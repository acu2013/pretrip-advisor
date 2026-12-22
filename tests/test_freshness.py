"""Last successful fetch and "MiCrew data as of" on both pages."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pretrip import app as A
from pretrip import freshness, schedule

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def ics(desc="", extra="", start="20261223"):
    return (f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Fake//EN\r\nBEGIN:VEVENT\r\nUID:a@example.test\r\n"
            f"DTSTART;VALUE=DATE:{start}\r\nSUMMARY:PVAC\r\n{extra}DESCRIPTION:{desc}\r\n"
            f"END:VEVENT\r\nEND:VCALENDAR\r\n").encode()


def as_of(*feeds):
    return freshness.data_as_of([e for f in feeds for e in schedule.parse_feed(f)[1]], NOW)


def test_newest_import_line_wins_over_calendar_fields():
    t, source = as_of(ics("This data imported on 16Dec at 13:58 (GMT -06:00)",
                          "LAST-MODIFIED:20261221T000000Z\r\n"),
                      ics("This data imported on 18Dec at 08:00 (GMT -06:00)"))
    assert t == datetime(2026, 12, 18, 14, 0, tzinfo=timezone.utc) and "MiCrew" in source


def test_import_time_is_never_in_the_future():
    # A June trip imported in December: the nearest-year guess says Dec 2027.
    t, _ = as_of(ics("This data imported on 16Dec at 13:58 (GMT -06:00)", start="20270610"))
    assert t == datetime(2026, 12, 16, 19, 58, tzinfo=timezone.utc)


def test_calendar_field_fallbacks():
    stamp, mod = "DTSTAMP:20261220T000000Z\r\n", "LAST-MODIFIED:20261219T000000Z\r\n"
    t, source = as_of(ics(extra=stamp + mod))
    assert t.day == 19 and "last-modified" in source
    t, source = as_of(ics(extra=stamp))
    assert t.day == 20 and "timestamp" in source
    assert as_of(ics()) == (None, None)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("FEED_URL", "https://example.test/SECRET")
    monkeypatch.setattr(A, "upcoming", lambda c, now=None: [])
    for k in A.state:
        monkeypatch.setitem(A.state, k, [] if k in ("legs", "events") else None)
    return A.app.test_client()


def pages(client):
    return [client.get(p).get_data(as_text=True) for p in ("/", "/schedule")]


def test_failed_fetch_keeps_last_good_time_then_recovers(client, monkeypatch):
    good = lambda url: (FIX / "micrew_extras.ics").read_bytes()

    def bad(url):
        raise RuntimeError("Schedule feed download failed (HTTPError, HTTP 503)")

    monkeypatch.setattr(schedule, "fetch", bad)
    client.post("/refresh")
    for page in pages(client):
        assert "No successful schedule fetch yet" in page and "The latest fetch failed at" in page

    monkeypatch.setattr(schedule, "fetch", good)
    client.post("/refresh")
    when = A.state["refreshed"]
    for page in pages(client):
        assert f"Last successful schedule fetch: <b>{freshness.central(when)}</b>" in page
        assert "MiCrew data as of <b>Wed 16 Dec 13:58 CST</b>" in page
        assert "latest fetch failed" not in page

    monkeypatch.setattr(schedule, "fetch", bad)
    client.post("/refresh")
    assert A.state["refreshed"] == when and A.state["legs"]
    for page in pages(client):
        assert freshness.central(when) in page and page.count("HTTP 503") == 1
        assert "SECRET" not in page


def test_other_errors_are_not_called_fetch_failures(client):
    A.set_error("Test alert failed: boom")
    page = client.get("/").get_data(as_text=True)
    assert "Last error: Test alert failed: boom" in page and "latest fetch failed" not in page
