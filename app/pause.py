"""Soft-pause: hold the grill at minimum temp while the lid is open.

Opening the lid dumps heat; the controller feeds extra pellets to recover and
overshoots when the lid closes. Pausing drops the setpoint to the grill's
minimum so the controller coasts (feeds less) instead of chasing the dip. After
PAUSE_SECONDS it auto-resumes, restoring the saved setpoint. "Resume now"
restores early.

Pausing *reduces* pellet feeding, it does not stop it: an open lid can still
pull the grill below its minimum, at which point the controller resumes feeding
to hold that minimum.

Reachability is not "on". The poll loop can only tell whether the grill is
reachable and reporting (relay connected + a recent successful read). It cannot
tell whether the grill is actually fired on: this grill's moduleIsOn flag is
never populated (its 40-byte status frame does not carry it), so it is not used,
and a grill switched off by hand but still reporting cannot be distinguished
from one that is on. An unattended auto-resume may therefore command a grill
that was switched off by hand. A power-off issued through this app *does*
cancel the pause (see the control_power endpoint). This limit is documented in
the README.
"""
import asyncio
import logging
import time

from . import catalog, config, db, settings

log = logging.getLogger("pause")

PAUSE_SECONDS = 300          # auto-resume after 5 minutes
RETRY_GIVEUP_SECONDS = 600   # stop retrying 10 minutes after the deadline
_COMMAND_TIMEOUT = 15        # a grill command must never hang the poll loop
_FALLBACK_HOLD_TEMP_F = 180  # model minimum (F) when the catalog can't tell us

# --- module state (one process: uvicorn + the poll loop share it) ---
_last_commanded: int | None = None   # last setpoint we successfully commanded
_last_commanded_ts: float = 0.0      # when we commanded it
_alerts = None                       # AlertEngine, bound by main.py at startup
_lock: asyncio.Lock | None = None
_lock_loop = None


def get_lock() -> asyncio.Lock:
    """The single lock serialising pause / resume / set-temp / power / auto-resume.

    Recreated if the running event loop changes (the test suite runs several).
    """
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock


def bind_alerts(alerts) -> None:
    global _alerts
    _alerts = alerts


# --- temperature helpers (catalog minimums are Fahrenheit) ---

def hold_temp_f(grill_model: str) -> int:
    """The model's minimum cook temperature, in Fahrenheit."""
    m = catalog.get(grill_model) if grill_model else None
    if m and m.get("min_temp"):
        try:
            return int(m["min_temp"])
        except (TypeError, ValueError):
            pass
    return _FALLBACK_HOLD_TEMP_F


def to_grill_unit(temp_f: int, is_fahrenheit: bool) -> int:
    """Convert a Fahrenheit temperature into the grill's reporting unit."""
    return temp_f if is_fahrenheit else round((temp_f - 32) * 5 / 9)


def _is_fahrenheit(monitor) -> bool:
    return bool((monitor.last_state or {}).get("isFahrenheit", True))


# --- last-commanded tracking (the grill lags a command by a poll or two) ---

async def _command(monitor, temp: int) -> None:
    global _last_commanded, _last_commanded_ts
    await monitor.set_grill_temp(temp)
    _last_commanded = int(temp)
    _last_commanded_ts = time.time()


def effective_setpoint(monitor) -> int | None:
    """Best guess of the setpoint the grill is targeting right now.

    Our own last commanded value wins while it is newer than the grill's last
    successful reading (the grill lags a command); otherwise we trust the
    reading. This stops a pause started immediately after a resume or a temp
    change from saving a stale setpoint.
    """
    if _last_commanded is not None and _last_commanded_ts > (monitor.last_update or 0):
        return _last_commanded
    return (monitor.last_state or {}).get("grillSetTemp")


# --- pause state ---

def is_paused() -> bool:
    return db.get_setting("pause_active") == "true"


def _deadline() -> float:
    try:
        return float(db.get_setting("pause_deadline") or 0)
    except (TypeError, ValueError):
        return 0.0


def seconds_left() -> int:
    return max(0, int(round(_deadline() - time.time())))


def _int_setting(key: str) -> int | None:
    v = db.get_setting(key)
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


_PAUSE_KEYS = (
    "pause_active", "pause_saved_setpoint", "pause_hold_temp",
    "pause_unit", "pause_deadline", "pause_retry_since",
)


def _clear() -> None:
    for k in _PAUSE_KEYS:
        db.set_setting(k, "")


def cancel(reason: str) -> None:
    """Drop any active pause without touching the grill."""
    if is_paused():
        log.info("pause cancelled: %s", reason)
    _clear()


def status() -> dict:
    """Dashboard view: paused?, the temps to restore/hold, countdown, unit."""
    if not is_paused():
        return {"paused": False}
    hold = _int_setting("pause_hold_temp")
    if hold is None:
        hold = hold_temp_f(db.get_setting("grill_model") or "")
    return {
        "paused": True,
        "saved_setpoint": _int_setting("pause_saved_setpoint"),
        "hold_temp": hold,
        "seconds_left": seconds_left(),
        "unit": db.get_setting("pause_unit") or "F",
    }


# --- auto-resume helpers ---

def _live_window() -> float:
    # Rides out the firmware briefly blanking status frames right after a
    # command, but goes stale if the grill stops reporting for good.
    return max(60.0, 5.0 * config.POLL_INTERVAL)


def _live(monitor) -> bool:
    """Reachable and reporting recently. NOT a guarantee the grill is fired on
    (see the module docstring); it only means a command will likely land."""
    return bool(monitor.connected) and (time.time() - (monitor.last_update or 0)) <= _live_window()


def _externally_changed(monitor) -> bool:
    """True when the grill reports a setpoint that is neither the hold temp we
    commanded nor the setpoint we saved, i.e. someone changed it at the grill.
    Both expected values are allowed because the grill lags our own command."""
    if not is_paused():
        return False
    reported = (monitor.last_state or {}).get("grillSetTemp")
    if reported is None or reported > 900:
        return False
    return reported not in {_int_setting("pause_hold_temp"), _int_setting("pause_saved_setpoint")}


async def _alert(kind: str, message: str) -> None:
    if _alerts is None:
        return
    try:
        await _alerts.fire(kind, message)
    except Exception as e:  # noqa: BLE001 - alerting must not break the loop
        log.warning("pause alert failed: %s", e)


# --- public operations ---

async def start(monitor, grill_model: str) -> dict:
    """Drop the grill to the hold temp, save the setpoint, arm the timer.

    State is written *before* the command goes out and only undone if the
    command definitely was not sent. After a timeout the grill may already be
    at the hold temp, so the pause stays armed either way.
    """
    async with get_lock():
        if is_paused():
            raise ValueError("already paused")
        current = effective_setpoint(monitor)
        if current is None or current > 900:  # None, or an unknown-value sentinel
            raise ValueError("no current setpoint to save; is the grill on and reporting?")
        is_f = _is_fahrenheit(monitor)
        unit = "F" if is_f else "C"
        # The catalog minimum is Fahrenheit; pytboss wants the grill's own unit.
        hold = to_grill_unit(hold_temp_f(grill_model), is_f)
        hold = min(hold, int(current))  # never command a temp above the current setpoint
        db.set_setting("pause_active", "true")
        db.set_setting("pause_saved_setpoint", str(int(current)))
        db.set_setting("pause_hold_temp", str(int(hold)))
        db.set_setting("pause_unit", unit)
        db.set_setting("pause_deadline", str(time.time() + PAUSE_SECONDS))
        try:
            await asyncio.wait_for(_command(monitor, hold), timeout=_COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("pause hold command timed out; grill may already be at %s%s; keeping pause armed", hold, unit)
        except Exception:
            # Command definitely did not take effect: undo the state we wrote.
            _clear()
            raise
        log.info("pause: setpoint %s%s held at %s%s (auto-resume in %ds)", int(current), unit, int(hold), unit, PAUSE_SECONDS)
        return {"hold_temp": int(hold), "seconds": PAUSE_SECONDS, "saved_setpoint": int(current), "unit": unit}


async def resume(monitor) -> dict:
    """Restore the saved setpoint now and disarm the timer."""
    async with get_lock():
        if not is_paused():
            raise ValueError("not paused")
        saved = _int_setting("pause_saved_setpoint")
        if saved is None:
            _clear()
            raise ValueError("pause had no saved setpoint to restore")
        unit = db.get_setting("pause_unit") or "F"
        await _command(monitor, saved)
        _clear()
        log.info("pause: resumed, restored setpoint %s%s", saved, unit)
        return {"restored": saved, "unit": unit}


async def set_point(monitor, temp: int) -> None:
    """Command a setpoint from the control API. A successful set cancels any
    active pause: the saved setpoint is stale once the user picks a new one, so
    the timer must not later stomp on it."""
    async with get_lock():
        await _command(monitor, temp)
        cancel("setpoint changed via the control API")


async def auto_resume(monitor) -> None:
    """Poll-loop tick: manage an active pause. Called every POLL_INTERVAL.

    - Grill reports a setpoint we didn't command -> drop the pause (changed at
      the grill; don't stomp on it).
    - Before the deadline -> do nothing.
    - At the deadline with control disabled -> send nothing, clear, alert.
    - At the deadline, reachable -> restore the setpoint under a timeout.
    - At the deadline, unreachable -> keep the pause, retry, alert once; give up
      RETRY_GIVEUP_SECONDS after the deadline with a final "not restored" alert.
    """
    async with get_lock():
        if not is_paused():
            return
        if _externally_changed(monitor):
            cancel("grill setpoint changed at the grill")
            return
        now = time.time()
        if now < _deadline():
            return

        unit = db.get_setting("pause_unit") or "F"
        hold = _int_setting("pause_hold_temp")

        if not settings.control_enabled():
            # Read-only mode forbids the restore command.
            cancel("control disabled (read-only)")
            await _alert("pause_not_restored",
                         "meat-monitor: control is disabled, so the pause was cleared without restoring "
                         f"your setpoint. The grill may be at the pause temperature ({hold}{unit}). "
                         "Set it manually when you re-enable control.")
            return

        saved = _int_setting("pause_saved_setpoint")
        if saved is None:
            cancel("nothing to restore")
            return

        if not _live(monitor):
            # Unreachable at the deadline: keep the pause and retry, alerting
            # once, then give up after the grace window with a clear warning.
            if not db.get_setting("pause_retry_since"):
                db.set_setting("pause_retry_since", str(now))
                await _alert("pause_stalled",
                             "meat-monitor: the pause timer ended but the grill is unreachable. "
                             "I'll keep retrying to restore your setpoint.")
            elif now - _deadline() > RETRY_GIVEUP_SECONDS:
                cancel("auto-resume gave up")
                await _alert("pause_not_restored",
                             "meat-monitor: I could not restore your setpoint after 10 minutes "
                             f"(grill unreachable). The grill may be left at the pause temperature ({hold}{unit}). "
                             "Please set it manually.")
            return

        try:
            await asyncio.wait_for(_command(monitor, saved), timeout=_COMMAND_TIMEOUT)
            cancel("auto-resume restored")
            log.info("pause auto-resume: restored %s%s", saved, unit)
        except asyncio.TimeoutError:
            log.warning("auto-resume command timed out; will retry")
        except Exception as e:  # noqa: BLE001 - grill unreachable; retry next tick
            log.warning("auto-resume failed (%s); will retry", e)