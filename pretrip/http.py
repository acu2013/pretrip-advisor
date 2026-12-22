"""Small HTTP helper with a short cache so the page and alerts don't
hammer the public APIs."""
import time

import requests

USER_AGENT = "pretrip-advisor/0.1 (personal planning aid)"
CACHE_SECONDS = 600
_cache = {}


def _key(url, params, headers):
    return (url, tuple(sorted((params or {}).items())),
            tuple(sorted((headers or {}).items())))


def clear():
    """Forget cached answers, so the next check gets current data."""
    _cache.clear()


def get(url, params=None, headers=None, as_json=True):
    k = _key(url, params, headers)
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    r = requests.get(url, params=params, headers=h, timeout=20)
    r.raise_for_status()
    if as_json:
        # aviationweather.gov answers 204 / empty body when it has no data.
        value = r.json() if r.status_code != 204 and r.content.strip() else []
    else:
        value = r.text
    _cache[k] = (time.time(), value)
    return value


def get_json(url, params=None, headers=None):
    return get(url, params, headers, as_json=True)


def get_text(url, params=None, headers=None):
    return get(url, params, headers, as_json=False)
