"""Synced schedule page and the parser's per-line notes."""
from datetime import datetime, timezone
from pathlib import Path

from pretrip import app as A
from pretrip import schedule

FIX = Path(__file__).parent / "fixtures"
SECRET = "https://p00-caldav.icloud.example/published/2/SECRETTOKEN"


def feed(name):
    return schedule.parse_feed((FIX / name).read_bytes())


def kinds(ev):
    return [k for _, k, _ in ev.lines]


def test_parse_feed_matches_parse_ical():
    legs, events = feed("sample.ics")
    assert [l.key for l in legs] == [l.key for l in schedule.parse_ical((FIX / "sample.ics").read_bytes())]
    assert [e.trip for e in events] == ["1111", "PVAC", "3333", "2222"]
    assert legs[0].duty == "23DEC" and legs[1].duty == "24DEC"
    assert legs[0].report == datetime(2026, 12, 23, 18, 8, tzinfo=timezone.utc)  # 13:08 EST at ATL
    trip = events[0]
    assert kinds(trip) == ["report", "leg", "ignored", "ignored", "report", "leg", "leg"]
    assert not trip.problems


def test_odd_lines_are_flagged():
    legs, events = feed("odd.ics")
    trip, orphan = events
    assert [l.flight for l in trip.legs] == ["DL530"]
    k = {t.strip(): (kind, why) for t, kind, why in trip.lines}
    assert k["DL531 DEN - ATL 16:30 to 21:00"][0] == "unknown"
    assert "flight" in k["DL531 DEN - ATL 16:30 to 21:00"][1]
    assert k["DL777  ATL-QQQ  18:00-19:00  321"] == ("skipped", "unknown airport QQQ")
    assert k["SOMETHING NEW"][0] == "unknown"
    assert k["SAMPLE HOTEL 555-0100"][0] == "ignored"
    assert len(trip.problems) == 3
    assert orphan.lines == [("DL1 ATL-LAX 09:00-11:00 321", "skipped", "no Rpt- line before this leg")]


def client(monkeypatch, name="sample.ics", error=None):
    legs, events = feed(name)
    monkeypatch.setenv("FEED_URL", SECRET)
    A.state.update(legs=legs, events=events, refreshed=datetime.now(timezone.utc), error=error, error_at=None)
    return A.app.test_client()


def test_page_lists_past_events_when_asked(monkeypatch):
    page = client(monkeypatch).get("/schedule?past=1").get_data(as_text=True)
    for s in ("DL530", "DL1001", "DL900", "ATL-DEN", "14:08", "1908Z", "DH DD", "75D", "PVAC",
              "Raw description", "LAYOVER DEN", "Every line was understood", "Sync now"):
        assert s in page, s
    assert SECRET not in page and "SECRETTOKEN" not in page


def test_page_hides_past_by_default(monkeypatch):
    # The fixture trips are in Dec 2026 / Jan 2027; pretend it is later.
    from pretrip import schedule_page
    c = A.cfg()
    with A.app.test_request_context():
        client(monkeypatch)
        html = schedule_page.render(c, A.state, A.lock, now=datetime(2027, 6, 1, tzinfo=timezone.utc))
    assert "DL530" not in html and "0 events" in html


def test_page_highlights_problems_and_error(monkeypatch):
    page = client(monkeypatch, "odd.ics", error="Schedule feed download failed (HTTPError, HTTP 404)") \
        .get("/schedule?past=1").get_data(as_text=True)
    assert "4 lines not understood or skipped" in page
    assert "unknown airport QQQ" in page and "not understood" in page
    assert "Last sync error" in page and "HTTP 404" in page


def test_main_page_links_to_schedule(monkeypatch):
    c = client(monkeypatch)
    assert 'href="/schedule"' in c.get("/").get_data(as_text=True)


def test_sync_now_returns_to_schedule_without_leaking_url(monkeypatch):
    c = client(monkeypatch)

    def boom(url):
        raise RuntimeError("Schedule feed download failed (ConnectionError)")
    monkeypatch.setattr(schedule, "fetch", boom)
    r = c.post("/refresh", data={"next": "schedule"})
    assert r.headers["Location"].endswith("/schedule")
    page = c.get("/schedule").get_data(as_text=True)
    assert "ConnectionError" in page and SECRET not in page
    assert c.post("/refresh", data={"next": "https://evil.example"}).headers["Location"].endswith("/")


def test_sync_now_reads_feed(monkeypatch):
    c = client(monkeypatch)
    A.state.update(legs=[], events=[])
    monkeypatch.setattr(schedule, "fetch", lambda url: (FIX / "sample.ics").read_bytes())
    c.post("/refresh", data={"next": "schedule"})
    assert len(A.state["events"]) == 4 and A.state["error"] is None


def test_duty_report_time_shared_by_its_legs():
    legs, _ = feed("sample.ics")
    # 24DEC duty reports 09:15 MST at DEN for both DL1001 and DL2002 (MSP).
    assert legs[1].report == legs[2].report == datetime(2026, 12, 24, 16, 15, tzinfo=timezone.utc)
