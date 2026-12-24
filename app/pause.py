"""Soft-pause: hold the grill at minimum temp while the lid is open.

Opening the lid dumps heat; the controller feeds extra pellets to recover and
overshoots when the lid closes. Pausing drops the setpoint to the grill's
minimum so the controller coasts (feeds less) instead of chasing the dip. After
PAUSE_SECONDS it auto-resumes, restoring the saved setpoint. "Resume now"
restores early.

Pausing *reduces* pellet feeding, it does not stop it: an open lid can still
pull the grill below its minimum, at which point the controller resumes feeding
to hold that minimum.

Reachability alone is not "on". The poll loop can tell whether the grill is
reachable and reporting (relay connected + a recent successful read), and the
grill's power flag (moduleIsOn) tells us whether it is actually fired on. A
pause refuses to start on a grill that is known to be off, and an auto-resume
sends nothing to one that is known to be off -- it clears the pause and alerts
instead. While the power flag is unknown, a reachable grill is still treated as
able to accept a command (the old behaviour). A power-off issued through this
app cancels the pause (see the control_power endpoint).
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
_SETPOINT_TOLERANCE = 5      # pytboss snaps to accepted setpoints + floors Celsius conversions
_COMMAND_CONFIRM_WINDOW = 60 # seconds; how long we keep trusting our own commanded value

# --- module state (one process: uvicorn + the poll loop share it) ---
_last_commanded: int | None = None   # last setpoint we successfully commanded
_last_commanded_ts: float = 0.0      # when we commanded it
_hold_command_ts: float = 0.0        # when we commanded the pause hold temp
_hold_confirmed_ts: float = 0.0      # when a reading newer than the hold command confirmed it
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

    After we command a setpoint the grill lags, so a reading that is merely
    newer than the command may still show the old value. We therefore keep using
    our commanded value until a reading actually matches it (within pytboss
    rounding tolerance). A time limit (_COMMAND_CONFIRM_WINDOW) means a change
    made at the grill is still picked up even if our command is never confirmed.
    This stops a pause started right after a resume or temp change from saving a
    stale setpoint.
    """
    reported = (monitor.last_state or {}).get("grillSetTemp")
    if reported is not None and reported > 900:  # unknown-value sentinel
        reported = None
    if _last_commanded is not None:
        if time.time() - _last_commanded_ts < _COMMAND_CONFIRM_WINDOW:
            if reported is not None and abs(reported - _last_commanded) <= _SETPOINT_TOLERANCE:
                return reported  # a reading confirms what we commanded
            return _last_commanded  # reading is stale/lagging; keep our value
        # Window expired without confirmation: trust the reading so a change at
        # the grill is still picked up.
    return reported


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
    """Reachable and reporting recently. This says the link is up, not that the
    grill is fired on -- that is the module_on flag, which auto_resume checks
    separately before sending a restore (see the module docstring)."""
    return bool(monitor.connected) and (time.time() - (monitor.last_update or 0)) <= _live_window()


def _externally_changed(monitor) -> bool:
    """True when the grill reports a setpoint showing someone changed it at the
    grill itself.

    A reading only counts as evidence once one NEWER than the hold command has
    confirmed the hold temp, and a later reading then differs from it. A stale
    reading from before the hold command, or a blank poll, is not evidence, so a
    lagging grill never gets its pause cancelled. pytboss snaps to accepted
    setpoints and floors Celsius conversions, so comparisons allow a small
    tolerance. Side effect: records when a fresh reading confirms the hold.
    """
    global _hold_confirmed_ts
    if not is_paused():
        return False
    reported = (monitor.last_state or {}).get("grillSetTemp")
    if reported is None or reported > 900:  # blank poll: not a reading
        return False
    hold = _int_setting("pause_hold_temp")
    if hold is None:
        return False
    ts = monitor.last_update or 0
    if ts <= _hold_command_ts:  # stale: read before we commanded the hold
        return False
    if abs(reported - hold) <= _SETPOINT_TOLERANCE:
        # A fresh reading confirms the hold temp; remember when.
        if ts > _hold_confirmed_ts:
            _hold_confirmed_ts = ts
        return False
    # A fresh reading differs from the hold. Only an external change if the hold
    # had already been confirmed by an earlier fresh reading.
    return _hold_confirmed_ts > 0 and ts > _hold_confirmed_ts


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
    global _hold_command_ts, _hold_confirmed_ts
    async with get_lock():
        if is_paused():
            raise ValueError("already paused")
        # A grill we know is off cannot be paused: dropping its setpoint would
        # be meaningless, and lighting it is not what a pause is for. Unknown ->
        # proceed as before (reachability is the only signal we have).
        if getattr(monitor, "module_on", None) is False:
            raise ValueError("the grill is off; light it before pausing")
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
        _hold_command_ts = time.time()
        _hold_confirmed_ts = 0.0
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
    - At the deadline with the grill known to be off -> send nothing, clear,
      alert; a restore command could re-light it.
    - Past the grace window (e.g. the app was down) -> send nothing, clear,
      alert; never send a stale setpoint hours later.
    - At the deadline, reachable -> restore under a timeout. If the command keeps
      failing, or the grill is unreachable, keep the pause, retry, alert once,
      and give up with a final "not restored" alert after the grace window.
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

        # Known off: sending a restore command to a grill we know is off could
        # re-light it. Send nothing, clear the pause, and tell the user.
        if getattr(monitor, "module_on", None) is False:
            cancel("grill is known off; not restoring")
            await _alert("pause_not_restored",
                         "meat-monitor: the pause timer ended but the grill is off, so I sent "
                         f"nothing. Your saved setpoint ({saved}{unit}) was not restored. Set it "
                         "manually when you next light the grill.")
            return

        # Grace window passed (e.g. the app was down past the deadline): never
        # send a stale setpoint. Clear and tell the user it was not restored.
        if now - _deadline() > RETRY_GIVEUP_SECONDS:
            cancel("auto-resume: grace window passed before restore")
            await _alert("pause_not_restored",
                         "meat-monitor: the pause ended a while ago and I missed the window to restore "
                         f"your setpoint (I was likely down). Nothing was sent. The grill may be at the "
                         f"pause temperature ({hold}{unit}). Please set it manually.")
            return

        # Try to restore. A failure (unreachable grill, or a command that keeps
        # erroring or timing out) uses the same retry + alert rules.
        reachable = _live(monitor)
        restored = False
        if reachable:
            try:
                await asyncio.wait_for(_command(monitor, saved), timeout=_COMMAND_TIMEOUT)
                restored = True
            except asyncio.TimeoutError:
                log.warning("auto-resume command timed out; will retry")
            except Exception as e:  # noqa: BLE001 - grill not accepting commands; retry
                log.warning("auto-resume failed (%s); will retry", e)

        if restored:
            cancel("auto-resume restored")
            log.info("pause auto-resume: restored %s%s", saved, unit)
            return

        # Not restored: alert on the first failure. The grace-window check above
        # clears the pause and sends the final alert once the window passes.
        if not db.get_setting("pause_retry_since"):
            db.set_setting("pause_retry_since", str(now))
            reason = ("the grill is unreachable" if not reachable
                      else "the grill is not accepting the restore command")
            await _alert("pause_stalled",
                         f"meat-monitor: the pause timer ended but {reason}. "
                         "I'll keep retrying to restore your setpoint.")