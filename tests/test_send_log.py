"""What the log says about ntfy sends, skipped alerts and feed changes, and
the retries of a failed send. ntfy is a small local server here."""
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from pretrip import alerts, app
from pretrip.schedule import Leg
from test_tracker import MIN, leg, run, w  # noqa: F401

TOPIC, TOKEN = "secret-topic-name", "tk_secrettoken"
OK = (200, json.dumps({"id": "hwQ2YpKdmg", "event": "message", "topic": TOPIC}))


@pytest.fixture
def ntfy(monkeypatch, caplog):
    """ntfy.answers: one (status, body) per request, the last one repeats."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            server.got.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            status, body = server.answers.pop(0) if len(server.answers) > 1 else server.answers[0]
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.got, server.answers = [], [OK]
    server.cfg = {"channel": "ntfy", "ntfy_server": f"http://127.0.0.1:{server.server_port}"}
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)
    monkeypatch.setenv("NTFY_TOKEN", TOKEN)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(alerts, "RETRY_WAITS", (0, 0))
    caplog.set_level(logging.INFO, "pretrip")
    yield server
    server.shutdown()
    server.server_close()
    assert TOPIC not in caplog.text and TOKEN not in caplog.text


def levels(caplog):
    return [r.levelname for r in caplog.records]


def test_accepted_send_is_logged_with_its_id(ntfy, caplog):
    alerts.send("DL638 DEN-ATL: no flags", "body \u00e9", ntfy.cfg)
    assert ntfy.got == [(f"/{TOPIC}", "body \u00e9".encode())]
    assert levels(caplog) == ["INFO"]
    assert '"DL638 DEN-ATL: no flags" to 127.0.0.1:' in caplog.text
    assert "(7 bytes): HTTP 200, id hwQ2YpKdmg" in caplog.text


@pytest.mark.parametrize("status", [429, 500, 503])
def test_passing_trouble_is_retried(ntfy, caplog, status):
    ntfy.answers = [(status, f'{{"error": "try later {TOPIC} {TOKEN}"}}'), OK]
    alerts.send("T", "b", ntfy.cfg)
    assert len(ntfy.got) == 2 and levels(caplog) == ["WARNING", "INFO"]
    assert f"HTTP {status}" in caplog.text and "try later" in caplog.text and "try 2" in caplog.text


def test_gives_up_after_three_tries(ntfy, caplog):
    ntfy.answers = [(500, "")]
    with pytest.raises(RuntimeError, match="HTTP 500"):
        alerts.send("T", "b", ntfy.cfg)
    assert len(ntfy.got) == 3 and levels(caplog) == ["WARNING", "WARNING", "ERROR"]


def test_rejected_message_is_not_repeated(ntfy, caplog):
    ntfy.answers = [(400, '{"code": 40018, "error": "invalid actions"}')]
    with pytest.raises(RuntimeError, match="HTTP 400"):
        alerts.send("T", "b", ntfy.cfg)
    assert len(ntfy.got) == 1 and levels(caplog) == ["ERROR"] and "invalid actions" in caplog.text


@pytest.mark.parametrize("body", ["<html>Sign in</html>", "", "[]", "{}"])
def test_success_without_a_message_id_is_a_failure(ntfy, caplog, body):
    ntfy.answers = [(200, body)]
    with pytest.raises(RuntimeError, match="no message id"):
        alerts.send("T", "b", ntfy.cfg)
    assert levels(caplog) == ["ERROR"]


def test_unreachable_server(ntfy, caplog, monkeypatch):
    def post(url, **kw):
        raise alerts.requests.ConnectionError(f"cannot reach {url}")
    monkeypatch.setattr(alerts.requests, "post", post)
    with pytest.raises(RuntimeError, match="ConnectionError"):
        alerts.send("T", "b", ntfy.cfg)
    assert levels(caplog) == ["WARNING", "WARNING", "ERROR"] and "ConnectionError" in caplog.text


def test_message_turned_into_attachment_is_noted(ntfy, caplog):
    ntfy.answers = [(200, '{"id": "a", "attachment": {"name": "attachment.txt"}}')]
    alerts.send("T", "b", ntfy.cfg)
    assert levels(caplog) == ["INFO", "WARNING"]


def test_states_and_departure_time_are_logged(w, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, "pretrip")
    run(w, -59)
    dep, send_at = f"{w.dep0:%H%MZ}", f"{w.dep0 - 60 * MIN:%H%MZ}"
    assert f"new -> locked (snapshot for departure {dep}, send at {send_at})" in caplog.text
    assert f"done for the {dep} departure" in caplog.text
    assert f"locked -> alerted (reference departure {dep})" in caplog.text
    w.move(30)
    run(w, -50)
    moved = f"{w.dep0 + 30 * MIN:%H%MZ}"
    assert caplog.text.count(f"re-check due (departure moved from {dep} to {moved})") == 1
    assert f"alerted -> locked (recheck for departure {moved}" in caplog.text


def test_failed_alert_stays_locked(w, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, "pretrip")
    w.fail_sends = 1
    run(w, -60)
    assert "locked -> alerted" not in caplog.text and "will retry" in caplog.text
    run(w, -59)
    assert "locked -> alerted" in caplog.text and len(w.sent) == 1


def test_skipped_alerts_give_the_reason(w, caplog, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app, "skips_logged", set())
    caplog.set_level(logging.INFO, "pretrip")
    w.cfg["alerts"]["send"] = "issues"
    w.legs.append(leg(w.dep0, "DL9", deadhead=True))
    run(w, 0)
    assert w.sent == []
    assert caplog.text.count("nothing flagged (alerts.send") == 1
    assert caplog.text.count(": deadhead (") == 1


NOW = datetime(2026, 12, 24, 13, 40, tzinfo=timezone.utc)


def flight(hours, name="DL638", minutes=0):
    dep = NOW + timedelta(hours=hours, minutes=minutes)
    return Leg("T1", name, "DEN", "ATL", dep, dep + timedelta(hours=3))


def test_feed_changes(caplog):
    caplog.set_level(logging.INFO, "pretrip")
    a, far, past = flight(1.5), flight(100), flight(-1, "DL2")
    assert app.feed_changes([a, far, past], [a, far, past], [], NOW) == []
    assert caplog.text == ""
    gone = app.feed_changes([a, far, past], [], [], NOW)
    assert gone == [a] and "DL638 DEN-ATL 24Dec 1510Z is gone" in caplog.text
    assert app.feed_changes([], [], gone, NOW) == [a]          # still gone, logged once
    assert caplog.text.count("is gone") == 1
    assert app.feed_changes([], [a, far], gone, NOW) == []
    assert "1510Z is back" in caplog.text and "is new" not in caplog.text
    app.feed_changes([a], [flight(1.5, minutes=6), flight(5, "DL7")], [], NOW)
    assert "1510Z now departs 1516Z" in caplog.text and "DL7 DEN-ATL 24Dec 1840Z is new" in caplog.text
    assert app.feed_changes([], [], [a], NOW + timedelta(hours=2)) == []   # departed


def test_feed_read_often_while_a_near_leg_is_missing(w, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.state, "refreshed", w.dep0 - 96 * MIN)
    now = w.dep0 - 90 * MIN
    monkeypatch.setitem(app.state, "gone", [])
    assert not app.refresh_due(w.cfg, [], now)
    monkeypatch.setitem(app.state, "gone", [w.legs[0]])
    assert app.refresh_due(w.cfg, [], now)


def test_refresh_after_a_short_feed(monkeypatch, caplog):
    """2026-12-24: one read of the feed lacked the next flight."""
    caplog.set_level(logging.INFO, "pretrip")
    dep = datetime.now(timezone.utc) + timedelta(minutes=90)
    a = Leg("T1", "DL638", "DEN", "ATL", dep, dep + timedelta(hours=3))
    for k, v in {"legs": [], "events": [], "refreshed": None, "gone": []}.items():
        monkeypatch.setitem(app.state, k, v)
    monkeypatch.setenv("FEED_URL", "x")
    monkeypatch.setattr(app.schedule, "fetch", lambda url: "")
    feed = iter([[a], [], [a]])
    monkeypatch.setattr(app.schedule, "parse_feed", lambda *args: (next(feed), []))
    c = app.config.load()
    app.refresh_schedule(c)
    assert "feed:" not in caplog.text   # nothing to compare the first read with
    app.refresh_schedule(c)
    assert app.state["gone"] == [a] and "is gone" in caplog.text
    app.refresh_schedule(c)
    assert app.state["gone"] == [] and "is back" in caplog.text
