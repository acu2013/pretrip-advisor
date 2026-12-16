"""Read the crew schedule iCal feed and turn trips into flight legs.

Feed layout (MiCrew via iCloud): one event per trip. The event DESCRIPTION
holds the duty days and legs, for example:

    Rpt- 1308 23DEC
    DL530  ATL-DEN  14:08-15:29  75D
    DL2201 DEN-MSP  16:30-19:41  321
    LAYOVER MSP ...hotel lines (ignored)

Leg times are local to each airport. Only day and month are given, so the
year comes from the event start date.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

import requests
from icalendar import Calendar

from . import airports

MONTHS = {m: i for i, m in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}

RPT_RE = re.compile(r"^\s*Rpt-\s*(\d{3,4})\s+(\d{1,2})([A-Z]{3})\b", re.I)
# Optional prefix (DD/D = deadhead, I = unknown), flight, city pair, times, equipment.
LEG_RE = re.compile(
    r"^\s*(?P<prefix>[A-Z]{1,2})??\s*(?P<flight>[A-Z]{2}\d{1,4})\s+"
    r"(?P<org>[A-Z]{3})-(?P<dst>[A-Z]{3})\s+"
    r"(?P<dep>\d{1,2}:?\d{2})-(?P<arr>\d{1,2}:?\d{2})(?:\s+(?P<eq>\S+))?")


@dataclass
class Leg:
    trip: str
    flight: str
    origin: str
    dest: str
    dep: datetime          # UTC
    arr: datetime          # UTC
    equipment: str = ""
    prefix: str = ""
    deadhead: bool = False
    raw: str = ""
    test_id: int = None    # set for manually added test flights

    @property
    def key(self):
        return f"{self.flight}-{self.origin}-{self.dest}-{self.dep:%Y%m%d%H%M}"

    def dep_local(self):
        return self.dep.astimezone(airports.tz(self.origin))

    def arr_local(self):
        return self.arr.astimezone(airports.tz(self.dest))


def _hhmm(s):
    s = s.replace(":", "").zfill(4)
    return time(int(s[:2]), int(s[2:]))


def _local(d, t, iata):
    return datetime.combine(d, t, tzinfo=airports.tz(iata)).astimezone(timezone.utc)


def _year_for(month, start):
    """Pick the year for a DDMON date near the trip start date."""
    year = start.year
    if month < start.month - 6:
        year += 1
    elif month > start.month + 6:
        year -= 1
    return year


def parse_description(text, trip, start, deadhead_prefixes=("DD", "D")):
    """Return the legs in one trip's description. `start` is the event start date."""
    legs = []
    report = None      # (date, time) of the current duty day's report
    prev_arr = None    # UTC arrival of the previous leg in this duty day
    for line in text.splitlines():
        m = RPT_RE.match(line)
        if m:
            day, mon = int(m.group(2)), MONTHS.get(m.group(3).upper())
            if mon:
                report = (date(_year_for(mon, start), mon, day), _hhmm(m.group(1)))
                prev_arr = None
            continue
        m = LEG_RE.match(line)
        if not m or report is None:
            continue
        org, dst = m.group("org"), m.group("dst")
        try:
            otz, dtz = airports.tz(org), airports.tz(dst)
        except KeyError:
            continue
        if prev_arr is None:
            # First leg: departs on the report date, at or after report time.
            day = report[0]
            floor = _local(report[0], report[1], org)
        else:
            day = prev_arr.astimezone(otz).date()
            floor = prev_arr
        dep = _local(day, _hhmm(m.group("dep")), org)
        while dep < floor:
            dep += timedelta(days=1)
        arr_day = dep.astimezone(dtz).date()
        arr = _local(arr_day, _hhmm(m.group("arr")), dst)
        while arr <= dep:
            arr += timedelta(days=1)
        prefix = (m.group("prefix") or "").upper()
        legs.append(Leg(
            trip=trip, flight=m.group("flight"), origin=org, dest=dst,
            dep=dep, arr=arr, equipment=m.group("eq") or "", prefix=prefix,
            deadhead=prefix in deadhead_prefixes, raw=line.strip()))
        prev_arr = arr
    return legs


def parse_ical(data, deadhead_prefixes=("DD", "D")):
    """Return all legs from the feed, sorted by departure. Events without
    legs (vacation, training, days off and so on) are skipped."""
    cal = Calendar.from_ical(data)
    legs = []
    for ev in cal.walk("VEVENT"):
        desc = str(ev.get("DESCRIPTION", ""))
        if not desc:
            continue
        start = ev.decoded("DTSTART")
        start = start.date() if isinstance(start, datetime) else start
        trip = str(ev.get("SUMMARY", "")).split(" ")[0]
        legs += parse_description(desc, trip, start, tuple(deadhead_prefixes))
    legs.sort(key=lambda l: l.dep)
    return legs


def fetch(url):
    """Download the feed. The URL is secret: never log it."""
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        # Errors from requests include the URL, so report only the type/status.
        status = getattr(getattr(e, "response", None), "status_code", None)
        raise RuntimeError(f"Schedule feed download failed ({type(e).__name__}"
                           f"{', HTTP ' + str(status) if status else ''})") from None
    return r.content
