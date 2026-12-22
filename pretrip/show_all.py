"""The Show all button on ntfy alerts, and the small server behind it.

The button makes the phone POST to <PUBLIC_BASE_URL>/push/<key>/<leg id>; the
app then sends that leg's full message, as of its last check, through ntfy.

This server is separate from the web page: its own port (PUSH_PORT, 8081) and
its own Flask app with this one route, so a tunnel to that port can't reach
the page, the schedule or the approach table. It fetches nothing and answers
with a few fixed words; the message itself only ever goes to the ntfy topic.

<key> is made from PUSH_TOKEN and the leg id (HMAC), so the token itself is
never in a message or an address, and a key works for its own leg only.
Addresses must not be logged: they contain the key.
"""
import hashlib
import hmac
import logging
import os
import threading
import time
from collections import deque
from urllib.parse import urlsplit

from flask import Flask

log = logging.getLogger(__name__)

TEST_ID = "test"
MIN_TOKEN = 32
REPEAT_SECONDS = 60          # a second tap within this sends nothing new
MAX_SENDS, SENDS_WINDOW = 10, 600
MAX_BAD, BAD_WINDOW = 60, 60  # wrong addresses before answering 429
TEST_MESSAGE = {"title": "Pre-trip advisor test", "bodies": ["Show all works."], "markdown": False}


def _token():
    return (os.environ.get("PUSH_TOKEN") or "").strip()


def _base():
    return (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")


def _port():
    return int((os.environ.get("PUSH_PORT") or "").strip() or 8081)


def _token_problem():
    if not _token():
        return "PUSH_TOKEN is not set"
    if len(_token()) < MIN_TOKEN:
        return f"PUSH_TOKEN is shorter than {MIN_TOKEN} characters"
    return None


def problem():
    """Why there is no button, None if there is one."""
    if _token_problem():
        return _token_problem()
    if not _base():
        return "PUBLIC_BASE_URL is not set"
    try:
        parts = urlsplit(_base())
        ok = parts.scheme in ("http", "https") and parts.hostname and _base().isascii()
    except ValueError:
        ok = False
    return None if ok else "PUBLIC_BASE_URL is not an http(s) address"


def enabled():
    return problem() is None


def key(leg_id):
    return hmac.new(_token().encode(), f"show-all:{leg_id}".encode(), hashlib.sha256).hexdigest()[:40]


def button(leg_id):
    """The ntfy actions for a message about this leg, None without a button."""
    if not enabled():
        return None
    return [{"action": "http", "label": "Show all", "method": "POST",
             "url": f"{_base()}/push/{key(leg_id)}/{leg_id}"}]


def _drop_old(times, now, window):
    while times and now - times[0] >= window:
        times.popleft()


def create_app(get_message, send):
    """get_message(leg id) gives the message to send or None; send(message)
    sends it and raises if that fails."""
    app = Flask("pretrip.show_all", static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 1024
    app.url_map.merge_slashes = False   # no redirects either
    lock = threading.Lock()
    last = {}               # leg id -> (time sent, bodies)
    sends, bad = deque(), deque()

    def reply(text, code):
        return text + "\n", code, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}

    def not_found(_=None):
        now = time.time()
        with lock:
            _drop_old(bad, now, BAD_WINDOW)
            if len(bad) >= MAX_BAD:
                return reply("Too many requests", 429)
            bad.append(now)
        return reply("Not found", 404)

    # Every other path or method looks the same.
    app.register_error_handler(404, not_found)
    app.register_error_handler(405, not_found)

    @app.route("/push/<given>/<leg_id>", methods=["POST"], provide_automatic_options=False)
    def push(given, leg_id):
        if _token_problem() or not hmac.compare_digest(given.encode(), key(leg_id).encode()):
            return not_found()
        message = TEST_MESSAGE if leg_id == TEST_ID else get_message(leg_id)
        if not message:
            return reply("Nothing to show for this flight any more", 410)
        now = time.time()
        with lock:
            before = last.get(leg_id)
            if before and now - before[0] < REPEAT_SECONDS and before[1] == message["bodies"]:
                return reply("Already sent", 200)
            _drop_old(sends, now, SENDS_WINDOW)
            if len(sends) >= MAX_SENDS:
                return reply("Too many requests", 429)
            sends.append(now)
            for k in [k for k, v in last.items() if now - v[0] >= REPEAT_SECONDS]:
                del last[k]
            last[leg_id] = (now, message["bodies"])   # before sending: a double tap comes meanwhile
        try:
            send(message)
        except Exception as e:  # not with its traceback: that would log the address
            with lock:
                last.pop(leg_id, None)   # so the next tap tries again
            log.warning("Show all: sending the full message failed (%s)", type(e).__name__)
            return reply("Could not send", 502)
        log.info("Show all: full message sent")
        return reply("Sent", 200)

    return app


def start(get_message, send):
    """Serve the button on its own port in the background, if it is set up."""
    if not enabled():
        log.info("Show all button off: %s", problem())
    if _token_problem():
        return None
    from waitress import create_server
    server = create_server(create_app(get_message, send), host="0.0.0.0", port=_port(), threads=2,
                           max_request_body_size=1024, ident=None)
    threading.Thread(target=server.run, daemon=True).start()
    log.info("Show all server on port %s", _port())
    return server
