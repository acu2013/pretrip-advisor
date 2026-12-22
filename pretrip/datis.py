"""D-ATIS from ATIS Relay (https://atisrelay.com), a free third-party
service: supplemental information, never the only source.

Optional by design. Without ATIS_RELAY_API_KEY nothing is asked. Nothing
here raises or waits its turn: a failure, a rate limit or an airport
without D-ATIS gives a report with a status and a note, and the rest of the
check goes on. After a network failure or a 429 every request is skipped
for a while, so an outage costs at most one timeout.

Answers are kept in memory only, and never longer than 24 hours.
"""
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import timezone
from email.utils import parsedate_to_datetime

import requests

from . import atis_parse, http

log = logging.getLogger(__name__)

URL = "https://atisrelay.com/api/atis"
SITE = "https://atisrelay.com"
MAX_KEEP = 24 * 3600
# The free tier allows 10 a minute and 500 a day; stay below both.
PER_MINUTE, PER_DAY = 6, 400

DEFAULTS = {
    "enabled": True,
    "in_alert": True,
    "within_hours": 12,          # only for legs departing sooner than this
    "cache_minutes": 10,         # ask again for an airport after this long
    "no_datis_minutes": 60,      # ...and this long when it had no D-ATIS
    "keep_on_failure_minutes": 90,  # show the last copy this long if asking fails
    "timeout_seconds": 5,
}
PAUSE_NETWORK, PAUSE_KEY, PAUSE_429 = 120, 1800, 60

_lock = threading.Lock()
_cache = {}      # icao -> {"at": epoch, "data": response dict or None}
_calls = deque()  # epoch of each request in the last 24 h
_pause = {"until": 0.0, "why": ""}


class Unavailable(Exception):
    """No answer now; the text says why."""


def settings(cfg):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in ((cfg or {}).get("atis") or {}).items() if v is not None})
    return s


def api_key():
    return os.environ.get("ATIS_RELAY_API_KEY", "").strip()


def enabled(cfg):
    return bool(api_key()) and bool(settings(cfg)["enabled"])


def clear():
    with _lock:
        _cache.clear()
        _calls.clear()
        _pause.update(until=0.0, why="")


def purge(now=None):
    """Drop answers older than 24 hours."""
    now = now or time.time()
    with _lock:
        for k in [k for k, e in _cache.items() if now - e["at"] >= MAX_KEEP]:
            del _cache[k]


def _retry_after(value, now):
    """Seconds from a Retry-After header (a number or an HTTP date)."""
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(1.0, when.timestamp() - now)
    except (TypeError, ValueError):
        return PAUSE_429


def _pause_for(seconds, why):
    with _lock:
        _pause.update(until=time.time() + min(seconds, MAX_KEEP), why=why)


def _take_slot(now):
    """Count one request, or raise if one may not be made now."""
    with _lock:
        if now < _pause["until"]:
            raise Unavailable(_pause["why"])
        while _calls and now - _calls[0] >= 86400:
            _calls.popleft()
        if len(_calls) >= PER_DAY or sum(now - t < 60 for t in _calls) >= PER_MINUTE:
            raise Unavailable("rate limit reached, try again later")
        _calls.append(now)


def _request(icao, timeout):
    """The API's answer for one airport, or None if it has no D-ATIS."""
    now = time.time()
    _take_slot(now)
    try:
        # No redirects: the key must not follow one to another host.
        r = requests.get(URL, params={"icao": icao}, timeout=timeout, allow_redirects=False,
                         headers={"X-Api-Key": api_key(), "User-Agent": http.USER_AGENT,
                                  "Accept": "application/json"})
    except requests.RequestException as e:
        _pause_for(PAUSE_NETWORK, "ATIS Relay could not be reached")
        raise Unavailable(f"ATIS Relay could not be reached ({type(e).__name__})") from None
    code = r.status_code
    if code == 429:
        _pause_for(_retry_after(r.headers.get("Retry-After"), now), "ATIS Relay rate limit reached")
        raise Unavailable("ATIS Relay rate limit reached")
    if code in (401, 403):
        _pause_for(PAUSE_KEY, f"ATIS Relay refused the API key (HTTP {code})")
        raise Unavailable(f"ATIS Relay refused the API key (HTTP {code})")
    if code in (204, 404):
        return None
    if code != 200:
        _pause_for(PAUSE_NETWORK, f"ATIS Relay error (HTTP {code})")
        raise Unavailable(f"ATIS Relay error (HTTP {code})")
    try:
        data = r.json()
    except ValueError:
        raise Unavailable("ATIS Relay sent an unreadable answer") from None
    if not isinstance(data, dict):
        raise Unavailable("ATIS Relay sent an unexpected answer")
    return data if any(_body(data.get(k)) for k in ("atis", "arrival", "departure")) else None


def fetch(icao, s):
    """(answer or None, epoch it was fetched, note). Raises Unavailable."""
    now = time.time()
    purge(now)
    with _lock:
        hit = _cache.get(icao)
    if hit:
        keep = s["no_datis_minutes"] if hit["data"] is None else s["cache_minutes"]
        if now - hit["at"] < float(keep) * 60:
            return hit["data"], hit["at"], None
    try:
        data = _request(icao, float(s["timeout_seconds"]))
    except Unavailable as e:
        if hit and hit["data"] and now - hit["at"] < float(s["keep_on_failure_minutes"]) * 60:
            return hit["data"], hit["at"], f"last copy, {e}"
        raise
    with _lock:
        _cache[icao] = {"at": now, "data": data}
    return data, now, None


def _body(item):
    return " ".join(str(item.get("dataBody") or "").split()) if isinstance(item, dict) else ""


_HEAD = re.compile(r"\bINFO(?:RMATION)?\s+([A-Z])\b(?:\s+(\d{4})Z?\b)?")
_TIME = re.compile(r"^(\d{4})Z?$")


def pick(data, role):
    """The ATIS for "arrival" or "departure": that one where the airport has
    separate broadcasts, else the combined one, else the other one."""
    other = "departure" if role == "arrival" else "arrival"
    for k in (role, "atis", other):
        if _body(data.get(k)):
            return k, data[k]
    return None, None


def report(icao, role, cfg):
    """D-ATIS for one airport. Never raises.

    status    ok, none (no D-ATIS there) or unavailable
    note      why there is nothing, or a remark on what is shown
    letter, time ("1656Z" or None), text (as broadcast), fetched (epoch)
    kind      atis (combined), arrival or departure
    runways   {"arrivals": ["27L"], "departures": ["4R"],
               "approaches": [{"runway": "27L", "types": ["ILS"]}]}
    """
    out = {"status": "unavailable", "note": None, "icao": icao, "letter": None, "time": None,
           "text": None, "fetched": None, "kind": None, "runways": atis_parse.empty()}
    try:
        s = settings(cfg)
        data, at, note = fetch(icao, s)
        if data is None:
            out.update(status="none", note="no D-ATIS available")
            return out
        kind, item = pick(data, role)
        text = _body(item)
        head = _HEAD.search(text.upper())
        letter = str(item.get("letter") or item.get("atisCode") or "").strip().upper()
        if not re.fullmatch(r"[A-Z]", letter):
            letter = head[1] if head else None
        t = head[2] if head and head[2] else None
        if not t:
            m = _TIME.match(str(item.get("time") or "").strip().upper())
            t = m[1] if m else None
        if kind not in ("atis", role):
            note = "; ".join(x for x in (note, f"only the {kind} ATIS is available") if x)
        out.update(status="ok", note=note, letter=letter, time=f"{t}Z" if t else None, text=text,
                   fetched=at, kind=kind, runways=atis_parse.parse(text, s.get("patterns")))
    except Unavailable as e:
        out["note"] = str(e)
    except Exception as e:  # ATIS must never stop a check
        log.warning("D-ATIS failed for %s: %s", icao, type(e).__name__)
        out["note"] = f"could not be read ({type(e).__name__})"
    return out


def main(argv):
    """python -m pretrip.datis KATL: what the app gets and makes of it."""
    from . import config
    if len(argv) != 1:
        raise SystemExit("usage: python -m pretrip.datis KATL")
    if not api_key():
        raise SystemExit("ATIS_RELAY_API_KEY is not set")
    cfg = config.load()
    for role in ("arrival", "departure"):
        r = report(argv[0].upper(), role, cfg)
        print(f"{role}: {r['status']} {r['note'] or ''}")
        if r["status"] == "ok":
            print(f"  information {r['letter']} {r['time']} ({r['kind']})")
            print(f"  runways: {r['runways']}")
            print(f"  {r['text']}")


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
