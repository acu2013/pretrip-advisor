"""The alert message (ntfy / Telegram): a short title, then one line per
item in the order set by alerts.message.lines in config.yaml.

Default order (Andy's layout):
  flight                  flight, city pair, dep/arr local and Zulu
  takeoff_alternate       Takeoff Alternate Required: Y/N
  destination_alternate   Destination Alternate Required: Y/N
  departure_atc           Takeoff ATC delays
  destination_atc         Destination ATC delays
  departure_notams_yn     Significant departure NOTAMs: Y/N
  destination_notams_yn   Significant destination NOTAMs: Y/N
  destination_weather     METAR + TAF groups in the ETA window + D-ATIS
  destination_notams      flagged NOTAMs, one line each
  departure_weather       METAR + TAF groups in the departure window + D-ATIS
  departure_notams        flagged NOTAMs, one line each
A "blank" entry in the list adds an empty line there (repeats and a
blank at the top or bottom are dropped).

Markdown (alerts.message.markdown, ntfy only): the TAF window line is
labelled with a bold italic "TAF:" instead of "TAF (ETA window):" /
"TAF (dep window):", and the message is sent with ntfy's Markdown header.
Everything else is escaped so NOTAM/METAR text shows as typed, each line
ends in a hard break and empty lines hold a no-break space (ntfy's web app
would otherwise run the lines together and drop the empty ones).
Problems (weather/NOTAMs/ATC unavailable) and the footer always follow,
after an empty line when the layout uses blanks.

That is the full message, body(). With alerts.compact (default, ntfy only)
the alert is the shorter compact() instead, and the full one comes when the
Show all button is tapped (show_all.py).
"""
import logging
import re
from datetime import datetime, timezone

from . import airports, datis, notams, show_all, significant, takeoff, weather, winds

log = logging.getLogger(__name__)

BLANK = "blank"
DEFAULT_LINES = [
    "flight", BLANK,
    "takeoff_alternate", "destination_alternate", BLANK,
    "departure_atc", "destination_atc", BLANK,
    "departure_notams_yn", "destination_notams_yn", BLANK,
    "destination_weather", BLANK,
    "destination_notams", BLANK,
    "departure_weather", BLANK,
    "departure_notams",
]
DEFAULTS = {
    "lines": DEFAULT_LINES,
    "max_notams_per_airport": 6,   # flagged NOTAMs listed per airport, rest "+N more"
    "notam_chars": 140,            # each NOTAM is cut to this many characters
    "atc_chars": 120,              # each ATC delay entry is cut to this
    "max_bytes": 3900,             # ntfy limit is 4096; NOTAMs are trimmed to fit
    "footer": "Planning aid only. Verify with official sources.",
    # ntfy priority (min, low, default, high, max) by headline status.
    "priority": {"alternate_required": "high", "flagged": "default", "clear": "default"},
    # Optional ntfy tags by headline status, e.g. {alternate_required: "rotating_light"}
    # (tag names that are emoji shortcodes show as emoji). Empty = no tags.
    "tags": {},
    # Send as Markdown (ntfy only): the TAF window label shows as bold
    # italic "TAF:". Rendered by ntfy's Android and web apps; the iPhone
    # app shows the raw asterisks, so turn this off there.
    "markdown": True,
    # For the compact message (alerts.compact). Closures are always listed.
    "compact_max_notams_per_airport": 4,
    "compact_notam_chars": 100,
}
CLOSED_MARK = "\u26d4 CLOSED "


def settings(cfg):
    m = dict(DEFAULTS)
    m.update(((cfg or {}).get("message")) or {})
    for k in ("priority", "tags"):
        m[k] = dict(DEFAULTS[k], **(((cfg or {}).get("message") or {}).get(k) or {}))
    return m


# Characters Markdown could act on anywhere in a line, and at its start
# (headings, lists, quotes); escaped so text shows as typed.
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>&~|])")
_MD_LINE_START = re.compile(r"^(\s*)([#+=-]|\d+(?=[.)]))")
# Placeholder for the bold italic label, swapped in after escaping.
WINDOW_LABEL = "\x00TAF\x00"


def use_markdown(cfg):
    """Markdown only for ntfy (Telegram gets plain text)."""
    return bool(settings(cfg).get("markdown")) and (cfg or {}).get("channel") == "ntfy"


def _md(text):
    """Plain text to Markdown that shows the same lines."""
    out = []
    for ln in text.split("\n"):
        if not ln.strip():
            out.append("\u00a0")   # an empty line that survives Markdown
            continue
        ln = _MD_SPECIAL.sub(r"\\\1", ln)
        ln = _MD_LINE_START.sub(lambda g: g[1] + g[2] + "\\" if g[2][0].isdigit()
                                else g[1] + "\\" + g[2], ln)
        ln = ln.replace(WINDOW_LABEL, "***TAF:***")
        out.append(ln)
    return "  \n".join(out)   # two trailing spaces: a hard line break


def _plain(text):
    return text.replace(WINDOW_LABEL, "")


def _cut(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:max(1, n - 3)].rstrip() + "..."


def _reason(text):
    """A TAF reason without its trailing '(alternate required)' etc."""
    return re.sub(r" \((alternate required|near minimums)\)$", "", text or "")


def _alert_notams(items):
    return [n for n in items or [] if n.get("severity", "alert") == "alert"]


# ----- one function per line ------------------------------------------------

def _flight(rep, m):
    leg = rep["leg"]
    return [f"{leg.flight} {leg.origin}-{leg.dest}  "
            f"Dep {leg.dep_local():%H:%M}L/{leg.dep:%H%M}Z  "
            f"Arr {leg.arr_local():%H:%M}L/{leg.arr:%H%M}Z"]


def _takeoff_yn(rep, m):
    t = rep.get("takeoff")
    if not t:
        return ["Takeoff Alternate Required: not checked"]
    st = t["status"]
    if st == takeoff.REQUIRED:
        why = _reason((t["reasons"] or [""])[0])
        return ["Takeoff Alternate Required: Y" + (f" ({_cut(why, 90)})" if why else "")]
    if st == takeoff.NEAR:
        return ["Takeoff Alternate Required: N (near minimums)"]
    if st == takeoff.UNKNOWN:
        return ["Takeoff Alternate Required: ? (no forecast)"]
    return ["Takeoff Alternate Required: N"]


def _dest_yn(rep, m):
    wx = rep.get("wx")
    if not wx:
        return ["Destination Alternate Required: ? (weather unavailable)"]
    st, src = wx["status"], wx.get("source", "")
    note = " (current METAR)" if "METAR" in src else ""
    if st == weather.ALT:
        rs = (rep.get("weather") or {}).get("reasons") or [""]
        # The reason that made it "required" (a TAF group, thunderstorms or
        # the Canadian rule), else the first one.
        why = _reason(next((r for r in rs if r.endswith("alternate required)")
                            or r == "Canadian rule: alternate required"), rs[0]))
        if "METAR" in src:
            why = ", ".join((rep.get("metar_check") or {}).get("reasons") or [])
        return ["Destination Alternate Required: Y" + (f" ({_cut(why, 90)})" if why else note)]
    if st == weather.EXEMPT:
        return [f"Destination Alternate Required: N ({src})"]
    if st == weather.NEAR:
        return ["Destination Alternate Required: N (near minimums" + (", current METAR" if note else "") + ")"]
    if st == weather.UNKNOWN:
        return ["Destination Alternate Required: ? (no forecast for ETA yet)"]
    return ["Destination Alternate Required: N"]


def _atc(label, apt):
    def f(rep, m):
        if rep.get("atc_error"):
            return [f"{label} ATC Delays: unavailable"]
        if apt(rep) not in (rep.get("atc") or {}):
            return [f"{label} ATC Delays: not checked"]
        evs = rep["atc"][apt(rep)]
        if not evs:
            return [f"{label} ATC Delays: none"]
        return [f"{label} ATC Delays: " + "; ".join(
            _cut(f"{e['type']} {e['details']}", m["atc_chars"]) for e in evs)]
    return f


def _origin_state(rep):
    """(status, flagged+info list, hidden) for the departure airport."""
    o = rep.get("origin")
    if not o:
        return "off", None, {}
    return o["status"], o.get("notams"), o.get("hidden") or {}


def _dest_state(rep):
    st = rep.get("notam_status")
    if st is None:  # report built without a NOTAM check
        st = "ok" if rep.get("notams") is not None else "off"
    if st == "ok" and rep.get("notams") is None:
        st = "off"
    return st, rep.get("notams"), rep.get("notams_hidden") or {}


def _yn(label, state):
    def f(rep, m):
        st, items, _ = state(rep)
        if st == "pending":
            return [f"Significant {label} NOTAMs: ? (not pulled yet, rate limit)"]
        if st == "unavailable":
            return [f"Significant {label} NOTAMs: ? (UNAVAILABLE)"]
        if st != "ok":
            return [f"Significant {label} NOTAMs: not checked"]
        n = len(_alert_notams(items))
        return [f"Significant {label} NOTAMs: " + (f"Y ({n})" if n else "N")]
    return f


def _taf_window(raw, periods):
    """Raw TAF groups that overlap the window, joined with ' / '."""
    segs = weather.taf_segments(raw, periods) or []
    return " / ".join(s["text"] for s in segs if s["period"] and s["period"].get("in_window"))


def _label(m, which):
    """'TAF (ETA window):' in plain text; a placeholder that becomes bold
    italic 'TAF:' in Markdown."""
    return WINDOW_LABEL if m.get("_md") else f"TAF ({which} window):"


def _atis_line(rep, m, where):
    """" ATIS B 1656Z, Current at 1710Z (supplemental):" and the full text, or
    when a single message would get too long (m["_short_atis"]) only the
    runways: "...: landing 27L (ILS), 32" / "...: departing 4R". The
    status has its time because a locked alert goes out some minutes later. Nothing without D-ATIS."""
    a = (rep.get("atis") or {}).get(where)
    if not a or a["status"] != "ok" or not rep.get("atis_in_alert", True):
        return []
    head = " ".join(x for x in ("ATIS", a["letter"], a["time"]) if x)
    if a["freshness"]:
        head += (f", {a['freshness'] if a['freshness'] != datis.EXPIRED else 'EXPIRED'} at "
                 f"{datetime.fromtimestamp(a['checked'], timezone.utc):%H%MZ}")
    head += " (supplemental)"
    if a.get("text") and not m.get("_short_atis"):
        return [f" {head}:", f" {a['text']}"]
    rw = a["runways"]
    if where == "departure":
        verb, items = "departing", rw["departures"]
    else:
        types = {x["runway"]: "/".join(x["types"]) for x in rw["approaches"]}
        verb = "landing"
        items = [f"{r} ({types[r]})" if types.get(r) else r for r in rw["arrivals"]]
    return [f" {head}: " + (_cut(f"{verb} {', '.join(items)}", 120) if items
                            else f"{verb} runway not recognized, see page")]


def _dest_wx(rep, m):
    leg = rep["leg"]
    out = [f"{leg.dest} Weather:"]
    w = rep.get("weather")
    if rep.get("metar"):
        out.append(f" {rep['metar']}")
    if not w:
        out.append(" TAF: unavailable")
    elif w.get("beyond_taf") or not rep.get("taf_raw"):
        out.append(f" TAF: {_cut((w.get('reasons') or ['none'])[0], 110)}")
    else:
        groups = _taf_window(rep["taf_raw"], w.get("periods"))
        if groups:
            out.append(f" {_label(m, 'ETA')} {groups}")
        else:  # couldn't split the TAF: say why it matters instead
            out += [f" TAF: {_cut(r, 120)}" for r in w.get("reasons") or []] or [" TAF: OK in ETA window"]
        if any(t.startswith("TAF remarks") for t in w.get("ts") or []):
            out.append(" TS in TAF remarks")
    if rep.get("wx_note"):
        out.append(f" {rep['wx_note']}")
    return out + _atis_line(rep, m, "destination")


def _dep_wx(rep, m):
    leg = rep["leg"]
    t = rep.get("takeoff")
    if not t:
        return [f"{leg.origin} Weather: not checked (takeoff alternate check off)"] + _atis_line(rep, m, "departure")
    out = [f"{leg.origin} Weather:"]
    if t.get("metar"):
        out.append(f" {t['metar']}")
    groups = _taf_window(t.get("taf_raw"), t.get("taf_periods"))
    if groups:
        out.append(f" {_label(m, 'dep')} {groups}")
    elif not t.get("taf_raw"):
        out.append(" TAF: none")
    return out + _atis_line(rep, m, "departure")


def _notam_line(n, m):
    mark = CLOSED_MARK if n.get("closure") else ""
    cats = ", ".join(c.replace("_", " ") for c in n["categories"])
    return f" {mark}[{cats}] {_cut(n['text'], m['notam_chars'])}"


class NotamSection:
    """Flagged NOTAM one-liners for one airport; `keep` can be lowered to
    make the message fit, the rest become '+N more, see page'."""

    def __init__(self, label, state, rep, m, pulled=None):
        self.label, self.m = label, m
        self.st, items, hidden = state
        self.flagged = _alert_notams(items)
        self.info = len(items or []) - len(self.flagged)
        self.hidden = len(hidden)
        self.pulled = pulled
        self.keep = min(len(self.flagged), int(m["max_notams_per_airport"]))

    def lines(self):
        if self.st == "pending":
            return [f"{self.label} NOTAMs: NOT PULLED YET (rate limit), see page"]
        if self.st == "unavailable":
            return [f"{self.label} NOTAMs: UNAVAILABLE"]
        if self.st != "ok":
            return [f"{self.label} NOTAMs: not checked"]
        head = f"{self.label} NOTAMs" + (f" (pulled {self.pulled})" if self.pulled else "") + ":"
        out = [head + ("" if self.flagged else " none flagged")]
        for n in self.flagged[:self.keep]:  # already in priority order
            out.append(_notam_line(n, self.m))
        more = len(self.flagged) - self.keep
        extra = []
        if more:
            extra.append(f"+{more} more")
        if self.info:
            extra.append(f"+{self.info} info")
        if self.hidden:
            extra.append(f"{self.hidden} for closed rwy/airport not listed")
        if extra:
            out.append(f" ({', '.join(extra)}, see page)")
        return out


def _pulled(icao):
    when = notams.fetched_at(icao) if notams.provider() == "nms" else None
    return f"{datetime.fromtimestamp(when, timezone.utc):%H%MZ}" if when else None


LINES = {
    "flight": _flight,
    "takeoff_alternate": _takeoff_yn,
    "destination_alternate": _dest_yn,
    "departure_atc": _atc("Takeoff", lambda r: r["leg"].origin),
    "destination_atc": _atc("Destination", lambda r: r["leg"].dest),
    "departure_notams_yn": _yn("Departure", _origin_state),
    "destination_notams_yn": _yn("Destination", _dest_state),
    "destination_weather": _dest_wx,
    "departure_weather": _dep_wx,
}


def text(plain, cfg=None):
    """A short plain-text message in the format the channel needs."""
    return _md(plain) if use_markdown(cfg) else plain


def prepend(body_text, line, markdown):
    """Put a line and an empty line above a finished body()."""
    return (_md(line + "\n") + "  \n" if markdown else line + "\n\n") + body_text


def body(rep, cfg=None, lead=()):
    """The alert text, trimmed to fit one message. cfg is the `alerts` section
    of config.yaml. `lead` lines go on top, above an empty line."""
    m = settings(cfg)
    m["_md"] = use_markdown(cfg)
    limit = int(m["max_bytes"])
    for m["_short_atis"] in (False, True):   # shorten the ATIS before dropping NOTAMs
        render, sections = _layout(rep, m, lead)
        text = _finish(render(), m)
        if len(text.encode("utf-8")) <= limit:
            return text
    # Too long: drop NOTAMs from the end of the longest list until it fits.
    while len(text.encode("utf-8")) > limit:
        s = max(sections, key=lambda s: s.keep, default=None)
        if not s or s.keep == 0:
            break
        s.keep -= 1
        text = _finish(render(), m)
    if len(text.encode("utf-8")) > limit:  # still too long: cut at a line
        text = _truncate(text, limit, m["_md"])
    return text


def _finish(text, m):
    return _md(text) if m["_md"] else _plain(text)


def bodies(rep, cfg=None, lead=()):
    """Like body(), but as many messages as it takes instead of trimming."""
    m = settings(cfg)
    m["_md"] = use_markdown(cfg)
    limit = int(m["max_bytes"])
    out, cur = [], ""

    def fits(text):
        return len(_finish(text, m).encode("utf-8")) <= limit
    # Break between groups if possible, else between lines, else words.
    todo = [("\n\n", g) for g in _layout(rep, m, lead)[0]().split("\n\n")]
    while todo:
        sep, piece = todo.pop(0)
        joined = cur + sep + piece if cur else piece
        if fits(joined):
            cur = joined
        elif not fits(piece) and ("\n" in piece or " " in piece.strip()):
            by = "\n" if "\n" in piece else " "
            first, *rest = piece.split(by)
            todo = [(sep, first)] + [(by, x) for x in rest] + todo
        else:
            if cur:
                out.append(cur)
            cur = piece
    return [_finish(t, m) for t in [*out, cur] if t.strip()]


def _layout(rep, m, lead):
    """(render, NOTAM sections) for the full message: render() gives its text
    with the NOTAMs the sections keep at that moment."""
    leg = rep["leg"]
    parts = [[*lead, ""]] if lead else []   # each: list of lines, or a NotamSection
    for name in m["lines"] or DEFAULT_LINES:
        if name == "destination_notams":
            st = _dest_state(rep)
            parts.append(NotamSection(leg.dest, st, rep, m,
                                      _pulled(airports.icao(leg.dest)) if st[0] == "ok" else None))
        elif name == "departure_notams":
            st = _origin_state(rep)
            parts.append(NotamSection(leg.origin, st, rep, m))
        elif name in LINES:
            parts.append(LINES[name](rep, m))
        elif str(name).lower() in (BLANK, "", "-"):
            parts.append([""])
    tail = [f"! {_cut(e, 200)}" for e in rep.get("errors") or []]
    if m.get("footer"):
        tail.append(m["footer"])
    spaced = any(p == [""] for p in parts)

    def render():
        lines = []
        for p in parts:
            for ln in p.lines() if isinstance(p, NotamSection) else p:
                # No blank at the top and never two in a row.
                if ln == "" and (not lines or lines[-1] == ""):
                    continue
                lines.append(ln)
        while lines and lines[-1] == "":
            lines.pop()
        if tail and spaced and lines:
            lines.append("")
        return "\n".join(lines + tail)

    return render, [p for p in parts if isinstance(p, NotamSection)]


# ----- compact message ------------------------------------------------------

def is_compact(cfg):
    """Only for ntfy: Telegram has no Show all button to get the rest."""
    c = cfg or {}
    return c.get("compact") is not False and c.get("channel") == "ntfy"


def message(rep, cfg=None, lead=()):
    """The alert text, compact or full."""
    if is_compact(cfg):
        try:
            return compact(rep, cfg, lead)
        except Exception as e:  # better the long message than none
            log.exception("compact message failed, full one used: %s", type(e).__name__)
    return body(rep, cfg, lead)


def full(rep, cfg, now):
    """What Show all sends for this check: one message, or more if it's long."""
    return {"title": title(rep), "bodies": bodies(rep, cfg, lead=[f"Full details, checked {now:%H%M}Z"]),
            "markdown": is_markdown(cfg)}


def _significant(rep, m):
    """What needs a look apart from the alternates: a list of lines for the
    departure airport and one for the destination, ATC delays first."""
    leg = rep["leg"]
    where = "in Show all" if show_all.enabled() else "see page"
    short = dict(m, notam_chars=m["compact_notam_chars"])
    sig = significant.signature(rep) if rep.get("atis_in_alert", True) else {"atis": {}}

    def airport(apt, state, notes):
        out = [f"{apt} ATC: {_cut(e['type'] + ' ' + e['details'], m['atc_chars'])}"
               for e in (rep.get("atc") or {}).get(apt) or []] + notes
        st, items, _ = state
        if st == "pending":
            out.append(f"{apt} NOTAMs: NOT PULLED YET (rate limit)")
        elif st == "unavailable":
            out.append(f"{apt} NOTAMs: UNAVAILABLE")
        elif st != "ok":
            out.append(f"{apt} NOTAMs: not checked")
        flagged = _alert_notams(items)
        keep = max(int(m["compact_max_notams_per_airport"]), sum(bool(n.get("closure")) for n in flagged))
        flagged.sort(key=lambda n: not n.get("closure"))   # else in priority order
        out += [f"{apt}{_notam_line(n, short)}" for n in flagged[:keep]]
        if len(flagged) > keep:
            out.append(f"{apt} +{len(flagged) - keep} more NOTAMs, {where}")
        a = sig["atis"].get(apt)
        shut = [r for r in a["closed"] if r not in sig["closed"][apt]] if a else []
        if shut:
            out.append(f"{apt} ATIS: RWY {', '.join(shut)} closed")
        return out

    t = rep.get("takeoff") or {}
    storms = weather.thunderstorms(
        f"{t.get('metar') or ''} {_taf_window(t.get('taf_raw'), t.get('taf_periods'))}", {})
    return (airport(leg.origin, _origin_state(rep), [
                f"{leg.origin}: thunderstorms around departure ({' '.join(dict.fromkeys(storms))})"] if storms else []),
            airport(leg.dest, _dest_state(rep), [f"{leg.dest}: {rep['wx_note']}"] if rep.get("wx_note") else []))


def _conditions(wx, true=False):
    w = wx["wind"]
    return " " + ", ".join([
        "Wind " + (winds.wind_text(w) + (" true" if true and w["kt"] else "") if w else "?"),
        wx["altimeter"] or "altimeter ?", wx["temp"] or "temp ?"])


def _compact_atis(rep, where):
    """Letter, runways, wind with components, altimeter, temperature. The
    METAR's values where there is no D-ATIS."""
    leg, dep = rep["leg"], where == "departure"
    apt = leg.origin if dep else leg.dest
    a = (rep.get("atis") or {}).get(where)
    if not a or a["status"] != "ok":
        metar = (rep.get("takeoff") or {}).get("metar") if dep else rep.get("metar")
        if not metar:
            return [f"{apt}: no ATIS or METAR"]
        at = re.search(r"\b\d{2}(\d{4}Z)\b", metar)
        return [f"{apt} METAR{' ' + at[1] if at else ''} (no ATIS)", _conditions(winds.parse(metar), true=True)]
    head = " ".join(x for x in (apt, "ATIS", a["letter"], a["time"]) if x)
    if a["freshness"] and a["freshness"] != datis.CURRENT:
        word = "EXPIRED" if a["freshness"] == datis.EXPIRED else a["freshness"]
        head += f", {word} at {datetime.fromtimestamp(a['checked'], timezone.utc):%H%MZ}"
    rw = a["runways"]
    types = {} if dep else {x["runway"]: "/".join(x["types"]) for x in rw["approaches"]}
    names = [f"{r} ({types[r]})" if types.get(r) else r for r in rw["departures" if dep else "arrivals"]]
    verb = "Departing" if dep else "Landing"
    out = [head, f" {verb} {', '.join(names)}" if names else f" {verb} runway not recognized",
           _conditions(a["wx"])]
    return out + [f" RWY {', '.join(rs)}: {text}" for rs, text in a.get("components") or []]


def compact(rep, cfg=None, lead=()):
    """The short alert: flight, alternates, ATIS, what is significant."""
    m = settings(cfg)
    m["_md"] = use_markdown(cfg)
    problems = [f"! {_cut(e, 200)}" for e in rep.get("errors") or []]
    groups = [list(lead), _flight(rep, m), _takeoff_yn(rep, m) + _dest_yn(rep, m)]
    if rep.get("atis_in_alert", True):
        groups += [_compact_atis(rep, "departure"), _compact_atis(rep, "destination")]
    found = [[f" {x}" for x in lines] for lines in _significant(rep, m) if lines]
    if found:
        found[0].insert(0, "Significant:")   # an empty line between the airports
    groups += found or ([] if problems else [["Nothing significant."]])
    groups.append(problems)
    if m.get("footer"):
        groups.append([m["footer"]])
    text = "\n\n".join("\n".join(g) for g in groups if g)
    text = _md(text) if m["_md"] else _plain(text)
    if len(text.encode("utf-8")) > int(m["max_bytes"]):
        text = _truncate(text, int(m["max_bytes"]), m["_md"])
    return text


def _truncate(text, limit, markdown):
    cut = text.encode("utf-8")[:limit - 30].decode("utf-8", "ignore")
    end = "  \n\\(truncated, see page\\)" if markdown else "\n(truncated, see page)"
    return cut.rsplit("\n", 1)[0] + end


def _changed(c, rep, m):
    """The lines for one change from significant.diff()."""
    leg, apt, kind = rep["leg"], c["apt"], c["kind"]
    if kind == "new_taf":
        if apt == leg.dest:
            raw, periods, which = rep["taf_raw"], (rep.get("weather") or {}).get("periods"), "ETA"
        else:
            raw, periods, which = rep["takeoff"]["taf_raw"], rep["takeoff"].get("taf_periods"), "dep"
        groups = _taf_window(raw, periods)
        return [f"New TAF {apt}:", f" {_label(m, which)} {groups}" if groups else f" {_cut(raw, 300)}"]
    if kind in ("takeoff_alternate", "destination_alternate"):
        line = (_takeoff_yn if kind == "takeoff_alternate" else _dest_yn)(rep, m)[0]
        return [f"{line}, was {c['was']}"]
    if kind == "new_flagged_notam":
        items = (rep.get("origin") or {}).get("notams") if apt == leg.origin else rep.get("notams")
        keep = int(m["max_notams_per_airport"])
        out = [f"New flagged NOTAMs {apt}:"]
        new = [n for n in _alert_notams(items) if significant.notam_key(n) in c["new"]]
        out += [_notam_line(n, m) for n in new[:keep]]
        return out + ([f" (+{len(new) - keep} more, see page)"] if len(new) > keep else [])
    if kind in ("new_atc_delay", "longer_atc_delay"):
        word = "New" if kind == "new_atc_delay" else "Longer"
        return [f"{word} ATC {apt}: " + "; ".join(_cut(f"{t} {d}", m["atc_chars"]) for t, d in c["new"])]
    if kind.startswith("atis"):
        a = rep["atis"]["destination" if apt == leg.dest else "departure"]
        return [f"{c['label']} ({' '.join(x for x in ('ATIS', a['letter'], a['time']) if x)}, supplemental)"]
    if kind == "new_metar":
        return [f"New METAR {apt}:", f" {rep['metar'] if apt == leg.dest else rep['takeoff']['metar']}"]
    return [c["label"][0].upper() + c["label"][1:]]


def update(rep, changes, cfg, now):
    """(title, text, priority, tags) of the short message about significant
    changes found between the alert and departure."""
    m = settings(cfg)
    m["_md"] = use_markdown(cfg)
    leg = rep["leg"]
    lines = [f"Changed since the last message (checked {now:%H%M}Z, "
             f"{(leg.dep - now).total_seconds() / 60:.0f} min before departure):"]
    for c in changes:
        lines += ["", *_changed(c, rep, m)]
    tail = [f"! {_cut(e, 200)}" for e in rep.get("errors") or []]
    if m.get("footer"):
        tail.append(m["footer"])
    text = "\n".join(lines + ([""] + tail if tail else []))
    text = _md(text) if m["_md"] else _plain(text)
    if len(text.encode("utf-8")) > int(m["max_bytes"]):
        text = _truncate(text, int(m["max_bytes"]), m["_md"])
    st = "alternate_required" if any(c.get("now") == "Y" for c in changes) else "flagged"
    what = "update, " + ", ".join(dict.fromkeys(c["short"] for c in changes))
    return short_title(leg, what), text, m["priority"].get(st) or None, m["tags"].get(st) or None


def status(rep):
    """alternate_required, flagged or clear: drives ntfy priority/tags."""
    if (rep.get("wx") or {}).get("status") == weather.ALT or \
            (rep.get("takeoff") or {}).get("status") == takeoff.REQUIRED:
        return "alternate_required"
    return "flagged" if rep.get("flags") or rep.get("errors") else "clear"


def short_title(leg, what):
    prefix = "TEST " if getattr(leg, "test_id", None) is not None else ""
    return f"{prefix}{leg.flight} {leg.origin}-{leg.dest}: {what}"


def title(rep):
    """Short headline: flight, city pair, and only what needs a look."""
    leg = rep["leg"]
    bits = []
    t, wx = rep.get("takeoff") or {}, rep.get("wx") or {}
    if t.get("status") == takeoff.REQUIRED:
        bits.append("T/O ALT REQ")
    elif t.get("status") == takeoff.NEAR:
        bits.append("T/O near mins")
    if wx.get("status") == weather.ALT:
        bits.append("DEST ALT REQ")
    elif wx.get("status") == weather.NEAR:
        bits.append("DEST near mins")
    if _alert_notams((rep.get("origin") or {}).get("notams")):
        bits.append(f"NOTAMs {leg.origin}")
    if _alert_notams(rep.get("notams")):
        bits.append(f"NOTAMs {leg.dest}")
    for apt, evs in (rep.get("atc") or {}).items():
        if evs:
            bits.append(f"ATC {apt}")
    if rep.get("errors"):
        bits.append("check page")
    return short_title(leg, ", ".join(bits) or "no flags")


def ntfy_extras(rep, cfg=None):
    """(priority, tags) for the ntfy headers; None to leave out."""
    m = settings(cfg)
    st = status(rep)
    return m["priority"].get(st) or None, m["tags"].get(st) or None


def is_markdown(cfg=None):
    """Whether body() wrote Markdown, so the ntfy Markdown header goes along."""
    return use_markdown(cfg)
