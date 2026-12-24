# meat-monitor

**Version 0.1.0** (early release)

Self-hosted temps, alerts, and dashboards for Wi-Fi pellet smokers (Pit Boss,
Louisiana Grills). Runs in Docker, logs live telemetry, graphs it, alerts when a
probe hits its target, and lets you control the grill from a browser. No hardware
swap.

It talks to the grill through the vendor's cloud relay but needs **no account and
no pairing** — only your grill's board_id (below). Self-hosted means your data and
your grill's credential stay on your network.

> **Not an official product.** This project is not affiliated with Louisiana
> Grills, Pit Boss, or Dansons, and you use it at your own risk. Read the
> [Disclaimer](#disclaimer) before you connect it to your grill.

## Getting started

meat-monitor runs in a **Docker container**. There is no installer and no phone
app: you run the container on a computer that stays on, then open the dashboard
in a browser.

**You need:**

- A computer that stays on while you cook (a home server, NAS, mini PC, or
  similar) with internet access.
- [Docker](https://docs.docker.com/get-docker/) with Docker Compose, and `git`.
- A [supported grill](#supported-grills), already connected to your Wi-Fi with
  the official app.
- Your grill's **board_id**. See [Finding your board_id](#finding-your-board_id).

**Steps:**

1. **Download it.**

   ```bash
   git clone https://github.com/4claps/meat-monitor.git
   cd meat-monitor
   ```

2. **Create your settings file.** The defaults work, so you don't have to edit it.

   ```bash
   cp .env.example .env
   ```

3. **Build and start the container.**

   ```bash
   docker compose up -d --build
   ```

4. **Open the dashboard** at `http://<computer's address>:8096`, or
   `http://localhost:8096` on the same computer.

5. **Finish the setup page.** Create an admin password, enter your board_id, and
   pick your model. Do this right away: until a password is set, anyone on your
   network can open the setup page.

6. **Check it.** Turn the grill on and compare the temperatures with the grill's
   own display before you rely on them.

**Keep it on your home network.** The dashboard can control a fire and uses plain
HTTP, so don't open its port to the internet. For access away from home, use a VPN.

**Only want to watch temperatures?** Set `CONTROL_ENABLED=false` in `.env` before
step 3 to turn off every control.

**Useful commands:**

| To do this | Run |
|---|---|
| See the logs | `docker compose logs -f` |
| Stop it | `docker compose down` |
| Update it | `git pull && docker compose up -d --build` |
| Start over (**erases your password and history**) | `docker compose down -v` |

The password is stored hashed (PBKDF2) and can't be recovered. If you lose it, you
have to start over.

## What it does

- **Logging** polls the grill every `POLL_INTERVAL` seconds (default 10) and
  writes grill temp, setpoint, and both meat-probe temps to SQLite.
- **Dashboard** at `http://<host>:<port>`: live temps, a 24h history chart,
  controls, and an alert feed. Password-protected
  (see [Getting started](#getting-started)).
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
- **Login.** After setup, the dashboard and the control API require a login. The
  `/metrics` endpoint stays open so Prometheus can scrape it without credentials;
  it never exposes the board_id.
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
python tests/test_module_on.py             # on/off detection
python tests/test_pytboss_integration.py   # needs: pip install -r requirements.txt
```

`httpx2` is the HTTP client Starlette's `TestClient` uses; plain `httpx` is
deprecated there.

## Credits

- Built on [pytboss](https://github.com/dknowles2/pytboss) by David Knowles
  (Apache License 2.0), a Python library for the Pit Boss / Dansons platform.
- The relay and wire protocol were reverse-engineered from the Louisiana Grills /
  Pit Boss mobile app and cloud API; the community ecosystem (ha-pitboss,
  openkb-pitboss-controller, and others) charted the same ground.

## Disclaimer

**No affiliation.** meat-monitor is an independent hobby project. It is not
affiliated with, authorized, sponsored, or endorsed by Louisiana Grills, Pit Boss,
Dansons, or any of their parent companies, subsidiaries, or affiliates. In this
project, "LG" means Louisiana Grills; it has no connection to LG Electronics. All
product names and trademarks belong to their respective owners and are used only
to say which grills this software works with.

**Use at your own risk.** This software can light a fire and change the
temperature of a real grill. It is not a safety device. Never leave a lit grill
unattended, follow your grill's manual, and check food with a separate
thermometer. Using it may affect your grill's warranty, and it may stop working at
any time if the manufacturer changes its service.

**No warranty or liability.** The software is provided "as is", without warranty
of any kind. To the fullest extent permitted by law, the authors and contributors
are not liable for any claim, loss, or damage arising from its use, including
property damage, fire, injury, illness, spoiled food, or damage to your grill. See
the [LICENSE](LICENSE) for the full terms.

## License

MIT — see [LICENSE](LICENSE).