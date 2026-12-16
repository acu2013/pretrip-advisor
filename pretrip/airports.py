"""Airport lookups (ICAO code and time zone) from the airportsdata package."""
from functools import lru_cache
from zoneinfo import ZoneInfo

import airportsdata


@lru_cache(maxsize=1)
def _db():
    return airportsdata.load("IATA")


def info(iata):
    a = _db().get(iata.upper())
    if not a:
        raise KeyError(f"Unknown airport {iata}")
    return a


def icao(iata):
    return info(iata)["icao"] or "K" + iata.upper()


def tz(iata):
    return ZoneInfo(info(iata)["tz"])
