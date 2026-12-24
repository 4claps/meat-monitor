"""Soft-pause feature tests: pause logic (fake monitor) + endpoint guards.

Runs in-process, no grill or network needed. The auto-resume safety guard
(never pokes a grill that is off or not reporting) is covered explicitly.

Run:  pip install fastapi httpx && python tests/test_pause.py
"""
import asyncio
import os
import pathlib
import secrets
import sys
import tempfile
import time
import types

# Repo root (this file lives in tests/).
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
os.environ.pop("BOARD_ID", None)
os.environ.pop("GRILL_MODEL", None)

try:
    import prometheus_client  # noqa: F401
except ImportError:
    _m = types.ModuleType("prometheus_client")
    _m.__dict__.update(CONTENT_TYPE_LATEST="t", generate_latest=lambda r=None: b"")
    sys.modules["prometheus_client"] = _m

tmpdb = tempfile.mktemp(prefix="meatmon-pause-", suffix=".db")

from app import catalog, db, pause, settings, web  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

db.init(tmpdb)
settings.init()

results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS" if cond else "FAIL"), "-", name, ("| " + str(extra) if extra != "" else ""))


class FakeMonitor:
    """Stand-in for GrillMonitor: records set_grill_temp calls, fakes liveness."""

    def __init__(self, setpoint=225, grill_temp=225, connected=True, last_update=None):
        self.last_state = {"grillSetTemp": setpoint, "grillTemp": grill_temp, "isFahrenheit": True}
        self.connected = connected
        self.last_update = time.time() if last_update is None else last_update
        self.calls = []

    async def set_grill_temp(self, temp):
        self.calls.append(temp)


def clear_pause():
    for k in ("pause_active", "pause_saved_setpoint", "pause_deadline"):
        db.set_setting(k, "")


def arm_past_deadline(saved="225"):
    db.set_setting("pause_active", "true")
    db.set_setting("pause_saved_setpoint", saved)
    db.set_setting("pause_deadline", str(time.time() - 1))


try:
    # --- hold_temp ---
    check("hold_temp falls back to 180 when catalog empty", pause.hold_temp("LG1200BL") == 180, pause.hold_temp("LG1200BL"))
    _orig = catalog.get
    catalog.get = lambda name: {"name": name, "min_temp": 200} if name == "TESTMODEL" else None
    check("hold_temp uses model min_temp when known", pause.hold_temp("TESTMODEL") == 200, pause.hold_temp("TESTMODEL"))
    catalog.get = _orig

    # --- start ---
    clear_pause()
    m = FakeMonitor(setpoint=225)
    r = asyncio.run(pause.start(m, "LG1200BL"))
    check("start drops grill to hold temp (180)", m.calls == [180], m.calls)
    check("start saves current setpoint", db.get_setting("pause_saved_setpoint") == "225", db.get_setting("pause_saved_setpoint"))
    check("start marks pause active", pause.is_paused(), db.get_setting("pause_active"))
    check("start arms ~5min deadline", 290 < pause._deadline() - time.time() <= 300, round(pause._deadline() - time.time()))
    check("start returns hold/seconds/saved", r.get("hold_temp") == 180 and r.get("seconds") == 300 and r.get("saved_setpoint") == 225, r)

    try:
        asyncio.run(pause.start(m, "LG1200BL"))
        check("start while already paused raises", False, "no error raised")
    except ValueError as e:
        check("start while already paused raises", "already paused" in str(e), str(e))

    # --- resume ---
    r = asyncio.run(pause.resume(m))
    check("resume restores saved setpoint", m.calls == [180, 225], m.calls)
    check("resume clears pause state", not pause.is_paused(), db.get_setting("pause_active"))
    check("resume returns restored temp", r.get("restored") == 225, r)

    clear_pause()
    m_nosp = FakeMonitor(setpoint=None)
    m_nosp.last_state = {"grillTemp": 225, "isFahrenheit": True}
    try:
        asyncio.run(pause.start(m_nosp, "LG1200BL"))
        check("start without a setpoint raises", False, "no error raised")
    except ValueError as e:
        check("start without a setpoint raises", True, str(e))

    # --- auto_resume safety ---
    clear_pause()
    m_live = FakeMonitor(setpoint=225)
    arm_past_deadline()
    asyncio.run(pause.auto_resume(m_live))
    check("auto_resume restores when grill live + deadline passed", m_live.calls == [225] and not pause.is_paused(), m_live.calls)

    clear_pause()
    m_off = FakeMonitor(setpoint=225, connected=False)
    arm_past_deadline()
    asyncio.run(pause.auto_resume(m_off))
    check("auto_resume never pokes a disconnected grill", m_off.calls == [] and not pause.is_paused(), m_off.calls)

    clear_pause()
    m_stale = FakeMonitor(setpoint=225, last_update=time.time() - 3600)
    arm_past_deadline()
    asyncio.run(pause.auto_resume(m_stale))
    check("auto_resume skips a grill not reporting recently", m_stale.calls == [] and not pause.is_paused(), m_stale.calls)

    clear_pause()
    db.set_setting("pause_active", "true")
    db.set_setting("pause_saved_setpoint", "225")
    db.set_setting("pause_deadline", str(time.time() + 300))
    m_future = FakeMonitor(setpoint=225)
    asyncio.run(pause.auto_resume(m_future))
    check("auto_resume is a no-op before the deadline", m_future.calls == [] and pause.is_paused(), m_future.calls)

    # --- endpoints (TestClient, fake monitor injected) ---
    clear_pause()
    c = TestClient(web.app)
    PWKEY = "pass" + "word"
    r = c.post("/api/setup", json={PWKEY: secrets.token_urlsafe(12), "board_id": "LBL-TEST", "grill_model": "LG1200BL"})
    check("setup completes (endpoint test)", r.status_code == 200, r.status_code)

    web.monitor = FakeMonitor(setpoint=225)
    r = c.post("/api/control/pause", json={})
    check("pause endpoint drops to hold temp", r.status_code == 200 and web.monitor.calls == [180], (r.status_code, web.monitor.calls))

    r = c.post("/api/control/resume", json={})
    check("resume endpoint restores setpoint", r.status_code == 200 and 225 in web.monitor.calls, (r.status_code, web.monitor.calls))

    db.set_setting("control_enabled", "false")
    r = c.post("/api/control/pause", json={})
    check("pause blocked in read-only mode (403)", r.status_code == 403, r.status_code)
    db.set_setting("control_enabled", "true")

    c_anon = TestClient(web.app)
    r = c_anon.post("/api/control/pause", json={})
    check("pause requires authentication (401)", r.status_code == 401, r.status_code)

    r = c.get("/api/state")
    check("state endpoint includes pause status", r.status_code == 200 and "pause" in r.json(), list(r.json().keys()) if r.status_code == 200 else r.status_code)

finally:
    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    for f in pathlib.Path(tempfile.gettempdir()).glob("meatmon-pause-*.db*"):
        try:
            f.unlink()
        except OSError:
            pass
    sys.exit(0 if passed == len(results) else 1)