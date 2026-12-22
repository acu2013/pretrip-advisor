from pretrip import alerts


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
