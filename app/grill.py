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

# The grill's FE0B status frame is 40 bytes, but pytboss discards it: its length
# guard wants 41 bytes (a recipe-time field this firmware never sends), so the
# whole frame -- including the power flag -- is thrown away and moduleIsOn never
# reaches the app. Byte 21 of that frame is the power flag: 1 = fired on, 2 =
# off (verified against live frames, 2026-12-24). We capture the raw frame and
# decode just that byte ourselves; pytboss's own parsing is left untouched, so
# temperatures still come from the FE0C frame.
_MODULE_ON_OFFSET = 21
# ControlBoard is a frozen dataclass, so the captured frame can't live on the
# instance; one grill per process means a module holder is the simplest home.
_SC11_HOLDER = {"frame": None}
_sc11_hook_armed = False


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
        self._module_on: bool | None = None  # last decoded power flag

    async def start(self) -> None:
        await self._boss.start()
        self._arm_status_capture()
        log.info("grill connection started")

    async def stop(self) -> None:
        await self._boss.stop()

    @property
    def connected(self) -> bool:
        try:
            return self._boss.is_connected()
        except Exception:
            return False

    @property
    def module_on(self) -> bool | None:
        """True = fired on, False = off, None = not yet known."""
        return self._module_on

    def _arm_status_capture(self) -> None:
        """Snapshot the raw FE0B status frame on every parse (see module note).

        Capture-only: wrap ControlBoard.parse_status at the class level to
        record the message into _SC11_HOLDER, then call the original, so
        pytboss's own behavior (including discarding this 40-byte frame) is
        unchanged. ControlBoard is a frozen dataclass, so the frame lives in a
        module holder rather than on the instance. Armed once per process; a
        monitor rebuild reuses the hook already in place.
        """
        global _sc11_hook_armed
        if _sc11_hook_armed:
            return
        import pytboss.grills as _pg

        original = _pg.ControlBoard.parse_status

        def hooked(self_cb, message):
            _SC11_HOLDER["frame"] = message
            return original(self_cb, message)

        _pg.ControlBoard.parse_status = hooked
        _sc11_hook_armed = True

    @staticmethod
    def decode_module_on(sc11) -> bool | None:
        """Decode the power flag from a raw FE0B frame.

        True = on, False = off, None = unknown (frame absent / malformed / too
        short). Byte 21 counts from the start of the frame including the FE0B
        header, matching the vendor parser's `parts[21] === 1`.
        """
        if not sc11 or not isinstance(sc11, str):
            return None
        s = sc11.strip().upper()
        if not s.startswith("FE0B") or len(s) % 2:
            return None
        try:
            parts = [int(s[i:i + 2], 16) for i in range(0, len(s), 2)]
        except ValueError:
            return None
        if len(parts) <= _MODULE_ON_OFFSET:
            return None
        return parts[_MODULE_ON_OFFSET] == 1

    def _apply_power_state(self, st: dict, sc11) -> None:
        """Put the decoded power flag into the state dict.

        `sc11` is this poll's captured raw FE0B frame (None if the firmware
        blanked it, e.g. right after a command); in that case the last known
        flag is carried forward instead of flapping the dashboard on/off.
        """
        decoded = self.decode_module_on(sc11)
        if decoded is not None:
            self._module_on = decoded
        elif self._module_on is not None:
            decoded = self._module_on
        if decoded is not None:
            st["moduleIsOn"] = decoded

    async def poll(self, timeout: float = 8) -> dict | None:
        """Return the current state dict, or None if unavailable/empty."""
        self.poll_count += 1
        _SC11_HOLDER["frame"] = None  # fresh capture for this poll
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
        self._apply_power_state(st, _SC11_HOLDER["frame"])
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