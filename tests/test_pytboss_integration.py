"""Integration tests for grill power state using the REAL pytboss classes.

Only the network connection is faked (FakeConnection below). pytboss's Grill /
ControlBoard / parse routines and its frame builders are the real ones from the
installed pytboss package, and GrillMonitor.start() + poll() run end to end.
That is the point: the unit tests stub pytboss, so they cannot catch regressions
in how GrillMonitor hooks pytboss (e.g. assigning to its frozen dataclass) or in
the real frame layouts. These tests can.

They need pytboss, which the bare host does not have. Run them where it is
installed -- the app image / container:

    docker run --rm -v "$PWD":/work -w /work \
        lg-grill-monitor-grill-monitor:latest \
        python tests/test_pytboss_integration.py

If pytboss is not importable the suite prints SKIP and exits 0.
"""
import asyncio
import os
import sys

# Repo root (this file lives in tests/).
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

try:
    import pytboss.grills as pg
    from pytboss import testing
except ImportError:
    print("SKIP - pytboss not installed; run inside the app image/container")
    sys.exit(0)

import app.grill as grill_mod  # noqa: E402
from app.grill import GrillMonitor  # noqa: E402

results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS" if cond else "FAIL"), "-", name, ("| " + str(extra) if extra != "" else ""))


def run_test(name, fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - a raising test is a failed test
        results.append(False)
        print(f"FAIL - {name} | {type(e).__name__}: {e}")


# Real 40-byte LBL FE0B frame captured from the grill (byte 21 = 0x01 = on).
# pytboss DISCARDS this frame (its length guard wants 41 bytes), so moduleIsOn
# must come from GrillMonitor's byte-21 decode. testing.status_frame cannot stand
# in here: it synthesizes a 42-byte frame that pytboss parses fine, which is not
# the real LBL situation.
LBL_ON_SC11 = "FE0B00000000050700050700000000000000070802010001000000000000000000000100000000FF"


class FakeConnection:
    """The only faked piece: the transport PitBoss talks to.

    Implements just the surface GrillMonitor/PitBoss use during start/poll/stop
    and returns canned frames, so no grill or network is ever touched.
    """

    def __init__(self, board_id, base_url=None, **kwargs):
        self.board_id = board_id
        self.sc11 = None
        self.sc12 = None
        self._connected = False

    async def connect(self):
        self._connected = True

    async def disconnect(self):
        self._connected = False

    def is_connected(self):
        return self._connected

    def set_state_callback(self, cb):
        pass

    def set_vdata_callback(self, cb):
        pass

    async def send_command(self, cmd, params):
        if cmd == "PB.GetState":
            return {"sc_11": self.sc11, "sc_12": self.sc12}
        return {}


def _fe0c_for(model, **temps):
    """A real FE0C temperature frame for `model`, built by pytboss itself."""
    return testing.temperatures_frame(pg.get_grill(model), **temps)


# ---------------------------------------------- 7a: LBL start() + poll()

def t_lbl_start_poll():
    """start() + poll() against real pytboss, only the connection faked.

    On the pre-fix commit this fails inside start(): the old capture assigned to
    ControlBoard.parse_status on the instance, and ControlBoard is a frozen
    dataclass, so start() raised "cannot assign to field 'parse_status'".
    """
    real_cls = grill_mod.WebSocketConnection
    grill_mod.WebSocketConnection = FakeConnection
    try:
        async def scenario():
            m = GrillMonitor("LBL-TEST", "LG1200BL", "wss://relay.invalid", "LBL")
            m._conn.sc11 = LBL_ON_SC11   # real 40-byte frame pytboss discards
            m._conn.sc12 = _fe0c_for("LG1200BL", grillTemp=225, grillSetTemp=360, p1Temp=170)
            await m.start()
            check("7a: start resolved the board to LBL", m._board_name == "LBL", m._board_name)
            st = await m.poll()
            check("7a: poll returned a state dict", st is not None)
            check("7a: temps came from the real FE0C parse",
                  st is not None and st.get("grillTemp") == 225,
                  st.get("grillTemp") if st else None)
            check("7a: moduleIsOn decoded from byte 21 (on frame -> True)",
                  st is not None and st.get("moduleIsOn") is True,
                  st.get("moduleIsOn") if st else None)
            check("7a: monitor.module_on property agrees", m.module_on is True, m.module_on)
            await m.stop()
        asyncio.run(scenario())
    finally:
        grill_mod.WebSocketConnection = real_cls


run_test("lbl_start_poll", t_lbl_start_poll)


# ------------------------------------- 7b: item 1 on a non-LBL board

def t_nonlbl_keeps_pytboss():
    """Item 1: pytboss's moduleIsOn must survive on a non-LBL board.

    PBM's status frame puts the power flag somewhere other than byte 21 (byte 21
    is 0 here), so a naive byte-21 decode would report "off" while the grill is
    on -- the bug this change fixes. pytboss parses PBM correctly; the monitor
    must keep its value instead of clobbering it.
    """
    pbm = next(gr for gr in pg.get_grills()
               if gr.control_board is not None and gr.control_board.name == "PBM")
    sc11 = testing.status_frame(pbm, moduleIsOn=True, grillTemp=225)
    pytboss_state = pbm.control_board.parse_status(sc11) or {}
    check("7b: real pytboss parses PBM moduleIsOn=True",
          pytboss_state.get("moduleIsOn") is True, pytboss_state.get("moduleIsOn"))
    parts = [int(sc11[i:i + 2], 16) for i in range(0, len(sc11), 2)]
    check("7b: PBM byte 21 is not the power flag (it is %s)" % parts[21],
          parts[21] != 1, parts[21])
    # Run the monitor's power logic over pytboss's parsed state (board = PBM).
    m = GrillMonitor.__new__(GrillMonitor)   # logic only; no connection needed
    m._module_on = None
    m._board_name = "PBM"
    st = dict(pytboss_state)
    m._apply_power_state(st, sc11)
    check("7b: item1 - PBM moduleIsOn kept True (byte-21 did not clobber it)",
          st.get("moduleIsOn") is True, st.get("moduleIsOn"))


run_test("nonlbl_keeps_pytboss", t_nonlbl_keeps_pytboss)


print()
passed = sum(results)
print(f"{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)