"""Send alerts through ntfy or a Telegram bot. Secrets come from .env.

Every ntfy send is logged with ntfy's answer, never with the topic or token.
"""
import json
import logging
import os
import time
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

# Seconds to wait before the second and third try. After that the caller
# decides: an alert stays waiting and is tried again a minute later.
RETRY_WAITS = (2, 5)


def send(title, body, cfg, priority=None, tags=None, markdown=False, actions=None):
    """Send one alert. Errors are reworded so the topic/token never reach logs.
    priority/tags/markdown/actions (a list of ntfy action buttons) are ntfy
    headers, ignored for Telegram."""
    try:
        _send(title, body, cfg, priority, tags, markdown, actions)
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        raise RuntimeError(f"Alert send failed ({type(e).__name__}"
                           f"{', HTTP ' + str(status) if status else ''})") from None


def _clean(text, *secrets):
    """Text from outside for the log: one line, short, without the secrets."""
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return " ".join(text.split())[:300]


def _receipt(r):
    """ntfy's description of the message it accepted, {} if it gave none."""
    try:
        got = r.json()
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _post_ntfy(server, topic, token, data, headers):
    """Post to ntfy, with a few tries if the trouble may pass. Raises unless
    ntfy confirmed the message with an id."""
    try:
        parts = urlsplit(server)
        host = parts.hostname + (f":{parts.port}" if parts.port else "")   # no user:password@
    except (TypeError, ValueError):
        host = "ntfy"
    what = f'"{_clean(headers["Title"], topic, token)}" to {host} ({len(data)} bytes)'
    tries = len(RETRY_WAITS) + 1
    for n in range(1, tries + 1):
        try:
            r = requests.post(f"{server}/{topic}", data=data, headers=headers, timeout=20)
        except requests.RequestException as e:   # its text has the address with the topic
            error, why, passing = e, type(e).__name__, isinstance(e, (requests.ConnectionError, requests.Timeout))
        else:
            got = _receipt(r)
            answer = f"HTTP {r.status_code}: {_clean(r.text, topic, token) or 'empty answer'}"
            if r.ok and got.get("id"):
                log.info("ntfy accepted %s: HTTP %s, id %s%s", what, r.status_code,
                         _clean(str(got["id"]), topic, token), f", try {n}" if n > 1 else "")
                if got.get("attachment"):
                    log.warning("ntfy turned %s into an attachment: too long for a message", what)
                return
            if r.ok:   # some other page answered, e.g. after a redirect
                error, why, passing = RuntimeError("Alert send failed (no message id in ntfy's answer)"), \
                    f"no message id, {answer}", False
            else:
                error, why = requests.HTTPError(response=r), answer
                passing = r.status_code == 429 or r.status_code >= 500
        last = n == tries or not passing
        log.log(logging.ERROR if last else logging.WARNING, "ntfy send failed, %s, try %d of %d: %s",
                what, n, tries, why)
        if last:
            raise error
        time.sleep(RETRY_WAITS[n - 1])


def _send(title, body, cfg, priority=None, tags=None, markdown=False, actions=None):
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
        if actions:
            headers["Actions"] = json.dumps(actions)
        token = os.environ.get("NTFY_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        _post_ntfy(server, topic, token, body.encode("utf-8"), headers)
    elif channel == "telegram":
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": f"{title}\n{body}"}, timeout=20)
        r.raise_for_status()
    else:
        log.info("alert (channel none): %s", title)
