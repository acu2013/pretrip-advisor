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
    duty: str = ""         # report day of the duty this leg belongs to, e.g. "23DEC"
    report: datetime = None  # UTC report time of that duty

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


# Lines that look like a flight (two letters + number and a city pair) but
# that LEG_RE did not accept: shown as "not understood" on the schedule page.
FLIGHTISH_RE = re.compile(r"[A-Z]{2}\d{1,4}\b.*\b[A-Z]{3}\s*-\s*[A-Z]{3}\b")
LAYOVER_RE = re.compile(r"^\s*LAYOVER\b", re.I)

# Known lines that are not schedule data. Kept visible (grey) on the schedule page.
# "This data imported on 16Dec at 13:58 (GMT -06:00)": when MiCrew exported the feed.
EXPORT_RE = re.compile(
    r"^\s*This\s+data\s+(?:was\s+)?(?:imported|exported)\s+on\s+(?P<when>.+?)\s*$", re.I)
EXPORT_WHEN_RE = re.compile(
    r"^(?P<day>\d{1,2})\s*(?P<mon>[A-Za-z]{3})[A-Za-z]*\.?(?:\s*(?P<year>\d{2}|\d{4})\b)?"
    r"(?:\s*(?:at|@|,)?\s*(?P<h>\d{1,2}):?(?P<m>\d{2}))?"
    r"(?:\s*\(?\s*(?:GMT|UTC|Z)\s*(?P<sign>[+-])\s*(?P<oh>\d{1,2}):?(?P<om>\d{2})?\s*\)?)?", re.I)
# "TOTALS": header of the pay summary.
TOTALS_RE = re.compile(r"^\s*(?:TRIP\s+|PAIRING\s+)?TOTALS?\s*:?\s*$", re.I)
# "21:11TL\t16:49BL\t04:22CR00:00M/U": pay times (TL, BL, CR, M/U, ...), any spacing.
PAY_ITEM = r"\d{1,4}:\d{2}\s*[A-Z][A-Z/]{0,5}"
PAY_RE = re.compile(rf"^\s*(?:{PAY_ITEM}\s*)+$", re.I)


def parse_export_time(when, start=None):
    """Read "16Dec at 13:58 (GMT -06:00)" as a UTC datetime, or None. Without a
    year in the text, the year nearest the event's `start` date is used."""
    m = EXPORT_WHEN_RE.match(when.strip())
    if not m or not m.group("h"):
        return None
    mon = MONTHS.get(m.group("mon").upper())
    y = m.group("year")
    y = (2000 + int(y) if len(y) == 2 else int(y)) if y else (_year_for(mon, start) if start and mon else None)
    if not mon or not y:
        return None
    off = timedelta(0)
    if m.group("sign"):
        off = timedelta(hours=int(m.group("oh")), minutes=int(m.group("om") or 0))
        if m.group("sign") == "-":
            off = -off
    try:
        local = datetime(y, mon, int(m.group("day")), int(m.group("h")), int(m.group("m")),
                         tzinfo=timezone(off))
    except ValueError:
        return None
    return local.astimezone(timezone.utc)


def known_ignorable(line, extra=()):
    """Why a non-leg line is known to be harmless, or None."""
    if EXPORT_RE.match(line):
        return "MiCrew export time"
    if TOTALS_RE.match(line):
        return "pay totals header"
    if PAY_RE.match(line):
        return "pay detail"
    for rx in extra:
        if rx.search(line):
            return "ignore_lines in config.yaml"
    return None


def compile_ignore(patterns):
    """Compile the schedule.ignore_lines regexes from config.yaml (case-insensitive)."""
    return [re.compile(p, re.I) for p in (patterns or [])]


def parse_description(text, trip, start, deadhead_prefixes=("DD", "D"), lines=None, ignore=()):
    """Return the legs in one trip's description. `start` is the event start date.

    If `lines` is a list, one (text, kind, note) tuple is added per line so
    the schedule page can show what the parser did with it. Kinds:
    report, leg, ignored (blank, layover and hotel lines), skipped (a leg the
    parser recognised but could not use) and unknown (not understood).
    `ignore` is a list of compiled regexes for more harmless lines."""
    legs = []
    report = None      # (date, time) of the current duty day's report
    prev_arr = None    # UTC arrival of the previous leg in this duty day
    duty = ""
    report_utc = None  # report time, local at the duty's first departure airport
    in_layover = False

    def note(line, kind, why=""):
        if lines is not None:
            lines.append((line.rstrip(), kind, why))

    for line in text.splitlines():
        if not line.strip():
            note(line, "ignored")
            continue
        m = RPT_RE.match(line)
        if m:
            in_layover = False
            day, mon = int(m.group(2)), MONTHS.get(m.group(3).upper())
            try:
                d = date(_year_for(mon, start), mon, day) if mon else None
            except ValueError:
                d = None
            if d is None:
                report, prev_arr = None, None
                note(line, "unknown", "report date not understood; legs until the next report are skipped")
                continue
            report = (d, _hhmm(m.group(1)))
            duty = f"{day:02d}{m.group(3).upper()}"
            prev_arr = None
            note(line, "report")
            continue
        m = LEG_RE.match(line)
        if not m:
            if LAYOVER_RE.match(line):
                in_layover = True
                note(line, "ignored", "layover")
            elif (why := known_ignorable(line, ignore)):
                note(line, "ignored", why)
            elif FLIGHTISH_RE.search(line.upper()):
                note(line, "unknown", "looks like a flight but the format was not recognised")
            elif in_layover:
                note(line, "ignored", "hotel/layover detail")
            else:
                note(line, "unknown")
            continue
        in_layover = False
        if report is None:
            note(line, "skipped", "no Rpt- line before this leg")
            continue
        org, dst = m.group("org"), m.group("dst")
        try:
            otz, dtz = airports.tz(org), airports.tz(dst)
        except KeyError:
            bad = [a for a in (org, dst) if not _known(a)]
            note(line, "skipped", f"unknown airport {', '.join(bad) or org + '/' + dst}")
            continue
        if prev_arr is None:
            # First leg: departs on the report date, at or after report time.
            day = report[0]
            floor = report_utc = _local(report[0], report[1], org)
        else:
            day = prev_arr.astimezone(otz).date()
            floor = prev_arr
        try:
            dep = _local(day, _hhmm(m.group("dep")), org)
            arr_t = _hhmm(m.group("arr"))
        except ValueError:
            note(line, "skipped", "time not understood")
            continue
        while dep < floor:
            dep += timedelta(days=1)
        arr_day = dep.astimezone(dtz).date()
        arr = _local(arr_day, arr_t, dst)
        while arr <= dep:
            arr += timedelta(days=1)
        prefix = (m.group("prefix") or "").upper()
        legs.append(Leg(
            trip=trip, flight=m.group("flight"), origin=org, dest=dst,
            dep=dep, arr=arr, equipment=m.group("eq") or "", prefix=prefix,
            deadhead=prefix in deadhead_prefixes, raw=line.strip(), duty=duty,
            report=report_utc))
        note(line, "leg")
        prev_arr = arr
    return legs


def _known(iata):
    try:
        airports.tz(iata)
        return True
    except KeyError:
        return False


@dataclass
class Event:
    """One calendar event as read from the feed, for the schedule page."""
    summary: str
    trip: str
    start: object          # datetime (report) or date (all-day event)
    end: object            # datetime (release) or date
    description: str
    legs: list = field(default_factory=list)
    lines: list = field(default_factory=list)   # (text, kind, note)
    exported: object = None  # UTC time MiCrew exported the feed ("This data imported on ...")
    exported_text: str = ""
    modified: object = None  # UTC LAST-MODIFIED, if the feed has it
    stamped: object = None   # UTC DTSTAMP

    @property
    def problems(self):
        return [ln for ln in self.lines if ln[1] in ("unknown", "skipped")]

    @property
    def looks_like_trip(self):
        """Trip events have a pairing number first in the summary."""
        return bool(re.match(r"^\d{3,5}\b", self.summary))

    @property
    def sort_key(self):
        s = self.start
        if not isinstance(s, datetime):
            s = datetime.combine(s, time(), tzinfo=timezone.utc)
        elif s.tzinfo is None:
            s = s.replace(tzinfo=timezone.utc)
        return s


def _utc_field(ev, name):
    """A calendar timestamp field as a UTC datetime, or None if absent or unusable."""
    try:
        v = ev.decoded(name)
    except (KeyError, ValueError):
        return None
    if not isinstance(v, datetime):
        return None
    return v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)


def parse_feed(data, deadhead_prefixes=("DD", "D"), ignore_lines=()):
    """Return (legs sorted by departure, events sorted by start). `ignore_lines`
    are extra regexes (strings) for harmless description lines."""
    ignore = compile_ignore(ignore_lines)
    cal = Calendar.from_ical(data)
    legs, events = [], []
    for ev in cal.walk("VEVENT"):
        desc = str(ev.get("DESCRIPTION", ""))
        start = ev.decoded("DTSTART")
        end = ev.decoded("DTEND") if ev.get("DTEND") else None
        summary = str(ev.get("SUMMARY", ""))
        e = Event(summary=summary, trip=summary.split(" ")[0], start=start, end=end, description=desc,
                  modified=_utc_field(ev, "LAST-MODIFIED"), stamped=_utc_field(ev, "DTSTAMP"))
        if desc:
            sdate = start.date() if isinstance(start, datetime) else start
            e.legs = parse_description(desc, e.trip, sdate, tuple(deadhead_prefixes), e.lines, ignore)
            for ln in desc.splitlines():
                m = EXPORT_RE.match(ln)
                if m:
                    e.exported_text = m.group("when")
                    e.exported = parse_export_time(e.exported_text, sdate)
                    break
            legs += e.legs
            if not e.legs and not e.looks_like_trip and not any(
                    k == "skipped" or (k == "unknown" and why) for _, k, why in e.lines):
                # Vacation, training, days off: their text is not schedule data.
                e.lines = [(t, "ignored", "not a trip") if k == "unknown" else (t, k, why)
                           for t, k, why in e.lines]
        events.append(e)
    legs.sort(key=lambda l: l.dep)
    events.sort(key=lambda e: e.sort_key)
    return legs, events


def parse_ical(data, deadhead_prefixes=("DD", "D")):
    """Return all legs from the feed, sorted by departure. Events without
    legs (vacation, training, days off and so on) are skipped."""
    return parse_feed(data, deadhead_prefixes)[0]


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
