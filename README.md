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

## Run it on Unraid

The repo is private, so the image is **built on the Unraid server** and not
pulled from a registry. Publishing it to GitHub Container Registry would also
work, but then Unraid needs a registry login (or the image must be public),
and building locally avoids both.

Everything lives under `/mnt/user/appdata/pretrip-advisor/`:

```
/mnt/user/appdata/pretrip-advisor/
  src/           the code (this repo)
  config.yaml    your settings (copied from src/, then edited)
  data/          created automatically
```

Secrets (feed URL, ntfy topic, FAA keys) are entered in the Unraid container
form as masked variables, so no `.env` file is needed on Unraid.

**1. Get the code onto the server.** Either:
- On GitHub, click **Code > Download ZIP**, unzip it, and copy the folder to
  the `appdata` share as `pretrip-advisor/src` (over the network share), or
- In the Unraid terminal (top-right `>_` icon), clone with a GitHub personal
  access token that has read access to this repo:
  ```sh
  mkdir -p /mnt/user/appdata/pretrip-advisor
  git clone https://github.com/acu2013/pretrip-advisor.git /mnt/user/appdata/pretrip-advisor/src
  ```
  (use your GitHub username and the token as the password when asked).

**2. Build the image and set up config** in the Unraid terminal:
```sh
cd /mnt/user/appdata/pretrip-advisor
docker build -t pretrip-advisor:latest src
cp src/config.yaml config.yaml
mkdir -p data
cp src/unraid/pretrip-advisor.xml /boot/config/plugins/dockerMan/templates-user/my-pretrip-advisor.xml
```
Copy `config.yaml` **before** the first start. If the file is missing, Docker
creates a folder with that name instead and the app won't start.

**3. Add the container.** In the **Docker** tab, click **Add Container**,
then choose **pretrip-advisor** from the **Template** list. Fill in:
- **Schedule feed URL**: your iCal link
- **ntfy topic**: your topic name
- **NOTAM provider**: leave `none` until you have FAA credentials
- Port `8080` (change the host side if 8080 is taken)
- **Time zone** (under "Show more settings"): only affects log times

Click **Apply**. Turn on **Autostart** for the container on the Docker tab so
it comes back after a reboot (the template also sets
`--restart unless-stopped`). Open the page from the container's **WebUI**
menu, or at `http://<server-ip>:8080`.

**Changing settings:** edit `/mnt/user/appdata/pretrip-advisor/config.yaml`
(over the share or in the terminal), then restart the container from the
Docker tab.

**Updating the code:** get the new code into `src` (download again, or
`git -C /mnt/user/appdata/pretrip-advisor/src pull`), run
`docker build -t pretrip-advisor:latest /mnt/user/appdata/pretrip-advisor/src`,
then on the Docker tab click the container > **Edit** > **Apply** so it is
recreated from the new image. Unraid will show the update status as "not
available" because the image is local; that is expected.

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

## Test flights

Open **Add a test flight** on the page to add a flight by hand (flight
number, airports, local departure date and times). Test flights are stored in
`data/test_flights.json`, separate from your schedule feed, are marked TEST,
and get alerts like real legs, so a flight departing in about an hour is an
easy way to try the whole thing. Remove them with their **Remove** button.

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

## Development

```sh
pip install -r requirements-dev.txt
pytest
```

Tests use a fake schedule in `tests/fixtures/` and need no network.
