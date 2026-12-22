"""Find the runways and approaches in use in the text of an ATIS.

ATIS wording differs by airport, so this looks for cue words ("ARRIVALS
EXPECT", "LNDG", "DEPG") and gives each runway to the cue before it, or to
the one after it if none came before. Sentences about closures, outages,
hold-short instructions and the like are skipped whole: a missed runway is
better than a wrong one, and the full text is always shown as well. Every
pattern can be replaced under atis: patterns: in config.yaml.
"""
import logging
import re

log = logging.getLogger(__name__)

DEFAULTS = {
    "arrival": r"\b(ARRIVALS?|ARRIVING|ARRS?|ARVLS?|ARVNG|LANDINGS?|LANDG|LNDG|LND|LDG|LNDNG|APPROACH(ES)?|APCHS?|APCHES|APPS?|APRS?|APPRS?|APPCH(S|ES)?)\b",
    "departure": r"\b(DEPARTURES?|DEPARTING|DEPS?|DEPG|DEPTG|DEPTS?|DEPARTS?|DPTG|DPTR|TAKE-?OFFS?|TKOFS?)\b",
    # Runways in a sentence with neither cue count for both if this matches.
    "both": r"\b(IN USE|ACTIVE)\b",
    # A sentence matching this is skipped.
    "exclude": (r"\b(CLSD|CLOSED|CLOSURE|OTS|U/S|OUT OF SERVICE|INOP\w*|UNUSABLE|UNAVBL|NOT AVBL|NOT AVAILABLE|"
                r"UNAVAILABLE|NOT AUTHORIZED|HOLD(ING)? SHORT|H/S|CROSS(ING)?|WIND ?SHEAR|LLWS|MICROBURST|PIREPS?|"
                r"BRAKING|FICON|RWYCC|CONDITION CODES?|RVR|PAPI|VASI|REIL|MALSR|ALSF\S*|BIRDS?|CRANES?|NO CAT)\b"),
    # Name shown: pattern. Checked in this order.
    "approaches": {
        "CAT II/III": r"\bCAT(EGORY)?\s*(II|III|2|3)\b(\s*(/|AND|OR)\s*(III|3)\b)?",
        "ILS": r"\bILS\b",
        "LOC": r"\b(LOC|LOCALIZER)\b",
        "RNAV": r"\b(R-?NAV|RNP|GPS)\b",
        "VISUAL": r"\b(VISUALS?|VSBL|VA|(?<!SFC )(?<!TWR )VIS(?!\s+\d+\s+\d))\b",
        "LDA": r"\bLDA\b",
        "VOR": r"\bVOR\b",
    },
}

_NUM = r"(?:0?[1-9]|[12]\d|3[0-6])"
_SIDE = r"(?:\s?(?:LEFT|RIGHT|CENTER|[LRC]))"
_KEY = r"(?:RUNWAYS?|RWYS?|RYS?)"
_SEP = r"(?:\s*(?:,|/|&)\s*(?:(?:AND|OR)\s+)?|\s+(?:AND|OR)\s+)"
_ONE = rf"{_NUM}(?:{_SIDE}\b|\b(?![./]\d))"
# "RWY 8L, 9R AND 10", "RWYS 28R 22L", "RWY 36L/C/R", "ILS 27L"
_KEYED = rf"{_NUM}(?:{_SIDE}\b|\b)"
_AND_SIDE = rf"{_SEP}(?:LEFT|RIGHT|CENTER|[LRC])\b"
_END = r"(?=\s*(?:,|&|/(?!\d)|$)|\s+(?:DEP|DPT|ARR|LAND|LND|LDG|APCH|APPR|AND|OR|IN USE))"
_MORE = (rf"(?:{_SEP}(?:{_KEY}\s*)?{_ONE}|{_AND_SIDE}|\s+(?:{_KEY}\s*{_ONE}|{_NUM}[LRC]\b|{_NUM}{_END}))*")
_LIST = re.compile(rf"(?:\b{_KEY}(?:\s+IN\s+USE)?[\s,]*{_KEYED}|(?<![\w/.]){_NUM}[LRC]\b){_MORE}")
# A number without a letter or "RWY" counts only right after a cue word or
# an approach type: "VIS 10", "DEP 27".
_BARE = re.compile(rf"{_NUM}{_END}{_MORE}")
_ITEM = re.compile(rf"(?P<n>{_NUM})\s?(?P<s>LEFT|RIGHT|CENTER|[LRC])?\b|(?<=[\s/,&])(?P<only>LEFT|RIGHT|CENTER|[LRC])\b")
_JOIN = re.compile(r"\s*(AND|OR|/|&)\s*")
_HEADER = re.compile(r"\s*(ATIS|INFO)")
_SENTENCE = re.compile(r"\.(?!\d)|;|\n")
# Between an approach type and its runway: "ILS Z RWY 9", "ILS TO RWYS, 13R".
_GAP = re.compile(r"(?:\s+(?:TO|[W-Z]|APCHS?|APPROACH(?:ES)?)\b)*[\s,]*")
# Spacing slips seen in real broadcasts: "RUNWAY 3 4 LEFT", "R Y 14".
_FIXES = [(re.compile(r"\bR Y\b"), "RY"),
          (re.compile(rf"\b({_KEY}) ([0-3]) (\d)\b"), r"\1 \2\3")]


def empty():
    return {"arrivals": [], "departures": [], "approaches": []}


def _compile(patterns):
    """The defaults with the user's changes; a broken pattern keeps its default."""
    user = patterns if isinstance(patterns, dict) else {}

    def rx(value, default, name):
        try:
            return re.compile(str(value))
        except re.error as e:
            log.warning("atis pattern %s is not a valid regular expression (%s), default used", name, e)
            return re.compile(default) if default else None

    out = {k: rx(user.get(k) or DEFAULTS[k], DEFAULTS[k], k)
           for k in ("arrival", "departure", "both", "exclude")}
    apps = dict(DEFAULTS["approaches"])
    if isinstance(user.get("approaches"), dict):
        apps.update(user["approaches"])
    out["approaches"] = {n: c for n, p in apps.items() if p
                         for c in [rx(p, DEFAULTS["approaches"].get(n), n)] if c}
    return out


def _runways(text):
    """["8L", "9R"] from a runway list. A pair of opposite ends ("8L/26R")
    names a strip, not a direction in use, and is left out."""
    out, last, prev_end = [], None, None
    for m in _ITEM.finditer(text):
        if m["only"]:
            if last:
                out.append((re.match(r"\d+", last)[0] + m["only"][0], False))
            continue
        last = str(int(m["n"]))
        slash = prev_end is not None and text[prev_end:m.start()].strip() == "/"
        out.append((last + (m["s"] or "")[:1], slash))
        prev_end = m.end()
    keep = []
    for name, slash in out:
        if slash and keep and abs(int(re.match(r"\d+", name)[0]) - int(re.match(r"\d+", keep[-1])[0])) == 18:
            keep.pop()
            continue
        keep.append(name)
    return keep


def _add(items, value):
    if value not in items:
        items.append(value)


def parse(text, patterns=None):
    """{"arrivals": ["27L"], "departures": ["4R"],
        "approaches": [{"runway": "27L", "types": ["ILS", "VISUAL"]}]}
    Runway names have no leading zero; empty lists mean "not recognized"."""
    p, out, types = _compile(patterns), empty(), {}
    text = re.sub(r"[ \t]+", " ", (text or "").upper())
    for rx, fixed in _FIXES:
        text = rx.sub(fixed, text)
    for part in _SENTENCE.split(text):
        if not p["exclude"].search(part):
            _sentence(part, p, out, types)
    out["approaches"] = [{"runway": r, "types": t} for r, t in types.items()]
    return out


# "RWY 27L, 9R CLSD", but not "TWY K BTN RWY 31R AND E1 CLSD", "LAST 500 FT
# OF RWY 9 CLSD" or "RWY 9R HOLDING PAD CLSD".
_SHUT = re.compile(r"[\s,]*(?:(?:IS|ARE|NOW)\s+)*(?:CLSD|CLOSED)\b")
_NOT_ALL = re.compile(r"\b(TWYS?|TAXIWAYS?|TXWYS?|RAMPS?|APRONS?|BTN|BETWEEN|FIRST|LAST|PART|PORTION|NOT)\b")
_SHUT_WORD = re.compile(r"\b(?:CLSD|CLOSED)\b")


def strip_name(end):
    """The runway with both ends, lowest first: "22R" -> "4L/22R"."""
    n, side = int(re.match(r"\d+", end)[0]), end.lstrip("0123456789")
    other = f"{(n + 17) % 36 + 1}{ {'L': 'R', 'R': 'L'}.get(side, side) }"
    return "/".join(sorted((f"{n}{side}", other), key=lambda e: int(re.match(r"\d+", e)[0])))


def closures(text):
    """Runways the ATIS says are closed: ["4L/22R"], sorted."""
    text = re.sub(r"[ \t]+", " ", (text or "").upper())
    for rx, fixed in _FIXES:
        text = rx.sub(fixed, text)
    out = set()
    for part in _SENTENCE.split(text):
        for m in _LIST.finditer(part):
            if not _SHUT.match(part, m.end()):
                continue
            # What this closure is about starts after the one before it.
            before = max((c.end() for c in _SHUT_WORD.finditer(part, 0, m.start())), default=0)
            if not _NOT_ALL.search(part, before, m.start()):
                out.update(strip_name(str(int(i["n"])) + (i["s"] or "")[:1])
                           for i in _ITEM.finditer(m[0]) if i["n"])
    return sorted(out, key=lambda r: (int(re.match(r"\d+", r)[0]), r))


def _sentence(part, p, out, types):
    cues = [(m.start(), m.end(), "cue", role) for role in ("arrival", "departure")
            for m in p[role].finditer(part)
            if not _HEADER.match(part, m.end())]   # "ATL ARR INFO K", "DEP ATIS"
    kinds = [(m.start(), m.end(), "type", name)
             for name, rx in p["approaches"].items() for m in rx.finditer(part)]
    lists = {m.start(): m for m in _LIST.finditer(part)}
    for _, end, _, _ in cues + kinds:
        m = _BARE.match(part, len(part) - len(part[end:].lstrip()))
        if m and m.start() > end and m.start() not in lists:
            # A list found inside this longer one is part of it.
            lists = {k: v for k, v in lists.items() if not m.start() < k < m.end()}
            lists[m.start()] = m
    if not lists:
        return
    marks = [(m.start(), m.end(), "rwy", _runways(m[0])) for m in lists.values()] + cues + kinds
    # "ILS RWY 28R" is an arrival even without a cue word, or after
    # "DEPG RWY 1L"; "RNAV DEPARTURES" or "RNAV OFF THE GROUND" isn't.
    marks += [(start, end, "cue", "arrival") for start, end, _, _ in kinds
              if _GAP.match(part, end).end() in lists]
    marks.sort(key=lambda m: (m[0], m[1]))

    roles, cue_end = set(), None
    waiting, pending, bare = [], [], []
    # waiting: runways before any cue. pending: approach types not used yet.
    # bare: runways just named without a type ("RWY 28R ILS APCH").
    found = []
    for start, end, what, value in marks:
        if what == "cue":
            joined = cue_end is not None and _JOIN.fullmatch(part[cue_end:start])
            roles = roles | {value} if joined else {value}
            cue_end = end
            if waiting:
                found += [(r, set(roles)) for r in waiting]
                waiting = []
        elif what == "type":
            if bare:
                for r in bare:
                    _add(types.setdefault(r, []), value)
            else:
                _add(pending, value)
        else:
            if roles:
                found += [(r, set(roles)) for r in value]
            else:
                waiting += value
            bare = []
            if pending and (not roles or "arrival" in roles):
                for r in value:
                    for t in pending:
                        _add(types.setdefault(r, []), t)
            elif not roles or "arrival" in roles:
                bare = list(value)
            pending = []
    if waiting and p["both"].search(part):
        found += [(r, {"arrival", "departure"}) for r in waiting]
    for r, who in found:
        if "arrival" in who:
            _add(out["arrivals"], r)
        if "departure" in who:
            _add(out["departures"], r)
    for r in [r for r in types if r not in out["arrivals"]]:
        del types[r]
