"""App settings: DB-backed, falling back to env/config defaults.

Resolution order for every key: the ``settings`` DB table first (written by the
onboarding wizard), then the env/config default. That means an existing
``.env`` deploy keeps working untouched, while a fresh clone lands in the setup
wizard (no board_id, no password) until the user completes onboarding.

The session-signing secret is generated once on first run and persisted, so
session tokens are bound to this installation.
"""
import secrets

from . import config, db

_DEFAULTS = {
    "board_id": "",
    "grill_model": "",
    "control_board": "",
    "relay_url": "wss://socket.dansonscorp.com",
    "control_enabled": "true",
    "session_secret": "",
    "password_hash": "",
}

_TRUTHY = {"1", "true", "yes", "on"}


def init() -> None:
    """Mint the session secret on first run (idempotent)."""
    if not db.get_setting("session_secret"):
        db.set_setting("session_secret", secrets.token_hex(32))


def _default(key: str) -> str:
    # Env/config defaults are read live from the config module so a changed
    # environment is reflected until the wizard writes an explicit DB value.
    if key == "board_id":
        return config.BOARD_ID or ""
    if key == "grill_model":
        return config.GRILL_MODEL or ""
    if key == "control_board":
        return config.CONTROL_BOARD or ""
    if key == "relay_url":
        return config.RELAY_URL or _DEFAULTS.get(key, "")
    if key == "control_enabled":
        return getattr(config, "CONTROL_ENABLED", "true")
    return _DEFAULTS.get(key, "")


def get(key: str) -> str:
    v = db.get_setting(key)
    if v is not None:
        return v
    return _default(key)


def get_bool(key: str) -> bool:
    return get(key).strip().lower() in _TRUTHY


def set(key: str, value) -> None:
    db.set_setting(key, str(value))


def has_password() -> bool:
    return bool(get("password_hash"))


def is_onboarded() -> bool:
    return has_password() and bool(get("board_id").strip())


def session_secret() -> str:
    return get("session_secret")


def control_enabled() -> bool:
    return get_bool("control_enabled")