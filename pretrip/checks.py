"""Run all checks for one leg and build a report."""
import logging
from datetime import datetime, timedelta, timezone

from . import airports, approaches, atc, notams, rules, takeoff, weather

log = logging.getLogger(__name__)


def check_leg(leg, cfg):
    dest_icao = airports.icao(leg.dest)
    rep = {"leg": leg, "errors": [], "weather": None, "metar": None,
           "notams": None, "atc": {}, "flags": [], "taf_raw": None, "metar_check": None,
           "wx": None, "wx_note": None, "takeoff": None, "notam_status": "off",
           "notams_all": None, "notams_hidden": {}, "notams_total": None,
           "origin": None,
           "notams_pulled": None, "notam_retry_at": None, "taf_segments": None}

    try:
        taf = weather.fetch_taf(dest_icao)
        rep["taf_raw"] = taf.get("rawTAF") if taf else None
        rep["taf"] = taf
        rep["weather"] = weather.evaluate_taf(taf, leg.arr, cfg["weather"])
        if (cfg["weather"].get("taf_highlight") or {}).get("enabled", True) \
                and not rep["weather"].get("beyond_taf"):
            rep["taf_segments"] = weather.taf_segments(rep["taf_raw"], rep["weather"].get("periods"))
        metar = weather.fetch_metar(dest_icao)
        rep["metar"] = weather.metar_summary(metar)
        rep["metar_check"] = weather.evaluate_metar(metar, cfg["weather"])
    except Exception as e:  # keep going with the other checks
        log.warning("weather check failed for %s: %s", dest_icao, e)
        rep["errors"].append(f"Weather unavailable: {e}")

    raw_notams = None
    if notams.provider() != "none":
        try:
            raw_notams = notams.get(dest_icao)
            ncfg = cfg["notams"]
            start = leg.arr - timedelta(minutes=ncfg["window_before_eta_minutes"])
            end = leg.arr + timedelta(minutes=ncfg["window_after_eta_minutes"])
            # NOTAMs for a runway (or airport) that is closed anyway are
            # left out of the flagged list and the alert; they stay in the
            # full list with a note. Approach checks below still see them.
            rep["notams"], hidden = notams.hide_under_closures(
                notams.classify(raw_notams, leg.arr, ncfg), start, end)
            rep["notams_hidden"] = {h["text"]: h["hidden_by"] for h in hidden}
            rep["notams_all"] = notams.active(raw_notams, start, end)
            rep["notams_total"] = len(raw_notams)
            rep["notam_status"] = "ok"
            rep["notams_pulled"] = notams.fetched_at(dest_icao) if notams.provider() == "nms" else None
        except notams.RateLimited as e:
            # Not an error: the rate limit says when it can be pulled.
            rep["notam_status"] = "pending"
            rep["notam_retry_at"] = e.retry_at
        except Exception as e:
            log.warning("NOTAM check failed for %s: %s", dest_icao, e)
            rep["notam_status"] = "unavailable"
            rep["errors"].append(f"NOTAMs unavailable for {leg.dest}: {e}")

    if notams.provider() != "none" and notams.departure_settings(cfg)["enabled"]:
        rep["origin"] = departure_notams(leg, cfg)
        if rep["origin"].get("error"):
            rep["errors"].append(rep["origin"]["error"])

    try:
        events = atc.fetch()
        # notams.ignore (VTOL-only items) applies to NAS Status entries too.
        ignore = list(cfg["atc"].get("ignore_patterns") or []) + \
            [p.pattern for p in notams.ignore_patterns(cfg.get("notams") or {})]
        if cfg["atc"].get("check_departure", True):
            rep["atc"][leg.origin] = atc.for_airport(events, leg.origin, ignore)
        if cfg["atc"].get("check_arrival", True):
            rep["atc"][leg.dest] = atc.for_airport(events, leg.dest, ignore)
    except Exception as e:
        log.warning("NAS status check failed: %s", e)
        rep["errors"].append(f"ATC status unavailable: {e}")

    try:
        rules.apply(rep, leg, cfg["weather"], approaches.table(cfg.get("approaches")), raw_notams, cfg["notams"])
    except Exception as e:
        log.warning("ops rules failed for %s: %s", leg.dest, e)
        rep["errors"].append(f"Ops-spec rules (thunderstorms / Exemption 10332) failed: {e}")
    rep["wx"], rep["wx_note"] = headline(rep, leg, cfg["weather"])

    tcfg = cfg.get("takeoff_alternate") or {}
    if tcfg.get("enabled", False):
        try:
            rep["takeoff"] = check_takeoff(leg, cfg)
        except Exception as e:
            log.warning("takeoff alternate check failed for %s: %s", leg.origin, e)
            rep["errors"].append(f"Takeoff alternate check failed: {e}")
    if rep["takeoff"] and rep["takeoff"]["status"] != takeoff.NOT_REQUIRED:
        rep["flags"].append(f"{leg.origin} {rep['takeoff']['status']}")
    if rep["wx"] and rep["wx"]["status"] != weather.OK:
        rep["flags"].append(f"{leg.dest} {rep['wx']['status']} ({rep['wx']['source']})")
    alert_notams = [n for n in rep["notams"] or [] if n.get("severity", "alert") == "alert"]
    if alert_notams:
        cats = list(dict.fromkeys(c for n in alert_notams for c in n["categories"]))
        rep["flags"].append(f"{leg.dest} NOTAMs: {', '.join(c.replace('_', ' ') for c in cats)}")
    o_alert = [n for n in (rep["origin"] or {}).get("notams") or [] if n["severity"] == "alert"]
    if o_alert:
        cats = list(dict.fromkeys(c for n in o_alert for c in n["categories"]))
        rep["flags"].append(f"{leg.origin} NOTAMs: {', '.join(c.replace('_', ' ') for c in cats)}")
    for apt, evs in rep["atc"].items():
        for e in evs:
            rep["flags"].append(f"{apt} {e['type']}")
    return rep


def departure_notams(leg, cfg):
    """The departure airport's NOTAMs, filtered and grouped the same way as
    the destination's, for departure to window_after_departure_minutes
    after (notams.departure). The takeoff alternate check is separate."""
    icao = airports.icao(leg.origin)
    d = notams.departure_settings(cfg)
    ncfg = cfg["notams"]
    start = leg.dep - timedelta(minutes=d["before"])
    end = leg.dep + timedelta(minutes=d["after"])
    out = {"status": "off", "notams": None, "hidden": {}, "all": None, "total": None,
           "pulled": None, "retry_at": None, "error": None, "window": (start, end)}
    try:
        raw = notams.get(icao)
    except notams.RateLimited as e:
        out.update(status="pending", retry_at=e.retry_at)
        return out
    except Exception as e:
        log.warning("NOTAM check failed for %s: %s", icao, e)
        out.update(status="unavailable", error=f"NOTAMs unavailable for {leg.origin}: {e}")
        return out
    shown, hidden = notams.hide_under_closures(
        notams.classify(raw, None, ncfg, start=start, end=end), start, end)
    out.update(status="ok", notams=shown, hidden={h["text"]: h["hidden_by"] for h in hidden},
               all=notams.active(raw, start, end), total=len(raw),
               pulled=notams.fetched_at(icao) if notams.provider() == "nms" else None)
    return out


def check_takeoff(leg, cfg):
    icao = airports.icao(leg.origin)
    taf, metar = weather.fetch_taf(icao), weather.fetch_metar(icao)
    raw, note, pending_at = None, None, None
    if notams.provider() != "none":
        try:
            raw = notams.get(icao)
        except notams.RateLimited as e:
            pending_at = e.retry_at
            note = f"NOTAMs for {leg.origin} not pulled yet (rate limit), approaches unverified"
        except Exception as e:
            log.warning("NOTAM check failed for %s: %s", icao, e)
            note = f"NOTAMs unavailable for {leg.origin}: {e}"
    out = takeoff.check(leg, taf, metar, approaches.table(cfg.get("approaches")), raw, cfg)
    if raw is not None:
        tcfg = cfg["takeoff_alternate"]
        out["notams_all"] = notams.active(
            raw, leg.dep - timedelta(minutes=tcfg["window_before_departure_minutes"]),
            leg.dep + timedelta(minutes=tcfg["window_after_departure_minutes"]))
    if note:
        out["notes"].append(note)
    out["notam_retry_at"] = pending_at
    out["metar"] = weather.metar_summary(metar)
    return out


def headline(rep, leg, cfg, now=None):
    """Pick the destination weather status to lead with, and say where it
    came from. The TAF for the ETA window is the basis. When the ETA is
    close (metar_in_headline_within_minutes), a worse current METAR wins.
    Otherwise a worse METAR is shown as a note."""
    w, m = rep["weather"], rep["metar_check"]
    if not w:
        return None, None
    best = {"status": w["status"], "source": "TAF for ETA window"}
    if w.get("canada"):
        best["source"] = "1-2-3 and Canadian rules, TAF for ETA window"
        if m and m["status"] != weather.OK:
            return best, f"Current METAR: {m['status'].lower()} by the 1-2-3 values"
        return best, None
    if w.get("exemption"):
        best["source"] = w["exemption"]["label"]
    if w.get("exemption") and m:
        m = dict(m)
        if m.get("ts"):
            m["status"] = weather.ALT
        elif (m.get("ceiling") is None or m["ceiling"] >= w["exemption"]["ceiling_ft"]) and \
                (m.get("vis") is not None and m["vis"] >= w["exemption"]["visibility_sm"]):
            m["status"] = weather.OK  # current conditions meet the exemption values
    if not m or weather.RANK[m["status"]] <= weather.RANK[w["status"]]:
        return best, None
    now = now or datetime.now(timezone.utc)
    close = (leg.arr - now).total_seconds() / 60 <= cfg.get("metar_in_headline_within_minutes", 180)
    if close:
        return {"status": m["status"], "source": "current METAR, worse than the TAF"}, None
    return best, f"Current METAR is worse ({m['status'].lower()}), but ETA is still hours away"


def notam_lines(label, flagged_and_info, hidden):
    """Alert text for one airport's classified NOTAMs: flagged ones under
    their priority headings, then counts of info and hidden ones."""
    lines = []
    flagged = [n for n in flagged_and_info or [] if n.get("severity", "alert") == "alert"]
    info = len(flagged_and_info or []) - len(flagged)
    if flagged_and_info:
        lines.append(f"NOTAMs {label}:" + ("" if flagged else " none flagged"))
    group = None
    for n in flagged:  # already in priority order
        if n.get("group") and n["group"] != group:
            group = n["group"]
            lines.append(f" {group}")
        mark = "\u26d4 CLOSED " if n.get("closure") else ""
        lines.append(f"  {mark}[{', '.join(c.replace('_', ' ') for c in n['categories'])}] "
                     f"{' '.join(n['text'].split())[:200]}")
    if info:
        lines.append(f"  (+{info} info NOTAM{'s' if info != 1 else ''}, see page)")
    hidden = len(hidden or {})
    if hidden:
        lines.append(f"  ({hidden} NOTAM{'s' if hidden != 1 else ''} for closed runways/airport not listed, see page)")
    return lines


def alert_text(rep):
    leg = rep["leg"]
    lines = [f"{leg.flight} {leg.origin}-{leg.dest} dep {leg.dep_local():%H:%M} local "
             f"({leg.dep:%H%MZ}), ETA {leg.arr_local():%H:%M} local"]
    w = rep["weather"]
    if w:
        lines.append(f"WX {leg.dest}: {rep['wx']['status']} ({rep['wx']['source']})")
        lines += [f"  TAF: {r}" for r in w["reasons"]]
        if rep["wx_note"]:
            lines.append(f"  {rep['wx_note']}")
        if w.get("canada"):
            fails = [t for res, t in w["canada"]["tests"] if res == "FAIL"]
            lines += [f"  Canada: {t}" for t in fails]
        for label, tests in (w.get("exemption_tests") or {}).items():
            fails = [t for res, t in tests if res != "PASS"]
            if w.get("exemption") and w["exemption"]["label"].endswith(label):
                lines.append(f"  Exemption 10332 {label} applies" +
                             (f" ({'; '.join(fails)})" if fails else ""))
                break
            lines.append(f"  Exemption 10332 {label} no: {'; '.join(fails)}")
    if rep["metar"]:
        mc = rep["metar_check"]
        lines.append(f"  Now (METAR): {mc['status'] + ' ' + ', '.join(mc['reasons']) if mc else ''}")
        lines.append(f"  {rep['metar']}")
    t = rep.get("takeoff")
    if t:
        lines.append(f"Takeoff alt {leg.origin}: {t['status']} (mins: {t['minimums']})")
        lines += [f"  {r}" for r in t["reasons"] + t["notes"]]
    o = rep.get("origin")
    if o:
        if o["status"] == "unavailable":
            lines.append(f"NOTAMs {leg.origin} (departure): UNAVAILABLE (see below)")
        elif o["status"] == "pending":
            lines.append(f"NOTAMs {leg.origin} (departure): NOT PULLED YET (rate limit), check the page")
        else:
            lines += notam_lines(f"{leg.origin} (departure)", o["notams"], o["hidden"])
    if rep.get("notam_status") == "unavailable":
        lines.append(f"NOTAMs {leg.dest}: UNAVAILABLE (see below)")
    elif rep.get("notam_status") == "pending":
        lines.append(f"NOTAMs {leg.dest}: NOT PULLED YET (rate limit), check the page")
    elif rep["notams"] is None:
        lines.append("NOTAMs: not checked")
    else:
        lines += notam_lines(leg.dest, rep["notams"], rep.get("notams_hidden"))
    when = notams.fetched_at(airports.icao(leg.dest)) if notams.provider() == "nms" else None
    if when and rep.get("notam_status") == "ok":
        lines.append(f"  (NOTAMs pulled {datetime.fromtimestamp(when, timezone.utc):%H%MZ})")
    for apt, evs in rep["atc"].items():
        for e in evs:
            lines.append(f"ATC {apt}: {e['type']} {e['details']}")
    if not any(rep["atc"].values()) and rep["atc"]:
        lines.append("ATC: no delays reported")
    lines += [f"! {e}" for e in rep["errors"]]
    lines.append("Planning aid only. Verify with official sources.")
    return "\n".join(lines)
