from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import yaml

from pretrip import checks, weather

CFG = yaml.safe_load(open("config.yaml"))["weather"]
NOW = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)


def rep(taf_status, metar_status):
    return {"weather": {"status": taf_status, "reasons": []},
            "metar_check": {"status": metar_status, "reasons": ["vis 1 SM"]}}


def leg(hours):
    return SimpleNamespace(arr=NOW + timedelta(hours=hours))


def test_worse_metar_wins_when_eta_is_close():
    wx, note = checks.headline(rep(weather.OK, weather.ALT), leg(1.5), CFG, NOW)
    assert wx["status"] == weather.ALT and "METAR" in wx["source"] and note is None


def test_worse_metar_is_a_note_when_eta_is_far():
    wx, note = checks.headline(rep(weather.OK, weather.ALT), leg(8), CFG, NOW)
    assert wx["status"] == weather.OK and "TAF" in wx["source"]
    assert "METAR is worse" in note


def test_taf_leads_when_metar_is_better():
    wx, note = checks.headline(rep(weather.NEAR, weather.OK), leg(1), CFG, NOW)
    assert wx["status"] == weather.NEAR and note is None


def test_metar_beats_no_forecast_when_close():
    wx, _ = checks.headline(rep(weather.UNKNOWN, weather.NEAR), leg(1), CFG, NOW)
    assert wx["status"] == weather.NEAR
