"""Probe-target alert engine.

Fires when a probe reaches its target. Delivery: always recorded to the DB
(shown on the dashboard); optionally pushed to ntfy and/or a generic webhook.
A per-probe cooldown prevents repeat spam while the probe stays above target.
"""
import logging
import time

import aiohttp

log = logging.getLogger("alerts")


class AlertEngine:
    def __init__(
        self,
        db,
        ntfy_topic: str = "",
        webhook_url: str = "",
        cooldown: float = 600,
    ) -> None:
        self.db = db
        self.ntfy_topic = ntfy_topic
        self.webhook_url = webhook_url
        self.cooldown = cooldown
        self._last: dict[str, float] = {}

    async def check(self, state: dict) -> None:
        unit = "F" if state.get("isFahrenheit", True) else "C"
        for probe in (1, 2):
            temp = state.get(f"p{probe}Temp")
            target = state.get(f"p{probe}Target")
            if temp is None or target is None or target <= 0:
                continue
            if temp >= target:
                await self._maybe_fire(
                    f"probe{probe}",
                    f"Probe {probe} reached its target: {temp}{unit} (target {target}{unit})",
                )

    async def _maybe_fire(self, key: str, message: str) -> None:
        now = time.time()
        if now - self._last.get(key, 0) < self.cooldown:
            return
        self._last[key] = now
        await self.fire("probe_reached", message)

    async def fire(self, kind: str, message: str) -> None:
        log.warning("ALERT %s: %s", kind, message)
        self.db.insert_alert(kind, message)
        if self.ntfy_topic:
            await self._ntfy(message)
        if self.webhook_url:
            await self._webhook(kind, message)

    async def _ntfy(self, message: str) -> None:
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(
                    f"https://ntfy.sh/{self.ntfy_topic}",
                    data=message.encode(),
                    timeout=aiohttp.ClientTimeout(total=10),
                )
        except Exception as e:  # noqa: BLE001
            log.error("ntfy send failed: %s", e)

    async def _webhook(self, kind: str, message: str) -> None:
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(
                    self.webhook_url,
                    json={"kind": kind, "message": message},
                    timeout=aiohttp.ClientTimeout(total=10),
                )
        except Exception as e:  # noqa: BLE001
            log.error("webhook send failed: %s", e)