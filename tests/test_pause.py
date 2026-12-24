"""Soft-pause feature tests: pause logic (fake monitor) + endpoint guards.

Runs in-process, no grill or network needed. Two groups:

* basic behaviour (hold temp, start/resume, auto-resume, endpoint guards);
* one regression test per reviewed bug (bug1a/bug1b ... bug6). Each bug test
  is written against stable surfaces (the HTTP endpoints, pause.start /
  pause.resume / pause.auto_resume, is_paused, db state, the fake monitor's
  call log) so it FAILS on the pre-fix code and PASSES on the fixed code.

Every test runs isolated (an exception counts as a failure, not a crash) and
module state is reset between tests.

Run:  pip install fastapi httpx2 && python tests/test_pause.py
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
    """Stand-in for GrillMonitor: records set_grill_temp / power calls, fakes liveness."""

    def __init__(self, setpoint=225, grill_temp=225, connected=True, last_update=None,
                 is_fahrenheit=True, module_on=None):
        self.last_state = {"grillSetTemp": setpoint, "grillTemp": grill_temp,
                           "isFahrenheit": is_fahrenheit}
        self.connected = connected
        self.last_update = time.time() if last_update is None else last_update
        self.calls = []        # set_grill_temp
        self.power_calls = []  # turn_on / turn_off
        # Power flag: True = on, False = off, None = unknown (pause reads this).
        self.module_on = module_on
        # Attributes /api/state reads off the monitor:
        self.last_error = None
        self.poll_count = 0
        self.empty_count = 0

    async def set_grill_temp(self, temp):
        self.calls.append(temp)

    async def turn_on(self):
        self.power_calls.append("on")

    async def turn_off(self):
        self.power_calls.append("off")


class FakeAlerts:
    """Stand-in for AlertEngine: records fire() calls."""

    def __init__(self):
        self.fired = []

    async def fire(self, kind, message):
        self.fired.append((kind, message))


_PAUSE_KEYS = ("pause_active", "pause_saved_setpoint", "pause_hold_temp",
               "pause_unit", "pause_deadline", "pause_retry_since")


def reset():
    """Clean pause state + module globals so each test starts from zero.

    poke_* attributes are set even on builds that lack them (harmless), so this
    helper runs against both the pre-fix and the fixed pause module.
    """
    for k in _PAUSE_KEYS:
        db.set_setting(k, "")
    db.set_setting("control_enabled", "true")
    pause._last_commanded = None
    pause._last_commanded_ts = 0.0
    pause._hold_command_ts = 0.0
    pause._hold_confirmed_ts = 0.0
    pause._alerts = None


def run_test(name, fn):
    reset()
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - a raising test is a failed test
        results.append(False)
        print(f"FAIL - {name} | {type(e).__name__}: {e}")


def arm_past_deadline(saved="225", hold="180", unit="F"):
    db.set_setting("pause_active", "true")
    db.set_setting("pause_saved_setpoint", saved)
    db.set_setting("pause_hold_temp", hold)
    db.set_setting("pause_unit", unit)
    db.set_setting("pause_deadline", str(time.time() - 1))


# One-time onboarding + an authenticated client for the endpoint tests.
_c = TestClient(web.app)
_setup_resp = _c.post("/api/setup", json={
    "pass" + "word": secrets.token_urlsafe(12),
    "board_id": "LBL-TEST", "grill_model": "LG1200BL",
})
_c_anon = TestClient(web.app)

try:
    # ------------------------------------------------------------------ basic

    def t_hold_temp_f():
        # hold_temp_f was hold_temp before the Celsius fix; resolve either so
        # this basic check also runs against the pre-fix module.
        hold_fn = getattr(pause, "hold_temp_f", None) or getattr(pause, "hold_temp")
        check("hold_temp_f falls back to 180 when catalog empty",
              hold_fn("LG1200BL") == 180, hold_fn("LG1200BL"))
        _orig = catalog.get
        catalog.get = lambda name: {"name": name, "min_temp": 200} if name == "TESTMODEL" else None
        try:
            check("hold_temp_f uses model min_temp when known",
                  hold_fn("TESTMODEL") == 200, hold_fn("TESTMODEL"))
        finally:
            catalog.get = _orig

    run_test("hold_temp_f", t_hold_temp_f)

    def t_start():
        m = FakeMonitor(setpoint=225)
        r = asyncio.run(pause.start(m, "LG1200BL"))
        check("start drops grill to hold temp (180)", m.calls == [180], m.calls)
        check("start saves current setpoint", db.get_setting("pause_saved_setpoint") == "225",
              db.get_setting("pause_saved_setpoint"))
        check("start marks pause active", pause.is_paused(), db.get_setting("pause_active"))
        check("start arms ~5min deadline", 290 < pause._deadline() - time.time() <= 300,
              round(pause._deadline() - time.time()))
        check("start returns hold/seconds/saved",
              r.get("hold_temp") == 180 and r.get("seconds") == 300 and r.get("saved_setpoint") == 225, r)

    run_test("start", t_start)

    def t_start_already_paused():
        m = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(m, "LG1200BL"))
        try:
            asyncio.run(pause.start(m, "LG1200BL"))
            check("start while already paused raises", False, "no error raised")
        except ValueError as e:
            check("start while already paused raises", "already paused" in str(e), str(e))

    run_test("start_already_paused", t_start_already_paused)

    def t_resume():
        m = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(m, "LG1200BL"))
        r = asyncio.run(pause.resume(m))
        check("resume restores saved setpoint", m.calls == [180, 225], m.calls)
        check("resume clears pause state", not pause.is_paused(), db.get_setting("pause_active"))
        check("resume returns restored temp", r.get("restored") == 225, r)

    run_test("resume", t_resume)

    def t_start_no_setpoint():
        m = FakeMonitor(setpoint=None)
        m.last_state = {"grillTemp": 225, "isFahrenheit": True}
        try:
            asyncio.run(pause.start(m, "LG1200BL"))
            check("start without a setpoint raises", False, "no error raised")
        except ValueError:
            check("start without a setpoint raises", True)

    run_test("start_no_setpoint", t_start_no_setpoint)

    def t_auto_resume_restores():
        m = FakeMonitor(setpoint=225)
        arm_past_deadline()
        asyncio.run(pause.auto_resume(m))
        check("auto_resume restores when grill live + deadline passed",
              m.calls == [225] and not pause.is_paused(), m.calls)

    run_test("auto_resume_restores", t_auto_resume_restores)

    def t_auto_resume_disconnected():
        m = FakeMonitor(setpoint=225, connected=False)
        arm_past_deadline()
        asyncio.run(pause.auto_resume(m))
        check("auto_resume sends nothing to a disconnected grill", m.calls == [], m.calls)

    run_test("auto_resume_disconnected", t_auto_resume_disconnected)

    def t_auto_resume_stale():
        m = FakeMonitor(setpoint=225, last_update=time.time() - 3600)
        arm_past_deadline()
        asyncio.run(pause.auto_resume(m))
        check("auto_resume sends nothing to a grill not reporting recently", m.calls == [], m.calls)

    run_test("auto_resume_stale", t_auto_resume_stale)

    def t_auto_resume_before_deadline():
        db.set_setting("pause_active", "true")
        db.set_setting("pause_saved_setpoint", "225")
        db.set_setting("pause_deadline", str(time.time() + 300))
        m = FakeMonitor(setpoint=225)
        asyncio.run(pause.auto_resume(m))
        check("auto_resume is a no-op before the deadline", m.calls == [] and pause.is_paused(), m.calls)

    run_test("auto_resume_before_deadline", t_auto_resume_before_deadline)

    def t_setup_endpoint():
        check("setup completes (endpoint test)", _setup_resp.status_code == 200, _setup_resp.status_code)

    run_test("setup_endpoint", t_setup_endpoint)

    def t_pause_endpoint():
        web.monitor = FakeMonitor(setpoint=225)
        r = _c.post("/api/control/pause", json={})
        check("pause endpoint drops to hold temp",
              r.status_code == 200 and web.monitor.calls == [180], (r.status_code, web.monitor.calls))

    run_test("pause_endpoint", t_pause_endpoint)

    def t_resume_endpoint():
        web.monitor = FakeMonitor(setpoint=225)
        _c.post("/api/control/pause", json={})
        r = _c.post("/api/control/resume", json={})
        check("resume endpoint restores setpoint",
              r.status_code == 200 and 225 in web.monitor.calls, (r.status_code, web.monitor.calls))

    run_test("resume_endpoint", t_resume_endpoint)

    def t_readonly_403():
        web.monitor = FakeMonitor(setpoint=225)
        db.set_setting("control_enabled", "false")
        r = _c.post("/api/control/pause", json={})
        check("pause blocked in read-only mode (403)", r.status_code == 403, r.status_code)

    run_test("readonly_403", t_readonly_403)

    def t_anon_401():
        r = _c_anon.post("/api/control/pause", json={})
        check("pause requires authentication (401)", r.status_code == 401, r.status_code)

    run_test("anon_401", t_anon_401)

    def t_state_includes_pause():
        web.monitor = FakeMonitor(setpoint=225)
        r = _c.get("/api/state")
        check("state endpoint includes pause status",
              r.status_code == 200 and "pause" in r.json(),
              list(r.json().keys()) if r.status_code == 200 else r.status_code)

    run_test("state_includes_pause", t_state_includes_pause)

    # ------------------------------------------------- bug regression tests

    def t_bug1a():
        # Bug 1a: a successful /api/control/temp must cancel the pause, or the
        # timer later stomps the new setpoint with the stale saved one.
        web.monitor = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(web.monitor, "LG1200BL"))
        check("bug1a: pause active before temp set", pause.is_paused())
        r = _c.post("/api/control/temp", json={"temp": 275})
        check("bug1a: control/temp succeeds", r.status_code == 200, r.status_code)
        check("bug1a: setting temp cancels the pause", not pause.is_paused())
        check("bug1a: new temp commanded", web.monitor.calls == [180, 275], web.monitor.calls)

    run_test("bug1a_temp_cancels_pause", t_bug1a)

    def t_bug1b():
        # Bug 1b: an external change is only acted on after a fresh reading has
        # confirmed the hold temp; a later reading that differs then cancels the
        # pause instead of restoring over it.
        m = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(m, "LG1200BL"))   # saved=225, hold=180, commands 180
        base = time.time()                        # after start, so > _hold_command_ts
        m.last_state = {"grillSetTemp": 180, "grillTemp": 180, "isFahrenheit": True}
        m.last_update = base + 1                  # fresh reading confirms the hold
        asyncio.run(pause.auto_resume(m))         # before deadline -> no-op
        check("bug1b: hold confirmed, pause still active", pause.is_paused())
        m.last_state = {"grillSetTemp": 275, "grillTemp": 275, "isFahrenheit": True}
        m.last_update = base + 2                  # later reading differs
        asyncio.run(pause.auto_resume(m))         # external change -> cancel
        check("bug1b: external change after confirmation cancels the pause", not pause.is_paused())
        check("bug1b: no setpoint command sent (don't stomp)", m.calls == [180], m.calls)

    run_test("bug1b_external_change_cancels", t_bug1b)

    def t_bug2():
        # Bug 2: grill unreachable at the deadline -> keep the pause, retry,
        # alert. (Pre-fix code cleared the pause and left the grill at the hold
        # temp with no warning.)
        m = FakeMonitor(setpoint=225, connected=False)
        arm_past_deadline(saved="225", hold="180")
        fa = FakeAlerts()
        if hasattr(pause, "bind_alerts"):
            pause.bind_alerts(fa)
        asyncio.run(pause.auto_resume(m))
        check("bug2: no command sent to unreachable grill", m.calls == [], m.calls)
        check("bug2: pause is kept for retry (not cleared)", pause.is_paused())
        if hasattr(pause, "bind_alerts"):
            check("bug2: an alert was sent", len(fa.fired) >= 1, fa.fired)

    run_test("bug2_unreachable_keeps_pause", t_bug2)

    def t_bug3():
        # Bug 3: pause -> resume -> pause again immediately. The grill's reading
        # lags, so the second pause must save the setpoint we commanded (225),
        # not the stale reading (180).
        m = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(m, "LG1200BL"))   # saved=225, drops to 180
        asyncio.run(pause.resume(m))              # restores 225
        m.last_state = {"grillSetTemp": 180, "grillTemp": 180, "isFahrenheit": True}
        m.last_update = time.time() - 100         # reading lags behind the resume
        asyncio.run(pause.start(m, "LG1200BL"))   # second pause
        saved = db.get_setting("pause_saved_setpoint")
        check("bug3: re-pause saves commanded setpoint (225), not stale reading (180)",
              saved == "225", saved)

    run_test("bug3_repause_after_resume", t_bug3)

    def t_bug4():
        # Bug 4: a successful power-off must cancel the pause, or the timer
        # later sends the old setpoint to a grill that was just switched off.
        web.monitor = FakeMonitor(setpoint=225)
        asyncio.run(pause.start(web.monitor, "LG1200BL"))
        check("bug4: pause active before power off", pause.is_paused())
        r = _c.post("/api/control/power", json={"action": "off"})
        check("bug4: power off succeeds", r.status_code == 200, r.status_code)
        check("bug4: power off cancels the pause", not pause.is_paused())
        check("bug4: grill was turned off", web.monitor.power_calls == ["off"], web.monitor.power_calls)

    run_test("bug4_power_off_cancels_pause", t_bug4)

    def t_bug5():
        # Bug 5: control disabled during a pause -> send nothing, clear, alert.
        # (Pre-fix auto-resume ignored control_enabled and still commanded.)
        db.set_setting("control_enabled", "false")
        m = FakeMonitor(setpoint=225)  # live
        arm_past_deadline(saved="225", hold="180")
        fa = FakeAlerts()
        if hasattr(pause, "bind_alerts"):
            pause.bind_alerts(fa)
        asyncio.run(pause.auto_resume(m))
        check("bug5: no command sent when control disabled", m.calls == [], m.calls)
        check("bug5: pause cleared", not pause.is_paused())
        if hasattr(pause, "bind_alerts"):
            check("bug5: alerted that setpoint was not restored",
                  any(k == "pause_not_restored" for k, _ in fa.fired), fa.fired)

    run_test("bug5_control_disabled", t_bug5)

    def t_bug6():
        # Bug 6: on a Celsius grill the catalog minimum (180F) must be converted
        # to the grill's unit (~82C), never sent as 180C, and never raise the
        # setpoint.
        m = FakeMonitor(setpoint=107, is_fahrenheit=False)  # 107C ~ 225F
        r = asyncio.run(pause.start(m, "LG1200BL"))
        check("bug6: hold temp converted to Celsius (82, not 180)", m.calls == [82], m.calls)
        check("bug6: pause never raises the setpoint", r.get("hold_temp") == 82 and 82 < 107, r)
        check("bug6: banner unit is Celsius", r.get("unit") == "C", r)

    run_test("bug6_celsius_conversion", t_bug6)

    # --------------------------------------------- second-review gap tests

    def t_gap_a():
        # Gap A: a stale reading from BEFORE the hold command must not be taken
        # for a grill-side change. Set 275 (reading lags at 225), pause before
        # the next reading, then auto_resume while last_state still says 225.
        m = FakeMonitor(setpoint=225)             # old reading: 225
        asyncio.run(pause.set_point(m, 275))      # user sets 275; grill hasn't caught up
        asyncio.run(pause.start(m, "LG1200BL"))   # pause before the next reading
        check("gapA: pause saved the commanded 275, not the stale 225",
              db.get_setting("pause_saved_setpoint") == "275", db.get_setting("pause_saved_setpoint"))
        asyncio.run(pause.auto_resume(m))         # last_state still says 225 (stale)
        check("gapA: stale reading does not cancel the pause", pause.is_paused())
        check("gapA: no command sent on the stale reading", m.calls == [275, 180], m.calls)

    run_test("gapA_stale_reading_no_false_cancel", t_gap_a)

    def t_gap_b():
        # Gap B: effective_setpoint must not trust a reading that is newer than
        # our command but still shows the old value. After a resume to 275, a
        # first reading of 180 (lag) must not make the next pause save 180.
        m = FakeMonitor(setpoint=275)
        asyncio.run(pause.start(m, "LG1200BL"))   # saved=275, hold=180
        asyncio.run(pause.resume(m))              # restores 275
        m.last_state = {"grillSetTemp": 180, "grillTemp": 180, "isFahrenheit": True}
        m.last_update = time.time()               # a NEW reading, still showing 180
        asyncio.run(pause.start(m, "LG1200BL"))   # pause again
        check("gapB: pause after resume saves commanded 275, not lagging 180",
              db.get_setting("pause_saved_setpoint") == "275", db.get_setting("pause_saved_setpoint"))

    run_test("gapB_effective_setpoint_lag", t_gap_b)

    def t_gap_c():
        # Gap C: grill live but the restore command keeps failing -> alert on the
        # first failure (pre-fix code retried silently forever, no alert).
        class FailMonitor(FakeMonitor):
            async def set_grill_temp(self, temp):
                raise ConnectionError("grill not accepting commands")
        m = FailMonitor(setpoint=225)
        arm_past_deadline(saved="225", hold="180")
        fa = FakeAlerts()
        if hasattr(pause, "bind_alerts"):
            pause.bind_alerts(fa)
        asyncio.run(pause.auto_resume(m))
        check("gapC: alert sent when restore keeps failing", len(fa.fired) >= 1, fa.fired)
        check("gapC: pause kept for retry (not silently cleared)", pause.is_paused())
        check("gapC: no successful restore command landed", m.calls == [], m.calls)

    run_test("gapC_restore_failure_alerts", t_gap_c)

    def t_gap_d():
        # Gap D: the app was down past the deadline and comes back hours later.
        # It must NOT send the stale saved setpoint; the 10-minute limit is
        # checked first, then the pause is cleared with a final alert.
        m = FakeMonitor(setpoint=225)             # live
        db.set_setting("pause_active", "true")
        db.set_setting("pause_saved_setpoint", "225")
        db.set_setting("pause_hold_temp", "180")
        db.set_setting("pause_unit", "F")
        db.set_setting("pause_deadline", str(time.time() - 7200))   # 2 hours past
        fa = FakeAlerts()
        if hasattr(pause, "bind_alerts"):
            pause.bind_alerts(fa)
        asyncio.run(pause.auto_resume(m))
        check("gapD: nothing sent after the grace window passed", m.calls == [], m.calls)
        check("gapD: pause cleared", not pause.is_paused())
        check("gapD: final not-restored alert sent",
              any(k == "pause_not_restored" for k, _ in fa.fired), fa.fired)

    run_test("gapD_grace_window_passed", t_gap_d)

    # ------------------------------------------ power-flag (item 3) tests

    def t_start_known_off_refused():
        # A grill known to be off must not be pausable: dropping its setpoint is
        # meaningless, and lighting it is not what a pause is for.
        m = FakeMonitor(setpoint=225, module_on=False)
        try:
            asyncio.run(pause.start(m, "LG1200BL"))
            check("item3: start refuses a known-off grill", False, "no error raised")
        except ValueError as e:
            check("item3: start refuses a known-off grill", "off" in str(e), str(e))
            check("item3: refused start commanded nothing", m.calls == [], m.calls)
            check("item3: refused start left no pause armed", not pause.is_paused())

    run_test("start_known_off_refused", t_start_known_off_refused)

    def t_auto_resume_known_off():
        # At the deadline a grill that is LIVE but KNOWN OFF must get nothing:
        # the pre-item-3 code would restore, and a restore could re-light it.
        # Instead: send nothing, clear the pause, alert.
        m = FakeMonitor(setpoint=225, module_on=False)   # connected + reporting
        arm_past_deadline(saved="225", hold="180")
        fa = FakeAlerts()
        pause.bind_alerts(fa)
        asyncio.run(pause.auto_resume(m))
        check("item3: live but known-off grill gets no restore command", m.calls == [], m.calls)
        check("item3: pause cleared", not pause.is_paused())
        check("item3: not-restored alert sent",
              any(k == "pause_not_restored" for k, _ in fa.fired), fa.fired)

    run_test("auto_resume_known_off", t_auto_resume_known_off)

finally:
    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    for f in pathlib.Path(tempfile.gettempdir()).glob("meatmon-pause-*.db*"):
        try:
            f.unlink()
        except OSError:
            pass
    sys.exit(0 if passed == len(results) else 1)