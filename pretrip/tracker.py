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
X
     one-line message says so; otherwise a full alert goes out. The new
     time becomes the reference.
4. If that re-check was done long before the new departure, the leg gets
   one more at the usual lead time (recheck.repeat_if_early_minutes).
5. From the alert until watch.stop_before_departure_minutes (15) before
   departure the leg is checked every watch.every_minutes (5). A short
   message goes out only if something significant changed since the last
   message; otherwise nothing is sent.

Legs are matched to their record by flight number, city pair and nearest
departure time, so a changed time never looks like a new flight. Records
live in DATA_DIR/alert_state.json and survive restarts. A record only
moves on once its message was really sent, so a failed send is retried.
"""
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from . import alert_format, significant

log = logging.getLogger(__name__)

DEFAULTS = {
    "lead_time_minutes": 60,
    "snapshot_minutes": 70,
    "departure_tolerance_minutes": {"early": 10, "late": 10},
    "recheck": {"atc_increase_minutes": 15, "repeat_if_early_minutes": 30},
    "watch": {"enabled": True, "every_minutes": 5, "stop_before_departure_minutes": 15, "notam_minutes": 15},
}
# A schedule entry this far from a known departure is another flight.
MATCH_WITHIN = timedelta(hours=12)
KEEP_AFTER_DEPARTURE = timedelta(hours=36)
# NOTAMs for a re-check must be pulled no longer than this before the need arose.
RECHECK_NOTAM_AGE = timedelta(minutes=5)

# The last look before departure may start this late (a slow round before it).
WATCH_GRACE = timedelta(minutes=2)

SNAPSHOT, SEND, RECHECK, REPEAT, WATCH = "snapshot", "send", "recheck", "repeat", "watch"


def _watch_settings(w):
    """The `watch` settings, None when it is off. A value that can't be used
    gives the default: it must not get in the way of the alert itself."""
    w = {"enabled": w} if isinstance(w, bool) else w if isinstance(w, dict) else {}
    if w.get("enabled") is False:
        return None

    def minutes(k, least):
        try:
            return timedelta(minutes=max(least, float(w[k])))
        except (KeyError, TypeError, ValueError, OverflowError):
            return timedelta(minutes=DEFAULTS["watch"][k])

    return {"every": minutes("every_minutes", 1), "stop": minutes("stop_before_departure_minutes", 0),
            "notam_age": minutes("notam_minutes", 0)}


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
        "watch": _watch_settings(a.get("watch")),
    }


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


def _log_state(leg, old, new, why=""):
    """A change of a leg's record in alert_state.json."""
    log.info("alert state of %s: %s -> %s%s", leg.key, old, new, f" ({why})" if why else "")


def _is_test(leg):
    return getattr(leg, "test_id", None) is not None


class Tracker:
    """One record per leg:

    dep         departure time last seen in the schedule
    base        reference departure of the last message; None = none sent yet
    checked_at  when the check behind that message was made
    signature   significant items as of the last message (significant.py)
    watched     when the leg was last looked at by the watch
    notified    a message was really sent (not held back by send: issues)
    outbox      a finished message waiting for its send time
    moved_from  original departure, if it moved before the first alert
    need_at     when the re-check now being done became necessary
    id          random, names this leg in the Show all address
    full        the full message as of the last check, for Show all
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
        r = {"id": secrets.token_hex(6), "full": None,
             "flight": leg.flight, "origin": leg.origin, "dest": leg.dest, "test": _is_test(leg),
             "dep": _iso(leg.dep), "base": None, "checked_at": None, "signature": None,
             "notified": False, "outbox": None, "moved_from": None, "need_at": None, "watched": None}
        self.records.append(r)
        return r

    def match(self, legs, now):
        """Pair the legs with their records (nearest departure first), drop
        old records. Returns the legs without repeats of the same entry."""
        self.records = [r for r in self.records if _dt(r["dep"]) + KEEP_AFTER_DEPARTURE > now]
        for r in self.records:   # saved by an older version
            r.setdefault("id", secrets.token_hex(6))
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

    def full(self, leg_id):
        """The full message for Show all: a dict with title, bodies (one text
        per message) and markdown, or None if there is none (any more)."""
        f = next((r.get("full") for r in self.records if r.get("id") == leg_id), None)
        if f and "bodies" not in f:   # saved by 0.21
            f = {**f, "bodies": [f["body"]]}
        return f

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
            log.info("alert for %s dropped before sending: departure moved from %s to %s", leg.key,
                     f"{_dt(r['outbox']['dep']):%H%MZ}", f"{leg.dep:%H%MZ}")
            _log_state(leg, "locked", "waiting for a new check")
            if r["base"] is None:
                r["moved_from"] = r["moved_from"] or r["outbox"]["dep"]
            r["outbox"] = None
        if not r or r["base"] is None:
            return SNAPSHOT, leg.dep - s["snapshot"]
        if moved(r["base"]):
            if not r["need_at"]:
                r["need_at"] = _iso(now)
                _log_state(leg, "alerted", "re-check due", f"departure moved from {_dt(r['base']):%H%MZ} "
                                                           f"to {leg.dep:%H%MZ}")
            return RECHECK, _dt(r["need_at"])
        r["need_at"] = None
        # A normal snapshot is already (snapshot - lead) older than the alert.
        at = _dt(r["base"]) - s["lead"]
        if at - _dt(r["checked_at"]) > s["snapshot"] - s["lead"] + s["repeat_if_early"]:
            return REPEAT, at
        return self._next_look(leg, r, s, now)

    @staticmethod
    def _next_look(leg, r, s, now):
        """(WATCH, time) of the look that is due or comes next, or None.
        Looks are a fixed interval apart from the alert time; missed ones
        are skipped, and one is not needed right after another check."""
        w = s["watch"]
        if not w:
            return None
        start, end = _dt(r["base"]) - s["lead"], leg.dep - w["stop"]
        if end < start or now > end + WATCH_GRACE:
            return None
        if now < start:
            return WATCH, start
        slot = start + (min(now, end) - start) // w["every"] * w["every"]
        if slot > max(_dt(t) for t in (r["checked_at"], r.get("watched")) if t):
            return WATCH, slot
        slot += w["every"]
        return (WATCH, slot) if slot <= end else None

    # ----- results -----

    def store(self, leg, action, rep, a, now, stale=False):
        """Turn a finished check into the message to send. `stale`: the
        NOTAMs could not be pulled again for this re-check."""
        s = settings(a)
        r = self.record(leg)
        before = "alerted" if r and r["base"] else "waiting" if r else "new"
        if not r:
            r = self._new(leg)
            self.by_key[(leg.key, _is_test(leg))] = r
        sig = significant.signature(rep)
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
            what = [c["label"] for c in significant.diff(r["signature"], sig, leg, significant.rules(a),
                                                         s["atc_increase"])] if r["signature"] else []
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
            body = alert_format.message(rep, a, lead=lead)
            prio, tags = alert_format.ntfy_extras(rep, a)
        r["full"] = alert_format.full(rep, a, now)
        r["outbox"] = {
            "title": title, "body": body, "priority": prio, "tags": tags,
            "markdown": alert_format.is_markdown(a), "dep": _iso(leg.dep), "send_at": _iso(send_at),
            "checked_at": _iso(now), "wanted": wanted,
            # Compare the next check with what this message says.
            "signature": significant.merge(r["signature"], sig, s["atc_increase"]) if r["signature"] else sig}
        self.save()
        _log_state(leg, before, "locked", f"{action} for departure {leg.dep:%H%MZ}, send at {send_at:%H%MZ}"
                                          + ("" if wanted else ", nothing flagged so it won't be sent"))

    def look(self, leg, rep, a, now, send):
        """Compare a check made by the watch with the last message and send
        what changed, if anything. Returns the labels of the changes. Raises
        if sending fails; the next tick then looks again."""
        s, r = settings(a), self.record(leg)
        old, sig = r["signature"], significant.signature(rep)
        found = []
        if old:   # else nothing to compare with yet (sent by an old version)
            sig = significant.carry_over(old, sig, leg)
            found = significant.diff(old, sig, leg, significant.rules(a), s["atc_increase"])
            sig = significant.merge(old, sig, s["atc_increase"])
        if found:
            title, body, prio, tags = alert_format.update(rep, found, a, now)
            r["full"] = alert_format.full(rep, a, now)
            send(title, body, priority=prio, tags=tags, markdown=alert_format.is_markdown(a))
            r["notified"] = True
        r.update(signature=sig, watched=_iso(now), full=alert_format.full(rep, a, now))
        self.save()
        return [c["label"] for c in found]

    def looked(self, leg, now):
        """Note a look that failed, so the next one waits its turn."""
        self.record(leg)["watched"] = _iso(now)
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
        _log_state(leg, "locked", "alerted", f"reference departure {locked:%H%MZ}"
                                             + ("" if leg.dep == locked else f", now {leg.dep:%H%MZ}"))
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
            seen = f" Last looked for changes {_dt(r['watched']):%H%MZ}." if r.get("watched") else ""
            return f"Alerted: checked {_dt(r['checked_at']):%H%MZ} for the {_dt(r['base']):%H%MZ} departure.{seen}"
        return None
