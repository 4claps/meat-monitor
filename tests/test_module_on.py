"""Grill power-state (moduleIsOn) detection tests.

The grill's FE0B status frame is 40 bytes, but pytboss discards it (its length
guard wants 41), so the power flag at byte 21 never reached the app and the
dashboard could not tell on from off. GrillMonitor now captures the raw frame
and decodes that byte itself. These tests pin the decode against real frames
captured from the grill on 2026-12-24 (byte 21: 0x01 = on, 0x02 = off) plus the
carry-forward behavior when the firmware momentarily blanks the frame.

Runs in-process; no grill or network needed. pytboss is stubbed when the host
lacks it (the decode logic is pure Python).

Run:  python tests/test_module_on.py
"""
import os
import sys
import types

# Repo root (this file lives in tests/).
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

# grill.py imports pytboss at module load; stub it when the host lacks it so the
# pure decode logic is still testable (same approach test_pause.py uses for
# prometheus_client).
try:
    import pytboss  # noqa: F401
except ImportError:
    _p = types.ModuleType("pytboss")
    _p.PitBoss = object
    _p.WebSocketConnection = object
    sys.modules["pytboss"] = _p

from app.grill import GrillMonitor  # noqa: E402

# Real frames captured from the grill. Byte 21 (0-indexed, FE0B header included)
# is the power flag: 0x01 = fired on, 0x02 = off.
ON_FRAME = "FE0B00000000050700050700000000000000070802010001000000000000000000000100000000FF"
OFF_FROZEN = "FE0B00000002000802060400000000000002070502020001000000000000000000000100000000FF"
OFF_FRESH = "FE0B00000000050700060700000000000001020302020001000000000000000000000100000000FF"

results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS" if cond else "FAIL"), "-", name, ("| " + str(extra) if extra != "" else ""))


class _Stub:
    """Minimal stand-in exposing just what _apply_power_state touches."""
    decode_module_on = staticmethod(GrillMonitor.decode_module_on)

    def __init__(self, board="LBL"):
        self._module_on = None
        self._board_name = board


def apply(frame, prior=None, board="LBL", st=None):
    """Run _apply_power_state with a captured frame (or None) and a prior flag.

    `st` is the dict the poll loop hands in: normally just temps, but it already
    carries moduleIsOn when pytboss parsed the status frame itself.
    """
    s = _Stub(board)
    s._module_on = prior
    if st is None:
        st = {"grillTemp": 200}
    GrillMonitor._apply_power_state(s, st, frame)
    return st.get("moduleIsOn", "ABSENT")


# --- decode_module_on: the core byte-21 logic, against real frames ---
check("on frame -> True", GrillMonitor.decode_module_on(ON_FRAME) is True)
check("off (frozen) frame -> False", GrillMonitor.decode_module_on(OFF_FROZEN) is False)
check("off (fresh, panel) frame -> False", GrillMonitor.decode_module_on(OFF_FRESH) is False)
check("None -> None", GrillMonitor.decode_module_on(None) is None)
check("empty string -> None", GrillMonitor.decode_module_on("") is None)
check("wrong frame (FE0C) -> None", GrillMonitor.decode_module_on("FE0C0000") is None)
check("odd-length hex -> None", GrillMonitor.decode_module_on("FE0B0") is None)
check("too short for byte 21 -> None", GrillMonitor.decode_module_on("FE0B000000") is None)
check("non-hex bytes -> None", GrillMonitor.decode_module_on("FE0BZZ00") is None)
# Byte 21 other than 1 or 2 is unknown, never assumed "off" (item 2).
other_byte = ON_FRAME[:42] + "00" + ON_FRAME[44:]
check("byte 21 = 0 (not 1/2) -> None, not False", GrillMonitor.decode_module_on(other_byte) is None)

# --- _apply_power_state: fresh decode + carry-forward across a blanked frame ---
check("apply: on frame sets True", apply(ON_FRAME) is True)
check("apply: off frame sets False", apply(OFF_FRESH) is False)
check("apply: blanked frame carries prior True", apply(None, prior=True) is True)
check("apply: blanked frame carries prior False", apply(None, prior=False) is False)
check("apply: blanked + no prior leaves key absent", apply(None, prior=None) == "ABSENT")
check("apply: fresh decode overrides prior", apply(OFF_FRESH, prior=True) is False)

# --- item 1: pytboss's value wins; byte-21 is an LBL-only fallback ---
check("item1: pytboss moduleIsOn kept even when byte-21 disagrees",
      apply(OFF_FRESH, st={"moduleIsOn": True, "grillTemp": 200}) is True)
check("item1: non-LBL + no pytboss value -> unknown, no byte-21 guess",
      apply(OFF_FRESH, board="PBM") == "ABSENT")
check("item1: non-LBL keeps pytboss moduleIsOn",
      apply(OFF_FRESH, board="PBM", st={"moduleIsOn": True, "grillTemp": 200}) is True)

print()
passed = sum(results)
print(f"{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)