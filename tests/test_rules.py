from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import yaml

from pretrip import notams, rules, weather

C = yaml.safe_load(open("config.yaml"))
WCFG, NCFG = C["weather"], C["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)
LEG = SimpleNamespace(dest="BOS", dep=ETA - timedelta(hours=2), arr=ETA)
APPS = {"BOS": [
    {"name": "ILS RWY 4R", "runway": "4R", "type": "CAT I", "da_ft": 200, "rvr_ft": 1800},
    {"name": "ILS RWY 4R (CAT II/III)", "runway": "4R", "type": "CAT II/III"},
]}


def ts(dt):
    return int(dt.timestamp())


def taf(vis, ceil, wx=None, extra=()):
    g = {"fcstChange": None, "visib": vis, "wxString": wx,
         "clouds": [{"cover": "OVC", "base": ceil}] if ceil else [],
         "timeFrom": ts(ETA - timedelta(hours=10)), "timeTo": ts(ETA + timedelta(hours=10))}
    return {"validTimeTo": ts(ETA + timedelta(hours=10)), "rawTAF": "TAF KBOS", "fcsts": [g, *extra]}


def run(t, metar="METAR KBOS 231951Z 05010KT 10SM OVC015", raw_notams=(), apps=APPS):
    rep = {"weather": weather.evaluate_taf(t, ETA, WCFG), "metar": metar}
    rules.apply(rep, LEG, WCFG, apps, None if raw_notams is None else list(raw_notams), NCFG)
    return rep["weather"]


def notam(text):
    return notams.normalize({"properties": {"coreNOTAMData": {"notam": {
        "text": text, "effectiveStart": "2026-12-20T00:00:00Z", "effectiveEnd": "2026-12-30T00:00:00Z"}}}})


def test_ts_pattern():
    f = lambda s: weather.thunderstorms(s, WCFG)
    assert f("TSRA") and f("+TSRA") and f("VCTS") and f("-TSRA BR") and f("RMK TSB15")
    assert not f("RMK AO2 TSNO") and not f("LAST NO AMDTS AFT 2300") and not f("BR")


def test_thunderstorm_in_taf_requires_alternate():
    w = run(taf("6+", 5000, extra=[{"fcstChange": "TEMPO", "wxString": "TSRA", "visib": 3,
                                    "clouds": [{"cover": "BKN", "base": 3000}],
                                    "timeFrom": ts(ETA - timedelta(minutes=30)),
                                    "timeTo": ts(ETA + timedelta(hours=2))}]))
    assert w["status"] == weather.ALT and any("Thunderstorms" in r for r in w["reasons"])


def test_thunderstorm_in_metar_remarks_requires_alternate():
    w = run(taf("6+", 5000), metar="METAR KBOS 231951Z 05010KT 10SM FEW050 RMK AO2 LTG DSNT W TS 10W")
    assert w["status"] == weather.ALT


def test_cat1_exemption_applies():
    w = run(taf(4, 1200))
    assert w["status"] == weather.EXEMPT and w["exemption"]["label"] == "Exemption 10332 CAT I"


def test_cat2_3_exemption_when_vis_below_3():
    w = run(taf(2, 1200))
    assert w["exemption"]["label"] == "Exemption 10332 CAT II/III"
    assert any(res == "FAIL" and "visibility" in t for res, t in w["exemption_tests"]["CAT I"])


def test_ceiling_below_1000_no_exemption():
    w = run(taf(4, 800))
    assert w["status"] == weather.ALT and w["exemption"] is None


def test_thunderstorm_voids_exemption():
    w = run(taf(4, 1200, wx="VCTS"))
    assert w["status"] == weather.ALT and w["exemption"] is None


def test_no_approach_data():
    w = run(taf(4, 1200), apps={})
    assert w["status"] == weather.ALT
    assert any("No approach data" in t for _, t in w["exemption_tests"]["CAT I"])


def test_cat1_minimums_too_high():
    apps = {"BOS": [{"name": "ILS RWY 4R", "runway": "4R", "type": "CAT I", "da_ft": 250, "rvr_ft": 2400}]}
    assert run(taf(4, 1200), apps=apps)["status"] == weather.ALT


def test_ils_notam_on_runway_voids_exemption():
    w = run(taf(4, 1200), raw_notams=[notam("NAV ILS RWY 04R GP U/S")])
    assert w["status"] == weather.ALT
    assert any("out" in t for _, t in w["exemption_tests"]["CAT I"])


def test_ils_notam_other_runway_ok():
    w = run(taf(4, 1200), raw_notams=[notam("NAV ILS RWY 33L OTS")])
    assert w["status"] == weather.EXEMPT


def test_unmatched_ils_notam_not_relied_on():
    w = run(taf(4, 1200), raw_notams=[notam("NAV ILS U/S")])
    assert w["status"] == weather.ALT
    assert any("can't tell" in t for _, t in w["exemption_tests"]["CAT I"])


def test_notams_not_checked_blocks_exemption_by_default():
    w = run(taf(4, 1200), raw_notams=None)
    assert w["status"] == weather.ALT
    cfg = dict(WCFG, exemption_10332=dict(WCFG["exemption_10332"], require_notam_check=False))
    rep = {"weather": weather.evaluate_taf(taf(4, 1200), ETA, cfg), "metar": None}
    rules.apply(rep, LEG, cfg, APPS, None, NCFG)
    assert rep["weather"]["status"] == weather.EXEMPT


def test_approach_lights_out_warns_but_exemption_still_applies():
    w = run(taf(4, 1200), raw_notams=[notam("RWY 04R ALSF2 U/S")])
    assert w["status"] == weather.EXEMPT
    warns = [t for res, t in w["exemption_tests"]["CAT I"] if res == "WARN"]
    assert warns and "may raise minimums" in warns[0] and "ALSF2" in warns[0]
