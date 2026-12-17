"""Company ops-spec rules layered on top of the basic 1-2-3 check:

1. Thunderstorms forecast or reported (TAF in the ETA window, TAF remarks,
   current METAR including remarks) make an alternate required.
2. Exemption 10332 CAT I and CAT II/III can remove the alternate
   requirement. Every test is listed so it is clear why it did or did not
   apply.

All numbers come from config.yaml (weather.thunderstorms,
weather.exemption_10332); approaches come from
pretrip.approaches (the page's table merged with config.yaml).
"""
from datetime import timedelta

from . import notams as notam_mod
from . import canada, weather



def _rwy(r):
    return str(r).upper().lstrip("0") if r else ""


def thunderstorm_reasons(rep, cfg):
    w, out = rep["weather"], []
    if w:
        out += w.get("ts") or []
    ts_cfg = cfg.get("thunderstorms") or {}
    if ts_cfg.get("check_metar", True) and rep.get("metar"):
        out += [f"METAR: {c}" for c in weather.thunderstorms(rep["metar"], cfg)]
    return out


def _effects(ncfg):
    """Category name -> approach_effect ("out", "warn" or "none")."""
    eff = {c["name"]: c["approach_effect"] for c in notam_mod.categories(ncfg)}
    for name in ("ils_out", "runway_closure"):
        if name in eff and eff[name] == "none":
            eff[name] = "out"
    return eff


def approach_outages(approach, raw_notams, start, end, ncfg):
    """NOTAMs that take this approach out, and NOTAMs we can't match.
    Returns (affecting, unclear) lists of NOTAM texts. Runway closures, ILS
    outages and any category with approach_effect: out count."""
    affecting, unclear = [], []
    if raw_notams is None:
        return affecting, unclear
    eff = _effects(ncfg)
    out_cats = {n for n, e in eff.items() if e == "out"}
    hits = notam_mod.classify(raw_notams, None, ncfg, start=start, end=end)
    rwy = _rwy(approach.get("runway"))
    for n in hits:
        cats = set(n["categories"]) & out_cats
        if not cats:
            continue
        if cats == {"approach_na"}:
            # Only the procedures the NOTAM names (kind, Z/Y, SA CAT I...).
            eff = notam_mod.procedure_na_effect(n["text"], approach)
            if eff == "out":
                affecting.append(n["text"])
            elif eff == "unclear":
                unclear.append(n["text"])
            continue
        rwys = notam_mod.runways(n["text"])
        if rwy and rwy in rwys:
            affecting.append(n["text"])
        elif cats - {"runway_closure"} and (not rwys or not rwy):
            # An outage NOTAM we can't tie to a runway, or an approach with no
            # runway listed: can't tell, so don't rely on the approach.
            unclear.append(n["text"])
    return affecting, unclear


def approach_warnings(approach, raw_notams, start, end, ncfg):
    """NOTAMs in categories with approach_effect: warn (approach lights,
    RVR, TDZ/centerline lights) on this approach's runway, or naming no
    runway, and qualified "PROCEDURE NA" NOTAMs for this approach. These
    can raise the minimums but don't take the approach out."""
    if raw_notams is None:
        return []
    warn_cats = {n for n, e in _effects(ncfg).items() if e == "warn"}
    rwy = _rwy(approach.get("runway"))
    out = []
    for n in notam_mod.classify(raw_notams, None, ncfg, start=start, end=end):
        if "approach_na" in n["categories"] and \
                notam_mod.procedure_na_effect(n["text"], approach) == "partial":
            out.append(n["text"])  # circling NA, NA at night, NA except...
            continue
        if not set(n["categories"]) & warn_cats:
            continue
        rwys = notam_mod.runways(n["text"])
        if not rwys or not rwy or rwy in rwys:
            out.append(n["text"])
    return out


def check_exemption(kind, rep, leg, cfg, approaches, raw_notams, ncfg):
    """Return (applies, tests) for one exemption kind: 'cat1' or 'cat2_3'."""
    ecfg = cfg["exemption_10332"][kind]
    w = rep["weather"]
    tests = []

    def test(ok, text):
        tests.append(("PASS" if ok else "FAIL", text))
        return ok

    ok = True
    ts = thunderstorm_reasons(rep, cfg)
    ok &= test(not ts, "No thunderstorms reported or forecast" if not ts
               else "Thunderstorms: " + "; ".join(ts))
    ceil, vis = w.get("min_ceiling"), w.get("min_vis")
    ok &= test(ceil is None or ceil >= ecfg["ceiling_ft"],
               f"Lowest ceiling in window {str(ceil) + ' ft' if ceil is not None else 'none'}"
               f" (need {ecfg['ceiling_ft']} ft or more)")
    ok &= test(vis is not None and vis >= ecfg["visibility_sm"],
               f"Lowest visibility in window {vis if vis is not None else 'unknown'} SM"
               f" (need {ecfg['visibility_sm']:g} SM or more)")

    want = "CAT I" if kind == "cat1" else "CAT II/III"
    apps = [a for a in approaches.get(leg.dest, []) or []
            if str(a.get("type", "")).upper().replace(" ", "") == want.replace(" ", "")]
    if kind == "cat1":
        apps = [a for a in apps
                if a.get("da_ft") is not None and a["da_ft"] <= ecfg["max_da_ft"]
                and ((a.get("rvr_ft") is not None and a["rvr_ft"] <= ecfg["max_rvr_ft"])
                     or (a.get("vis_sm") is not None and a["vis_sm"] <= ecfg["max_vis_sm"]))]
    if not approaches.get(leg.dest):
        return False, tests + [("FAIL", f"No approach data for {leg.dest} in the approach table")]
    if not apps:
        need = (f"{want} with DA {ecfg['max_da_ft']} ft and RVR {ecfg['max_rvr_ft']} "
                f"(or {ecfg['max_vis_sm']:g} SM) or lower") if kind == "cat1" else want
        return False, tests + [("FAIL", f"No {need} approach listed for {leg.dest}")]

    # Approach must be available from departure through the ETA window.
    start = leg.dep
    end = leg.arr + timedelta(minutes=cfg["window_after_eta_minutes"])
    if raw_notams is None:
        if cfg["exemption_10332"].get("require_notam_check", True):
            return False, tests + [("FAIL", "NOTAMs not checked, so the approach can't be "
                                            "confirmed operational")]
        return ok, tests + [("WARN", f"{apps[0]['name']}: NOTAMs not checked, operational "
                                     "status unverified")]
    usable = None
    for a in apps:
        affecting, unclear = approach_outages(a, raw_notams, start, end, ncfg)
        if affecting:
            test(False, f"{a['name']} out: {affecting[0][:120]}")
        elif unclear:
            test(False, f"{a['name']}: can't tell if this NOTAM affects it, not relied on: "
                        f"{unclear[0][:120]}")
        else:
            usable = a
            break
    ok &= test(usable is not None,
               f"Operational {want} approach: {usable['name']}" if usable
               else f"No operational {want} approach")
    if usable:
        for text in approach_warnings(usable, raw_notams, start, end, ncfg)[:3]:
            tests.append(("WARN", f"{usable['name']}: NOTAM may raise minimums or restrict it, "
                                  f"check the chart: {' '.join(text.split())[:120]}"))
    return bool(ok), tests


def apply(rep, leg, cfg, approaches, raw_notams, ncfg):
    """Adjust rep['weather'] for thunderstorms and Exemption 10332."""
    w = rep["weather"]
    if not w or w.get("beyond_taf") or w["status"] == weather.UNKNOWN:
        return
    ts = thunderstorm_reasons(rep, cfg)
    if ts:
        w["status"] = weather.ALT
        w["reasons"] += [f"Thunderstorms: {t} (alternate required)" for t in ts]
    w["exemption"] = None
    w["exemption_tests"] = {}
    w["canada"] = None
    if canada.applies(leg, cfg):
        res = canada.check(rep, leg, rep.get("taf"), approaches, raw_notams, cfg, ncfg)
        w["canada"] = res
        cstatus = weather.OK if res["ok"] else weather.ALT
        w["reasons"].append("Canadian rule: " + ("no alternate required" if res["ok"]
                                                  else "alternate required"))
        if cfg["canada"].get("mode", "stricter") == "replace":
            w["reasons_123"] = [r for r in w["reasons"] if not r.startswith(("Thunderstorms", "Canadian"))]
            w["reasons"] = [r for r in w["reasons"] if r.startswith(("Thunderstorms", "Canadian"))]
            w["status"] = weather.ALT if ts else cstatus
        else:
            w["reasons"].insert(-1, f"1-2-3 rule: {w['status'].lower()}")
            w["status"] = max(w["status"], cstatus, key=weather.RANK.get)
        return  # Exemption 10332 is not used at Canadian airports
    ecfg = cfg.get("exemption_10332") or {}
    if w["status"] != weather.ALT or not ecfg.get("enabled", False):
        return
    for kind, label in (("cat1", "CAT I"), ("cat2_3", "CAT II/III")):
        applies, tests = check_exemption(kind, rep, leg, cfg, approaches, raw_notams, ncfg)
        w["exemption_tests"][label] = tests
        if applies:
            w["exemption"] = {"label": f"Exemption 10332 {label}",
                              "ceiling_ft": ecfg[kind]["ceiling_ft"],
                              "visibility_sm": ecfg[kind]["visibility_sm"]}
            w["status"] = weather.EXEMPT
            w["reasons"].append(f"Alternate not required under Exemption 10332 {label}")
            return
