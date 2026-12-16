"""Run all checks for one leg and build a report."""
import logging

from . import airports, atc, notams, weather

log = logging.getLogger(__name__)


def check_leg(leg, cfg):
    dest_icao = airports.icao(leg.dest)
    rep = {"leg": leg, "errors": [], "weather": None, "metar": None,
           "notams": None, "atc": {}, "flags": [], "taf_raw": None, "metar_check": None}

    try:
        taf = weather.fetch_taf(dest_icao)
        rep["taf_raw"] = taf.get("rawTAF") if taf else None
        rep["weather"] = weather.evaluate_taf(taf, leg.arr, cfg["weather"])
        metar = weather.fetch_metar(dest_icao)
        rep["metar"] = weather.metar_summary(metar)
        rep["metar_check"] = weather.evaluate_metar(metar, cfg["weather"])
    except Exception as e:  # keep going with the other checks
        log.warning("weather check failed for %s: %s", dest_icao, e)
        rep["errors"].append(f"Weather unavailable: {e}")

    if notams.provider() != "none":
        try:
            raw = [notams.normalize(n) for n in notams.fetch(dest_icao)]
            rep["notams"] = notams.classify(raw, leg.arr, cfg["notams"])
        except Exception as e:
            log.warning("NOTAM check failed for %s: %s", dest_icao, e)
            rep["errors"].append(f"NOTAMs unavailable: {e}")

    try:
        events = atc.fetch()
        if cfg["atc"].get("check_departure", True):
            rep["atc"][leg.origin] = atc.for_airport(events, leg.origin)
        if cfg["atc"].get("check_arrival", True):
            rep["atc"][leg.dest] = atc.for_airport(events, leg.dest)
    except Exception as e:
        log.warning("NAS status check failed: %s", e)
        rep["errors"].append(f"ATC status unavailable: {e}")

    w = rep["weather"]
    if w and w["status"] != weather.OK:
        rep["flags"].append(f"{leg.dest} {w['status']}")
    if rep["notams"]:
        cats = sorted({c for n in rep["notams"] for c in n["categories"]})
        rep["flags"].append(f"{leg.dest} NOTAMs: {', '.join(c.replace('_', ' ') for c in cats)}")
    for apt, evs in rep["atc"].items():
        for e in evs:
            rep["flags"].append(f"{apt} {e['type']}")
    return rep


def alert_text(rep):
    leg = rep["leg"]
    lines = [f"{leg.flight} {leg.origin}-{leg.dest} dep {leg.dep_local():%H:%M} local "
             f"({leg.dep:%H%MZ}), ETA {leg.arr_local():%H:%M} local"]
    w = rep["weather"]
    if w:
        lines.append(f"WX {leg.dest}: {w['status']}")
        lines += [f"  {r}" for r in w["reasons"]]
    if rep["metar"]:
        mc = rep["metar_check"]
        lines.append(f"  Now (METAR, not a forecast for ETA): {mc['status'] if mc else ''}")
        lines.append(f"  {rep['metar']}")
    if rep["notams"] is None:
        lines.append("NOTAMs: not checked")
    elif rep["notams"]:
        lines.append(f"NOTAMs {leg.dest}:")
        lines += [f"  {n['text'][:200]}" for n in rep["notams"]]
    for apt, evs in rep["atc"].items():
        for e in evs:
            lines.append(f"ATC {apt}: {e['type']} {e['details']}")
    if not any(rep["atc"].values()) and rep["atc"]:
        lines.append("ATC: no delays reported")
    lines += [f"! {e}" for e in rep["errors"]]
    lines.append("Planning aid only. Verify with official sources.")
    return "\n".join(lines)
