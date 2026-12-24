# meat-monitor

Self-hosted temps, alerts, and dashboards for Wi-Fi pellet smokers (Pit Boss,
Louisiana Grills). Runs in Docker, logs live telemetry, graphs it, alerts when a
probe hits its target, and lets you control the grill from a browser. No hardware
swap.

It talks to the grill through the vendor's cloud relay but needs **no account and
no pairing** — only your grill's board_id (below). Self-hosted means your data and
your grill's credential stay on your network.

## What it does

- **Logging** polls the grill every `POLL_INTERVAL` seconds (default 10) and
  writes grill temp, setpoint, and both meat-probe temps to SQLite.
- **Dashboard** at `http://<host>:<port>`: live temps, a 24h history chart,
  controls, and an alert feed. Password-protected (see Setup).
- **Control** set grill temperature, set probe targets, light / turn off the grill.
- **Alerts** when a probe reaches its target. Recorded to the dashboard always;
  optionally pushed to ntfy and/or a webhook.
- **Metrics** a Prometheus endpoint (`/metrics`) for Grafana and fleet monitoring.

## Supported grills

Anything on the Dansons / Pit Boss cloud platform that
[pytboss](https://github.com/dknowles2/pytboss) supports — **147 models** across
the Pit Boss and Louisiana Grills lines. The setup wizard ships with the full
catalog; pick your model or type it.

## How it connects

The grill's WiFi control board (an ESP32) phones home to the vendor relay
(`socket.dansonscorp.com`). meat-monitor joins that relay's room for your grill
and speaks the same JSON-RPC protocol the official app uses.

The relay is **unauthenticated**: the board_id *is* the credential. Whoever knows
it can read and control that grill. That is a vendor design flaw we cannot fix, so
treat your board_id like a password. It lives in your gitignored `.env` (or the
settings DB), is never committed, and is masked in the UI.

The board_id cannot be read over local WiFi — this firmware exposes no HTTP/RPC
control interface on the LAN — so the cloud relay is the only remote path.

## Finding your board_id

The **board_id** is the name your grill advertises over Bluetooth. Louisiana
Grills units look like `LBL-XXXXXXX`; Pit Boss units look like
`PBV2-xxxxxxxxxxxx` (twelve hex chars, normally the control module's MAC).

Three ways to find yours:

1. **Official app (easiest).** Open the Louisiana Grills or Pit Boss app and run
   its Bluetooth / device scan. The grill's advertised name (its board_id) appears
   there. The module advertises even while the grill is powered off.
2. **Any BLE scanner.** Stand near the grill and scan with nRF Connect, LightBlue,
   or similar; look for the advertised name in the format above.
3. **From a paired phone (advanced).** The app keeps it in a local SQLite DB
   (`Grills.controller_name`); on Android with USB debugging you can pull it from
   the app's data directory.

## Setup

First run lands in a one-time setup wizard:

1. **Create an admin password.** It protects the dashboard and the control API.
   It is stored hashed (PBKDF2) and cannot be recovered — lose it and you must
   wipe the data volume and start over.
2. **Enter your board_id and pick your model** from the catalog, unless you set
   them in `.env` (then the wizard only asks for the password).

After setup, the dashboard and every API route require a login session. The
`/metrics` endpoint stays open so Prometheus can scrape it without credentials.

To reset everything: stop the container, delete the `grill-data` volume, restart.

## Quick start

```bash
cp .env.example .env      # optionally set BOARD_ID, GRILL_MODEL, alert hooks
docker compose up -d --build
# open http://<host>:8096 and finish the setup wizard
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `BOARD_ID` | *(empty)* | Grill board_id. Set in `.env` or the setup wizard. |
| `GRILL_MODEL` | *(empty)* | Grill model. Set in the wizard or `.env`. |
| `CONTROL_BOARD` | auto | Pin the control board generation. |
| `RELAY_URL` | `wss://socket.dansonscorp.com` | Cloud relay endpoint. |
| `CONTROL_ENABLED` | `true` | `false` = read-only mode (control endpoints off). |
| `POLL_INTERVAL` | `10` | Seconds between state polls. |
| `GET_STATE_TIMEOUT` | `8` | Seconds before a poll gives up. |
| `ALERT_NTFY_TOPIC` | empty | ntfy topic for push alerts. |
| `ALERT_WEBHOOK_URL` | empty | Webhook URL for alerts. |
| `ALERT_COOLDOWN` | `600` | Min seconds between repeat alerts per probe. |
| `HOST_PORT` | `8096` | Host port for the dashboard. |

`BOARD_ID`, `GRILL_MODEL`, and `CONTROL_BOARD` are also captured by the setup
wizard and persisted in the settings DB, so they survive container rebuilds;
`.env` seeds them on first run.

## Security

- **board_id is a secret.** The relay is unauthenticated, so anyone who has it can
  control your grill. Keep it in `.env` (gitignored); it is masked in the UI.
- **Read-only mode.** Set `CONTROL_ENABLED=false` to disable every control
  endpoint. Temps still log and graph.
- **Ignition is confirmed.** "Light grill" needs an explicit confirmation in the
  UI *and* a server-side `confirm` flag, so a stray request cannot start a fire.
- **Sessions** are signed, HttpOnly, SameSite cookies with a 30-day expiry.

## Alerts

- **ntfy:** install the ntfy app (iOS/Android), subscribe to your topic, set
  `ALERT_NTFY_TOPIC`. Alerts push instantly.
- **Webhook:** set `ALERT_WEBHOOK_URL`. It receives
  `POST {"kind": "probe_reached", "message": "..."}`.
- Alerts are always shown on the dashboard and stored in the database.

## Soft pause (basting)

Opening the lid dumps heat, and the controller feeds extra pellets to recover,
which overshoots when you close it. **Pause** drops the grill to its minimum
temperature while the lid is open so the controller coasts instead of chasing the
dip. After 5 minutes it auto-resumes and restores your setpoint; **Resume now**
does it early.

What pause does, and its limits:

- It **reduces** pellet feeding, it does not stop it. An open lid can still pull
  the grill below its minimum, and the controller will resume feeding to hold
  that minimum.
- It is a setpoint change, not a dedicated grill mode (this firmware has no pause
  command). Setting a new temperature, or powering the grill off from the
  dashboard, cancels the pause so the timer cannot later override your change.
- If the grill is unreachable when the timer ends, meat-monitor keeps the pause
  and retries, and sends you an alert. If it is still unreachable 10 minutes
  later, it gives up and alerts that your setpoint was **not** restored.
- On a Celsius grill the hold temperature is converted to Celsius (the catalog
  minimum is in Fahrenheit), and a pause never raises your setpoint.
- **On/off is detected.** The grill reports a power flag that meat-monitor
  decodes, so it knows whether the grill is fired on, not merely reachable. It
  refuses to start a pause on a grill that is known to be off, and an
  auto-resume sends nothing to one that is known to be off (it clears the pause
  and alerts instead). Until the flag is known it falls back to reachability.
  Powering off from the dashboard does cancel the pause.

## Metrics + Grafana

`GET /metrics` (open, no auth) exposes `grill_temp_fahrenheit`,
`grill_set_temp_fahrenheit`, `grill_probe_temp_fahrenheit{probe}`,
`grill_probe_target_fahrenheit{probe}`, `grill_connected` (0/1 relay link), and
`grill_on` (0/1 power state, absent until the flag is known).
Values are normalized to Fahrenheit even if the grill reports Celsius. Scrape it
with any Prometheus.

A ready-made Grafana dashboard is generated by `grafana_dashboard_builder.py`,
which validates every query first and reads the API key from stdin:

```bash
GRAFANA_URL=http://localhost:3000 PROMETHEUS_URL=http://localhost:9090 \
  python3 grafana_dashboard_builder.py < /path/to/grafana_api_key
```

## Notes

- When the grill is off the relay may keep returning the last known state, so
  the dashboard labels those temps as last known. The power state itself is the
  `grill_on` metric (absent until known) and the dashboard's power pill;
  `grill_connected` is only the relay link, and probe temps going `null` are a
  liveness hint.
- Control commands are sent to the grill. "Light grill" starts a fire. Use care.
- State is stored in SQLite at `/data/grill.db` in a Docker volume (`grill-data`),
  so it survives container rebuilds.

## Development

Run the test suites (in-process; no grill or network needed). `prometheus_client`
is stubbed if it is absent:

```bash
pip install fastapi httpx2
python tests/test_auth.py     # auth + onboarding
python tests/test_pause.py    # soft-pause behaviour
```

`httpx2` is the HTTP client Starlette's `TestClient` uses; plain `httpx` is
deprecated there.

## Credits

- Built on [pytboss](https://github.com/dknowles2/pytboss) by David Knowles
  (Apache License 2.0), a Python library for the Pit Boss / Dansons platform.
- The relay and wire protocol were reverse-engineered from the Louisiana Grills /
  Pit Boss mobile app and cloud API; the community ecosystem (ha-pitboss,
  openkb-pitboss-controller, and others) charted the same ground.
- "Louisiana Grills" and "Pit Boss" are trademarks of their respective owners.
  This project is not affiliated with or endorsed by Dansons / Outdoor Brands.

## License

MIT — see [LICENSE](LICENSE).