"""Send alerts through ntfy or a Telegram bot. Secrets come from .env."""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger(__name__)


def send(title, body, cfg, priority=None, tags=None, markdown=False):
    """Send one alert. Errors are reworded so the topic/token never reach logs.
    priority/tags/markdown are ntfy headers (ignored for Telegram)."""
    try:
        _send(title, body, cfg, priority, tags, markdown)
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        raise RuntimeError(f"Alert send failed ({type(e).__name__}"
                           f"{', HTTP ' + str(status) if status else ''})") from None


def _send(title, body, cfg, priority=None, tags=None, markdown=False):
    channel = cfg.get("channel", "none")
    if channel == "ntfy":
        topic = os.environ.get("NTFY_TOPIC")
        if not topic:
            raise RuntimeError("NTFY_TOPIC not set")
        server = cfg.get("ntfy_server", "https://ntfy.sh").rstrip("/")
        # Header values must be latin-1; the title is plain ASCII anyway.
        headers = {"Title": title.encode("ascii", "replace").decode()}
        if priority:
            headers["Priority"] = str(priority)
        if tags:
            headers["Tags"] = str(tags)
        if markdown:
            headers["Markdown"] = "yes"
        token = os.environ.get("NTFY_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"),
                          headers=headers, timeout=20)
        r.raise_for_status()
    elif channel == "telegram":
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": f"{title}\n{body}"}, timeout=20)
        r.raise_for_status()
    else:
        log.info("alert (channel none): %s", title)


def due(legs, sent, cfg, now=None):
    """Legs whose alert time has come and that have not been alerted yet.
    A leg is due from (departure - lead time) until departure."""
    now = now or datetime.now(timezone.utc)
    lead = timedelta(minutes=cfg["lead_time_minutes"])
    out = []
    for leg in legs:
        if leg.deadhead and not cfg.get("include_deadheads", False):
            continue
        if leg.key in sent:
            continue
        if leg.dep - lead <= now < leg.dep:
            out.append(leg)
    return out


class SentLog:
    """Remembers which legs were already alerted, across restarts."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.keys = set(json.load(f))
        except (FileNotFoundError, ValueError):
            self.keys = set()

    def __contains__(self, key):
        return key in self.keys

    def add(self, key):
        self.keys.add(key)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(sorted(self.keys)[-500:], f)
