"""Entry point: run the grill poller + web dashboard together."""
import asyncio
import logging
import time

import uvicorn

from . import __version__, config, db, metrics, pause, settings, web
from .alerts import AlertEngine
from .grill import GrillMonitor

log = logging.getLogger("main")


async def poll_loop(alerts: AlertEngine, interval: float) -> None:
    """Self-managing poll loop.

    Reads board_id/model from settings on every tick, so completing onboarding
    in the wizard (which writes settings after startup) is picked up without a
    restart. If the configured grill changes, the monitor is rebuilt. While no
    grill is configured yet (fresh install), it simply idles.
    """
    monitor = None
    cur_key = None
    started = False
    last_fast = 0.0
    try:
        while True:
            board_id = settings.get("board_id").strip()
            model = settings.get("grill_model").strip()
            if not board_id or not model:
                # Not configured yet — idle until the wizard fills this in.
                web.monitor = None
                await asyncio.sleep(interval)
                continue

            relay = settings.get("relay_url")
            control_board = settings.get("control_board").strip() or None
            key = (board_id, model, relay, control_board)
            if monitor is None or key != cur_key:
                if monitor is not None:
                    try:
                        await monitor.stop()
                    except Exception:  # noqa: BLE001
                        pass
                monitor = GrillMonitor(board_id, model, relay, control_board)
                cur_key = key
                started = False
                web.monitor = monitor

            if not started:
                try:
                    await monitor.start()
                    started = True
                    log.info("grill connected")
                except Exception as e:  # noqa: BLE001
                    log.warning("connect failed, retrying in %ss: %s", interval, e)
                    await asyncio.sleep(interval)
                    continue

            state = await monitor.poll(timeout=config.GET_STATE_TIMEOUT)
            if state:
                # Probe 2's target lives in virtual data on this board (the FE0C
                # frame doesn't report it); merge it in for alerts + dashboard.
                vt = await monitor.get_virtual_targets()
                if vt.get(2) is not None:
                    state["p2Target"] = vt[2]
                db.insert_state(state)
                await alerts.check(state)
                metrics.update_from_state(state)
            metrics.grill_connected.set(1 if monitor.connected else 0)
            # Auto-resume a soft pause once its timer expires (guarded: only
            # restores while the grill is live, never re-ignites an off grill).
            await pause.auto_resume(monitor)
            # Optionally ask the grill to push fast (every 5s for 5 min). Off by default.
            if config.FAST_UPDATE_EVERY > 0 and time.monotonic() - last_fast >= config.FAST_UPDATE_EVERY:
                try:
                    if state and state.get("moduleIsOn"):
                        await monitor.request_fast_updates()
                        last_fast = time.monotonic()
                except Exception as e:  # noqa: BLE001
                    log.debug("fast updates failed: %s", e)
            await asyncio.sleep(interval)
    finally:
        if monitor is not None:
            try:
                await monitor.stop()
            except Exception:  # noqa: BLE001
                pass


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log.info("meat-monitor v%s", __version__)
    db.init(config.DB_PATH)
    settings.init()  # mint the session-signing secret on first run
    alerts = AlertEngine(
        db, config.ALERT_NTFY_TOPIC, config.ALERT_WEBHOOK_URL, config.ALERT_COOLDOWN
    )
    web.alerts = alerts
    pause.bind_alerts(alerts)  # pause auto-resume alerts on stall / give-up
    # web.monitor is created and managed by poll_loop once a grill is configured.

    if settings.is_onboarded():
        log.info("onboarded (model=%s); poll loop starting", settings.get("grill_model"))
    else:
        log.info("not onboarded yet; setup wizard available at /setup")

    poller = asyncio.create_task(poll_loop(alerts, config.POLL_INTERVAL))
    uv_config = uvicorn.Config(
        web.app, host=config.WEB_HOST, port=config.WEB_PORT, log_level="info"
    )
    server = uvicorn.Server(uv_config)
    try:
        await server.serve()
    finally:
        poller.cancel()
        try:
            await poller
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass