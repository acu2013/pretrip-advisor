"""What counts as a significant change between two checks of a leg. Used by
the re-check after a departure change and by the watch between the alert and
departure (see tracker.py).

A check is reduced to its signature: a small dict that can be saved. diff()
compares two of them. Each kind of change can be switched on or off under
alerts.significant_changes in config.yaml.
"""
import logging
import re

from . import atis_parse, notams, takeoff, weather

log = logging.getLogger(__name__)

RULES = {
    "new_taf": True,                 # any new or amended TAF, either airport
    "takeoff_alternate": True,       # requirement changed (METARs included)
    "destination_alternate": True,
    "new_flagged_notam": True,
    "new_atc_delay": True,
    "longer_atc_delay": True,        # by recheck.atc_increase_minutes
    "atis_runways": True,            # departing (origin) / landing (destination)
    "atis_approaches": True,         # approach type for the same landing runway
    "atis_closures": True,           # a runway closure not mentioned before
    "new_atis": False,               # every new letter
    "new_metar": False,              # every new METAR or SPECI
}
SEEN_TAFS = 6


def rules(alerts_cfg):
    user = (alerts_cfg or {}).get("significant_changes")
    out = dict(RULES)
    if isinstance(user, dict):
        out.update({k: bool(v) for k, v in user.items() if k in RULES and v is not None})
    return out


# ----- signature ------------------------------------------------------------

def _alternate(status, required, unknown, exempt=None):
    if status == required:
        return "Y"
    if status in (None, unknown):
        return "?"
    return "N (exemption)" if exempt and status == exempt else "N"


def notam_key(n):
    return " ".join(n["text"].split())


def _flagged(items):
    return sorted({notam_key(n) for n in items or [] if n.get("severity", "alert") == "alert"})


def _closed_by_notam(items):
    return sorted({atis_parse.strip_name(r) for n in items or [] if n.get("closure")
                   for r in notams.runways(n["text"])})


def _atis(a, role):
    """The runway information of a datis.report(), None without one."""
    if not a or a.get("status") != "ok":
        return None
    rw = a["runways"]
    landing = role == "destination"
    try:
        closed = atis_parse.closures(a.get("text"))
    except Exception as e:  # odd ATIS wording must never stop an alert
        log.warning("closures in the ATIS could not be read: %s", type(e).__name__)
        closed = []
    return {"letter": a.get("letter"), "time": a.get("time"), "issued": a.get("issued"),
            "runways": sorted(rw["arrivals" if landing else "departures"]),
            "approaches": {x["runway"]: sorted(x["types"]) for x in rw["approaches"]} if landing else {},
            "closed": closed}


def signature(rep):
    """The significant items of a check, in a form that can be saved."""
    t = rep.get("takeoff") or {}
    o = rep.get("origin") or {}
    leg = rep["leg"]
    broadcast = rep.get("atis") or {}
    atis = {leg.dest: _atis(broadcast.get("destination"), "destination"),
            leg.origin: _atis(broadcast.get("departure"), "departure")}
    return {
        "taf": {leg.dest: rep.get("taf_raw"), leg.origin: t.get("taf_raw")},
        "metar": {leg.dest: rep.get("metar"), leg.origin: t.get("metar")},
        "takeoff_alternate": _alternate(t.get("status"), takeoff.REQUIRED, takeoff.UNKNOWN),
        "destination_alternate": _alternate((rep.get("wx") or {}).get("status"), weather.ALT,
                                            weather.UNKNOWN, weather.EXEMPT),
        "notams": {leg.dest: _flagged(rep.get("notams")), leg.origin: _flagged(o.get("notams"))},
        "notams_ok": {leg.dest: rep.get("notam_status") == "ok", leg.origin: o.get("status") == "ok"},
        "closed": {leg.dest: _closed_by_notam(rep.get("notams")),
                   leg.origin: _closed_by_notam(o.get("notams"))},
        "atc": {apt: [[e["type"], e["details"]] for e in evs]
                for apt, evs in (rep.get("atc") or {}).items()},
        "atis": {apt: a for apt, a in atis.items() if a},
    }


def _of(sig, part, apt, default=None):
    """sig[part][apt]; signatures saved by older versions lack some parts."""
    return (sig.get(part) or {}).get(apt) or default


def carry_over(old, new, leg):
    """`new` with the alternate requirements this check could not establish
    taken from `old`, so a source that is briefly down doesn't look like a
    change (and then like another one when it is back)."""
    out = dict(new)
    for k, apt in (("takeoff_alternate", leg.origin), ("destination_alternate", leg.dest)):
        # Without NOTAMs an approach can't be confirmed, which may turn an
        # exemption into "required".
        no_notams = _of(old, "notams_ok", apt) and not _of(new, "notams_ok", apt)
        # Without the METAR a requirement that came from it seems gone.
        no_metar = _of(old, "metar", apt) and not _of(new, "metar", apt) and new[k] != "Y"
        if new[k] == "?" or no_notams or no_metar:
            out[k] = old[k]
    return out


# ----- comparing ------------------------------------------------------------

_DURATION = re.compile(r"(?:(\d+)\s*(?:hours?|hrs?)\b)?(?:\s*(?:and\s+)?(\d+)\s*(?:minutes?|mins?)\b)?", re.I)


def _longest_delay(details):
    """The longest delay named in an ATC entry, in minutes (0 if none)."""
    return max((int(h or 0) * 60 + int(m or 0) for h, m in _DURATION.findall(details)), default=0)


def _delays(entries):
    """{type of ATC entry: longest delay}"""
    out = {}
    for kind, details in entries or []:
        out[kind] = max(out.get(kind, 0), _longest_delay(details))
    return out


def _in_use(a):
    return ", ".join(r + (f" ({'/'.join(a['approaches'][r])})" if a["approaches"].get(r) else "")
                     for r in a["runways"])


def _atis_changes(apt, role, old, new, on):
    was, now = _of(old, "atis", apt), _of(new, "atis", apt)
    if not was or not now:
        return
    if was["issued"] and now["issued"] and now["issued"] < was["issued"]:
        return   # an older copy than the one already compared
    verb = "landing" if role == "destination" else "departing"
    # An empty list means "not recognized", not "none in use".
    moved = was["runways"] and now["runways"] and was["runways"] != now["runways"]
    other = any(was["approaches"].get(r) and t and was["approaches"][r] != t
                for r, t in now["approaches"].items())
    if (moved and on["atis_runways"]) or (other and on["atis_approaches"]):
        yield {"kind": "atis_runways", "apt": apt, "short": f"RWYS {apt}",
               "label": f"{apt} {verb} {_in_use(now)}, was {_in_use(was)}"}
    if on["atis_closures"]:
        known = set(was["closed"]) | set(_of(old, "closed", apt, [])) | set(_of(new, "closed", apt, []))
        shut = [r for r in now["closed"] if r not in known]
        if shut:
            yield {"kind": "atis_closures", "apt": apt, "short": f"RWY CLSD {apt}",
                   "label": f"{apt} ATIS: RWY {', '.join(shut)} closed"}
    if on["new_atis"] and (was["letter"], was["time"]) != (now["letter"], now["time"]):
        yield {"kind": "new_atis", "apt": apt, "short": f"ATIS {apt}",
               "label": f"new ATIS {apt} {now['letter'] or ''}".strip()}


def diff(old, new, leg, on=RULES, atc_increase=15):
    """Significant changes from one signature to the next. Things that went
    away are not listed, except for an alternate that is no longer required.
    Each is a dict: kind (a key of RULES), label (a short text), short (for
    a title), apt, and new (NOTAM texts or ATC entries)."""
    out = []
    apts = list(dict.fromkeys((leg.dest, leg.origin)))
    for apt in apts:
        raw = _of(new, "taf", apt)
        if on["new_taf"] and raw and raw != _of(old, "taf", apt) and raw not in _of(old, "taf_seen", apt, []):
            out.append({"kind": "new_taf", "apt": apt, "label": f"new TAF {apt}", "short": f"TAF {apt}"})
    for k, apt, name in (("takeoff_alternate", leg.origin, "T/O ALT"),
                         ("destination_alternate", leg.dest, "DEST ALT")):
        if on[k] and new[k] != old[k]:
            out.append({"kind": k, "apt": apt, "was": old[k], "now": new[k],
                        "label": f"{k.replace('_', ' ')} required {old[k]} to {new[k]}",
                        "short": f"{name} {'REQ' if new[k] == 'Y' else 'not req' if new[k][0] == 'N' else '?'}"})
    for apt in apts if on["new_flagged_notam"] else []:
        before = set(_of(old, "notams", apt, []))
        texts = [t for t in _of(new, "notams", apt, []) if t not in before]
        if texts:
            n = len(texts)
            out.append({"kind": "new_flagged_notam", "apt": apt, "new": texts, "short": f"NOTAMs {apt}",
                        "label": f"{n} new flagged NOTAM{'s' if n > 1 else ''} {apt}"})
    for apt in apts:
        before = _delays(_of(old, "atc", apt))
        entries = _of(new, "atc", apt, [])
        for kind, delay in _delays(entries).items():
            if kind not in before:
                rule, word = "new_atc_delay", "new"
            elif delay - before[kind] >= atc_increase:
                rule, word = "longer_atc_delay", "longer"
            else:
                continue
            if on[rule]:
                out.append({"kind": rule, "apt": apt, "label": f"{word} ATC {apt} {kind}", "short": f"ATC {apt}",
                            "new": [e for e in entries if e[0] == kind]})
    out += _atis_changes(leg.dest, "destination", old, new, on)
    out += _atis_changes(leg.origin, "departure", old, new, on)
    for apt in apts if on["new_metar"] else []:
        raw = _of(new, "metar", apt)
        if raw and raw != _of(old, "metar", apt):
            out.append({"kind": "new_metar", "apt": apt, "label": f"new METAR {apt}", "short": f"METAR {apt}"})
    return out


def _merge_atis(was, now):
    if not was or not now:
        return now or was
    if was["issued"] and now["issued"] and now["issued"] < was["issued"]:
        return was
    runways = now["runways"] or was["runways"]
    types = {**was["approaches"], **{r: t for r, t in now["approaches"].items() if t}}
    return {**now, "runways": runways, "approaches": {r: t for r, t in types.items() if r in runways},
            "closed": sorted(set(was["closed"]) | set(now["closed"]))}


def merge(old, new, atc_increase=15):
    """What to compare the next check with, once the changes in `new` were
    reported (or there were none). Parts missing from `new` stay as they
    were, NOTAMs, TAFs and ATIS closures already seen are remembered, and an
    ATC delay keeps the length last reported, so slow growth adds up."""
    out = dict(new)
    apts = list(new["taf"])
    out["taf_seen"] = {a: list(dict.fromkeys(
        [*_of(old, "taf_seen", a, []), *(x for x in (_of(old, "taf", a), _of(new, "taf", a)) if x)]))[-SEEN_TAFS:]
        for a in apts}
    for part in ("taf", "metar", "notams_ok"):
        out[part] = {a: _of(new, part, a) or _of(old, part, a) for a in apts}
    for part in ("notams", "closed"):
        out[part] = {a: sorted({*_of(old, part, a, []), *_of(new, part, a, [])}) for a in apts}
    out["atc"] = {a: evs for a, evs in (old.get("atc") or {}).items() if a not in new["atc"]}
    for apt, evs in new["atc"].items():
        before, now, kept = _delays(_of(old, "atc", apt)), _delays(evs), []
        for kind, delay in now.items():
            source = _of(old, "atc", apt) if kind in before and delay - before[kind] < atc_increase else evs
            kept += [e for e in source if e[0] == kind]
        out["atc"][apt] = kept
    atis = {a: _merge_atis(_of(old, "atis", a), _of(new, "atis", a)) for a in apts}
    out["atis"] = {a: x for a, x in atis.items() if x}
    return out
