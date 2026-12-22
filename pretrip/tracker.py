"""Decides when each leg is checked and alerted, and follows its departure
time as the schedule changes.

1. `snapshot_minutes` (70) before departure the leg is checked and the
   alert text is locked. That departure time is the reference time.
2. The locked alert goes out `lead_time_minutes` (60) before the reference
   time. As long as the departure stays within
   `departure_tolerance_minutes` of the reference, nothing is checked or
   sent again; the alert only mentions the new time.
3. A move outside the tolerance:
   - before the alert went out: the snapshot is thrown away and the leg
     starts over with the new time, so there is still just one alert.
   - after it went out: the leg is re-checked right away. If nothing
     significant changed since the last full alert (see changes()), a
     one-line message says so; otherwise a full alert goes out. The new
     time becomes the reference.
4. If that re-check was done long before the new departure, the leg gets
   one more at the usual lead time (recheck.repeat_if_early_minutes).

Legs are matched to their record by flight number, city pair and nearest
departure time, so a changed time never looks like a new flight. Records
live in DATA_DIR/alert_state.json and survive restarts. A record only
moves on once its message was really sent, so a failed send is retried.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from . import alert_format, takeoff, weather

log = logging.getLogger(__name__)

DEFAULTS = {
    "lead_time_minutes": 60,
    "snapshot_minutes": 70,
    "departure_tolerance_minutes": {"early": 10, "late": 10},
    "recheck": {"atc_increase_minutes": 15, "repeat_if_early_minutes": 30},
}
# A schedule entry this far from a known departure is another flight.
MATCH_WITHIN = timedelta(hours=12)
KEEP_AFTER_DEPARTURE = timedelta(hours=36)
# NOTAMs for a re-check must be pulled no longer than this before the need arose.
RECHECK_NOTAM_AGE = timedelta(minutes=5)

SNAPSHOT, SEND, RECHECK, REPEAT = "snapshot", "send", "recheck", "repeat"


def settings(a):
    """The timing settings from the `alerts` section, with defaults for a
    config.yaml that doesn't have them yet."""
    a = a or {}

    def get(d, k, default):
        v = (d or {}).get(k)
        return default if v is None else v

    tol = a.get("departure_tolerance_minutes")
    if isinstance(tol, (int, float)):
        tol = {"early": tol, "late": tol}
    dt, dr = DEFAULTS["departure_tolerance_minutes"], DEFAULTS["recheck"]
    lead = float(get(a, "lead_time_minutes", DEFAULTS["lead_time_minutes"]))
    return {
        "lead": timedelta(minutes=lead),
        # Never later than the alert itself.
        "snapshot": timedelta(minutes=max(lead, float(get(a, "snapshot_minutes", DEFAULTS["snapshot_minutes"])))),
        "early": timedelta(minutes=abs(float(get(tol, "early", dt["early"])))),
        "late": timedelta(minutes=abs(float(get(tol, "late", dt["late"])))),
        "atc_increase": float(get(a.get("recheck"), "atc_increase_minutes", dr["atc_increase_minutes"])),
        "repeat_if_early": timedelta(minutes=float(
            get(a.get("recheck"), "repeat_if_early_minutes", dr["repeat_if_early_minutes"]))),
    }


# ----- what counts as a significant change ----------------------------------

def _alternate(status, required, unknown, exempt=None):
    if status == required:
        return "Y"
    if status in (None, unknown):
        return "?"
    return "N (exemption)" if exempt and status == exempt else "N"


def _flagged(items):
    return sorted({" ".join(n["text"].split()) for n in items or []
                   if n.get("severity", "alert") == "alert"})


def signature(rep):
    """The significant items of a check, in a form that can be saved."""
    t = rep.get("takeoff") or {}
    leg = rep["leg"]
    return {
        "taf": {leg.dest: rep.get("taf_raw"), leg.origin: t.get("taf_raw")},
        "takeoff_alternate": _alternate(t.get("status"), takeoff.REQUIRED, takeoff.UNKNOWN),
        "destination_alternate": _alternate((rep.get("wx") or {}).get("status"), weather.ALT,
                                            weather.UNKNOWN, weather.EXEMPT),
        "notams": {leg.dest: _flagged(rep.get("notams")),
                   leg.origin: _flagged((rep.get("origin") or {}).get("notams"))},
        "atc": {apt: [[e["type"], e["details"]] for e in evs]
                for apt, evs in (rep.get("atc") or {}).items()},
    }


_DURATION = re.compile(r"(?:(\d+)\s*(?:hours?|hrs?)\b)?(?:\s*(?:and\s+)?(\d+)\s*(?:minutes?|mins?)\b)?", re.I)


def _longest_delay(details):
    """The longest delay named in an ATC entry, in minutes (0 if none)."""
    return max((int(h or 0) * 60 + int(m or 0) for h, m in _DURATION.findall(details)), default=0)


def changes(old, new, atc_increase=15):
    """Significant changes from one signature to the next, as short texts:
    a new TAF, a changed alternate requirement (from any cause, METARs
    included), a newly flagged NOTAM, a new ATC delay or one that grew by
    `atc_increase` minutes. Things that went away are not listed, except
    for an alternate that is no longer required."""
    out = []
    for apt, raw in new["taf"].items():
        if raw and raw != old["taf"].get(apt):
            out.append(f"new TAF {apt}")
    for k, label in (("takeoff_alternate", "takeoff alternate"),
                     ("destination_alternate", "destination alternate")):
        if new[k] != old[k]:
            out.append(f"{label} required {old[k]} to {new[k]}")
    for apt, texts in new["notams"].items():
        n = len(set(texts) - set(old["notams"].get(apt) or []))
        if n:
            out.append(f"{n} new flagged NOTAM{'s' if n > 1 else ''} {apt}")
    for apt, evs in new["atc"].items():
        before = {}
        for kind, details in old["atc"].get(apt) or []:
            before[kind] = max(before.get(kind, 0), _longest_delay(details))
        for kind, details in evs:
            if kind not in before:
                out.append(f"new ATC {apt} {kind}")
            elif _longest_delay(details) - before[kind] >= atc_increase:
                out.append(f"longer ATC {apt} {kind}")
    return list(dict.fromkeys(out))


def missing(rep):
    """Whether part of the check could not be done, so "no significant
    changes" can't be claimed."""
    return bool(rep.get("errors") or rep.get("notam_status") == "pending"
                or (rep.get("origin") or {}).get("status") == "pending")


# ----- records --------------------------------------------------------------

def _iso(dt):
    return dt.isoformat() if dt else None


def _dt(s):
    return datetime.fromisoformat(s) if s else None


def _minutes(delta):
    m = round(delta.total_seconds() / 60)
    return f"{m:+d} min"


def _is_test(leg):
    return getattr(leg, "test_id", None) is not None


class Tracker:
    """One record per leg:

    dep         departure time last seen in the schedule
    base        reference departure of the last message; None = none sent yet
    checked_at  when the check behind that message was made
    signature   significant items of the last full alert
    notified    a message was really sent (not held back by send: issues)
    outbox      a finished message waiting for its send time
    moved_from  original departure, if it moved before the first alert
    need_at     when the re-check now being done became necessary
    """

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "alert_state.json")
        self.records = []
        self.by_key = {}
        self.old_keys = set()
        try:
            with open(self.path) as f:
                self.records = json.load(f)["records"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            # Up to 0.17 the sent alerts were a list of keys: don't repeat those.
            try:
                with open(os.path.join(data_dir, "alerts_sent.json")) as f:
                    self.old_keys = set(json.load(f))
            except (FileNotFoundError, ValueError, TypeError):
                pass

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"records": self.records}, f)
            os.replace(tmp, self.path)
        except OSError as e:  # the copy in memory still prevents repeats
            log.warning("could not save the alert state: %s", e)

    def _new(self, leg):
        r = {"flight": leg.flight, "origin": leg.origin, "dest": leg.dest, "test": _is_test(leg),
             "dep": _iso(leg.dep), "base": None, "checked_at": None, "signature": None,
             "notified": False, "outbox": None, "moved_from": None, "need_at": None}
        self.records.append(r)
        return r

    def match(self, legs, now):
        """Pair the legs with their records (nearest departure first), drop
        old records. Returns the legs without repeats of the same entry."""
        self.records = [r for r in self.records if _dt(r["dep"]) + KEEP_AFTER_DEPARTURE > now]
        unique = list({(leg.key, _is_test(leg)): leg for leg in legs}.values())
        pairs = []
        for i, leg in enumerate(unique):
            for j, r in enumerate(self.records):
                if (r["flight"], r["origin"], r["dest"], r["test"]) == \
                        (leg.flight, leg.origin, leg.dest, _is_test(leg)):
                    gap = abs(leg.dep - _dt(r["dep"]))
                    if gap <= MATCH_WITHIN:
                        pairs.append((gap, i, j))
        by_key, used = {}, set()
        for _, i, j in sorted(pairs):
            leg = unique[i]
            if (leg.key, _is_test(leg)) in by_key or j in used:
                continue
            used.add(j)
            by_key[(leg.key, _is_test(leg))] = self.records[j]
            self.records[j]["dep"] = _iso(leg.dep)
        for leg in unique:
            if leg.key in self.old_keys and (leg.key, _is_test(leg)) not in by_key:
                r = self._new(leg)
                r.update(base=_iso(leg.dep), notified=True,
                         checked_at=_iso(leg.dep - timedelta(minutes=60)))
                by_key[(leg.key, _is_test(leg))] = r
        self.by_key = by_key
        return unique

    def record(self, leg):
        return self.by_key.get((leg.key, _is_test(leg)))

    # ----- planning -----

    def plan(self, leg, a, now):
        """(action, time it is due) for this leg, or None if nothing is left
        to do. Follows a changed departure time."""
        if leg.deadhead and not (a or {}).get("include_deadheads", False):
            return None
        if leg.dep <= now:
            return None
        s = settings(a)

        def moved(ref):
            return not -s["early"] <= leg.dep - _dt(ref) <= s["late"]

        r = self.record(leg)
        if r and r["outbox"]:
            if not moved(r["outbox"]["dep"]):
                return SEND, _dt(r["outbox"]["send_at"])
            # Moved before the message went out: it is out of date.
            log.info("alert for %s dropped before sending: departure moved", leg.key)
            if r["base"] is None:
                r["moved_from"] = r["moved_from"] or r["outbox"]["dep"]
            r["outbox"] = None
        if not r or r["base"] is None:
            return SNAPSHOT, leg.dep - s["snapshot"]
        if moved(r["base"]):
            r["need_at"] = r["need_at"] or _iso(now)
            return RECHECK, _dt(r["need_at"])
        r["need_at"] = None
        # A normal snapshot is already (snapshot - lead) older than the alert.
        at = _dt(r["base"]) - s["lead"]
        if at - _dt(r["checked_at"]) > s["snapshot"] - s["lead"] + s["repeat_if_early"]:
            return REPEAT, at
        return None

    # ----- results -----

    def store(self, leg, action, rep, a, now, stale=False):
        """Turn a finished check into the message to send. `stale`: the
        NOTAMs could not be pulled again for this re-check."""
        s = settings(a)
        r = self.record(leg)
        if not r:
            r = self._new(leg)
            self.by_key[(leg.key, _is_test(leg))] = r
        sig = signature(rep)
        lead, short = [], False
        if action == SNAPSHOT:
            send_at = leg.dep - s["lead"]
            if r["moved_from"]:
                lead = [self._moved(leg, r["moved_from"])]
        else:
            send_at = now
            shift = leg.dep - _dt(r["base"])
            lead = [self._moved(leg, r["base"]) + ", re-checked" if action == RECHECK else
                    f"Re-checked {s['lead'].total_seconds() / 60:.0f} min before the new departure"]
            what = changes(r["signature"], sig, s["atc_increase"]) if r["signature"] else []
            short = bool(r["signature"]) and not what and not stale and not missing(rep)
            if what:
                lead.append("Changed: " + ", ".join(what))
            if stale:
                lead.append("NOTAMs could not be pulled again, they may be out of date")
        wanted = ((a or {}).get("send", "always") == "always" or bool(rep["flags"] or rep["errors"])
                  or (action != SNAPSHOT and r["notified"]))
        if short:
            body = alert_format.text(f"{lead[0]}.\nRe-check complete, no significant changes.", a)
            title, prio, tags = alert_format.short_title(leg, "re-check, no significant changes"), None, None
        else:
            title = alert_format.title(rep)
            if action != SNAPSHOT:
                title = title.replace(": ", f" ({_minutes(shift)}): " if action == RECHECK
                                      else " (re-check): ", 1)
            body = alert_format.body(rep, a, lead=lead)
            prio, tags = alert_format.ntfy_extras(rep, a)
        r["outbox"] = {
            "title": title, "body": body, "priority": prio, "tags": tags,
            "markdown": alert_format.is_markdown(a), "dep": _iso(leg.dep), "send_at": _iso(send_at),
            "checked_at": _iso(now), "wanted": wanted,
            # Compare the next re-check with what the last full alert said.
            "signature": r["signature"] if short else sig}
        self.save()

    @staticmethod
    def _moved(leg, old):
        old = _dt(old)
        return (f"Departure moved {_minutes(leg.dep - old)} "
                f"({old:%H%M}Z to {leg.dep_local():%H:%M}L/{leg.dep:%H%M}Z)")

    def deliver(self, leg, send):
        """Send the waiting message with send(title, body, priority=, tags=,
        markdown=). Raises if that fails; the message then stays waiting."""
        r = self.record(leg)
        o = r["outbox"]
        body, locked = o["body"], _dt(o["dep"])
        if leg.dep != locked:
            note = (f"Departure now {leg.dep_local():%H:%M}L/{leg.dep:%H%M}Z "
                    f"({_minutes(leg.dep - locked)}), checked for {locked:%H%M}Z")
            body = alert_format.prepend(body, note, o["markdown"])
        if o["wanted"]:
            send(o["title"], body, priority=o["priority"], tags=o["tags"], markdown=o["markdown"])
            r["notified"] = True
        r.update(base=o["dep"], checked_at=o["checked_at"], signature=o["signature"],
                 outbox=None, moved_from=None, need_at=None)
        self.save()
        return o["wanted"]

    def describe(self, leg):
        """One line about this leg's alert for the status page, or None."""
        r = self.record(leg)
        if not r:
            return None
        if r["outbox"]:
            o = r["outbox"]
            return (f"Alert locked: checked {_dt(o['checked_at']):%H%MZ} for the {_dt(o['dep']):%H%MZ} "
                    f"departure, goes out {_dt(o['send_at']):%H%MZ}.")
        if r["base"]:
            return f"Alerted: checked {_dt(r['checked_at']):%H%MZ} for the {_dt(r['base']):%H%MZ} departure."
        return None
