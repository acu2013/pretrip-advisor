"""Page and test-flight tests with all network calls stubbed out."""
from datetime import datetime, timedelta, timezone

import pytest

from zoneinfo import ZoneInfo

from pretrip import app as A
from pretrip import atc, notams, testflights, weather


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NOTAM_PROVIDER", "none")
    now = datetime.now(timezone.utc)
    taf = {"rawTAF": "TAF KDEN FAKE", "validTimeTo": int((now + timedelta(hours=24)).timestamp()),
           "fcsts": [{"timeFrom": int((now - timedelta(hours=6)).timestamp()),
                      "timeTo": int((now + timedelta(hours=24)).timestamp()),
                      "visib": "6+", "clouds": [{"cover": "BKN", "base": 5000}]}]}
    monkeypatch.setattr(weather, "fetch_taf", lambda icao: taf)
    monkeypatch.setattr(weather, "fetch_metar", lambda icao: {"rawOb": "METAR FAKE", "visib": "10+", "clouds": []})
    monkeypatch.setattr(atc, "fetch", lambda: [])
    A.state.update(legs=[], refreshed=now, error=None)
    return A.app.test_client()


def add(client, when, **kw):
    form = {"flight": "DL530", "origin": "ATL", "dest": "DEN",
            "date": when.strftime("%Y-%m-%d"), "dep": when.strftime("%H:%M"), "arr": "23:59"}
    form.update(kw)
    return client.post("/test-flights", data=form)


def test_add_check_and_remove_test_flight(client):
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    assert len(testflights.legs()) == 1
    page = client.get("/?all=1").get_data(as_text=True)
    assert "TEST" in page and "DL530" in page
    assert "not checked" in page and "Check failed" not in page
    client.post("/test-flights/0/delete")
    assert testflights.legs() == []


def test_bad_input_shows_message(client):
    r = add(client, datetime.now(timezone.utc), origin="ZZZ")
    assert "form_error" in r.headers["Location"]
    r = add(client, datetime.now(timezone.utc), flight="530")
    assert "form_error" in r.headers["Location"]
    assert testflights.legs() == []


def test_beyond_taf_message(client):
    far = datetime.now(timezone.utc) + timedelta(days=4)
    add(client, far, dep="10:00", arr="12:00")
    page = client.get("/?all=1").get_data(as_text=True)
    assert "No forecast available yet" in page
    assert "Latest TAF (ends before your ETA" in page
    assert "Current conditions (METAR now" in page


def test_all_notams_listed(client, monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")

    def fake(icao):
        def n(num, text, start=None, end=None):
            return {"number": num, "text": text, "start": start, "end": end, "cancelled": False,
                    "type": "N", "classification": "DOM"}
        old = datetime.now(timezone.utc) - timedelta(days=30)
        return [n("12/001", "RWY 08L/26R CLSD"), n("12/002", "TWY B CLSD"),
                n("12/004", "SVC ATIS U/S"),
                n("12/003", "SVC TWR CLSD", end=old)]   # ended: not listed
    monkeypatch.setattr(notams, "get", fake)
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    assert "All 3 DEN NOTAMs in effect around ETA (4 on file" in page
    # Flagged on top, info only inside a collapsed list.
    top = page.split("info NOTAM")[0]
    assert "[runway_closure] RWY 08L/26R CLSD" in top and "SVC ATIS" not in top
    assert "1 info NOTAM for DEN (not flagged)" in page
    assert "12/002 TWY B CLSD" in page and "12/003" not in page
    assert "All 3 ATL NOTAMs in effect around departure" in page
