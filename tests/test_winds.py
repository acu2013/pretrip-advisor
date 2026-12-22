"""Wind, altimeter and temperature parsing, and runway wind components."""
import pytest

from pretrip import runways, winds


def wind(d, kt, gust=None):
    return {"dir": d, "kt": kt, "gust": gust, "range": None}


@pytest.mark.parametrize("text, w, alt, temp", [
    ("DEN DEP INFO F 1402Z SPECIAL. 35015G24KT 9SM SCT025 BKN035 OVC050 M03/M11 A2965 (TWO NINER SIX FIVE).",
     "350/15G24", "A2965", "M03/M11"),
    # The visibility, RVR and remarks are not temperatures.
    ("SEA ATIS INFO A 1353Z. 12003KT 1/4SM R16L/2400VP6000FT FG VV002 01/00 A3013 (X) RMK AO2 SFC VIS 1/2",
     "120/03", "A3013", "01/00"),
    ("METAR CYYZ 221400Z VRB02KT 15SM FEW030 05/ A2992 RWY 10/28 CLSD", "VRB/02", "A2992", "05/"),
    ("X 00000KT 10SM CLR 06/M01 A3013", "calm", "A3013", "06/M01"),
    ("X 09012KT 060V130 10SM CLR 06/M01 Q1013", "090/12 (060V130)", "Q1013", "06/M01"),
])
def test_parse(text, w, alt, temp):
    got = winds.parse(text)
    assert (winds.wind_text(got["wind"]), got["altimeter"], got["temp"]) == (w, alt, temp)


def test_parse_nothing():
    assert winds.parse("RWY 10/28 CLSD") == winds.parse(None) == {"wind": None, "altimeter": None, "temp": None}


@pytest.mark.parametrize("w, heading, text", [
    (wind(90, 10), 90, "headwind 10, crosswind 0"),
    (wind(270, 10), 90, "tailwind 10, crosswind 0"),
    (wind(120, 20), 90, "headwind 17, crosswind 10 R"),
    (wind(60, 20, 30), 90, "headwind 17G26, crosswind 10G15 L"),
    (wind(210, 20, 30), 90, "tailwind 10G15, crosswind 17G26 R"),
    (wind(360, 10), 10, "headwind 10, crosswind 2 L"),
    (wind(10, 10), 350, "headwind 9, crosswind 3 R"),
    (wind(180, 10), 90, "headwind 0, crosswind 10 R"),
    (wind(None, 5, 12), 90, "variable, up to 12 from any side"),
    (wind(0, 0), 90, "calm"),
])
def test_components(w, heading, text):
    assert winds.components(w, heading) == text


CSV = """airport_ident,closed,le_ident,le_heading_degT,he_ident,he_heading_degT
KSEA,0,16L,180,34R,360
KSEA,0,16R,,34L,
KSEA,0,16C,90,34C,270
"""


def test_headings_are_magnetic(monkeypatch):
    monkeypatch.setattr(runways, "_cache", {"by_icao": runways.load(CSV)})
    h = winds.headings("SEA", ["16L", "34R", "16R", "16C"])
    assert 163 < h["16L"] < 167 and 343 < h["34R"] < 347   # variation about 15 east
    assert h["16R"] == 160 and h["16C"] == 160   # no heading, and one that can't be right


def test_runway_numbers_when_no_data(monkeypatch):
    calls = []

    def down(icao):
        calls.append(icao)
        raise OSError("down")
    monkeypatch.setattr(runways, "for_airport", down)
    monkeypatch.setitem(winds._failed, "until", 0.0)
    assert winds.headings("ATL", ["27R", "9L"]) == {"27R": 270, "9L": 90}
    winds.headings("ATL", ["8L"])
    assert len(calls) == 1   # not asked again right away
    assert winds.for_runways("ATL", ["8L", "8R", "26L"], wind(80, 10)) == [
        (["8L", "8R"], "headwind 10, crosswind 0"), (["26L"], "tailwind 10, crosswind 0")]
    winds._failed["until"] = 0.0
