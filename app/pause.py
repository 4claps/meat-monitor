"""Soft-pause: hold the grill at minimum temp while the lid is open.

Opening the lid dumps heat; the controller feeds extra pellets to recover and
overshoots when the lid closes. Pausing drops the setpoint to the grill's
minimum so the controller coasts (stops feeding) instead of chasing the dip.
After PAUSE_SECONDS it auto-resumes, restoring the saved setpoint. "Resume
now" restores early.

Safety: auto-resume is unattended, so it only restores while the grill is
connected and has reported live temperatures recently. A grill that has been
switched off is never poked. Manual resume mirrors the normal Set-temperature
control (the user is present and explicit).
"""
import logging
import time

from . import catalog, config, db

log = logging.getLogger("pause")

PAUSE_SECONDS = 300  # auto-resume after 5 minutes
_FALLBACK_HOLD_TEMP = 180  # used when the model's min_temp is unknown


def hold_temp(grill_model: str) -> int:
    """Temperature to drop to while paused: the model's minimum, else 180F."""
    m = catalog.get(grill_model) if grill_model else None
    if m and m.get("min_temp"):
        try:
            return int(m["min_temp"])
        except (TypeError, ValueError):
            pass
    return _FALLBACK_HOLD_TEMP


def is_paused() -> bool:
    return db.get_setting("pause_active") == "true"


def _deadline() -> float:
    try:
        return float(db.get_setting("pause_deadline") or 0)
    except (TypeError, ValueError):
        return 0.0


def seconds_left() -> int:
    return max(0, int(round(_deadline() - time.time())))


def _clear() -> None:
    for k in ("pause_active", "pause_saved_setpoint", "pause_deadline"):
        db.set_setting(k, "")


def status() -> dict:
    """Dashboard view: paused?, the setpoint to restore, and the countdown."""
    if not is_paused():
        return {"paused": False}
    saved = db.get_setting("pause_saved_setpoint")
    return {
        "paused": True,
        "saved_setpoint": int(saved) if saved else None,
        "seconds_left": seconds_left(),
        "hold_temp": hold_temp(db.get_setting("grill_model") or ""),
    }


async def start(monitor, grill_model: str) -> dict:
    """Drop the grill to the hold temp, save the setpoint, arm the timer."""
    if is_paused():
        raise ValueError("already paused")
    state = monitor.last_state or {}
    current = state.get("grillSetTemp")
    if current is None or current > 900:  # None, or an unknown-value sentinel
        raise ValueError("no current setpoint to save; is the grill on and reporting?")
    hold = hold_temp(grill_model)
    await monitor.set_grill_temp(hold)  # grill errors propagate (endpoint -> 502)
    db.set_setting("pause_active", "true")
    db.set_setting("pause_saved_setpoint", str(int(current)))
    db.set_setting("pause_deadline", str(time.time() + PAUSE_SECONDS))
    log.info("pause: setpoint %s held at %s F (auto-resume in %ds)", current, hold, PAUSE_SECONDS)
    return {"hold_temp": hold, "seconds": PAUSE_SECONDS, "saved_setpoint": int(current)}


async def resume(monitor) -> dict:
    """Restore the saved setpoint now and disarm the timer."""
    if not is_paused():
        raise ValueError("not paused")
    saved = db.get_setting("pause_saved_setpoint")
    if not saved:
        _clear()
        raise ValueError("pause had no saved setpoint to restore")
    await monitor.set_grill_temp(int(saved))  # grill errors propagate
    _clear()
    log.info("pause: resumed, restored setpoint %s F", saved)
    return {"restored": int(saved)}


def _live_window() -> float:
    # Generous enough to ride out the firmware briefly blanking status frames
    # right after a command, but stale enough that a switched-off grill fails it.
    return max(60.0, 5.0 * config.POLL_INTERVAL)


async def auto_resume(monitor) -> None:
    """Poll-loop tick: restore the setpoint once the pause deadline passes.

    Unattended, so it is conservative: it only restores while the grill is
    connected and has reported live temperatures recently. A grill that has
    been switched off is never poked; the pause is simply cleared and the cook
    continues when the user sets a temperature again.
    """
    if not is_paused():
        return
    if time.time() < _deadline():
        return
    fresh = (time.time() - (monitor.last_update or 0)) <= _live_window()
    if not monitor.connected or not fresh:
        _clear()
        log.info("pause auto-resume skipped (grill not live); pause cleared")
        return
    saved = db.get_setting("pause_saved_setpoint")
    if not saved:
        _clear()
        return
    try:
        await monitor.set_grill_temp(int(saved))
        _clear()
        log.info("pause auto-resume: restored setpoint %s F", saved)
    except Exception as e:  # noqa: BLE001 - grill unreachable; retry next tick
        log.warning("pause auto-resume failed (%s); will retry", e)