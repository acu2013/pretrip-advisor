"""Runway lists per airport from the free OurAirports database
(github.com/davidmegginson/ourairports-data). Downloaded on first use and
cached in DATA_DIR for 30 days. Not an official source."""
import csv
import io
import os
import time

import requests

URL = "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/runways.csv"
MAX_AGE = 30 * 86400
_cache = {"by_icao": None}


def _path():
    return os.path.join(os.environ.get("DATA_DIR", "data"), "runways.csv")


def _text():
    p = _path()
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < MAX_AGE:
        with open(p, encoding="utf-8") as f:
            return f.read()
    try:
        r = requests.get(URL, timeout=60)
        r.raise_for_status()
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(r.text)
        return r.text
    except requests.RequestException:
        if os.path.exists(p):  # stale copy is better than none
            with open(p, encoding="utf-8") as f:
                return f.read()
        raise


def _heading(value):
    """A true heading in degrees, None if the list has none."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load(text=None):
    by = {}
    for row in csv.DictReader(io.StringIO(text if text is not None else _text())):
        if row.get("closed") == "1" or (row.get("le_ident") or "").upper().startswith("H"):
            continue  # closed runways and helipads
        ends = [row.get("le_ident") or "", row.get("he_ident") or ""]
        by.setdefault(row["airport_ident"].upper(), []).append(
            {"ends": [e.upper().lstrip("0") for e in ends if e],
             "headings": {e.upper().lstrip("0"): _heading(row.get(k))
                          for e, k in zip(ends, ("le_heading_degT", "he_heading_degT")) if e},
             "name": "/".join(e for e in ends if e),
             "length_ft": row.get("length_ft"), "surface": row.get("surface")})
    return by


def for_airport(icao):
    if _cache["by_icao"] is None:
        _cache["by_icao"] = load()
    return _cache["by_icao"].get(icao.upper(), [])
