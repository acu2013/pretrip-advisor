import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

from pretrip import notams, rules, runways, weather

C = yaml.safe_load(open("config.yaml"))
WCFG, NCFG = C["weather"], C["notams"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)
LEG = SimpleNamespace(origin="ATL", dest="YYZ", dep=ETA - timedelta(hours=2), arr=ETA)
# YYZ field elevation ~569 ft. FAF 2700 MSL -> need ceiling >= 3131 ft AGL.
APPS = {"YYZ": [{"name": "ILS RWY 6L", "runway": "6L", "type": "CAT I", "da_ft": 200,
                 "rvr_ft": 1800, "faf_ft": 2700, "mda_ft": 1200}]}
CSV = '''"id","airport_ref","airport_ident","length_ft","width_ft","surface","lighted","closed","le_ident","he_ident"
1,1,"CYYZ",11000,200,"ASP",1,0,"06L","24R"
2,1,"CYYZ",9000,200,"ASP",1,0,"15R","33L"
3,1,"CYYZ",3000,100,"ASP",0,1,"10","28"
4,1,"CYYZ",60,60,"ASP",0,0,"H1",""
'''


@pytest.fixture(autouse=True)
def fake_runways(monkeypatch):
    data = runways.load(CSV)
    monkeypatch.setattr(runways, "for_airport", lambda icao: data.get(icao, []))


def ts(dt):
    return int(dt.timestamp())


def taf(vis, ceil=None, wx=None, extra=()):
    g = {"fcstChange": None, "visib": vis, "wxString": wx,
         "clouds": [{"cover": "OVC", "base": ceil}] if ceil else [],
         "timeFrom": ts(ETA - timedelta(hours=10)), "timeTo": ts(ETA + timedelta(hours=10))}
    return {"validTimeTo": ts(ETA + timedelta(hours=10)), "rawTAF": "TAF CYYZ", "fcsts": [g, *extra]}


def notam(text):
    return notams.normalize({"properties": {"coreNOTAMData": {"notam": {
        "text": text, "effectiveStart": "2026-12-20T00:00:00Z", "effectiveEnd": "2026-12-30T00:00:00Z"}}}})


def run(t, raw=(), apps=APPS, cfg=WCFG):
    rep = {"weather": weather.evaluate_taf(t, ETA, cfg), "metar": None, "taf": t}
    rules.apply(rep, LEG, cfg, apps, None if raw is None else list(raw), NCFG)
    return rep["weather"]


def fails(w):
    return [t for r, t in w["canada"]["tests"] if r == "FAIL"]


def test_runway_csv_skips_closed_and_helipads():
    assert [r["name"] for r in runways.for_airport("CYYZ")] == ["06L/24R", "15R/33L"]


def test_good_weather_no_alternate():
    w = run(taf(6, 3500))   # 1-2-3 OK; FAF test: 3500+569 >= 3700
    assert w["status"] == weather.OK and w["canada"]["ok"], fails(w)
    assert "1-2-3 rule: ok" in w["reasons"]


def test_canada_fail_overrides_123_ok():
    w = run(taf("6+", 4000, wx="-FZDZ"))   # 1-2-3 fine, freezing drizzle fails Canada
    assert w["status"] == weather.ALT


def test_replace_mode():
    # 1-2-3 says alternate required (ceiling 1900); Canadian MDA option passes: 1900+569 >= 600+1500, vis 6
    apps = {"YYZ": [dict(APPS["YYZ"][0], mda_ft=600)]}
    cfg = copy.deepcopy(WCFG)
    cfg["canada"]["mode"] = "replace"
    w = run(taf("6+", 1900), apps=apps, cfg=cfg)
    assert w["status"] == weather.OK and w["reasons_123"]


def test_ceiling_too_low_for_faf_and_mda():
    w = run(taf("6+", 1500))
    assert w["status"] == weather.ALT and any("does not meet" in t for t in fails(w))


def test_fog_in_tempo_fails():
    tempo = {"fcstChange": "TEMPO", "visib": 4, "wxString": "BCFG", "clouds": [],
             "timeFrom": ts(ETA), "timeTo": ts(ETA + timedelta(hours=2))}
    w = run(taf("6+", 4000, extra=[tempo]))
    assert w["status"] == weather.ALT and any("Fog" in t for t in fails(w))


def test_freezing_precip_fails():
    w = run(taf("6+", 4000, wx="-FZDZ"))
    assert any("Freezing" in t for t in fails(w))


def test_runway_closure_drops_below_two():
    w = run(taf("6+", 4000), raw=[notam("RWY 15R/33L CLSD")])
    assert w["status"] == weather.ALT and any("1 operational runway" in t for t in fails(w))


def test_no_faf_data():
    w = run(taf("6+", 4000), apps={})
    assert any("No FAF altitude or MDA" in t for t in fails(w))


def test_notams_not_checked():
    assert run(taf("6+", 4000), raw=None)["status"] == weather.ALT


def test_stricter_is_default():
    assert WCFG["canada"]["mode"] == "stricter"
    cfg = WCFG
    apps = {"YYZ": [dict(APPS["YYZ"][0], mda_ft=600)]}
    assert run(taf("6+", 1900), apps=apps, cfg=cfg)["status"] == weather.ALT


def test_us_airport_unaffected():
    leg = SimpleNamespace(origin="ATL", dest="BOS", dep=LEG.dep, arr=ETA)
    rep = {"weather": weather.evaluate_taf(taf("6+", 4000), ETA, WCFG), "metar": None}
    rules.apply(rep, leg, WCFG, {}, [], NCFG)
    assert rep["weather"]["canada"] is None
