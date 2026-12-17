"""TAF groups in the ETA window colored by what each group alone gives."""
from datetime import datetime, timedelta, timezone

import yaml

from pretrip import weather

WCFG = yaml.safe_load(open("config.yaml"))["weather"]
ETA = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
RAW = ("TAF KORD 171720Z 1718/1824 31012KT P6SM BKN035 "
       "FM172200 32010KT 4SM -SN OVC022 "
       "TEMPO 1723/1802 2SM -SN BKN008 "
       "PROB30 TEMPO 1800/1803 1SM TSRA OVC015 "
       "FM180600 30008KT P6SM SCT050 RMK NXT FCST BY 00Z")


def ts(h, m=0):
    return int((datetime(2026, 12, 17, tzinfo=timezone.utc) + timedelta(hours=h, minutes=m)).timestamp())


def g(frm, to, vis, cover, base, change=None, wx=None, prob=None):
    return {"fcstChange": change, "probability": prob, "timeFrom": ts(frm), "timeTo": ts(to),
            "visib": vis, "wxString": wx, "clouds": [{"cover": cover, "base": base}]}


TAF = {"rawTAF": RAW, "validTimeTo": ts(48), "fcsts": [
    g(18, 22, "6+", "BKN", 3500),
    g(22, 30, 4, "OVC", 2200, "FM", "-SN"),
    g(23, 26, 2, "BKN", 800, "TEMPO", "-SN"),
    g(24, 27, 1, "OVC", 1500, "TEMPO", "TSRA", prob=30),
    g(30, 48, "6+", "SCT", 5000, "FM"),
]}


def test_periods_and_segments():
    w = weather.evaluate_taf(TAF, ETA, WCFG)
    p = w["periods"]
    assert [x["in_window"] for x in p] == [False, True, True, True, False]
    assert p[1]["status"] == weather.NEAR          # 2200 ft / 4 SM: near minimums
    assert p[2]["status"] == weather.ALT           # 800 ft / 2 SM
    assert p[3]["status"] == weather.ALT and "thunderstorms" in p[3]["why"][-1]
    segs = weather.taf_segments(RAW, p)
    assert [s["text"].split()[0] for s in segs] == ["TAF", "FM172200", "TEMPO", "PROB30", "FM180600", "RMK"]
    assert segs[3]["text"].startswith("PROB30 TEMPO 1800/1803")
    assert segs[-1]["period"] is None


def test_ok_group_in_window_is_green():
    t = {"rawTAF": "TAF KORD 171720Z 1718/1824 31012KT P6SM BKN035", "validTimeTo": ts(48),
         "fcsts": [g(18, 48, "6+", "BKN", 3500)]}
    w = weather.evaluate_taf(t, ETA, WCFG)
    assert w["periods"][0]["status"] == weather.OK and w["periods"][0]["in_window"]


def test_mismatch_falls_back_to_plain():
    w = weather.evaluate_taf(TAF, ETA, WCFG)
    assert weather.taf_segments("TAF KORD 171720Z 1718/1824 31012KT P6SM BKN035", w["periods"]) is None


def test_ignored_tempo_marked_not_counted():
    cfg = dict(WCFG, tempo="ignore")
    w = weather.evaluate_taf(TAF, ETA, cfg)
    assert w["periods"][2]["counted"] is False and w["periods"][2]["status"] == weather.ALT
