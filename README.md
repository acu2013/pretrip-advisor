# Pre-trip advisor

> **Planning aid only.** This tool does not replace your dispatch release,
> official weather and NOTAM sources, company flight planning, or ATC.
> It can be wrong, late, or incomplete. Always verify with official sources.

Reads your crew schedule from an iCal feed and, for each upcoming leg, shows:

- **Destination weather**: TAF and METAR from aviationweather.gov, checked
  against alternate-required thresholds (default 1-2-3 rule: ceiling below
  2000 ft or visibility below 3 SM from 1 hour before to 1 hour after ETA),
  plus a "near minimums" buffer.
- **Destination NOTAMs** from the FAA, filtered to runway closures,
  ILS/glideslope out of service, and degraded runway condition codes.
- **ATC delays** (ground stops, ground delay programs, arrival/departure
  delays, closures) at both airports, from the FAA NAS Status feed. This is
  the current picture, not a forecast.

About an hour before each departure it sends an alert through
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

## Settings

**All tuning lives in [`config.yaml`](config.yaml)**: alternate-required
ceiling and visibility, the ETA window, near-minimums buffer, how TEMPO and
PROB groups count, NOTAM filter patterns, the RWYCC flag level, which
airports get ATC checks, and alert lead time and channel. Each setting is
commented.

**Secrets live in `.env`** (never committed):

| Variable | What it is |
|---|---|
| `FEED_URL` | Your schedule's iCal link. Treat it like a password. |
| `NOTAM_PROVIDER` | `nms`, `legacy` or `none` (see below) |
| `FAA_CLIENT_ID`, `FAA_CLIENT_SECRET` | FAA API credentials |
| `NTFY_TOPIC`, `NTFY_TOKEN` | ntfy topic (use a long random name) and optional token |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram bot alerts |

### Alerts

- **ntfy** (easiest): install the ntfy app on your phone, subscribe to a long
  random topic name, put the same name in `NTFY_TOPIC`. Anyone who knows the
  topic can read it, so keep it random. Use the **Send test alert** button on
  the page to check.
- **Telegram**: create a bot with @BotFather, send it a message, get your chat
  id, set `channel: telegram` in `config.yaml`.

Each leg is alerted once (remembered in `data/alerts_sent.json`). Deadheads
are not alerted unless `include_deadheads: true`.

### NOTAM API access

The FAA is moving from the old NOTAM API (external-api.faa.gov, keys from
api.faa.gov) to the NOTAM Management Service (NMS) API, which needs access
requested from the FAA (see faa.gov/about/initiatives/notam). Both are
supported; set `NOTAM_PROVIDER` to the one you have credentials for. Until
then NOTAMs show as "not configured" and everything else still works.

## How the schedule is read

Each trip is one calendar event. In the description, each duty day starts
with `Rpt- HHMM DDMON`, followed by legs like
`DL530  ATL-DEN  14:08-15:29  75D`. Leg times are local to each airport and
converted to UTC using each airport's time zone. Year comes from the event
date (December trips running into January are handled). Legs that start with
`DD` or `D` are treated as deadheads: shown, but not alerted. Events without
legs (vacation, training, days off) are skipped. Hotel and layover lines are
ignored.

## Development

```sh
pip install -r requirements-dev.txt
pytest
```

Tests use a fake schedule in `tests/fixtures/` and need no network.
