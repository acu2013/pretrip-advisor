"""Takeoff alternate check: is a takeoff alternate required because the
flight could not come back to the departure airport with CAT I approach
minimums or better?

Default logic (all settings in config.yaml under takeoff_alternate):
- Minimums: the lowest operational CAT I approach at the departure airport
  from the `approaches` table; ILS / runway closure NOTAMs take an approach
  out. Airport not listed: default_minimums, and the page says so.
- Weather: departure TAF groups overlapping the window around departure
  time (TEMPO/PROB handled like the destination check) and, when departure
  is close, the current METAR.
- Below minimums = takeoff alternate required.
"""
import copy
from datetime import datetime, timedelta, timezone

from . import rules, weather

REQUIRED, NEAR, NOT_REQUIRED, UNKNOWN = (
    "TAKEOFF ALTERNATE REQUIRED", "NEAR MINIMUMS", "NOT REQUIRED", "NO FORECAST")
_MAP = {weather.ALT: REQUIRED, weather.NEAR: NEAR, weather.OK: NOT_REQUIRED,
        weather.UNKNOWN: UNKNOWN}


def rvr_to_sm(rvr, table):
    """Convert RVR feet to statute miles with the config table (nearest at or below)."""
    pts = sorted((int(k), float(v)) for k, v in table.items())
    best = pts[0][1]
    for ft, sm in pts:
        if ft <= rvr:
            best = sm
    return best


def minimums(leg, approaches, raw_notams, tcfg, wcfg, ncfg):
    """Return (ceiling_ft, visibility_sm, description, notes)."""
    notes = []
    apps = [a for a in approaches.get(leg.origin, []) or []
            if str(a.get("type", "")).upper().replace(" ", "") == "CATI"
            and a.get("da_ft") is not None and (a.get("rvr_ft") or a.get("vis_sm"))]
    if not apps:
        d = tcfg["default_minimums"]
        notes.append(f"No CAT I approach data for {leg.origin} in the approach table, "
                     f"using default {d['ceiling_ft']} ft / {d['visibility_sm']:g} SM")
        return d["ceiling_ft"], d["visibility_sm"], "default minimums", notes
    start = leg.dep - timedelta(minutes=tcfg["window_before_departure_minutes"])
    end = leg.dep + timedelta(minutes=tcfg["window_after_departure_minutes"])
    usable = []
    for a in apps:
        if raw_notams is None:
            usable.append(a)
            continue
        affecting, unclear = rules.approach_outages(a, raw_notams, start, end, ncfg)
        if affecting:
            notes.append(f"{a['name']} out: {affecting[0][:120]}")
        elif unclear:
            notes.append(f"{a['name']}: can't tell if this NOTAM affects it, not relied on: "
                         f"{unclear[0][:120]}")
        else:
            usable.append(a)
    if raw_notams is None:
        notes.append("NOTAMs not checked, so approach availability is unverified")
    if not usable:
        return None, None, "no operational CAT I approach", notes

    def vis(a):
        return a["vis_sm"] if a.get("vis_sm") is not None else rvr_to_sm(a["rvr_ft"], tcfg["rvr_to_sm"])

    best = min(usable, key=lambda a: (vis(a), a["da_ft"]))
    if raw_notams is not None:
        for text in rules.approach_warnings(best, raw_notams, start, end, ncfg)[:3]:
            notes.append(f"{best['name']}: NOTAM may raise minimums or restrict it, "
                         f"check the chart: {' '.join(text.split())[:120]}")
    mins = f"RVR {best['rvr_ft']}" if best.get("rvr_ft") else f"{best['vis_sm']:g} SM"
    return best["da_ft"], vis(best), f"{best['name']} ({best['da_ft']} ft / {mins})", notes


def check(leg, taf, metar, approaches, raw_notams, cfg, now=None):
    """Return dict(status, reasons, minimums, notes)."""
    tcfg, wcfg, ncfg = cfg["takeoff_alternate"], cfg["weather"], cfg["notams"]
    ceil_min, vis_min, desc, notes = minimums(leg, approaches, raw_notams, tcfg, wcfg, ncfg)
    out = {"status": NOT_REQUIRED, "reasons": [], "minimums": desc, "notes": notes}
    if ceil_min is None:
        out["status"] = REQUIRED
        out["reasons"].append(f"No operational CAT I approach at {leg.origin}")
        return out

    # Reuse the TAF/METAR evaluator with these minimums and this window.
    c = copy.deepcopy(wcfg)
    c["alternate_required"] = {"ceiling_ft": ceil_min, "visibility_sm": vis_min}
    c["near_minimums_buffer"] = tcfg["near_buffer"]
    c["window_before_eta_minutes"] = tcfg["window_before_departure_minutes"]
    c["window_after_eta_minutes"] = tcfg["window_after_departure_minutes"]
    if not tcfg.get("thunderstorms_require", False):
        c["thunderstorms"] = dict(c.get("thunderstorms") or {}, require_alternate=False)
    t = weather.evaluate_taf(taf, leg.dep, c)
    out["taf_periods"] = t.get("periods")
    out["status"] = _MAP[t["status"]]
    out["reasons"] += [f"TAF: {r}" for r in t["reasons"]]
    if t.get("ts"):
        out["status"] = REQUIRED
        out["reasons"] += [f"Thunderstorms: {x}" for x in t["ts"]]

    now = now or datetime.now(timezone.utc)
    if metar and (leg.dep - now).total_seconds() / 60 <= wcfg.get("metar_in_headline_within_minutes", 180):
        m = weather.evaluate_metar(metar, c)
        if m and m["status"] != weather.OK:
            st = _MAP[m["status"]]
            out["reasons"].append(f"METAR now: {', '.join(m['reasons'])}")
            if [REQUIRED, NEAR, UNKNOWN, NOT_REQUIRED].index(st) < \
                    [REQUIRED, NEAR, UNKNOWN, NOT_REQUIRED].index(out["status"]):
                out["status"] = st
    if not tcfg.get("thunderstorms_require", False):
        ts = weather.thunderstorms((taf or {}).get("rawTAF"), wcfg) + \
            weather.thunderstorms((metar or {}).get("rawOb"), wcfg)
        if ts:
            out["notes"].append("Thunderstorms in departure TAF/METAR (not counted for "
                                "takeoff alternate per config): " + " ".join(sorted(set(ts))))
    return out
