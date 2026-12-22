"""Wind, altimeter and temperature from an ATIS or METAR, and the wind
components for the runways in use.

ATIS wind is MAGNETIC, METAR and TAF wind is TRUE. (Seen on atis.info on
2026-12-22 against the METARs of the same minute: SEA 120 / 140, PDX 170 /
190, BOS 310 / 290, i.e. the local variation each time.) So components for
the ATIS wind use magnetic runway headings: the true heading from OurAirports
minus the variation from the World Magnetic Model. If either is missing, the
runway number times 10 is used, which can be several degrees off.
"""
import logging
import math
import re
import time
from datetime import datetime, timezone

from . import airports, runways

log = logging.getLogger(__name__)

_WIND = re.compile(r"\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT\b(?:\s+(\d{3}V\d{3})\b)?")
_ALTIMETER = re.compile(r"\b(A[23]\d{3}|Q\d{4})\b")
_TEMP = re.compile(r"(?<![\w/])(M?\d{2})/(M?\d{2})?(?![\w/])")
# A heading this far from the runway number is bad data.
MAX_OFF = 25
RETRY = 600
_failed = {"until": 0.0}


def parse(text):
    """{"wind": {"dir": 90 or None if variable, "kt", "gust", "range"},
        "altimeter": "A3013", "temp": "06/M01"}; None for what isn't found."""
    text = str(text or "").upper()
    out = {"wind": None, "altimeter": None, "temp": None}
    w = _WIND.search(text)
    if w and (w[1] == "VRB" or int(w[1]) <= 360):
        out["wind"] = {"dir": None if w[1] == "VRB" else int(w[1]), "kt": int(w[2]),
                       "gust": int(w[3]) if w[3] else None, "range": w[4]}
    a = _ALTIMETER.search(text)
    if a:
        out["altimeter"] = a[1]
    # The temperature comes right before the altimeter: a pair elsewhere
    # ("RWY 10/28") is something else.
    found = _TEMP.findall(text[w.end() if w else 0:a.start()]) if a else []
    if found:
        out["temp"] = "/".join(found[-1])
    return out


def wind_text(w):
    """"090/07", "350/15G24", "VRB/04", "calm"."""
    if not w["kt"] and not w["gust"]:
        return "calm"
    head = "VRB" if w["dir"] is None else f"{w['dir']:03d}"
    return (f"{head}/{w['kt']:02d}" + (f"G{w['gust']}" if w["gust"] else "")
            + (f" ({w['range']})" if w["range"] else ""))


def variation(lat, lon):
    """Magnetic variation in degrees, east positive."""
    from pygeomag import GeoMag
    now = datetime.now(timezone.utc)
    return GeoMag().calculate(glat=lat, glon=lon, alt=0, time=now.year + now.timetuple().tm_yday / 366).d


def _off(a, b):
    """The angle between two directions, 0 to 180."""
    return abs((a - b + 180) % 360 - 180)


def headings(iata, names):
    """{runway: magnetic heading} for runway names such as "27L"."""
    by_number = {r: int(re.match(r"\d+", r)[0]) * 10 for r in names}
    out = dict(by_number)
    if time.time() < _failed["until"]:
        return out
    try:
        a = airports.info(iata)
        true = {end: h for rw in runways.for_airport(airports.icao(iata)) for end, h in rw["headings"].items()}
        var = variation(a["lat"], a["lon"])
    except Exception as e:   # no runway data must never hold an alert
        _failed["until"] = time.time() + RETRY
        log.warning("runway headings for %s not available, runway numbers used: %s", iata, type(e).__name__)
        return out
    for r in names:
        if true.get(r) is not None:
            mag = (true[r] - var) % 360
            if _off(mag, by_number[r]) <= MAX_OFF:
                out[r] = mag
    return out


def _kt(value):
    return int(math.floor(abs(value) + 0.5))


def components(w, heading):
    """"headwind 12G20, crosswind 5G8 R" for a wind and a heading in the same
    reference. R / L: the side the wind comes from."""
    top = w["gust"] or w["kt"]
    if not top:
        return "calm"
    if w["dir"] is None:
        return f"variable, up to {top} from any side"
    angle = math.radians(w["dir"] - heading)

    def part(f):
        steady, gust = _kt(w["kt"] * f), _kt(w["gust"] * f) if w["gust"] else None
        return f"{steady}G{gust}" if gust is not None and gust != steady else str(steady)

    along, across = math.cos(angle), math.sin(angle)
    side = "" if not _kt(top * across) else " R" if across > 0 else " L"
    along_text = f"{'tail' if along < 0 and _kt(top * along) else 'head'}wind {part(along)}"
    return f"{along_text}, crosswind {part(across)}{side}"


def for_runways(iata, names, wind):
    """[(["8R", "9L"], "headwind 7, crosswind 1 L")]: runways with the same
    components together, in the order given."""
    if not wind or not names:
        return []
    out = {}
    hdg = headings(iata, names)
    for r in names:
        out.setdefault(components(wind, hdg[r]), []).append(r)
    return [(rs, text) for text, rs in out.items()]
