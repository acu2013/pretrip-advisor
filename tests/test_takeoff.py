import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import yaml

from pretrip import notams, takeoff

C = yaml.safe_load(open("config.yaml"))
DEP = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
LEG = SimpleNamespace(origin="ATL", dest="DEN", dep=DEP, arr=DEP + timedelta(hours=3))
FAR = DEP - timedelta(hours=10)   # "now" well before departure: METAR not used
APPS = {"ATL": [
    {"name": "ILS RWY 8L", "runway": "8L", "type": "CAT I", "da_ft": 200, "rvr_ft": 1800},
    {"name": "ILS RWY 9R", "runway": "9R", "type": "CAT I", "da_ft": 250, "rvr_ft": 2400},
]}


def ts(dt):
    return int(dt.timestamp())


def taf(vis, ceil=None, wx=None):
    return {"validTimeTo": ts(DEP + timedelta(hours=12)), "rawTAF": f"TAF KATL {wx or ''}",
            "fcsts": [{"fcstChange": None, "visib": vis, "wxString": wx,
                       "clouds": [{"cover": "OVC", "base": ceil}] if ceil else [],
                       "timeFrom": ts(DEP - timedelta(hours=6)), "timeTo": ts(DEP + timedelta(hours=12))}]}


def notam(text):
    return notams.normalize({"properties": {"coreNOTAMData": {"notam": {
        "text": text, "effectiveStart": "2026-12-20T00:00:00Z", "effectiveEnd": "2026-12-30T00:00:00Z"}}}})


def run(t, apps=APPS, raw=(), metar=None, now=FAR, cfg=C):
    return takeoff.check(LEG, t, metar, apps, None if raw is None else list(raw), cfg, now=now)


def test_rvr_table():
    tbl = C["takeoff_alternate"]["rvr_to_sm"]
    assert takeoff.rvr_to_sm(2400, tbl) == 0.5 and takeoff.rvr_to_sm(1800, tbl) == 0.375
    assert takeoff.rvr_to_sm(2000, tbl) == 0.375


def test_good_weather_not_required():
    r = run(taf("6+", 3000))
    assert r["status"] == takeoff.NOT_REQUIRED and "ILS RWY 8L" in r["minimums"]


def test_below_best_cat1_required():
    assert run(taf("1/4", 100))["status"] == takeoff.REQUIRED


def test_between_uses_best_approach():
    # 1/2 SM, 300 ft: above 8L (200 / RVR 1800) -> near buffer 0.375+0.25
    assert run(taf("1/2", 300))["status"] == takeoff.NEAR


def test_ils_notam_falls_back_to_next_approach():
    r = run(taf("1/2", 300), raw=[notam("NAV ILS RWY 08L OTS")])
    assert "ILS RWY 9R" in r["minimums"] and r["status"] == takeoff.NEAR
    r = run(taf("3/8", 300), raw=[notam("NAV ILS RWY 08L OTS")])
    assert r["status"] == takeoff.REQUIRED


def test_all_approaches_out():
    r = run(taf("6+", 3000), raw=[notam("RWY 08L/26R CLSD"), notam("RWY 09R/27L CLSD")])
    assert r["status"] == takeoff.REQUIRED


def test_no_approach_data_uses_default():
    r = run(taf("1/4", 100), apps={})
    assert r["status"] == takeoff.REQUIRED and r["minimums"] == "default minimums"
    assert any("No CAT I approach data" in n for n in r["notes"])


def test_thunderstorm_note_or_required():
    r = run(taf("6+", 3000, wx="TSRA"))
    assert r["status"] == takeoff.NOT_REQUIRED and any("Thunderstorms" in n for n in r["notes"])
    cfg = copy.deepcopy(C)
    cfg["takeoff_alternate"]["thunderstorms_require"] = True
    assert run(taf("6+", 3000, wx="TSRA"), cfg=cfg)["status"] == takeoff.REQUIRED


def test_metar_counts_when_departure_close():
    metar = {"rawOb": "METAR KATL 0800Z 1/4SM FG VV001", "visib": "1/4", "clouds": [], "vertVis": 100}
    assert run(taf("6+", 3000), metar=metar, now=DEP - timedelta(hours=1))["status"] == takeoff.REQUIRED
    assert run(taf("6+", 3000), metar=metar)["status"] == takeoff.NOT_REQUIRED


def test_rvr_out_noted_on_best_approach():
    r = run(taf("6+", 3000), raw=[notam("RWY 08L RVRT U/S")])
    assert r["status"] == takeoff.NOT_REQUIRED
    assert any("may raise minimums" in n and "RVRT" in n for n in r["notes"])
