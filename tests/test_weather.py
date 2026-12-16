from datetime import datetime, timedelta, timezone

import yaml

from pretrip import weather

CFG = yaml.safe_load(open("config.yaml"))["weather"]
ETA = datetime(2026, 12, 23, 22, 30, tzinfo=timezone.utc)


def ts(dt):
    return int(dt.timestamp())


def taf(*groups):
    return {"validTimeFrom": ts(ETA - timedelta(hours=10)),
            "validTimeTo": ts(ETA + timedelta(hours=14)),
            "fcsts": [dict(g, timeFrom=ts(ETA + timedelta(hours=a)),
                           timeTo=ts(ETA + timedelta(hours=b))) for a, b, g in groups]}


def base(vis, clouds, change=None, prob=None):
    return {"fcstChange": change, "probability": prob, "visib": vis, "clouds": clouds}


def test_visib_parsing():
    assert weather.parse_visib("6+") == 6
    assert weather.parse_visib("1/2") == 0.5
    assert weather.parse_visib("1 1/2") == 1.5
    assert weather.parse_visib(10) == 10
    assert weather.parse_visib(None) is None


def test_ok():
    r = weather.evaluate_taf(taf((-10, 14, base("6+", [{"cover": "BKN", "base": 5000}]))), ETA, CFG)
    assert r["status"] == weather.OK


def test_near_minimums_ceiling():
    r = weather.evaluate_taf(taf((-10, 14, base("6+", [{"cover": "OVC", "base": 2200}]))), ETA, CFG)
    assert r["status"] == weather.NEAR


def test_scattered_is_not_a_ceiling():
    r = weather.evaluate_taf(taf((-10, 14, base("6+", [{"cover": "SCT", "base": 500}]))), ETA, CFG)
    assert r["status"] == weather.OK


def test_alternate_required_by_visibility_in_window():
    r = weather.evaluate_taf(taf((-10, 0.5, base("6+", [])), (0.5, 14, base(2, []), )), ETA, CFG)
    assert r["status"] == weather.ALT


def test_bad_weather_outside_window_ignored():
    r = weather.evaluate_taf(taf((-10, 14, base("6+", [])),
                                 (3, 5, base("1/2", [{"cover": "OVC", "base": 200}], "TEMPO"))), ETA, CFG)
    assert r["status"] == weather.OK


def test_tempo_modes():
    t = taf((-10, 14, base("6+", [])), (-1, 1, base(1, [], "TEMPO")))
    assert weather.evaluate_taf(t, ETA, CFG)["status"] == weather.ALT
    assert weather.evaluate_taf(t, ETA, dict(CFG, tempo="near"))["status"] == weather.NEAR
    assert weather.evaluate_taf(t, ETA, dict(CFG, tempo="ignore"))["status"] == weather.OK


def test_prob_group():
    t = taf((-10, 14, base("6+", [])), (0, 2, base("1/2", [{"cover": "OVC", "base": 200}], "PROB", 30)))
    r = weather.evaluate_taf(t, ETA, CFG)
    assert r["status"] == weather.ALT and "PROB30" in r["reasons"][0]
    assert weather.evaluate_taf(t, ETA, dict(CFG, prob="ignore"))["status"] == weather.OK


def test_becmg_carries_forward_visibility():
    t = taf((-10, 14, base(2, [])), (-2, 14, base(None, [{"cover": "OVC", "base": 800}], "BECMG")))
    r = weather.evaluate_taf(t, ETA, CFG)
    assert r["status"] == weather.ALT
    assert "vis 2 SM" in r["reasons"][-1]


def test_taf_not_covering_eta():
    t = taf((-10, 14, base("6+", [])))
    t["validTimeTo"] = ts(ETA)
    assert weather.evaluate_taf(t, ETA, CFG)["status"] == weather.UNKNOWN


def test_no_taf():
    assert weather.evaluate_taf(None, ETA, CFG)["status"] == weather.UNKNOWN
