"""Configuration from environment variables."""
import os


def _float(name: str, default: str) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _int(name: str, default: str) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return int(default)


# Grill identity (the board_id is the BLE/cloud device id; read from the app scan).
BOARD_ID = os.environ.get("BOARD_ID", "")
GRILL_MODEL = os.environ.get("GRILL_MODEL", "")
# Optional: pin the control board generation. Empty = let pytboss pick.
CONTROL_BOARD = os.environ.get("CONTROL_BOARD") or None
RELAY_URL = os.environ.get("RELAY_URL", "wss://socket.dansonscorp.com")
# Read-only kill switch. Set CONTROL_ENABLED=false to disable every control
# endpoint (temps still log and graph). The board_id is a credential, so this
# is the right default for anyone who only wants monitoring.
CONTROL_ENABLED = os.environ.get("CONTROL_ENABLED", "true")

# Polling. The grill also pushes state on its own; we poll as a reliable heartbeat.
POLL_INTERVAL = _float("POLL_INTERVAL", "10")
GET_STATE_TIMEOUT = _float("GET_STATE_TIMEOUT", "8")
# Ask the grill to push fast (every 5s for 5 min) this often, in seconds. 0 disables.
FAST_UPDATE_EVERY = _float("FAST_UPDATE_EVERY", "0")

# Storage
DB_PATH = os.environ.get("DB_PATH", "/data/grill.db")

# Web dashboard
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = _int("WEB_PORT", "8000")

# Alerts. Leave ntfy/webhook empty to keep alerts in the dashboard only.
ALERT_NTFY_TOPIC = os.environ.get("ALERT_NTFY_TOPIC", "")
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "")
# Minimum seconds between repeat alerts for the same probe (prevents spam).
ALERT_COOLDOWN = _float("ALERT_COOLDOWN", "600")