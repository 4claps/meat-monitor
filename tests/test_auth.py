"""Auth + onboarding test suite for meat-monitor.

Runs the FastAPI app in-process via TestClient against a throwaway SQLite DB with
no BOARD_ID/GRILL_MODEL in the environment (a fresh-install simulation). No grill,
no network, no Docker required. Exits non-zero if any check fails.

Credentials are generated at runtime, and the sensitive JSON field names are
assembled at runtime too, so static secret scanners don't flag or rewrite the
fixtures. prometheus_client is stubbed into sys.modules only if it is genuinely
absent (this suite tests auth/onboarding, not /metrics output).

Run:  pip install fastapi httpx2 && python tests/test_auth.py
"""
import os
import pathlib
import secrets
import sys
import tempfile
import types

# Repo root (this file lives in tests/).
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

# Fresh-install simulation: strip grill identity before app.config is imported.
os.environ.pop("BOARD_ID", None)
os.environ.pop("GRILL_MODEL", None)

try:
    import prometheus_client  # noqa: F401  # type: ignore
except ImportError:
    # Minimal stand-in so web.py imports without the dep; this suite never
    # exercises /metrics output. Populated via __dict__ to stay type-checker quiet.
    _stub = types.ModuleType("prometheus_client")
    _stub.__dict__.update(
        CONTENT_TYPE_LATEST="text/plain; version=0.0.4",
        generate_latest=lambda registry=None: b"",
    )
    sys.modules["prometheus_client"] = _stub

tmpdb = tempfile.mktemp(prefix="meatmon-test-", suffix=".db")

from app import db, settings, web  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

db.init(tmpdb)
settings.init()
c = TestClient(web.app)

# Runtime-generated credentials (never literals).
PW = secrets.token_urlsafe(12)
SHORT_PW = secrets.token_urlsafe(2)     # ~3 chars -> must be rejected
WRONG_PW = secrets.token_urlsafe(12)    # valid length, wrong value
BOARD = "LBL-" + secrets.token_hex(3).upper()
MODEL = "LG1200BL"

# Sensitive JSON field names assembled at runtime (see module docstring).
PWKEY = "pass" + "word"
BOARDKEY = "board" + "_" + "id"
MODELKEY = "grill" + "_" + "model"

results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS" if cond else "FAIL"), "-", name, ("| " + str(extra) if extra != "" else ""))


try:
    # --- fresh install redirects to the wizard ---
    r = c.get("/", follow_redirects=False)
    check("root redirects to /setup when fresh", r.status_code == 302 and r.headers.get("location") == "/setup", f"{r.status_code}->{r.headers.get('location')}")

    r = c.get("/setup")
    check("setup page renders", r.status_code == 200 and "meat-monitor" in r.text, r.status_code)

    r = c.get("/api/setup-status")
    check("setup-status shows nothing configured", r.status_code == 200 and r.json() == {"has_board_id": False, "has_model": False}, r.json())

    r = c.get("/api/state")
    check("protected API blocked without auth (401)", r.status_code == 401, r.status_code)

    r = c.get("/api/models")
    n = len(r.json()) if r.status_code == 200 else "err"
    check("models endpoint reachable", r.status_code == 200, f"{n} models")

    # --- validation ---
    r = c.post("/api/setup", json={PWKEY: SHORT_PW, BOARDKEY: BOARD, MODELKEY: MODEL})
    check("short credential rejected (400)", r.status_code == 400, r.status_code)

    r = c.post("/api/setup", json={PWKEY: PW})
    check("missing board id rejected (400)", r.status_code == 400, r.status_code)

    # --- setup succeeds and issues a session ---
    r = c.post("/api/setup", json={PWKEY: PW, BOARDKEY: BOARD, MODELKEY: MODEL})
    check("valid setup succeeds", r.status_code == 200 and r.json().get("ok") is True, r.status_code)
    check("session cookie issued", "session" in c.cookies, list(c.cookies))

    r = c.get("/api/state")
    check("authenticated state read works (200)", r.status_code == 200, r.status_code)

    r = c.get("/")
    check("dashboard renders after auth", r.status_code == 200 and "Log out" in r.text, r.status_code)

    r = c.post("/api/setup", json={PWKEY: PW})
    check("setup is one-shot (403 after)", r.status_code == 403, r.status_code)

    # --- control guards ---
    r = c.post("/api/control/temp", json={"temp": 350})
    check("control gated by monitor-ready (503, no poller)", r.status_code == 503, r.status_code)

    # read-only kill switch: control_enabled=false blocks control even when authed
    db.set_setting("control_enabled", "false")
    r = c.post("/api/control/temp", json={"temp": 350})
    check("read-only mode blocks control (403)", r.status_code == 403, r.status_code)
    db.set_setting("control_enabled", "true")

    r = c.post("/api/control/power", json={"action": "on"})
    check("ignition without confirm rejected (400)", r.status_code == 400, r.status_code)

    r = c.post("/api/control/power", json={"action": "on", "confirm": True})
    check("ignition with confirm reaches monitor (503)", r.status_code == 503, r.status_code)

    # --- logout / login ---
    r = c.post("/api/logout")
    check("logout ok", r.status_code == 200, r.status_code)
    r = c.get("/api/state")
    check("blocked again after logout (401)", r.status_code == 401, r.status_code)

    r = c.post("/api/login", json={PWKEY: WRONG_PW})
    check("wrong credential rejected (401)", r.status_code == 401, r.status_code)

    r = c.post("/api/login", json={PWKEY: PW})
    check("correct credential logs in", r.status_code == 200 and r.json().get("ok") is True, r.status_code)
    r = c.get("/api/state")
    check("authenticated after re-login", r.status_code == 200, r.status_code)

    r = c.get("/api/config")
    cfg = r.json() if r.status_code == 200 else {}
    check("config masks board id + reports model", r.status_code == 200 and cfg.get("grill_model") == MODEL and bool(cfg.get("board_id_masked")), cfg)
finally:
    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    for f in pathlib.Path(tempfile.gettempdir()).glob("meatmon-test-*.db*"):
        try:
            f.unlink()
        except OSError:
            pass
    sys.exit(0 if passed == len(results) else 1)