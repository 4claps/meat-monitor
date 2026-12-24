"""FastAPI web dashboard + control API, with auth and onboarding.

Access model (self-hosted, single admin):
- First run (no password): every path redirects to /setup, a wizard that creates
  the admin password and captures board_id + grill model. Setup is one-shot.
- After setup: the dashboard and all /api/* routes (except /metrics, /api/models,
  and the auth endpoints) require a signed session cookie.
- /metrics stays open so Prometheus/VictoriaMetrics can scrape without creds; it
  exposes temperatures only, never the board_id.
- Control endpoints additionally require the control_enabled setting (a read-only
  kill switch), and ignition (power "on") requires an explicit confirm flag so a
  stray click can never start a fire.
"""
import logging
import os
import time

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from . import __version__, auth, catalog, db, pause, settings

log = logging.getLogger("web")

app = FastAPI(title="meat-monitor", version=__version__)

# Set by main.py's poll loop once a grill is configured.
monitor = None
alerts = None

_COOKIE = "session"
_COOKIE_MAX_AGE = 30 * 24 * 3600  # 30 days
_TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates")


# --- helpers ---

def _render(name: str) -> str:
    with open(os.path.join(_TEMPLATE_DIR, name), encoding="utf-8") as f:
        return f.read().replace("__VERSION__", __version__)


def _authenticated(request: Request) -> bool:
    return auth.verify_session(request.cookies.get(_COOKIE), settings.session_secret())


def _issue_session(response: Response) -> None:
    token = auth.make_session(settings.session_secret())
    response.set_cookie(
        _COOKIE,
        token,
        max_age=_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


def require_session(request: Request) -> bool:
    """Dependency: reject with 401 unless a valid session cookie is present."""
    if not settings.has_password():
        raise HTTPException(401, "setup required")
    if not _authenticated(request):
        raise HTTPException(401, "not authenticated")
    return True


def _require_control() -> None:
    if not settings.control_enabled():
        raise HTTPException(403, "control is disabled (read-only mode)")


def _require_monitor():
    if monitor is None:
        raise HTTPException(503, "monitor not ready")
    return monitor


# --- public pages (redirect based on setup state) ---

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not settings.has_password():
        return RedirectResponse("/setup", status_code=302)
    if not _authenticated(request):
        return RedirectResponse("/login", status_code=302)
    return _render("index.html")


@app.get("/setup", response_class=HTMLResponse)
def setup_page():
    if settings.has_password():
        return RedirectResponse("/", status_code=302)
    return _render("setup.html")


@app.get("/login", response_class=HTMLResponse)
def login_page():
    if not settings.has_password():
        return RedirectResponse("/setup", status_code=302)
    return _render("login.html")


# --- public API (no auth: needed pre-setup, or non-sensitive) ---

@app.get("/api/models")
def api_models():
    """The full supported-model catalog for the onboarding picker."""
    return catalog.models()


@app.get("/api/setup-status")
def api_setup_status():
    """Tells the wizard which fields it must collect. Never returns values."""
    if settings.has_password():
        raise HTTPException(403, "setup already complete")
    return {
        "has_board_id": bool(settings.get("board_id").strip()),
        "has_model": bool(settings.get("grill_model").strip()),
    }


@app.get("/metrics")
def prometheus_metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# --- setup (one-shot, pre-auth) ---

@app.post("/api/setup")
async def api_setup(request: Request, response: Response):
    if settings.has_password():
        raise HTTPException(403, "setup already complete")
    data = await request.json()
    pw = data.get("password", "")
    if len(pw) < 8:
        raise HTTPException(400, "password must be at least 8 characters")
    # Fall back to env/config values when the wizard leaves a field blank
    # (an existing .env deploy is pre-configured on the device side).
    board_id = (data.get("board_id") or settings.get("board_id")).strip()
    model = (data.get("grill_model") or settings.get("grill_model")).strip()
    if not board_id:
        raise HTTPException(400, "board_id is required")
    if not model:
        raise HTTPException(400, "grill model is required")
    control_board = (data.get("control_board") or settings.get("control_board") or "").strip()

    settings.set("password_hash", auth.hash_password(pw))
    settings.set("board_id", board_id)
    settings.set("grill_model", model)
    settings.set("control_board", control_board)
    _issue_session(response)
    log.info("setup complete: model=%s board=%s", model, control_board or "(auto)")
    return {"ok": True}


# --- auth ---

@app.post("/api/login")
async def api_login(request: Request, response: Response):
    if not settings.has_password():
        raise HTTPException(400, "setup not complete")
    data = await request.json()
    pw = data.get("password", "")
    if not auth.verify_password(pw, settings.get("password_hash")):
        raise HTTPException(401, "incorrect password")
    _issue_session(response)
    return {"ok": True}


@app.post("/api/logout")
def api_logout(response: Response):
    response.delete_cookie(_COOKIE, path="/")
    return {"ok": True}


# --- protected read API ---

@app.get("/api/state")
def api_state(_: bool = Depends(require_session)):
    m = monitor
    return {
        "state": m.last_state if m else None,
        "connected": m.connected if m else False,
        "last_error": m.last_error if m else None,
        "last_update": m.last_update if m else 0,
        "poll_count": m.poll_count if m else 0,
        "empty_count": m.empty_count if m else 0,
        "pause": pause.status(),
        "now": time.time(),
    }


@app.get("/api/history")
def api_history(hours: float = 24, _: bool = Depends(require_session)):
    return db.history(hours)


@app.get("/api/alerts")
def api_alerts(limit: int = 50, _: bool = Depends(require_session)):
    return db.recent_alerts(limit)


@app.get("/api/config")
def api_config(_: bool = Depends(require_session)):
    bid = settings.get("board_id")
    masked = (bid[:4] + "…" + bid[-3:]) if len(bid) > 8 else ("set" if bid else "")
    return {
        "board_id_masked": masked,
        "grill_model": settings.get("grill_model"),
        "control_enabled": settings.control_enabled(),
        "model_count": len(catalog.models()),
    }


# --- protected control API ---

class TempBody(BaseModel):
    temp: int


@app.post("/api/control/temp")
async def control_temp(body: TempBody, _: bool = Depends(require_session)):
    _require_control()
    m = _require_monitor()
    try:
        # set_point cancels any active pause: a manual set makes the saved
        # setpoint stale, and the timer must not later stomp on it.
        await pause.set_point(m, body.temp)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"grill control failed: {e}")
    return {"ok": True}


class ProbeBody(BaseModel):
    probe: int
    temp: int


@app.post("/api/control/probe")
async def control_probe(body: ProbeBody, _: bool = Depends(require_session)):
    _require_control()
    m = _require_monitor()
    if body.probe not in (1, 2):
        raise HTTPException(400, "probe must be 1 or 2")
    try:
        await m.set_probe_target(body.probe, body.temp)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"grill control failed: {e}")
    return {"ok": True}


class PowerBody(BaseModel):
    action: str
    confirm: bool = False


@app.post("/api/control/power")
async def control_power(body: PowerBody, _: bool = Depends(require_session)):
    _require_control()
    if body.action == "on" and not body.confirm:
        # Ignition starts a fire; require an explicit confirmation flag so this
        # can't be triggered by a stray request or a CSRF-ish replay.
        raise HTTPException(400, "ignition requires confirm=true")
    m = _require_monitor()
    try:
        async with pause.get_lock():
            if body.action == "on":
                await m.turn_on()
            elif body.action == "off":
                await m.turn_off()
                # A power-off cancels the pause: we must not later restore a
                # setpoint to a grill that was just switched off. The grill's
                # power flag is readable now (see app/pause.py), so an
                # auto-resume also refuses to command a grill known to be off.
                pause.cancel("grill turned off")
            else:
                raise HTTPException(400, "action must be 'on' or 'off'")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"grill control failed: {e}")
    return {"ok": True}


@app.post("/api/control/pause")
async def control_pause(_: bool = Depends(require_session)):
    _require_control()
    m = _require_monitor()
    try:
        result = await pause.start(m, settings.get("grill_model"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"grill control failed: {e}")
    return {"ok": True, **result}


@app.post("/api/control/resume")
async def control_resume(_: bool = Depends(require_session)):
    _require_control()
    m = _require_monitor()
    try:
        result = await pause.resume(m)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"grill control failed: {e}")
    return {"ok": True, **result}