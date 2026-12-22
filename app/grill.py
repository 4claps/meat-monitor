"""Grill connection + polling + control via pytboss.

WebSocketConnection auto-reconnects with exponential backoff, so this is
safe to run 24/7. get_state() is a live RPC; the firmware blanks its status
frames briefly after any command, so an empty read is possible and is skipped
rather than logged as data.
"""
import asyncio
import logging
import time

from pytboss import PitBoss, WebSocketConnection

log = logging.getLogger("grill")


class GrillMonitor:
    def __init__(
        self,
        board_id: str,
        model: str,
        relay_url: str,
        control_board: str | None = None,
    ) -> None:
        self._conn = WebSocketConnection(board_id, base_url=relay_url)
        self._boss = PitBoss(self._conn, model, control_board=control_board)
        self.last_state: dict | None = None
        self.last_error: str | None = None
        self.last_update: float = 0.0
        self.poll_count: int = 0
        self.empty_count: int = 0

    async def start(self) -> None:
        await self._boss.start()
        log.info("grill connection started")

    async def stop(self) -> None:
        await self._boss.stop()

    @property
    def connected(self) -> bool:
        try:
            return self._boss.is_connected()
        except Exception:
            return False

    async def poll(self, timeout: float = 8) -> dict | None:
        """Return the current state dict, or None if unavailable/empty."""
        self.poll_count += 1
        try:
            st = await asyncio.wait_for(self._boss.get_state(), timeout=timeout)
        except Exception as e:  # noqa: BLE001 - any transport/RPC error
            self.last_error = f"{type(e).__name__}: {e}"
            log.debug("poll failed: %s", self.last_error)
            return None
        if not st or st.get("grillTemp") is None:
            # Firmware blanks status frames right after a command; skip empty reads.
            self.empty_count += 1
            self.last_error = None
            return None
        self.last_state = dict(st)
        self.last_error = None
        self.last_update = time.time()
        return self.last_state

    # --- control ---
    async def set_grill_temp(self, temp: int):
        return await self._boss.set_grill_temperature(temp)

    def _fahrenheit(self) -> bool:
        return (self.last_state or {}).get("isFahrenheit", True)

    def _to_store(self, temp: int) -> int:
        # The virtual-data store is always Fahrenheit.
        if self._fahrenheit():
            return int(temp)
        return round(temp * 9 / 5 + 32)

    def _from_store(self, temp) -> int:
        if self._fahrenheit():
            return int(temp)
        return round((temp - 32) * 5 / 9)

    async def set_probe_target(self, probe: int, temp: int):
        if probe == 1:
            # LBL has a board command for probe 1; the grill reports it back.
            return await self._boss.set_probe_target(1, temp)
        # Probe 2 has no board command on LBL. pytboss routes it through virtual
        # data but gates that on moduleIsOn, which this grill's 40-byte FE0B
        # frame never populates, so write the virtual-data store directly.
        data = await self._boss.get_virtual_data()
        data["p2T"] = self._to_store(temp)
        return await self._boss.set_virtual_data(data)

    async def get_virtual_targets(self) -> dict[int, int]:
        """Probe targets held in virtual data (probe 2's only home on LBL)."""
        try:
            data = await self._boss.get_virtual_data()
        except Exception:
            return {}
        out: dict[int, int] = {}
        for n in (1, 2):
            raw = data.get(f"p{n}T")
            if isinstance(raw, (int, float)):
                out[n] = self._from_store(raw)
        return out

    async def turn_on(self):
        return await self._boss.turn_grill_on()

    async def turn_off(self):
        return await self._boss.turn_grill_off()

    async def request_fast_updates(self):
        return await self._boss.request_fast_updates()