"""Web status page plus a background loop that refreshes the schedule and
sends alerts. Run with: python -m pretrip.app"""
import logging
import math
import traceback
from urllib.parse import urlencode
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Flask, redirect, render_template_string, request
from markupsafe import Markup

from . import airports, alert_format, alerts, approaches, checks, config, datis, http, notams, prefetch, schedule, testflights
from . import freshness, notam_store, show_all, tracker, version

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pretrip")

CHECK_HOURS = 36  # legs departing sooner than this get checked on the page

state = {"legs": [], "events": [], "refreshed": None, "error": None, "error_at": None,
         "fetch_error": None, "fetch_failed_at": None,  # set while the latest schedule fetch has failed
         "gone": []}  # near legs that dropped out of the feed
skips_logged = set()  # legs whose skipped alert is in the log already
lock = threading.Lock()
track = None  # tracker.Tracker once the background loop runs
app = Flask(__name__)


def cfg():
    c = config.load()
    http.CACHE_SECONDS = int(c.get("cache_minutes", 10)) * 60
    notams.configure(c.get("notams"))
    datis.purge()  # runs every minute: nothing is kept past 24 hours
    return c


def refresh_schedule(c):
    """Read the feed. On failure the last good schedule and its time are kept."""
    try:
        _refresh_schedule(c)
    except Exception as e:
        with lock:
            state.update(fetch_error=str(e)[:300], fetch_failed_at=datetime.now(timezone.utc))
        raise


def _refresh_schedule(c):
    url = os.environ.get("FEED_URL")
    if not url:
        raise RuntimeError("FEED_URL not set (.env file, or the Unraid container settings)")
    legs, events = schedule.parse_feed(schedule.fetch(url), c["schedule"]["deadhead_prefixes"],
                                       c["schedule"].get("ignore_lines") or [])
    now = datetime.now(timezone.utc)
    with lock:
        gone = feed_changes(state["legs"], legs, state["gone"], now) if state["refreshed"] else []
        state.update(legs=legs, events=events, refreshed=now, error=None, error_at=None,
                     fetch_error=None, fetch_failed_at=None, gone=gone)
    problems = sum(len(e.problems) for e in events)
    log.info("schedule refreshed: %d events, %d legs, %d lines not understood",
             len(events), len(legs), problems)


def feed_changes(old, new, gone, now):
    """Log what a refresh changed about the legs of the next CHECK_HOURS.
    Returns the legs that are missing now, `gone` being the earlier ones."""
    def near(leg):
        return timedelta(0) < leg.dep - now < timedelta(hours=CHECK_HOURS)

    def name(leg):
        return f"{leg.flight} {leg.origin}-{leg.dest} {leg.dep:%d%b %H%MZ}"

    def split(before, after):
        """Pairs of the same flight (nearest departures first), and the rest of each."""
        pairs = sorted(((abs(a.dep - b.dep), i, j) for i, b in enumerate(before) for j, a in enumerate(after)
                        if (a.flight, a.origin, a.dest) == (b.flight, b.origin, b.dest)
                        and abs(a.dep - b.dep) <= tracker.MATCH_WITHIN))
        used_b, used_a, same = set(), set(), []
        for _, i, j in pairs:
            if i not in used_b and j not in used_a:
                used_b.add(i)
                used_a.add(j)
                same.append((before[i], after[j]))
        return (same, [b for i, b in enumerate(before) if i not in used_b],
                [a for j, a in enumerate(after) if j not in used_a])

    same, lost, added = split(old, new)
    back, still, added = split(gone, added)
    for b, a in same:
        if a.dep != b.dep and (near(a) or near(b)):
            log.info("feed: %s now departs %s", name(b), f"{a.dep:%H%MZ}")
    for b, a in back:
        log.info("feed: %s is back", name(a))
    for a in filter(near, added):
        log.info("feed: %s is new", name(a))
    lost = [b for b in lost if near(b)]
    for b in lost:
        log.warning("feed: %s is gone from the schedule, no alert unless it comes back", name(b))
    return [b for b in still if near(b)] + lost


def set_error(msg):
    with lock:
        state.update(error=str(msg)[:300], error_at=datetime.now(timezone.utc))


def upcoming(c, now=None):
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(days=c["schedule"]["days_ahead"])
    with lock:
        legs = list(state["legs"])
    try:
        legs += testflights.legs()
    except Exception as e:
        log.warning("test flights unreadable: %s", e)
    legs.sort(key=lambda l: l.dep)
    return [l for l in legs if l.arr > now and l.dep < horizon]


def utcnow():
    return datetime.now(timezone.utc)


def refresh_due(c, legs, now):
    """Whether to read the feed again: every refresh_minutes, and more often
    while a departure is near, when the airline tends to change times."""
    if state["refreshed"] is None:
        return True
    s = c["schedule"]
    every = float(s["refresh_minutes"])
    ahead = tracker.settings(c["alerts"])["snapshot"] + timedelta(minutes=30)
    # A leg that dropped out of the feed may be back with the next read.
    if any(timedelta(minutes=-60) < leg.dep - now < ahead for leg in [*legs, *state["gone"]]):
        every = min(every, float(s.get("refresh_minutes_near_departure") or 5))
    return now - state["refreshed"] > timedelta(minutes=every)


def alert_tick(c, track):
    """Check and send whatever is due. Returns the seconds until the next
    NOTAM pull (or 60)."""
    a = c["alerts"]
    now = utcnow()
    legs = track.match(upcoming(c, now), now)
    plans = [(leg, track.plan(leg, a, now)) for leg in legs]
    for leg in legs:
        if leg.deadhead and not a.get("include_deadheads", False) and leg.key not in skips_logged \
                and timedelta(0) < leg.dep - now <= tracker.settings(a)["snapshot"]:
            skips_logged.add(leg.key)
            log.info("no alert for %s: deadhead (alerts.include_deadheads is off)", leg.key)
    checks_due = {id(leg): p for leg, p in plans if p and p[0] not in (tracker.SEND, tracker.WATCH)}
    nap, waiting = 60, set()
    if notams.provider() == "nms":
        def timing(leg):
            p = checks_due.get(id(leg))
            if not p:
                return None
            fresh = p[1] - tracker.RECHECK_NOTAM_AGE if p[0] == tracker.RECHECK else None
            return p[1].timestamp(), fresh.timestamp() if fresh else 0.0
        nap, waiting = prefetch.tick(legs, c, timing)
    hold = timedelta(minutes=float(notam_store.settings()["alert_wait_minutes"]))
    # Alerts first: watching another leg must not hold them up.
    for leg, p in sorted(plans, key=lambda x: bool(x[1]) and x[1][0] == tracker.WATCH):
        try:
            _handle(leg, p, c, track, leg.key in waiting, hold)
        except Exception as e:  # one leg's failure must not stop the others
            set_error(e)
            log.warning("alert for %s failed, will retry: %s", leg.key, state["error"])
    return nap


def _handle(leg, p, c, track, waiting, hold):
    now = utcnow()
    if not p or now < p[1]:
        return
    a, action = c["alerts"], p[0]
    if action == tracker.WATCH:
        return _look(leg, c, track, now)
    if action != tracker.SEND:
        # The latest time this check can wait for its data.
        alert_at = leg.dep - tracker.settings(a)["lead"] if action == tracker.SNAPSHOT else p[1]
        if waiting and now < min(alert_at + hold, leg.dep - timedelta(minutes=5)):
            log.info("%s of %s held: NOTAM pulls still coming, will wait until %s at the latest", action, leg.key,
                     f"{min(alert_at + hold, leg.dep - timedelta(minutes=5)):%H%MZ}")
            return
        if action != tracker.SNAPSHOT:
            http.clear()  # a re-check is about what changed: no cached weather or ATC
        with notams.scheduled():
            rep = checks.check_leg(leg, c)
        if action == tracker.SNAPSHOT and rep["errors"] and now < alert_at:
            log.info("snapshot of %s incomplete, trying again before the alert: %s", leg.key,
                     "; ".join(map(str, rep["errors"])))
            return
        track.store(leg, action, rep, a, now, stale=waiting)
        log.info("%s of %s done for the %s departure", action, leg.key, f"{leg.dep:%H%MZ}")
        p = track.plan(leg, a, now)
        if not p or p[0] != tracker.SEND or now < p[1]:
            return
    if track.deliver(leg, _sender(leg, a, track)):
        log.info("alert sent for %s", leg.key)
    else:
        log.info("no alert for %s: nothing flagged (alerts.send is not \"always\")", leg.key)


def _sender(leg, a, track):
    """send(title, body, ...) for this leg's messages, with the Show all button."""
    def send(title, body, **kw):
        r = track.record(leg)
        alerts.send(title, body, a, actions=show_all.button(r["id"]) if r.get("full") else None, **kw)
    return send


def _look(leg, c, track, now):
    """One look at a leg between its alert and departure."""
    a = c["alerts"]
    try:
        rep = checks.watch_leg(leg, c, tracker.settings(a)["watch"]["notam_age"].total_seconds())
    except Exception as e:
        log.warning("look for changes on %s failed: %s", leg.key, e)
        track.looked(leg, now)
        return
    found = track.look(leg, rep, a, now, _sender(leg, a, track))
    log.info("looked for changes on %s: %s", leg.key, "; ".join(found) or "nothing significant")


def loop():
    global track
    track = tracker.Tracker(os.environ.get("DATA_DIR", "data"))
    while True:
        nap = 60
        try:
            c = cfg()
            if refresh_due(c, state["legs"], datetime.now(timezone.utc)):
                try:
                    refresh_schedule(c)
                except Exception as e:  # keep alerting from the last good schedule
                    set_error(e)
                    log.warning("schedule refresh failed: %s", state["error"])
            a = c["alerts"]
            if a.get("enabled") and a.get("channel", "none") != "none":
                nap = alert_tick(c, track)
        except Exception as e:  # never log the feed URL
            set_error(e)
            log.warning("background loop error: %s", state["error"])
        # Wake up for the next scheduled NOTAM pull, but at least every minute.
        time.sleep(max(5, min(60, nap)))


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pre-trip advisor</title>
<style>
body{font-family:system-ui,sans-serif;margin:1rem;max-width:960px;color:#222}
.leg{border:1px solid #ccc;border-radius:8px;padding:.75rem;margin:.75rem 0}
.dh{opacity:.6}
.badge{display:inline-block;padding:.1rem .5rem;border-radius:4px;font-weight:600;font-size:.85rem}
.OK{background:#d8f0d8}.NEAR{background:#fff0b3}.ALT{background:#f7c6c6}.UNK{background:#e4e4e4}.EXM{background:#cfe3fa}.PASS{color:#1a6b1a}.FAIL{color:#a40000}.WARN{color:#8a6d00}pre.info{color:#555}
pre{white-space:pre-wrap;background:#f6f6f6;padding:.4rem;font-size:.8rem}
.warn{color:#a40000}.note{font-size:.85rem;color:#555}
pre.closed{color:#c00000;font-weight:700;background:#fde8e8}
.prio{font-size:.8rem;font-weight:600;color:#444;margin:.5rem 0 0;text-transform:uppercase;letter-spacing:.03em}
pre.taf{background:#fafafa}.tafp{display:inline-block;padding:0 .2rem;border-radius:3px}.tafo{color:#888}
table.apps{border-collapse:collapse;font-size:.85rem}table.apps td,table.apps th{border-bottom:1px solid #ddd;padding:.2rem .4rem;text-align:left}
</style></head><body>
{% macro notam_block(apt, heading, when, status, ns_list, hid, all_list, total, pulled) %}
  {% set flagged = (ns_list or [])|selectattr('severity', 'equalto', 'alert')|list %}
  {% set info = (ns_list or [])|selectattr('severity', 'equalto', 'info')|list %}
  <div>NOTAMs {{ heading }}: {% if status == 'unavailable' %}<span class="warn">NOTAMs unavailable</span>{% elif status == 'pending' %}<span class="WARN">not pulled yet, waiting for the rate limit (see top of page)</span>{% elif ns_list is none %}not checked (no NOTAM API set up){% elif not flagged %}none flagged{% endif %}{% if pulled %} <span class="note">(pulled {{ ago(pulled) }} ago)</span>{% endif %}</div>
  {% set g = namespace(group=none) %}{% for n in flagged %}{% if n.group and n.group != g.group %}{% set g.group = n.group %}<div class="prio">{{ n.group }}</div>{% endif %}<pre{% if n.closure %} class="closed"{% endif %}>[{{ n.categories|join(', ') }}] {{ n.text }}</pre>{% endfor %}
  {% set hid = hid or {} %}{% if hid %}<div class="note">{{ hid|length }} flagged NOTAM{{ 's' if hid|length != 1 }} for closed runways{{ ' / the closed airport' if 'airport closed' in hid.values()|list }} not shown here (in the full list below).</div>{% endif %}
  {% if info %}<details><summary class="note">{{ info|length }} info NOTAM{{ 's' if info|length != 1 }} for {{ apt }} (not flagged)</summary>
  {% for n in info %}<pre class="info">[{{ n.categories|join(', ') }}] {{ n.text }}</pre>{% endfor %}</details>{% endif %}
  {% if all_list is not none %}<details><summary class="note">All {{ all_list|length }} {{ apt }} NOTAMs in effect around {{ when }} ({{ total }} on file)</summary>
  {% for n in all_list %}<pre>{{ n.number }} {{ n.text }}{% if n.text in hid %} <span class="note">(hidden: {{ hid[n.text] }})</span>{% endif %}</pre>{% endfor %}</details>{% endif %}
{% endmacro %}
{% macro atis_block(apt, what, a) %}
  <div>D-ATIS {{ apt }} ({{ what }}): {% if a.status != 'ok' %}<span class="note">{{ a.note }}</span></div>{% else %}<b>{{ a.letter or '?' }}</b> {{ a.time or 'time unknown' }}
  <span class="badge {{ {'Current':'OK','Update pending':'NEAR','Expired':'ALT'}.get(a.freshness,'UNK') }}">{{ a.freshness or 'Age unknown' }}</span>{% if a.age %} <span class="note">{{ a.age }} old</span>{% endif %}
  <span class="note">(fetched {{ ago(a.fetched) }} ago{% if a.note %}; {{ a.note }}{% endif %})</span></div>
  {% set types = {} %}{% for x in a.runways.approaches %}{% set _ = types.update({x.runway: x.types|join('/')}) %}{% endfor %}
  <div class="note">&nbsp; {% if a.kind != 'departure' or a.runways.arrivals %}Landing: {% for r in a.runways.arrivals %}<b>{{ r }}</b>{% if types.get(r) %} ({{ types[r] }}){% endif %}{{ ', ' if not loop.last }}{% else %}not recognized{% endfor %} &nbsp; {% endif %}
  {% if a.kind != 'arrival' or a.runways.departures %}Departing: {% for r in a.runways.departures %}<b>{{ r }}</b>{{ ', ' if not loop.last }}{% else %}not recognized{% endfor %}{% endif %}</div>
  <pre>{{ a.text }}</pre>{% endif %}
{% endmacro %}
<h1>Pre-trip advisor</h1>
<p class="note"><b>Planning aid only.</b> Not a substitute for your dispatch release,
official weather, NOTAMs or ATC information.</p>
{{ freshness }}
<p class="note">{% if error %}<span class="warn">Last error: {{ error }}</span>{% endif %}
<form method="post" action="/refresh" style="display:inline"><button>Refresh now</button></form>
<a href="/schedule">Synced schedule</a>
<form method="post" action="/test-alert" style="display:inline"><button>Send test alert</button></form></p>
{% if notam_info %}<p class="note">{{ notam_info }}</p>{% endif %}
{% if pending %}<p class="WARN" id="notam-pending">NOTAMs not pulled yet for {{ pending|join(', ') }}
(the FAA allows one pull at a time). Next pull in <b id="notam-cd">{{ pending_wait }}</b>;
this page reloads itself then. <a href="{{ request.full_path }}">Retry now</a></p>
<script>
(function () {
  var left = {{ pending_seconds }}, el = document.getElementById("notam-cd");
  var end = Date.now() + left * 1000;
  function fmt(s) { return s >= 60 ? Math.floor(s / 60) + "m " + ("0" + s % 60).slice(-2) + "s" : s + "s"; }
  function tick() {
    var s = Math.ceil((end - Date.now()) / 1000);
    if (s <= 0) { el.textContent = "now, reloading"; location.reload(); return; }
    el.textContent = fmt(s);
    setTimeout(tick, 1000);
  }
  tick();
})();
</script>{% endif %}
<details{% if form_error %} open{% endif %}><summary>Add a test flight</summary>
<form method="post" action="/test-flights" class="note">
Flight <input name="flight" size="7" placeholder="DL530" required>
From <input name="origin" size="4" placeholder="ATL" required>
To <input name="dest" size="4" placeholder="DEN" required>
Date (local dep) <input type="date" name="date" required>
Dep <input name="dep" size="5" placeholder="14:08" required>
Arr <input name="arr" size="5" placeholder="15:29" required>
<button>Add</button><br>Times are local at each airport, like the schedule.
Test flights are kept apart from your feed and get alerts like real legs.</form>
{% if form_error %}<div class="warn">{{ form_error }}</div>{% endif %}</details>
<details id="approaches"{% if app_open %} open{% endif %}><summary>Approaches and minimums ({{ apps|length }})</summary>
<p class="note">Used for Exemption 10332, the takeoff alternate and the Canadian rule. An airport with
no approaches here gets no exemption and default takeoff minimums. Check every number against your charts.
Saved in data/approaches.json. Approaches in config.yaml are copied in once; after that this table wins.</p>
{% if app_error %}<div class="warn">{{ app_error }}</div>{% endif %}
{% if apps %}<table class="apps"><tr><th>Apt</th><th>Approach</th><th>Rwy</th><th>Type</th><th>DA</th><th>RVR</th><th>Vis</th><th>FAF</th><th>MDA</th><th></th></tr>
{% for a in apps %}<tr><td>{{ a.airport }}</td><td>{{ a.name }}</td><td>{{ a.runway or '' }}</td><td>{{ a.type }}</td>
<td>{{ a.da_ft if a.da_ft is not none else '' }}</td><td>{{ a.rvr_ft if a.rvr_ft is not none else '' }}</td>
<td>{{ '%g'|format(a.vis_sm) if a.vis_sm is not none else '' }}</td><td>{{ a.faf_ft if a.faf_ft is not none else '' }}</td>
<td>{{ a.mda_ft if a.mda_ft is not none else '' }}</td>
<td><a href="/?edit_approach={{ a.id }}#approaches">Edit</a>
<form method="post" action="/approaches/{{ a.id }}/delete" style="display:inline" data-msg="Delete {{ a.airport }} {{ a.name }}?" onsubmit="return confirm(this.dataset.msg)">
<input type="hidden" name="key" value="{{ a.key }}"><button>Delete</button></form></td></tr>{% endfor %}</table>{% endif %}
{% set e = app_form %}
<form method="post" action="/approaches" class="note" style="margin-top:.5rem"><b>{{ 'Edit approach' if app_edit is not none else 'Add an approach' }}</b><br>
{% if app_edit is not none %}<input type="hidden" name="edit_id" value="{{ app_edit }}"><input type="hidden" name="edit_key" value="{{ app_edit_key }}">{% endif %}
Airport <input name="airport" size="4" placeholder="BOS" value="{{ e.airport or '' }}" required>
Name <input name="name" size="18" placeholder="ILS RWY 4R" value="{{ e.name or '' }}" required>
Runway <input name="runway" size="3" placeholder="4R" value="{{ e.runway or '' }}">
Type <select name="type">{% for t in app_types %}<option{% if (e.type or 'CAT I') == t %} selected{% endif %}>{{ t }}</option>{% endfor %}</select><br>
DA (ft above TDZ) <input name="da_ft" size="5" placeholder="200" value="{{ e.da_ft if e.da_ft is not none else '' }}">
RVR (ft) <input name="rvr_ft" size="5" placeholder="1800" value="{{ e.rvr_ft if e.rvr_ft is not none else '' }}">
or vis (SM) <input name="vis_sm" size="4" placeholder="0.5" value="{{ e.vis_sm if e.vis_sm is not none else '' }}"><br>
Canada only: FAF (ft MSL) <input name="faf_ft" size="5" value="{{ e.faf_ft if e.faf_ft is not none else '' }}">
MDA (ft MSL) <input name="mda_ft" size="5" value="{{ e.mda_ft if e.mda_ft is not none else '' }}">
<button>{{ 'Save' if app_edit is not none else 'Add' }}</button>
{% if app_edit is not none %}<a href="/#approaches">Cancel</a>{% endif %}
<br>CAT I needs a DA and an RVR or visibility. CAT II/III needs no minimums. Runway lets ILS outage and runway closure NOTAMs knock the approach out.</form></details>
{% if not items %}<p>No legs in the next {{ days }} days.</p>{% endif %}
{% for it in items %}{% set l = it.leg %}{% set r = it.rep %}
<div class="leg {{ 'dh' if l.deadhead }}">
<b>{{ l.dep_local().strftime('%a %d %b') }}</b> &nbsp; <b>{{ l.flight }}</b>
{{ l.origin }}&rarr;{{ l.dest }} &nbsp; {{ l.dep_local().strftime('%H:%M') }}-{{ l.arr_local().strftime('%H:%M') }} local
({{ l.dep.strftime('%H%MZ') }}-{{ l.arr.strftime('%H%MZ') }}) {{ l.equipment }}
{% if l.deadhead %}<i>deadhead</i>{% endif %} {% if l.test_id is not none %}<span class="badge UNK">TEST</span>
<form method="post" action="/test-flights/{{ l.test_id }}/delete" style="display:inline"><button>Remove</button></form>
{% else %}<span class="note">trip {{ l.trip }}</span>{% endif %}
{% if it.alert %}<div class="note">{{ it.alert }}</div>{% endif %}
{% if r %}
  {% set w = r.weather %}
  <div>WX {{ l.dest }}:
  {% if r.wx %}<span class="badge {{ {'OK':'OK','NEAR MINIMUMS':'NEAR','ALTERNATE REQUIRED':'ALT','NO ALTERNATE (EXEMPTION 10332)':'EXM'}.get(r.wx.status,'UNK') }}">{{ r.wx.status }}</span>
  <span class="note">from {{ r.wx.source }}</span>{% endif %}
  {% if w %}<div class="note">TAF for ETA window ({{ w.window[0].strftime('%H%MZ') }}-{{ w.window[1].strftime('%H%MZ') }}): {{ w.status }}</div>
  {% for x in w.reasons %}<div class="note">&nbsp; {{ x }}</div>{% endfor %}{% endif %}
  {% if r.wx_note %}<div class="warn">{{ r.wx_note }}</div>{% endif %}
  {% if w and w.canada %}<div class="note">Canadian rule: {{ 'no alternate required' if w.canada.ok else 'alternate required' }}
  {% for res, t in w.canada.tests %}<div class="{{ res }}">&nbsp; {{ res }} {{ t }}</div>{% endfor %}
  {% if w.reasons_123 %}<div>&nbsp; (1-2-3 rule, not used here: {{ w.reasons_123|join('; ') }})</div>{% endif %}</div>{% endif %}
  {% if w and w.exemption_tests %}{% for label, tests in w.exemption_tests.items() %}
  <div class="note">Exemption 10332 {{ label }}: {{ 'applies' if w.exemption and w.exemption.label.endswith(label) else 'does not apply' }}
  {% for res, t in tests %}<div class="{{ res }}">&nbsp; {{ res }} {{ t }}</div>{% endfor %}</div>{% endfor %}{% endif %}</div>
  {% set t = r.takeoff %}{% if t %}
  <div>Takeoff alternate {{ l.origin }}:
  <span class="badge {{ {'NOT REQUIRED':'OK','NEAR MINIMUMS':'NEAR','TAKEOFF ALTERNATE REQUIRED':'ALT'}.get(t.status,'UNK') }}">{{ t.status }}</span>
  <span class="note">return minimums: {{ t.minimums }}</span>
  {% for x in t.reasons %}<div class="note">&nbsp; {{ x }}</div>{% endfor %}
  {% for x in t.notes %}<div class="WARN">&nbsp; {{ x }}</div>{% endfor %}
  {% if t.metar %}<pre>{{ t.metar }}</pre>{% endif %}</div>{% endif %}
  {% if r.metar %}{% set mc = r.metar_check %}
  <div class="note">Current conditions (METAR now, not a forecast for your ETA){% if mc %}:
  <span class="badge {{ {'OK':'OK','NEAR MINIMUMS':'NEAR','ALTERNATE REQUIRED':'ALT','NO ALTERNATE (EXEMPTION 10332)':'EXM'}.get(mc.status,'UNK') }}">{{ mc.status }}</span>
  {{ mc.reasons|join(', ') }}{% endif %}</div><pre>{{ r.metar }}</pre>{% endif %}
  {% if r.taf_raw %}<div class="note">{% if w and w.beyond_taf %}Latest TAF (ends before your ETA, for reference only){% else %}TAF{% endif %}</div>
  {% if r.taf_segments %}<pre class="taf">{% for sg in r.taf_segments %}{% set p = sg.period %}{% if p and p.in_window and p.status %}{% set k = taf_key[p.status] %}<span class="tafp" style="background:{{ taf_colors[k] }}" title="{{ p.label }} {{ p.from.strftime('%d%H%MZ') }}-{{ p.to.strftime('%d%H%MZ') }}: {{ p.status }}{% if p.why %} ({{ p.why|join(', ') }}){% endif %}{% if not p.counted %}, not counted (config){% endif %}"><b>{{ taf_tag[k] }}</b> {{ sg.text }}{% if not p.counted %} <i>(not counted)</i>{% endif %}</span>{% elif p %}<span class="tafo">       {{ sg.text }}</span>{% else %}<span class="tafo">       {{ sg.text }}</span>{% endif %}
{% endfor %}</pre>
  <div class="note">Shaded: groups in the ETA window, each by its own values (1-2-3 rule). Grey: outside the window.</div>
  {% else %}<pre>{{ r.taf_raw }}</pre>{% endif %}{% endif %}
  {% if r.atis and atis_source %}{{ atis_block(l.dest, 'destination', r.atis.destination) }}{{ atis_block(l.origin, 'departure', r.atis.departure) }}
  <div class="note">D-ATIS from <a href="{{ atis_source.site }}">{{ atis_source.name }}</a> (its terms: "{{ atis_source.disclaimer }}"). Supplemental only, never the sole source: current broadcast, not a forecast, and the runways are read from the text by pattern. Confirm on frequency.</div>{% endif %}
  {{ notam_block(l.dest, l.dest, 'ETA', r.notam_status, r.notams, r.notams_hidden, r.notams_all, r.notams_total, r.notams_pulled) }}
  {% set o = r.origin %}{% if o %}
  {{ notam_block(l.origin, l.origin ~ ' (departure, ' ~ o.window[0].strftime('%H%MZ') ~ '-' ~ o.window[1].strftime('%H%MZ') ~ ')', 'departure', o.status, o.notams, o.hidden, o.all, o.total, o.pulled) }}
  {% elif r.takeoff and r.takeoff.notams_all is defined %}<details><summary class="note">All {{ r.takeoff.notams_all|length }} {{ l.origin }} NOTAMs in effect around departure</summary>
  {% for n in r.takeoff.notams_all %}<pre>{{ n.number }} {{ n.text }}</pre>{% endfor %}</details>{% endif %}
  {% for apt, evs in r.atc.items() %}<div>ATC {{ apt }}:
    {% if not evs %}no delays reported{% endif %}
    {% for e in evs %}<div class="warn">{{ e.type }}: {{ e.details }}</div>{% endfor %}</div>{% endfor %}
  {% for e in r.errors %}<div class="warn">{{ e }}</div>{% endfor %}
{% else %}
  <div class="note">More than {{ hours }} h out, so no TAF yet. <a href="/?all=1">Check anyway</a></div>
{% endif %}
</div>{% endfor %}
<footer class="note" style="margin-top:2rem;border-top:1px solid #ddd;padding-top:.4rem">Pre-trip advisor version {{ version }} &middot; <a href="/schedule">Synced schedule</a></footer>
</body></html>"""


@app.get("/")
def index():
    c = cfg()
    now = datetime.now(timezone.utc)
    check_all = request.args.get("all") == "1"
    legs = [(leg, check_all or leg.dep - now < timedelta(hours=CHECK_HOURS)) for leg in upcoming(c, now)]
    # Pull NOTAMs first, in leg order (each leg's destination, then its
    # origin), then check every leg from the cache.
    takeoff_on = notams.origin_needed(c)
    wanted = []
    for leg, due in legs:
        if due:
            wanted.append(airports.icao(leg.dest))
            if takeoff_on:
                wanted.append(airports.icao(leg.origin))
    try:
        pending = notams.page_pull(wanted)
    except Exception as e:
        log.error("NOTAM page pull failed: %s", e)
        pending = {}
    items = []
    for leg, due in legs:
        rep = None
        if due:
            try:
                with notams.cached_only():
                    rep = checks.check_leg(leg, c)
            except Exception as e:
                log.error("check failed for %s:\n%s", leg.key, traceback.format_exc())
                rep = {"weather": None, "wx": None, "wx_note": None, "metar_check": None, "metar": None, "takeoff": None, "taf_raw": None, "notams": None,
                       "atc": {}, "errors": [f"Check failed: {type(e).__name__}: {e}"]}
        items.append({"leg": leg, "rep": rep, "alert": track.describe(leg) if track else None})
    # A failed fetch is already described in the freshness lines.
    error = state["error"] if state["error"] != state["fetch_error"] else None
    return render_template_string(PAGE, items=items, **approach_context(c), freshness=Markup(freshness.html(state, lock, now)), error=error,
                                  notam_info=notam_info(), ago=_ago, atis_source=datis.source(c), **taf_context(c), version=version.get(),
                                  pending=[p[1:] if len(p) == 4 and p[0] in "KP" else p for p in pending],
                                  pending_seconds=pending_seconds(pending),
                                  pending_wait=notam_store.fmt_wait(pending_seconds(pending)),
                                  days=c["schedule"]["days_ahead"], hours=CHECK_HOURS,
                                  form_error=request.args.get("form_error"))


TAF_COLORS = {"ok": "#cdeccd", "near": "#ffe9a8", "alt": "#f5c2c2"}


def taf_context(c):
    """Colors and text tags for the TAF groups in the ETA window."""
    colors = dict(TAF_COLORS)
    colors.update({k: str(v) for k, v in ((c.get("weather") or {}).get("taf_highlight") or {})
                   .get("colors", {}).items() if k in TAF_COLORS and v})
    return {"taf_colors": colors,
            "taf_key": {"OK": "ok", "NEAR MINIMUMS": "near", "ALTERNATE REQUIRED": "alt"},
            "taf_tag": {"ok": "\u2713 OK  ", "near": "\u25b2 NEAR", "alt": "\u2716 ALT "}}


def pending_seconds(pending):
    """Seconds until the page should reload to pull the next airport
    (at least 1, plus a second so the slot is surely free)."""
    if not pending:
        return 0
    return max(1, math.ceil(min(pending.values()) - time.time()) + 1)


def _ago(epoch):
    return notam_store.fmt_wait(time.time() - epoch)


def approach_context(c):
    """Template values for the approaches section."""
    ctx = {"apps": [], "app_error": request.args.get("app_error"), "app_types": approaches.TYPES,
           "app_edit": None, "app_edit_key": None,
           "app_form": dict.fromkeys(["airport", "name", "runway", "type", *approaches.NUMBERS])}
    try:
        blank = dict.fromkeys(["runway", *approaches.NUMBERS])
        ctx["apps"] = [dict(blank, **a, key=approaches.key(a["airport"], a["name"]))
                       for a in approaches.entries(c.get("approaches"))]
    except Exception as e:
        ctx["app_error"] = f"Approach table unreadable: {e}"
    edit = request.args.get("edit_approach", "")
    for a in ctx["apps"]:
        if edit.isdigit() and a["id"] == int(edit):
            ctx.update(app_edit=a["id"], app_edit_key=a["key"], app_form=a)
    if request.args.get("app_form"):  # refill the form after a rejected submit
        ctx["app_form"] = {k: request.args.get("f_" + k) for k in
                           ["airport", "name", "runway", "type", *approaches.NUMBERS]}
        ctx["app_form"] = {k: (v if v else None) for k, v in ctx["app_form"].items()}
        if request.args.get("edit_id", "").isdigit():
            ctx.update(app_edit=int(request.args["edit_id"]), app_edit_key=request.args.get("edit_key"))
    ctx["app_open"] = bool(ctx["app_error"] or ctx["app_edit"] is not None or request.args.get("app_form"))
    return ctx


def notam_info():
    """One line about the NOTAM rate limit and the next scheduled pull."""
    if notams.provider() != "nms":
        return None
    s = notam_store.settings()
    env = "FAA test environment" if s["staging"] else "FAA production"
    out = f"NOTAMs: {env}, at most one pull every {notam_store.fmt_wait(s['interval'])}."
    jobs = prefetch.last["jobs"]
    if jobs:
        j = jobs[0]
        out += (f" Next pull for an alert: {j.icao} at "
                f"{time.strftime('%H%MZ', time.gmtime(max(j.pull_at, time.time())))}"
                f" ({len(jobs)} pending).")
    return out


@app.post("/refresh")
def refresh():
    try:
        refresh_schedule(cfg())
    except Exception as e:
        set_error(e)
    # Only ever go back to one of our own pages.
    return redirect("/schedule" if request.form.get("next") == "schedule" else "/")


@app.get("/schedule")
def schedule_page():
    from . import schedule_page as sp
    return sp.render(cfg(), state, lock, show_past=request.args.get("past") == "1")


@app.post("/test-flights")
def add_test_flight():
    f = request.form
    try:
        testflights.add(f.get("flight", ""), f.get("origin", ""), f.get("dest", ""),
                        f.get("date", ""), f.get("dep", ""), f.get("arr", ""))
    except KeyError as e:
        return redirect("/?" + urlencode({"form_error": f"Unknown airport {e}"}))
    except ValueError as e:
        return redirect("/?" + urlencode({"form_error": str(e)}))
    return redirect("/")


@app.post("/test-flights/<int:index>/delete")
def remove_test_flight(index):
    testflights.remove(index)
    return redirect("/")


@app.post("/approaches")
def save_approach():
    f = request.form
    edit_id = f.get("edit_id", "")
    edit_id = int(edit_id) if edit_id.isdigit() else None
    try:
        approaches.save(f, cfg().get("approaches"), edit_id, f.get("edit_key"))
    except ValueError as e:
        q = {"app_error": str(e), "app_form": "1"}
        q.update({"f_" + k: f.get(k, "") for k in ["airport", "name", "runway", "type", *approaches.NUMBERS]})
        if edit_id is not None:
            q.update(edit_id=edit_id, edit_key=f.get("edit_key", ""))
        return redirect("/?" + urlencode(q) + "#approaches")
    return redirect("/#approaches")


@app.post("/approaches/<int:index>/delete")
def delete_approach(index):
    try:
        approaches.delete(index, request.form.get("key", ""), cfg().get("approaches"))
    except ValueError as e:
        return redirect("/?" + urlencode({"app_error": str(e)}) + "#approaches")
    return redirect("/#approaches")


@app.post("/test-alert")
def test_alert():
    try:
        why = show_all.problem()
        text = f"The Show all button is off: {why}." if why else "Tap Show all to test the button."
        alerts.send("Pre-trip advisor test", f"Test alert. Alerts are working. {text}", cfg()["alerts"],
                    actions=show_all.button(show_all.TEST_ID))
    except Exception as e:
        set_error(f"Test alert failed: {e}")
    return redirect("/")


def full_message(leg_id):
    return track.full(leg_id) if track else None


def send_full(message):
    a, texts = config.load()["alerts"], message["bodies"]
    for i, text in enumerate(texts, 1):
        part = f" ({i}/{len(texts)})" if len(texts) > 1 else ""
        alerts.send(message["title"] + part, text, a, markdown=message["markdown"])


def main():
    log.info("pre-trip advisor version %s", version.get())
    try:
        show_all.start(full_message, send_full)
    except Exception as e:  # the button is an extra: alerts go on without it
        log.error("Show all could not start: %s", e)
    threading.Thread(target=loop, daemon=True).start()
    from waitress import serve
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    main()
