"""Canadian "no alternate required" check, from 1 hour before to 1 hour
after ETA (settings in config.yaml under weather.canada):

- No risk of fog (FG in any TAF group in the window, TEMPO/PROB included)
  and no visibility below 3 SM.
- Forecast ceiling at least FAF altitude + 1000 ft with 3 SM, or at least
  MDA + 1500 ft with 6 SM. FAF/MDA are MSL from the `approaches` table;
  the TAF ceiling (above the airport) plus field elevation is compared.
- No freezing rain, freezing drizzle or ice pellets (sleet).
- At least two separate runways operational (OurAirports list, minus
  runways closed by NOTAM).

The app only sees the TAF. "Risk" judged from anything else (forecaster
discussion, local knowledge) is not seen.
"""
import re
from datetime import timedelta

from . import airports, notams as notam_mod, rules, runways, weather

RWY_RE = re.compile(r"\bRWY\s*0?(\d{1,2}[LRC]?)")


def applies(leg, cfg):
    c = cfg.get("canada") or {}
    if not c.get("enabled", False):
        return False
    try:
        return airports.info(leg.dest).get("country") in c.get("countries", ["CA"])
    except KeyError:
        return False


def _window_groups(taf, start, end):
    for g in (taf or {}).get("fcsts") or []:
        g_from, g_to = weather._ts(g["timeFrom"]), weather._ts(g["timeTo"])
        if g_to <= start or g_from >= end:
            continue
        change = (g.get("fcstChange") or "").upper()
        yield g, f"{weather._label(g, change)} {g_from:%d%H%MZ}-{g_to:%d%H%MZ}"


def operational_runways(leg, raw_notams, start, end, cfg, ncfg):
    """Return (count, names, notes)."""
    c = cfg["canada"]
    override = (c.get("runway_count_override") or {}).get(leg.dest)
    if override is not None:
        return int(override), [], [f"Runway count {override} from config.yaml override"]
    rwys = runways.for_airport(airports.icao(leg.dest))
    notes = [f"Runways from OurAirports (not official): {', '.join(r['name'] for r in rwys) or 'none'}"]
    if raw_notams is None:
        return len(rwys), [r["name"] for r in rwys], notes + ["NOTAMs not checked: closures unknown"]
    closed = set()
    for n in notam_mod.classify(raw_notams, None, ncfg, start=start, end=end):
        if "runway_closure" in n["categories"]:
            closed |= {x.upper().lstrip("0") for x in RWY_RE.findall(n["text"].upper())}
    open_rwys = [r for r in rwys if not set(r["ends"]) & closed]
    shut = [r["name"] for r in rwys if set(r["ends"]) & closed]
    if shut:
        notes.append(f"Closed by NOTAM: {', '.join(shut)}")
    return len(open_rwys), [r["name"] for r in open_rwys], notes


def check(rep, leg, taf, approaches, raw_notams, cfg, ncfg):
    """Return dict(ok, tests). tests = [(PASS|FAIL|WARN, text)]."""
    c = cfg["canada"]
    w = rep["weather"]
    start, end = w["window"]
    tests = []

    def test(ok, text):
        tests.append(("PASS" if ok else "FAIL", text))
        return ok

    fog, low_vis, frz, ceils, viss = [], [], [], [], []
    fog_re, frz_re = re.compile(c["fog_pattern"]), re.compile(c["freezing_pattern"])
    covers = {x.upper() for x in cfg["ceiling_covers"]}
    for g, label in _window_groups(taf, start, end):
        wx = (g.get("wxString") or "").upper()
        vis = weather.parse_visib(g.get("visib"))
        ceil = weather.ceiling_ft(g, covers)
        if fog_re.search(wx):
            fog.append(f"{label} {wx}")
        if vis is not None and vis < c["min_visibility_sm"]:
            low_vis.append(f"{label} {vis:g} SM")
        if frz_re.search(wx):
            frz.append(f"{label} {wx}")
        if ceil is not None:
            ceils.append(ceil)
        if vis is not None:
            viss.append(vis)

    ok = True
    ok &= test(not fog, "No fog forecast" if not fog else "Fog risk: " + "; ".join(fog))
    ok &= test(not low_vis, f"No visibility below {c['min_visibility_sm']:g} SM" if not low_vis
               else "Visibility below limit: " + "; ".join(low_vis))
    ok &= test(not frz, "No freezing rain, freezing drizzle or ice pellets" if not frz
               else "Freezing precipitation: " + "; ".join(frz))

    # Ceiling vs FAF / MDA (MSL), using field elevation.
    elev = airports.info(leg.dest).get("elevation") or 0
    low_ceil = min(ceils) if ceils else None
    vis_min = min(viss) if viss else None
    ceil_msl = None if low_ceil is None else low_ceil + elev
    ceil_txt = "no ceiling" if low_ceil is None else f"{low_ceil} ft AGL ({ceil_msl:.0f} MSL)"
    apps = [a for a in approaches.get(leg.dest, []) or []
            if a.get("faf_ft") is not None or a.get("mda_ft") is not None]
    # Approaches knocked out by NOTAM don't count.
    usable = []
    for a in apps:
        if raw_notams is not None:
            affecting, unclear = rules.approach_outages(a, raw_notams, leg.dep, end, ncfg)
            if affecting or unclear:
                tests.append(("WARN", f"{a['name']} not used: {(affecting or unclear)[0][:100]}"))
                continue
        usable.append(a)
    if not apps:
        ok &= test(False, f"No FAF altitude or MDA for {leg.dest} in config.yaml (approaches)")
    else:
        best = None
        for a in usable:
            if a.get("faf_ft") is not None and (ceil_msl is None or ceil_msl >= a["faf_ft"] + c["faf_margin_ft"]) \
                    and vis_min is not None and vis_min >= c["faf_visibility_sm"]:
                best = f"{a['name']}: FAF {a['faf_ft']} + {c['faf_margin_ft']} ft, {c['faf_visibility_sm']:g} SM"
                break
            if a.get("mda_ft") is not None and (ceil_msl is None or ceil_msl >= a["mda_ft"] + c["mda_margin_ft"]) \
                    and vis_min is not None and vis_min >= c["mda_visibility_sm"]:
                best = f"{a['name']}: MDA {a['mda_ft']} + {c['mda_margin_ft']} ft, {c['mda_visibility_sm']:g} SM"
                break
        ok &= test(best is not None,
                   f"Lowest ceiling {ceil_txt}, lowest vis {vis_min if vis_min is not None else 'unknown'} SM "
                   + (f"meets {best}" if best else "does not meet FAF + 1000 / 3 SM or MDA + 1500 / 6 SM "
                      "for any listed approach"))

    count, names, notes = operational_runways(leg, raw_notams, leg.dep, end, cfg, ncfg)
    ok &= test(count >= c["min_runways"],
               f"{count} operational runway(s), need {c['min_runways']}" + (f": {', '.join(names)}" if names else ""))
    tests += [("WARN", n) for n in notes]
    if raw_notams is None and c.get("require_notam_check", True):
        ok &= test(False, "NOTAMs not checked, so runway and approach status can't be confirmed")
    return {"ok": bool(ok), "tests": tests}
