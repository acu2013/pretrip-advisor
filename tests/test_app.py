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
                n("12/004", "SVC ATIS U/S"), n("12/005", "AD AP CLSD TO V-22 VTOL"),
                n("12/006", "AD AP CLSD EXC PPR"),   # partial: hides nothing
                n("12/003", "SVC TWR CLSD", end=old)]   # ended: not listed
    monkeypatch.setattr(notams, "get", fake)
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    assert "All 5 DEN NOTAMs in effect around ETA (6 on file" in page
    # Flagged on top in priority groups, info only inside a collapsed list.
    top = page.split("info NOTAM")[0]
    assert "[runway_closure] RWY 08L/26R CLSD" in top and "SVC ATIS" not in top
    assert top.index("Airport closures") < top.index("[airport_closed] AD AP CLSD EXC PPR") \
        < top.index("Runway closures") < top.index("RWY 08L/26R")
    assert "VTOL" not in top and "12/005 AD AP CLSD TO V-22 VTOL" in page
    assert "1 info NOTAM for DEN (not flagged)" in page
    assert "12/002 TWY B CLSD" in page and "12/003" not in page
    assert "All 5 ATL NOTAMs in effect around departure" in page


def test_closed_runway_items_hidden_on_page(client, monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")

    def fake(icao):
        def n(num, text):
            return {"number": num, "text": text, "start": None, "end": None, "cancelled": False,
                    "type": "N", "classification": "DOM"}
        return [n("12/001", "RWY 08L/26R CLSD"), n("12/002", "NAV ILS RWY 08L U/S"),
                n("12/003", "RWY 08L ALSF2 U/S"), n("12/004", "NAV ILS RWY 04R U/S")]
    monkeypatch.setattr(notams, "get", fake)
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    top = page.split("All 4 DEN NOTAMs")[0]
    assert '<pre class="closed">[runway_closure] RWY 08L/26R CLSD' in top
    assert "ILS RWY 04R" in top and "ILS RWY 08L" not in top and "ALSF2" not in top
    assert "2 flagged NOTAMs for closed runways not shown here" in top
    assert "12/002 NAV ILS RWY 08L U/S <span class=\"note\">(hidden: RWY 8L/26R closed)" in page


def test_approach_table_on_page(client, monkeypatch):
    from pretrip import approaches, rules
    form = {"airport": "DEN", "name": "ILS RWY 16R", "runway": "16R", "type": "CAT I",
            "da_ft": "200", "rvr_ft": "1800"}
    assert client.post("/approaches", data=form).status_code == 302
    page = client.get("/").get_data(as_text=True)
    assert "Approaches and minimums (1)" in page and "ILS RWY 16R" in page

    # A rejected form comes back with the error and the values filled in.
    r = client.post("/approaches", data=dict(form, name="ILS RWY 34L", rvr_ft="abc"))
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "RVR must be a whole number" in page and 'value="ILS RWY 34L"' in page

    # Edit, then the rules see the new value.
    page = client.get("/?edit_approach=0").get_data(as_text=True)
    assert "Edit approach" in page
    client.post("/approaches", data=dict(form, da_ft="250", edit_id="0",
                                         edit_key=approaches.key("DEN", "ILS RWY 16R")))
    seen = {}
    monkeypatch.setattr(rules, "apply", lambda rep, leg, w, apps, raw, n: seen.update(apps=apps))
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    client.get("/?all=1")
    assert seen["apps"]["DEN"][0]["da_ft"] == 250

    client.post("/approaches/0/delete", data={"key": approaches.key("DEN", "ILS RWY 16R")})
    assert approaches.entries() == []


def test_rate_limited_page_counts_down_and_reloads(client, monkeypatch):
    """NOTAMs still waiting for the rate limit: the page names the airport,
    counts down (never 0s), reloads itself and has a retry link that keeps
    ?all=1."""
    import time
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    seen = []

    def page_pull(icaos):
        seen.append(list(icaos))
        return {"KATL": time.time() + 0.2}
    monkeypatch.setattr(notams, "page_pull", page_pull)
    page = client.get("/?all=1").get_data(as_text=True)
    assert seen == [["KDEN", "KATL"]]
    assert "NOTAMs not pulled yet for ATL" in page
    assert 'id="notam-cd">2s<' in page or 'id="notam-cd">1s<' in page
    assert "location.reload()" in page
    assert 'href="/?all=1">Retry now' in page
    assert "retry in 0s" not in page
    testflights.remove(0)


def test_no_pending_no_reload(client, monkeypatch):
    monkeypatch.setattr(notams, "page_pull", lambda icaos: {})
    page = client.get("/").get_data(as_text=True)
    assert "location.reload()" not in page


def test_departure_notams_filtered_like_arrival(client, monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")

    def fake(icao):
        def n(num, text):
            return {"number": num, "text": text, "start": None, "end": None, "cancelled": False,
                    "type": "N", "classification": "DOM"}
        if icao == "KATL":
            return [n("12/101", "RWY 08L/26R CLSD"), n("12/102", "NAV ILS RWY 08L U/S"),
                    n("12/103", "SVC ATIS U/S"), n("12/104", "AD AP CLSD TO V-22 VTOL"),
                    n("12/105", "NAV ILS RWY 27R U/S")]
        return []
    monkeypatch.setattr(notams, "get", fake)
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    dep = page.split("NOTAMs ATL (departure")[1]
    top = dep.split("All 5 ATL NOTAMs in effect around departure")[0]
    assert top.index("Runway closures") < top.index('<pre class="closed">[runway_closure] RWY 08L/26R CLSD') \
        < top.index("Approach restrictions") < top.index("ILS RWY 27R")
    assert "ILS RWY 08L" not in top and "VTOL" not in top
    assert "1 flagged NOTAM for closed runways not shown here" in top
    assert "1 info NOTAM for ATL (not flagged)" in top


def test_departure_notams_in_flags_and_alert(monkeypatch):
    from types import SimpleNamespace
    from pretrip import checks, config
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    now = datetime.now(timezone.utc)
    leg = SimpleNamespace(origin="ATL", dest="DEN", dep=now + timedelta(hours=1),
                          arr=now + timedelta(hours=3), flight="DL1", deadhead=False,
                          dep_local=lambda: now, arr_local=lambda: now)
    start = now + timedelta(hours=1, minutes=30)

    def fake(icao):
        if icao != "KATL":
            return []
        return [{"number": "1", "text": "RWY 9L/27R CLSD", "start": None, "end": None,
                 "cancelled": False, "type": "N", "classification": "DOM"},
                # Starts after the departure window (dep + 60 min): not flagged.
                {"number": "2", "text": "AD AP CLSD", "start": start + timedelta(hours=1), "end": None,
                 "cancelled": False, "type": "N", "classification": "DOM"}]
    monkeypatch.setattr(notams, "get", fake)
    monkeypatch.setattr(weather, "fetch_taf", lambda icao: None)
    monkeypatch.setattr(weather, "fetch_metar", lambda icao: None)
    monkeypatch.setattr(atc, "fetch", lambda: [])
    c = config.load()
    rep = checks.check_leg(leg, c)
    assert "ATL NOTAMs: runway closure" in rep["flags"]
    text = checks.alert_text(rep)
    assert "ATL NOTAMs:" in text and "Significant Departure NOTAMs: Y (1)" in text and "RWY 9L/27R CLSD" in text
    assert "AD AP CLSD" not in text.replace("RWY 9L/27R CLSD", "")
    c["notams"]["departure"]["enabled"] = False
    assert checks.check_leg(leg, c)["origin"] is None


def test_taf_colored_and_version_footer(client):
    soon = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=1)
    add(client, soon, arr=(soon + timedelta(hours=1)).strftime("%H:%M"))
    page = client.get("/?all=1").get_data(as_text=True)
    assert '<span class="tafp" style="background:#cdeccd"' in page
    assert "\u2713 OK" in page and "TAF KDEN FAKE" in page
    from pretrip import version
    assert f"Pre-trip advisor version {version.get()}" in page
