# Pre-trip advisor

> **Planning aid only.** This tool does not replace your dispatch release,
> official weather and NOTAM sources, company flight planning, or ATC.
> It can be wrong, late, or incomplete. Always verify with official sources.

Reads your crew schedule from an iCal feed and, for each upcoming leg, shows:

- **Destination weather**: TAF and METAR from aviationweather.gov, checked
  against alternate-required thresholds (default 1-2-3 rule: ceiling below
  2000 ft or visibility below 3 SM from 1 hour before to 1 hour after ETA),
  plus a "near minimums" buffer.
- **Destination NOTAMs** from the FAA, sorted into categories (see
  [NOTAM categories](#notam-categories)): runway closures, ILS/glideslope
  out, degraded runway condition codes, approach/TDZ/centerline lights and
  RVR out, shortened runways, fuel, de-icing and ARFF, airport closures, and
  more as info.
- **ATC delays** (ground stops, ground delay programs, arrival/departure
  delays, closures) at both airports, from the FAA NAS Status feed. This is
  the current picture, not a forecast.

- **D-ATIS** (supplemental) for both airports: letter, time, runways
  and approaches in use, and the full text. See [D-ATIS](#d-atis).

About an hour before each departure it sends an alert, then a short follow-up
if something significant changes up to 15 minutes before departure or the
departure time moves by more than 10 minutes, through
[ntfy](https://ntfy.sh) or a Telegram bot.

## Run it with Docker

You need Docker Desktop (Windows/Mac) or Docker Engine (Linux).

```sh
git clone https://github.com/acu2013/pretrip-advisor.git
cd pretrip-advisor
cp .env.example .env        # Windows: copy .env.example .env
# edit .env: set FEED_URL, and the alert/NOTAM settings you want
docker compose up -d --build
```

Open <http://localhost:8080>. Logs: `docker compose logs -f`.

After editing `config.yaml`, run `docker compose restart`.
After pulling new code, run `docker compose up -d --build`.

## Run it on Unraid

Every push to `main` makes GitHub Actions run the tests, build the image and
publish it to GitHub Container Registry as
`ghcr.io/acu2013/pretrip-advisor:latest`. The package is **private** (it
inherits the private repo's visibility), so the Unraid server logs in to the
registry once. After that, the Docker tab shows **update available** whenever
there is a new build, and **apply update** pulls it.

Everything on the server lives under `/mnt/user/appdata/pretrip-advisor/`:

```
/mnt/user/appdata/pretrip-advisor/
  config.yaml    your settings
  data/          created automatically (alert history, test flights,
                 approach table). Keep it: it holds your approach minimums.
```

Secrets (feed URL, ntfy topic, FAA keys) go in the Unraid container form as
masked variables, so no `.env` file is needed on Unraid.

### 1. Create a GitHub token (one time)

GitHub Container Registry needs a **classic** personal access token
(fine-grained tokens don't work for it):

1. GitHub > your picture > **Settings** > **Developer settings** >
   **Personal access tokens** > **Tokens (classic)** > **Generate new token
   (classic)**.
2. Note: `unraid ghcr`. Expiration: your choice (when it expires, update
   checks fail until you log in again with a new token).
3. Tick only **read:packages**. Generate, and copy the token.

### 2. Log in from Unraid (one time)

In the Unraid terminal (top-right `>_` icon):

```sh
docker login ghcr.io -u acu2013
# Password: paste the token
```

Unraid keeps `/root` in memory, so this login is lost on reboot. To keep it,
save it to the flash drive and restore it at boot:

```sh
mkdir -p /boot/config/ghcr
cp /root/.docker/config.json /boot/config/ghcr/config.json
echo 'mkdir -p /root/.docker && cp /boot/config/ghcr/config.json /root/.docker/config.json' >> /boot/config/go
```

A running container keeps working without the login; only update checks and
pulls need it.

### 3. Settings file and template

```sh
mkdir -p /mnt/user/appdata/pretrip-advisor/data
cd /mnt/user/appdata/pretrip-advisor
curl -fsSL -u acu2013 -o config.yaml https://raw.githubusercontent.com/acu2013/pretrip-advisor/main/config.yaml
curl -fsSL -u acu2013 -o /boot/config/plugins/dockerMan/templates-user/my-pretrip-advisor.xml \
  https://raw.githubusercontent.com/acu2013/pretrip-advisor/main/unraid/pretrip-advisor.xml
```

(`curl` asks for a password: paste the same token. If it is refused, the
token also needs the **repo** scope, or just download the two files from
GitHub in your browser and copy them to those paths over the network share.)

Copy `config.yaml` **before** the first start. If the file is missing,
Docker creates a folder with that name instead and the app won't start. If
you already have a `config.yaml` there from before, keep yours.

### 4. Add the container

In the **Docker** tab, click **Add Container**, then choose
**pretrip-advisor** from the **Template** list. Fill in:
- **Schedule feed URL**: your iCal link
- **ntfy topic**: your topic name
- **NOTAM provider**: leave `none` until you have FAA credentials
- Port `8080` (change the host side if 8080 is taken)
- **Time zone** (under "Show more settings"): only affects log times

Click **Apply**. Turn on **Autostart** for the container so it comes back
after a reboot. Open the page from the container's **WebUI** menu, or at
`http://<server-ip>:8080`.

**Switching from the locally built image:** on the Docker tab, click the
existing container > **Edit**, change **Repository** to
`ghcr.io/acu2013/pretrip-advisor:latest`, and click **Apply**. Your settings
and appdata stay.

**Changing settings:** edit `/mnt/user/appdata/pretrip-advisor/config.yaml`,
then restart the container from the Docker tab.

**Updating:** on the Docker tab, click **Check for Updates**, then **apply
update** on the container. Unraid also checks on its own schedule.

**Building it yourself instead** (no registry): clone the repo to the server,
run `docker build -t pretrip-advisor:latest <folder>`, and set Repository to
`pretrip-advisor:latest`. Update checks won't work that way.

## Settings

**All tuning lives in [`config.yaml`](config.yaml)**: alternate-required
ceiling and visibility, the ETA window, near-minimums buffer, how TEMPO and
PROB groups count, NOTAM categories and their severity, the RWYCC flag level, which
airports get ATC checks, and alert lead time and channel. Each setting is
commented.

**Secrets live in `.env`** (never committed):

| Variable | What it is |
|---|---|
| `FEED_URL` | Your schedule's iCal link. Treat it like a password. |
| `NOTAM_PROVIDER` | `nms`, `legacy` or `none` (see below) |
| `FAA_CLIENT_ID`, `FAA_CLIENT_SECRET` | FAA API credentials (OAuth2 client id and secret for NMS) |
| `NMS_BASE_URL` | NMS-API base URL: staging `https://api-staging.cgifederal-aim.com/nmsapi/v1` (default) or production `https://api-nms.aim.faa.gov/nmsapi/v1` |
| `NMS_TOKEN_URL` | Optional. Defaults to `<host>/v1/auth/token` |
| `NTFY_TOPIC`, `NTFY_TOKEN` | ntfy topic (use a long random name) and optional token |
| `PUSH_TOKEN`, `PUBLIC_BASE_URL`, `PUSH_PORT` | The [Show all button](#show-all-button) on alerts. Empty token = no button |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram bot alerts |

### Alerts

- **ntfy** (easiest): install the ntfy app on your phone, subscribe to a long
  random topic name, put the same name in `NTFY_TOPIC`. Anyone who knows the
  topic can read it, so keep it random. Use the **Send test alert** button on
  the page to check.
- **Telegram**: create a bot with @BotFather, send it a message, get your chat
  id, set `channel: telegram` in `config.yaml`.

Deadheads are not alerted unless `include_deadheads: true`.

#### Snapshot, lock and re-check

The airline often moves a departure by a few minutes right around the hour
mark. So that this neither repeats nor skips an alert:

1. **Snapshot.** `snapshot_minutes` (70) before departure the leg is checked
   and the alert is locked. If a source is down, it keeps trying until the
   alert is due.
2. **Alert.** The locked alert goes out `lead_time_minutes` (60) before the
   departure time it was checked for.
3. **Small moves are ignored.** While the departure stays within
   `departure_tolerance_minutes` (10 early, 10 late, both inclusive) of the
   time it was checked for, nothing is checked or sent again. If it moved
   before the alert went out, the alert says "Departure now ...".
4. **Bigger moves are re-checked** with the new time and fresh weather,
   NOTAMs and ATC status, and you get a second message, "Departure moved
   +25 min, re-checked". The new time then becomes the one that
   later moves are measured from. If the move comes between the snapshot and
   the alert, the snapshot is dropped and you get one alert for the new time.
5. **Long delays.** If the re-check was made well before the new departure
   (`recheck.repeat_if_early_minutes`, 30, earlier than a normal check), the
   leg is checked once more an hour before it.

When a re-check finds nothing significant, the message is just:

```
Departure moved +25 min (2209Z to 17:34L/2234Z), re-checked.
Re-check complete, no significant changes.
```

Otherwise it is a full alert with a "Changed:" line on top. Significant means,
compared with the last message:

- a new TAF at either airport;
- the takeoff or destination alternate requirement changed, whether from a
  METAR, a NOTAM or the new time (a new METAR alone doesn't count);
- a newly flagged NOTAM at either airport (unflagged ones, and flagged ones
  that went away, don't count);
- a new ATC delay, or one that grew by `recheck.atc_increase_minutes` (15);
- from the ATIS: other departing runways at the departure airport, other
  landing runways or approach types at the destination, or a runway closure
  it didn't mention before (not repeated if a flagged NOTAM already has it).

Each can be turned on or off under `alerts: significant_changes:`. Every new
ATIS letter (`new_atis`) and every new METAR or SPECI (`new_metar`) can be
added there; both are off.

If any part of a re-check couldn't be done, you get the full alert showing
what is missing, never "no significant changes". With the production NOTAM
limit a re-check can take several minutes, since both airports are pulled again.

#### Watch until departure

From the alert until `watch.stop_before_departure_minutes` (15) before
departure, the leg is checked again every `watch.every_minutes` (5): METAR and
SPECI, TAF, ATC status and ATIS at both airports. If something significant
(the list above) changed since the last message, you get a short one with only
what changed. If not, nothing is sent.

```
DL1736 ATL-RSW: update, RWYS RSW

Changed since the last message (checked 1744Z, 25 min before departure):

RSW landing 24 (VISUAL), was 6 (ILS) (ATIS D 1741Z, supplemental)
```

- Each change is reported once. An ATC delay that grows slowly is reported
  when it has grown enough since you were last told.
- The first look is right at the alert time, because the alert itself was
  checked about 10 minutes earlier.
- **NOTAMs** are pulled again when an airport's copy is older than
  `watch.notam_minutes` (15) and the rate limit has a slot free that isn't
  reserved for another alert. In production that is one airport per look, so
  a new NOTAM can take up to about 25 minutes to show up.
- A source that is down is skipped for that look and never counts as a change.
  If a message can't be sent, it is tried again every minute.

Turn it off with `alerts: watch: enabled: false`. An older `config.yaml`
without these settings uses the defaults shown.

#### Schedule changes

The app only knows a new time once MiCrew has written it to the calendar feed.
Around each departure it reads the feed every
`schedule.refresh_minutes_near_departure` (5) minutes instead of every 30. If
the feed can't be read, alerts continue from the last good schedule. Alert
history is in `data/alert_state.json`. All of these settings have defaults, so
an older `config.yaml` works unchanged.

#### Compact alert

With `alerts.compact: true` (the default, ntfy only) the alert is short:

```
DL1736 ATL-RSW  Dep 17:09L/2209Z  Arr 19:09L/0009Z

Takeoff Alternate Required: N
Destination Alternate Required: Y (FM 172339Z-180309Z: ceiling 600 ft, vis 2 SM)

ATL ATIS X 2052Z
 Departing 27R, 28
 Wind 270/10G20, A3010, 12/02
 RWY 27R, 28: headwind 10G20, crosswind 1G2 L

RSW ATIS B 2053Z
 Landing 6 (ILS)
 Wind 090/08, A3001, 24/18
 RWY 6: headwind 7, crosswind 4 R

Significant:
 ATL ATC: Ground Delay Reason: WX / low ceilings; Avg: 45 minutes

 RSW ⛔ CLOSED [runway closure] !RSW 12/001 RSW RWY 14/32 CLSD

Planning aid only. Verify with official sources.
```

**Significant** lists the departure airport's items, then the destination's
after an empty line, each led by its ATC delays if there are any. With neither
it says "Nothing significant.". Items are:

- every flagged NOTAM (severity `alert`) at either airport, closures first.
  Up to `message.compact_max_notams_per_airport` (4) each, but closures are
  never left out; the rest are counted;
- every FAA delay, ground stop or closure (ATC) at either airport;
- a runway the ATIS says is closed that no flagged NOTAM covers;
- thunderstorms in the METAR or TAF around departure (at the destination they
  make an alternate required, which has its own line);
- a current destination METAR that is worse than the TAF;
- NOTAMs that were not checked, and any check that failed (`!`), so missing
  data never reads as "Nothing significant".

What is flagged is decided exactly as before; only the layout is shorter.

**ATIS wind components.** They are worked out for every runway the ATIS has
departures on (origin) or landings on (destination), because it can't tell
which one you will get. Runways with the same numbers share a line. `L` / `R`
is the side the wind comes from, `10G20` is steady and gust.

- The ATIS wind is taken as **magnetic**. METARs give true wind: comparing both
  for the same minute (2026-12-22) gave SEA 120 / 140, PDX 170 / 190 and
  BOS 310 / 290, which is the local variation.
- Runway headings are the true ones from OurAirports minus the variation from
  the World Magnetic Model (`pygeomag`, valid through 2029). If either is
  missing, the runway number times 10 is used, which can be several degrees off.
- Airports without D-ATIS show wind (true), altimeter and temperature from the
  METAR, without components because the runway isn't known.

The follow-up messages after the alert already list only what changed, so they
look the same as before. `compact: false` brings back the full message
everywhere.

#### Show all button

The button on every alert and follow-up sends you the full message as a second
notification, as of that flight's last check. It fetches nothing new, so it
costs no NOTAM pulls. A second tap within a minute does nothing unless there is
something new to show, and at most 10 are sent in 10 minutes. A message over
ntfy's size limit comes in parts, marked (1/2), (2/2) in the title.

Your phone has to reach the app for this. The button has **its own port
(8081)** that answers only the button; every other address there is "Not
found". The web page has no login and stays on 8080: **never point a tunnel or
port forward at 8080.**

1. **Token.** In a terminal, run `openssl rand -hex 32` and copy the result.
2. **Container settings.** On Unraid: Docker tab > pretrip-advisor > Edit. New
   template fields don't appear in an existing container, so use **Add another
   Path, Port, Variable, Label or Device** three times:

   | Type | Name | Container port / Key | Value |
   |---|---|---|---|
   | Port | Show all port | `8081` | `8081` |
   | Variable | Show all token | `PUSH_TOKEN` | the token |
   | Variable | Show all public address | `PUBLIC_BASE_URL` | `https://pretrip.example.com` (your hostname) |

   With docker compose, set the two variables in `.env`; the port is mapped.
3. **Cloudflare tunnel.** In the Cloudflare dashboard: **Networking > Tunnels >
   Create Tunnel**, and run the `cloudflared` command it shows (on Unraid, as a
   container). Then in the tunnel: **Routes > Add route > Published
   application**, with

   - Hostname: `pretrip` + your domain
   - Service URL: `http://<unraid-ip>:8081`

   Add no other route. With a `cloudflared` config file instead:

   ```yaml
   ingress:
     - hostname: pretrip.example.com
       path: ^/push/
       service: http://<unraid-ip>:8081
     - service: http_status:404
   ```

   Don't put Cloudflare Access or a challenge in front of that hostname: the
   ntfy app can't log in or solve one.
4. **Test.** Press **Send test alert** on the page and tap **Show all**: "Show
   all works." should arrive. If the test alert says the button is off, it says
   why. `https://pretrip.example.com/` in a browser must say "Not found".

No tunnel needed if your phone reaches the server through a VPN such as
Tailscale: set `PUBLIC_BASE_URL` to `http://<server's VPN address>:8081`.

**If a button link leaks** (the ntfy topic's readers see it), it can only make
the app send that one flight's message to your own topic again. The link holds a
key made from the token and a random flight id, never the token itself, and dies
36 hours after departure. To void all links, change `PUSH_TOKEN`.

#### Full message

The full message (Show all, or `compact: false`) is always in this order
(change it under `alerts.message.lines` in `config.yaml`):

```
DL1736 ATL-RSW  Dep 17:09L/2209Z  Arr 19:09L/0009Z

Takeoff Alternate Required: N
Destination Alternate Required: Y (FM 172339Z-180309Z: ceiling 600 ft, vis 2 SM)

Takeoff ATC Delays: Ground Delay Reason: WX / low ceilings; Avg: 45 minutes
Destination ATC Delays: none

Significant Departure NOTAMs: N
Significant Destination NOTAMs: Y (1)

RSW Weather:
 METAR KRSW 172053Z 09008KT 10SM SCT040 24/18 A3001
 TAF: TAF KRSW 171720Z 1718/1824 09008KT P6SM SCT040 / FM172300 08005KT 2SM BR OVC006

RSW NOTAMs:
 ⛔ CLOSED [runway closure] !RSW 12/001 RSW RWY 06/24 CLSD
 (1 for closed rwy/airport not listed, see page)

ATL Weather:
 METAR KATL 172052Z 27010KT 10SM BKN050 12/02 A3010
 TAF: TAF KATL 171720Z 1718/1824 27010KT P6SM BKN050

ATL NOTAMs: none flagged

Planning aid only. Verify with official sources.
```

- Groups are separated by empty lines: `blank` entries in
  `alerts.message.lines`. Remove them for a tighter layout, or move them.
- Weather lines show the current METAR and only the TAF groups that touch
  the ETA window (destination) or the departure window (departure),
  then the full ATIS text if the airport has D-ATIS. The
  window line's "TAF:" label is bold italic: ntfy gets the message as
  Markdown (`alerts.message.markdown: true`, the default). ntfy's Android
  and web apps render it; the iPhone app shows the raw `***` and `\`
  escapes, so set `markdown: false` there. With it off (or on Telegram) the
  label reads `TAF (ETA window):` / `TAF (dep window):` in plain text.
- NOTAMs are the flagged ones in priority order, one line each, cut to
  `notam_chars`. Past `max_notams_per_airport`, or when the message would
  go over ntfy's 4096-byte limit (`max_bytes`), the rest become
  "+N more, see page". Info NOTAMs and ones under a closed runway are
  counted, not listed.
- NOTAMs not pulled yet (rate limit) or unavailable show as `?` on the Y/N
  lines and say so in the NOTAM section; other problems are listed with `!`
  at the end.
- The ntfy title is the flight plus only what needs a look, e.g.
  `DL1736 ATL-RSW: DEST ALT REQ, NOTAMs RSW, ATC ATL` (or `no flags`).
  ntfy priority is `high` when an alternate is required (`message.priority`);
  `message.tags` can add ntfy tags per status (off by default).

### NOTAM API access

The FAA is moving from the old NOTAM API (external-api.faa.gov, keys from
api.faa.gov) to the NOTAM Management Service (NMS) API, which needs access
requested from the FAA (see faa.gov/about/initiatives/notam). Both are
supported; set `NOTAM_PROVIDER` to the one you have credentials for. Until
then NOTAMs show as "not configured" and everything else still works.

**NMS-API setup** (OAuth2 client credentials):

1. From the FAA's encrypted credentials file, copy the client id (key) and
   secret into `FAA_CLIENT_ID` and `FAA_CLIENT_SECRET` (Unraid: the masked
   fields in the container settings). Never put them in `config.yaml` or Git.
2. Set `NOTAM_PROVIDER=nms`. `NMS_BASE_URL` defaults to the FAA test
   environment. When production access is granted, change only
   `NMS_BASE_URL` (and the credentials if the FAA issues new ones).
3. Check the connection from the container console (Unraid: Docker tab,
   container icon, Console):

   ```
   python -m pretrip.notams KATL
   ```

   It prints the URLs in use and the first few NOTAMs, or why it failed.

How it works: the app gets a bearer token from `<host>/v1/auth/token`
(HTTP Basic with the client id and secret, form body fallback), keeps it in
memory until a minute before it expires, and gets a new one if the API
rejects it. It asks `GET <NMS_BASE_URL>/notams?location=KATL` with
`nmsResponseFormat: GEOJSON`, and if a US ICAO code finds nothing it asks
again with the FAA identifier (`ATL`); whichever worked is remembered per
airport, so later lookups take one pull. Cancelled NOTAMs and their NOTAMC
records are dropped, and for US airports the international-format duplicates
are hidden (the FAA FAQ says each one repeats a domestic NOTAM).

#### Rate limit (staging 1 per second, production 1 per 3 minutes)

The FAA allows one data pull, for one airport, per second on the test
environment and one every 3 minutes in production (HTTP 429 if exceeded).
The app follows `NMS_BASE_URL`: on the staging host it spaces pulls 1.1 s
apart, on any other host 185 s (3 min plus a 5 s margin). Nothing else
changes when you switch to production. Settings are under `notams: fetch:`
in `config.yaml`; all are optional.

- **One limiter for everything.** Alerts, the status page, "Check anyway",
  test flights and `python -m pretrip.notams` all take their pulls from one
  limiter. Its state is in `data/nms_rate.json`, so the limit holds across
  restarts and between the app and the console check.
- **Pulls start early for each alert.** "Alert time" here is when the leg is
  checked: the snapshot, 70 min before departure. Every leg with an alert coming up
  needs its destination NOTAMs (and departure NOTAMs, with the takeoff
  alternate check on). The scheduler lays those pulls out backwards from the
  alert time, one per 3 min, finishing `prefetch_margin_minutes` (2) before
  the alert. A city pair starts about 5 min early, or about 11 min the very
  first time an airport is seen (it may take the ICAO and FAA identifier
  lookups). Several alerts close together start earlier still.
- **Shared per airport.** One pull serves every alert at that airport within
  `alert_max_age_minutes` (15), so back-to-back legs through the same
  airport don't pull it twice. Answers are cached in `data/notam_cache/`.
- **Manual checks never go over.** The page and "Check anyway" reuse an
  airport's NOTAMs for `cache_minutes` (30). When a new pull isn't allowed,
  the leg shows "NOTAMs unavailable: rate limited (FAA allows one NOTAM pull
  every 3m 05s), retry in 2m 10s". Slots about to be used for an alert are
  reserved, so a page view can't make an alert late.
- **Failures.** A 429 stops all pulls for 2x the spacing, doubling on each
  repeat up to `backoff_max_seconds` (15 min). Other failures retry that
  airport after `retry_after_failure_seconds`. If an alert's NOTAMs still
  aren't in at alert time (after a restart, say), the alert waits up to
  `alert_wait_minutes` (10), then goes out with "NOTAMs unavailable".

The status page shows the spacing in use and the next scheduled pull, and
alerts say when the destination NOTAMs were pulled.

NOTAMs for the destination feed the runway closure / ILS-GS / RWYCC flags,
the Exemption 10332 approach availability test and the Canadian runway
count; departure NOTAMs feed the takeoff alternate approach check. If the
API can't be reached, the leg shows **NOTAMs unavailable** with the reason,
the alert says so, and the `require_notam_check` settings decide whether the
exemption and Canadian rule can still be used.

### NOTAM categories

Every category is in `config.yaml` under `notams.categories`, with its
regular expressions (`patterns`), patterns that cancel a match (`exclude`)
and a `severity`:

- **alert**: shown, listed in the leg's flags, and counts as an issue for
  `alerts.send: issues`.
- **info**: not flagged. On the page they sit in a collapsed "info NOTAMs"
  list under the flagged ones; the alert only gives their count.
- **off**: not checked.

NOTAMs whose subject is a taxiway, taxilane, apron or ramp (text starting
`TWY`, e.g. `TWY F CL LGT BTN TWY L AND TWY N U/S` or
`TWY A BTN RWY 10R AND TWY B CLSD`) never match the runway and approach
categories, even when they mention a runway or centerline lights; they only
go to `taxiway_apron`. That list is `notams.taxiway_items` in `config.yaml`.

Defaults:

| Category | Severity | Catches |
|---|---|---|
| `runway_closure` | alert | `RWY 16L/34R CLSD` (not taxiways "BTN RWY 9 AND TWY C", not chart amendments) |
| `ils_out` | alert | ILS, LOC or GS/GP out (not DME or marker-only outages) |
| `runway_condition` | alert | FICON/RWYCC at or below `rwycc_flag_at_or_below` |
| `braking_action` | alert | BA POOR / NIL / MEDIUM TO POOR |
| `approach_lighting` | alert, warn | ALS, ALSF2, MALSR, SSALR, ODALS out; ALSF2 "OPR AS SSALR" |
| `runway_lighting` | alert, warn | TDZ or centerline lights out |
| `rvr_out` | alert, warn | RVR / RVRT / RVRM / RVRR out |
| `runway_length` | alert | displaced/relocated threshold, TORA/TODA/ASDA/LDA distances, "FIRST 1000FT CLSD", length changed |
| `fuel` | alert | fuel not available or limited (avgas-only ignored) |
| `deicing` | alert | de-icing / de-ice pad not available or closed |
| `arff` | alert | any ARFF NOTAM (index reduced or not available) |
| `airport_closed` | alert | `AD AP CLSD` (GA-only closures ignored) |
| `airport_hours` | info | operating hours changed, curfew |
| `tower_atis` | info | tower closed, ATIS out (not lit-obstacle towers) |
| `approach_na` | alert, out | FDC/IAP "PROCEDURE NA" for a whole approach (see below) |
| `navaid_approach` | info | VOR/NDB/TACAN out |
| `sid_star` | alert | SID/STAR not authorized/unusable, or altitude/speed restrictions changed (MOCA/MEA-only changes ignored) |
| `gps` | info | GPS/GNSS unreliable or may not be available |
| `taxiway_apron` | off | taxiway/apron/ramp closures and lights out (very common) |
| `obstacles` | off | cranes, towers and other obstacles (very common) |

**approach_effect** links a category to the approach checks (Exemption
10332, takeoff alternate, Canadian rule):

- `warn` (approach lights, TDZ/CL lights, RVR): when the NOTAM is on the
  approach's runway (or names no runway), the check shows a WARN line saying
  the minimums may be higher and to check the chart. The approach is still
  counted, because how much the minimums rise depends on the chart, and the
  app has no chart data. Set it to `out` to treat it like an ILS outage.
- `out`: the approach is not counted. ILS outages and runway closures are
  always `out`.

**"PROCEDURE NA" NOTAMs** (`approach_na`) are matched to the approach table
more closely than by runway. In
`IAP CHICAGO OHARE INTL ... ILS Z RWY 10R (SA CAT I), ORIG-C ... ILS Z RWY 10R
(SA CAT II AND III), ORIG-C ... PROCEDURE NA.` only the approaches named are
out: an approach is matched by kind (ILS/LOC, RNAV/GPS, VOR, ...), runway,
Z/Y letter (if both have one) and variant: SA CAT I, SA CAT II/III, CAT II/III
or the normal chart. The approach's variant comes from its name, so **name SA
approaches with "(SA CAT I)" or "(SA CAT II/III)"** in the approach table;
type CAT II/III counts as CAT II/III. So that NOTAM takes out
`ILS Z RWY 10R (SA CAT I)` but leaves `ILS Z RWY 10R` (normal CAT I) and
`ILS Z RWY 10R (CAT II/III)` usable. A plain `ILS RWY 27L ... PROCEDURE NA`
takes out the normal ILS and makes the CAT II/III one "can't tell, not relied
on". A qualified NA (circling only, at night, "except for aircraft equipped
with" equipment not in `notams.equipped`) stays flagged but is a WARN on the
approach rather than taking it out. A "PROCEDURE NA" that names no approach
is "can't tell". Chart amendments without NA aren't flagged.

`approach_na` is built in: if your `config.yaml` doesn't list it, it is added
with these defaults (list it with `severity: "off"` to turn it off).

### Departure airport NOTAMs

The departure airport's NOTAMs go through the same categories, ignore list,
priority headings, closed-runway hiding and collapsed info list as the
destination's, for scheduled departure to 60 minutes after
(`notams.departure` in `config.yaml`). Flagged ones are listed in the leg's
flags and the alert under "NOTAMs ATL (departure)". This is a list only:
the takeoff alternate check is unchanged.

**What the page shows.** Under each leg, the NOTAMs listed are only the
destination NOTAMs that match a category (not set to off) and are in effect
from `window_before_eta_minutes` before to `window_after_eta_minutes` after
ETA. Cancelled NOTAMs, their NOTAMC records and, for US airports, the
international copies of domestic NOTAMs are dropped first. Below that, two
collapsed lists show **every** NOTAM in effect around ETA at the destination
and around departure at the origin, matched or not, so nothing is hidden.

**Equipment exceptions.** `notams.equipped` lists equipment the aircraft
always has (default: radio altimeter, GPS/GNSS, RNAV). A "PROCEDURE NA
EXCEPT FOR ACFT EQUIPPED WITH ..." phrase naming one of these is ignored
when matching categories, so it isn't flagged; the NOTAM still appears in
the full list. NA with no exception, or with other equipment (ADF, DME...),
is still flagged.

**Ignored NOTAMs.** `notams.ignore` is a list of patterns for NOTAMs that
are never flagged (default: VTOL-only items such as "AD AP CLSD TO V-22
VTOL", STOVL, tiltrotor). They still appear in the full list. The same
patterns also hide matching FAA airport status (ATC) entries.

**Priority order.** Flagged NOTAMs are listed under headings, on
the page and in the alert, in the order of `notams.priority`: airport
closures, runway closures, runway length changes, approach restrictions
(ILS, approach/runway lights, RVR, navaids, GPS), SID/STAR restrictions,
then everything else. Each group lists its categories; a NOTAM in several
goes in its highest group. Only headings that have NOTAMs are shown.

**Closures.** Runway and airport closures are bold red on the page and
start with "⛔ CLOSED" in the alert. When a runway is closed for the whole
window around ETA, other flagged NOTAMs for that runway (either end: a
closure of 8L/26R covers 8L and 26R items) are left out of the flagged list
and the alert, and marked "(hidden: RWY 8L/26R closed)" in the full list.
A whole-airport closure hides all other flagged NOTAMs the same way. A NOTAM
naming another runway too, or no runway, always stays. Partial closures
hide nothing: part of the runway ("FIRST 1000FT CLSD"), some aircraft or
operations ("CLSD TO ...", "EXC PPR", "FOR ARR"), or certain hours ("DLY",
"0200-0400", days of the week); "EXC XNG" still counts as closed. This is
display only: the alternate, Exemption 10332, takeoff alternate and
Canadian checks see every NOTAM as before.

A NOTAM's time window is its start and end. Time-of-day schedules in the
text ("DLY 0400-1100") aren't read, so such a NOTAM shows for its whole
period. Edge lights, PAPI/VASI and REIL are not matched.

To see what would be flagged at an airport right now, run
`python -m pretrip.notams KATL` in the container console; it lists each
match with its severity and categories.

## Ops-spec rules

On top of the 1-2-3 check (all values in `config.yaml` under `weather`):

- **Thunderstorms** (TS, TSRA, VCTS, +TSRA...) in any TAF group overlapping
  the ETA window (TEMPO and PROB included), in TAF remarks, or in the current
  METAR including its remarks make an alternate required. `TSNO` (sensor not
  available) is not counted.
- **Exemption 10332** is checked whenever the 1-2-3 rule says alternate
  required. CAT I: lowest ceiling in the window at least 1000 ft, lowest
  visibility at least 3 SM, no thunderstorms, and an operational CAT I
  approach with minimums of 200 ft and RVR 2400 (or 1/2 SM) or lower. CAT
  II/III: same, but visibility at least 2 SM and an operational CAT II/III
  approach. The page lists every test with PASS or FAIL.
- The approach must not be knocked out by an ILS/glideslope or runway
  closure NOTAM from departure through the ETA window. If an ILS NOTAM
  can't be tied to a runway, the approach is not relied on and the page says
  so. If NOTAMs aren't being checked, the exemption isn't applied
  (`require_notam_check`).

- **Takeoff alternate**: required when the flight could not return to the
  departure airport with CAT I minimums. The departure TAF (from departure
  to 1 hour after) and, close to departure, the METAR are compared with the
  lowest operational CAT I approach at the departure airport from the
  `approaches` table (ILS/runway closure NOTAMs take an approach out). With
  no approach data it uses `default_minimums` and says so. Thunderstorms at
  the departure airport are a note only unless `thunderstorms_require` is
  true. Settings under `takeoff_alternate` in `config.yaml`.

- **Canadian destinations** get both the 1-2-3 rule and the Canadian "no
  alternate required" rule, and the more restrictive result wins
  (`weather.canada.mode`). The Canadian rule runs from 1 hour before to 1 hour
  after ETA: no fog (FG in any TAF group, TEMPO/PROB included), no
  visibility below 3 SM, no freezing rain/drizzle or ice pellets, ceiling at
  least FAF altitude + 1000 ft with 3 SM or MDA + 1500 ft with 6 SM (FAF/MDA
  in feet MSL from `approaches`; TAF ceiling + field elevation is compared),
  and at least 2 operational runways. Runways come from the free
  [OurAirports](https://ourairports.com/data/) list (downloaded once a month
  into `data/`, not an official source) minus runways closed by NOTAM; you
  can override the count per airport. "Risk" is judged from the TAF only.
  Thunderstorms still require an alternate. Exemption 10332 is not used in
  Canada.

### Approach data

The exemption, the takeoff alternate check and the Canadian rule need each
airport's approaches. **You fill these in on the page**: open **Approaches and
minimums**, then add, edit or delete approaches (airport, name, runway, CAT I /
CAT II/III / Other, DA, RVR or visibility, and FAF / MDA in feet MSL for the
Canadian rule). CAT I needs a DA and an RVR or visibility; the page refuses
anything else and unknown airports. Airports not listed are treated as having
no approach data: no exemption there, and default takeoff minimums.

The table is saved in `data/approaches.json` (written to a temp file and then
renamed, so a crash never leaves it half-written). It lives in the data
folder, so it survives image updates, **as long as the data folder is
mapped** (`/data` on Unraid, `./data` in docker-compose). Back that folder up
along with `config.yaml`.

`approaches:` in `config.yaml` still works. On first start everything there
is copied into the page's table, and any approach you add there later is
copied in on the next check. After that the page wins: if the page and
`config.yaml` list the same airport and approach name, the page's numbers are
used, and an approach deleted on the page stays deleted. The app never
writes `config.yaml`. If `data/approaches.json` gets damaged, the app logs a
warning and uses `config.yaml`'s approaches until it is fixed.

Why not automatic: the FAA's free coded procedure data (CIFP) describes the
approach paths but not landing minimums, and the d-TPP download is the chart
PDFs plus an index of chart names. Minimums are only printed on the charts,
and your company charts can differ from FAA charts anyway. The chart index
could later be used to list which ILS and CAT II/III approaches exist at an
airport, but the minimums would still come from you.

## D-ATIS

From [atis.info](https://atis.info), a third-party service that needs no key
or setup. It says of itself: "Do not use for real world flight planning or
navigation." **Supplemental only**: never the sole source, confirm on
frequency. Turn it off with `atis: enabled: false` in `config.yaml`.

About 75 larger US airports have D-ATIS there; Canadian ones do not. To see
what the app gets and reads out of it, run `python -m pretrip.datis KATL` in
the container console.

For legs departing within `atis.within_hours` (12) the page shows, for both
airports, the letter, time, landing and departing runways, approaches in use
and the full text. Airports with separate arrival and departure ATIS use the
one that fits. The compact alert gets the letter, time,
runways, wind, altimeter and temperature; the full message has the whole
broadcast under each airport's weather (turn off with `atis.in_alert`).

- **It never holds or changes an alert.** No D-ATIS at the airport, a
  timeout or a rate limit leaves the line out of the alert and puts a short
  note on the page. ATIS adds no flags, and the alternate, takeoff alternate
  and NOTAM checks don't use it. A change of runway or approach does count as
  a [significant change](#snapshot-lock-and-re-check) after the alert.
- **Runways are read from the text by pattern**, and wording varies, so they
  can be missed or wrong. Sentences about closures, outages, hold short and
  the like are skipped. Anything not found shows as "not recognized"; the full
  text is always on the page. Tweak the patterns under `atis: patterns:`.
- **Status**: each ATIS is marked by its own time (Zulu) against the clock.
  - **Current**: issued since the last :50, mid-hour updates included. The
    next hour's ATIS usually comes out from :50 to :00.
  - **Update pending**: it is between :50 and :00 and this is still last
    hour's ATIS. Also used past :00 while the ATIS is no more than an hour old
    (a 1345Z update at 1405Z).
  - **Expired**: it is past :00 and the ATIS is more than an hour old. Common
    overnight, when a tower is closed.

  The cutoffs are `new_hour_minute` (50) and `expired_minute` (0). The alert
  gives the status with the time it was checked, because a locked alert goes
  out about 10 minutes later. The status is information only, like the rest.
- **Requests**: an airport is asked again after `cache_minutes` (10), or
  `recheck_minutes` (2) while its ATIS isn't current. The app
  stays under 20 requests a minute and 1000 a day, waits as long as the
  service asks after HTTP 429, and stops asking for a while after an outage.
  Answers are kept in memory only, at most 24 hours.
- **Other services** can be added as a class in `pretrip/datis.py`
  (`PROVIDERS`) and chosen with `atis: provider:`.
- **For later use in code**: `check_leg()` returns
  `rep["atis"]["destination"]["runways"]` (and `["departure"]`) as
  `{"arrivals": ["27L"], "departures": ["4R"], "approaches": [{"runway": "27L", "types": ["ILS"]}]}`.

## Test flights

Open **Add a test flight** on the page to add a flight by hand (flight
number, airports, local departure date and times). Test flights are stored in
`data/test_flights.json`, separate from your schedule feed, are marked TEST,
and get alerts like real legs, so a flight departing in about an hour is an
easy way to try the whole thing. Remove them with their **Remove** button.

## TAF coloring

On the page, each TAF group (the initial forecast, FM, BECMG, TEMPO,
PROB30/40) is on its own line. Groups that overlap the ETA window are
shaded by what that group alone gives under the 1-2-3 values: green with
"✓ OK", yellow with "▲ NEAR" (near minimums), red with "✖ ALT" (alternate
required; thunderstorms in the group count too). TEMPO and PROB groups
follow the `tempo` / `prob` settings ("near" caps them at NEAR; "ignore"
still shades them but marks them "not counted"). Groups outside the window
are grey. Hover over a group for its times and why. The shading is per group
and by the 1-2-3 values only; the headline badge above is the overall answer
(Exemption 10332, Canadian rule and METAR included). Colors are in
`weather.taf_highlight.colors`; `enabled: false` shows the plain TAF. If the
TAF text can't be lined up with its decoded groups, it is shown plain.

## Flights beyond the TAF

TAFs only reach about 24 to 30 hours ahead. For a later ETA the page says
"No forecast available yet for this ETA" and shows, clearly labeled, the
current METAR checked against your minimums and the latest TAF for
reference. Neither is a forecast for your arrival time.

## How the schedule is read

Each trip is one calendar event. In the description, each duty day starts
with `Rpt- HHMM DDMON`, followed by legs like
`DL530  ATL-DEN  14:08-15:29  75D`. Leg times are local to each airport and
converted to UTC using each airport's time zone. Year comes from the event
date (December trips running into January are handled). Legs that start with
`DD` or `D` are treated as deadheads: shown, but not alerted. Events without
legs (vacation, training, days off) are skipped. Hotel and layover lines are
ignored.

## How fresh the schedule is

Both pages show two times, in Central:

- **Last successful schedule fetch**: when the app last read the calendar
  feed. If the latest try failed, a red line says when and why, and the
  schedule from the last good fetch stays in use.
- **MiCrew data as of**: how old the data in the calendar is. It is the newest
  `This data imported on 16Dec at 13:58 (GMT -06:00)` line in any event. If
  the feed has no such line, the calendar's own `LAST-MODIFIED` is used, then
  `DTSTAMP`, and the page says which one it was.

A recent fetch with old MiCrew data means the calendar itself has not been
updated from MiCrew since then.

## Synced schedule page

The **Synced schedule** link (next to *Refresh now*, and in the page
footer) opens `/schedule`: everything the app read from the feed in its last
sync, so you can check it against MiCrew. It shows:

- when the feed was last read successfully, how old the MiCrew data in it is
  (see *How fresh the schedule is* below), the last error if any, and a
  **Sync now** button;
- every event from yesterday on (`show past too` for older ones): title,
  report and release times from the calendar event (local and Z), and for
  trips each leg with its duty (Rpt day and report time), date, flight,
  route, local and Zulu departure/arrival, equipment and deadhead prefix;
- test flights, marked TEST;
- the raw description text of each event, line by line: report lines bold,
  legs green, layover/hotel lines grey, and lines the parser did not
  understand or skipped (unknown airport, no `Rpt-` line before a leg, a
  flight line in an unexpected format) in red. Events with such lines are
  outlined red and open, and the count is at the top of the page.

Known harmless lines stay visible but grey, with the reason beside them: the
MiCrew export time, the `TOTALS` header and pay lines such as
`21:11TL 16:49BL 04:22CR00:00M/U` (any times, labels, tabs or spaces). For
other harmless lines, add regexes to `schedule: ignore_lines:` in
`config.yaml`, for example `ignore_lines: ["^\\s*CREW\\s*:"]`.

If the first `Rpt-` time of a trip differs from the calendar event's start
time, a grey note says so. The app always uses the `Rpt-` line (local time at
the first departure airport). The feed address is never shown on the page or
in the log.

## Reading the log

The log answers "why did I get no alert?". For one flight it looks like this:

```
snapshot of DL638-DEN-ATL-202612241510 held: NOTAM pulls still coming, will wait until 1420Z at the latest
alert state of DL638-DEN-ATL-202612241510: new -> locked (snapshot for departure 1510Z, send at 1410Z)
snapshot of DL638-DEN-ATL-202612241510 done for the 1510Z departure
ntfy accepted "DL638 DEN-ATL: no flags" to ntfy.sh (612 bytes): HTTP 200, id hwQ2YpKdmg
alert state of DL638-DEN-ATL-202612241510: locked -> alerted (reference departure 1510Z)
alert sent for DL638-DEN-ATL-202612241510
```

- **ntfy accepted** has the message id from ntfy's answer. If the phone did
  not show that message, the app and ntfy.sh did their part and it got lost on
  the way to the phone. ntfy.sh keeps messages for about 12 hours: open your
  topic in a browser and look for it.
- **ntfy send failed** has ntfy's answer or the kind of network error. Each
  send gets up to three tries within seconds (only one if ntfy rejects the
  message). An alert that still failed stays waiting and is tried again every
  minute. A success answer without a message id counts as failed too.
- **no alert for ...** says why a leg was skipped (deadhead, nothing flagged).
- **feed: ...** lines are about flights in the next 36 hours that moved,
  appeared or disappeared in the calendar. While a flight that is close to
  departure is missing, the feed is read every
  `refresh_minutes_near_departure` minutes, so its alert isn't late if it
  comes back.

The ntfy topic, tokens and the feed address are never logged.

## Development

```sh
pip install -r requirements-dev.txt
pytest
```

Tests use a fake schedule in `tests/fixtures/` and need no network.

### Version

The page footer shows the version, for example `0.11.0+3f2c1ab`: the number
in the `VERSION` file, then the commit the image was built from (the GitHub
Actions build passes it as `GIT_SHA`; a run from a git checkout reads it from
git). If neither is available it shows `dev`. Setting `APP_VERSION` in the
container replaces the whole string.

To bump it, edit `VERSION` in the change that should get a new number
(third number for fixes, middle number for new features) and merge to main.
The commit part changes on every build by itself, so two images with the
same number can still be told apart.
