"""SQLite storage for grill states, alerts, and app settings.

Uses the stdlib sqlite3 with a lock + WAL so the async poller (single writer)
and the web readers (many) coexist safely.
"""
import json
import sqlite3
import threading
import time

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    grill_temp INTEGER,
    grill_set_temp INTEGER,
    p1_temp INTEGER,
    p2_temp INTEGER,
    p1_target INTEGER,
    p2_target INTEGER,
    module_on INTEGER,
    is_fahrenheit INTEGER,
    raw TEXT
);
CREATE INDEX IF NOT EXISTS idx_states_ts ON states(ts);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def init(db_path: str) -> None:
    global _conn
    _conn = sqlite3.connect(db_path, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA synchronous=NORMAL")
    with _lock:
        _conn.executescript(_SCHEMA)
        _conn.commit()


def insert_state(state: dict) -> None:
    row = (
        time.time(),
        state.get("grillTemp"),
        state.get("grillSetTemp"),
        state.get("p1Temp"),
        state.get("p2Temp"),
        state.get("p1Target"),
        state.get("p2Target"),
        1 if state.get("moduleIsOn") else 0,
        1 if state.get("isFahrenheit") else 0,
        json.dumps(state),
    )
    with _lock:
        _conn.execute(
            "INSERT INTO states (ts, grill_temp, grill_set_temp, p1_temp, p2_temp,"
            " p1_target, p2_target, module_on, is_fahrenheit, raw)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            row,
        )
        _conn.commit()


def latest_state() -> dict | None:
    with _lock:
        cur = _conn.execute("SELECT raw FROM states ORDER BY ts DESC LIMIT 1")
        r = cur.fetchone()
    return json.loads(r["raw"]) if r else None


def history(hours: float = 24) -> list[dict]:
    since = time.time() - hours * 3600
    with _lock:
        cur = _conn.execute(
            "SELECT ts, grill_temp, grill_set_temp, p1_temp, p2_temp,"
            " p1_target, p2_target FROM states WHERE ts >= ? ORDER BY ts ASC",
            (since,),
        )
        rows = cur.fetchall()
    return [dict(r) for r in rows]


def insert_alert(kind: str, message: str) -> None:
    with _lock:
        _conn.execute(
            "INSERT INTO alerts (ts, kind, message) VALUES (?,?,?)",
            (time.time(), kind, message),
        )
        _conn.commit()


def recent_alerts(limit: int = 50) -> list[dict]:
    with _lock:
        cur = _conn.execute(
            "SELECT ts, kind, message FROM alerts ORDER BY ts DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
    return [dict(r) for r in rows]


# --- settings (key/value app config, set via the onboarding wizard) ---

def get_setting(key: str) -> str | None:
    with _lock:
        cur = _conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        r = cur.fetchone()
    return r["value"] if r else None


def set_setting(key: str, value: str) -> None:
    with _lock:
        _conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        _conn.commit()


def all_settings() -> dict[str, str]:
    with _lock:
        cur = _conn.execute("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in cur.fetchall()}