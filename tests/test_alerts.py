from datetime import datetime, timedelta, timezone
from pathlib import Path

from pretrip import alerts, schedule

CFG = {"lead_time_minutes": 60, "include_deadheads": False}
LEGS = schedule.parse_ical((Path(__file__).parent / "fixtures" / "sample.ics").read_bytes())


def test_due_window_and_dedup(tmp_path):
    first = LEGS[0]
    sent = alerts.SentLog(str(tmp_path / "sent.json"))
    assert alerts.due(LEGS, sent, CFG, first.dep - timedelta(minutes=61)) == []
    assert alerts.due(LEGS, sent, CFG, first.dep - timedelta(minutes=59)) == [first]
    sent.add(first.key)
    assert alerts.due(LEGS, alerts.SentLog(str(tmp_path / "sent.json")), CFG,
                      first.dep - timedelta(minutes=30)) == []


def test_deadheads_skipped_unless_enabled(tmp_path):
    dh = LEGS[1]
    sent = alerts.SentLog(str(tmp_path / "s.json"))
    now = dh.dep - timedelta(minutes=10)
    assert dh not in alerts.due(LEGS, sent, CFG, now)
    assert dh in alerts.due(LEGS, sent, dict(CFG, include_deadheads=True), now)


def test_ntfy_markdown_header(monkeypatch):
    sent = []

    class R:
        def raise_for_status(self):
            pass

    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setattr(alerts.requests, "post", lambda url, data, headers, timeout: sent.append(headers) or R())
    alerts.send("T", "b", {"channel": "ntfy"}, markdown=True)
    alerts.send("T", "b", {"channel": "ntfy"})
    assert sent[0].get("Markdown") == "yes" and "Markdown" not in sent[1]
