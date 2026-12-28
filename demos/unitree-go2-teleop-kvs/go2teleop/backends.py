"""The last hop: from the bridge to the Go2's high-level motion service ("sport").

Both Unitree SDKs expose the same SportClient (Init, SetTimeout, Move, StopMove,
StandUp, StandDown, BalanceStand, RecoveryStand), so one wrapper serves both:

  dds     unitree_sdk2_python over DDS on the robot's wired network. Go2 EDU.
  webrtc  unitree_webrtc_sdk over the Unitree app's WebRTC protocol. Go2 Air, Pro, X, EDU.
  fake    no robot; records the calls. For tests and dry runs.

The SDKs are imported only when their backend is opened.

Move is a velocity command that the robot keeps only while it is refreshed, like a
joystick; the bridge re-sends it at a fixed rate. Damp (motors off, the robot drops)
is deliberately not exposed: no remote command or failure path here may cut the motors.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, List, Optional, Tuple

from .camera import FakeSource, WebRtcSource

log = logging.getLogger(__name__)
SDK_TIMEOUT_S = 10.0
SNAPSHOT_TIMEOUT_S = 3.0
HINTS = {3102: ": could not send, the link to the robot is down; restart the bridge",
         -1: ": the robot refuses this in its current posture",
         3203: ": this robot does not have this move",
         3104: ": no answer in time, the robot may still be moving",
         4201: ": the robot stopped waiting, it may still be moving"}
MAY_STILL_MOVE = (3104, 4201)
# built-in moves: name here -> SportClient method, the same in both SDKs
GESTURES = {"hello": "Hello", "sit": "Sit", "rise_sit": "RiseSit", "stretch": "Stretch", "heart": "Heart",
            "dance1": "Dance1"}
# seconds each one takes, from the SDK. StopMove does not cut them short on a real Go2.
GESTURE_S = {"hello": 6, "sit": 5, "rise_sit": 5, "stretch": 7, "heart": 9, "dance1": 18}


class SportBackend:
    """Wraps either SDK's SportClient. Every call returns the SDK code (0 = accepted)."""

    def __init__(self, client: Any, name: str, closer: Optional[Callable[[], None]] = None,
                 camera_source: Any = None) -> None:
        self._c = client
        self.name = name
        self._closer = closer
        self._warned: dict = {}                 # (call, code) -> time of the last warning
        self.camera_source = camera_source      # see camera.py; None = no camera with this backend

    def _check(self, what: str, code: Any) -> int:
        if code not in (0, None):
            now = time.monotonic()              # Move fails 20 times per second when the robot is gone
            if now - self._warned.get((what, code), float("-inf")) >= 1.0:
                self._warned[(what, code)] = now
                log.warning("%s returned %s%s", what, code, HINTS.get(code, ""))
        return 0 if code is None else int(code)

    def move(self, vx: float, vy: float, vyaw: float) -> int:
        return self._check("Move", self._c.Move(vx, vy, vyaw))

    def stop_move(self) -> int:
        return self._check("StopMove", self._c.StopMove())

    def stand_up(self) -> int:
        return self._check("StandUp", self._c.StandUp())

    def stand_down(self) -> int:
        return self._check("StandDown", self._c.StandDown())

    def balance_stand(self) -> int:
        return self._check("BalanceStand", self._c.BalanceStand())

    def recovery_stand(self) -> int:
        return self._check("RecoveryStand", self._c.RecoveryStand())

    def gesture(self, name: str) -> int:
        """Blocks until the robot answers, which the SDK documents as the end of the move (up to 18 s)."""
        method = GESTURES[name]
        return self._check(method, getattr(self._c, method)())

    def close(self) -> None:
        if self._closer:
            self._closer()


def open_dds(interface: str, domain: int = 0) -> SportBackend:
    """Go2 EDU: the machine running this is on the robot's 192.168.123.x network via `interface`."""
    try:
        from unitree_sdk2py.core.channel import ChannelFactoryInitialize
        from unitree_sdk2py.go2.sport.sport_client import SportClient
    except ImportError as e:
        raise SystemExit(f"dds backend needs unitree_sdk2_python (see README): {e}") from None
    ChannelFactoryInitialize(domain, interface)
    c = SportClient()
    c.SetTimeout(SDK_TIMEOUT_S)
    c.Init()
    return SportBackend(c, f"dds:{interface}")


class ModeLog:
    """Logs the mode code the robot reports, each time it changes: what the body really does."""

    def __init__(self, names: dict) -> None:
        self._names = names
        self._last: Any = None

    def __call__(self, state: Any) -> None:
        code = state.get("error_code") if isinstance(state, dict) else getattr(state, "error_code", None)
        if code != self._last:
            self._last = code
            log.info("robot reports mode %s (%s)", code, self._names.get(code, "unknown"))


def _watch_mode(conn: Any) -> None:
    """Optional: driving must work even if this topic does not."""
    try:
        from unitree_webrtc_sdk.core.channel import ChannelSubscriber
        from unitree_webrtc_sdk.go2.sport.sport_state import MCF_MODE_CODES, SPORT_MODE_STATE_TOPIC
        ChannelSubscriber(SPORT_MODE_STATE_TOPIC, connection=conn).Init(ModeLog(MCF_MODE_CODES))
    except Exception:
        log.exception("cannot read the robot's mode; driving is not affected")


def open_webrtc() -> SportBackend:
    """Go2 over WebRTC. Connection settings come from UNITREE_* environment variables
    (UNITREE_CONNECTION_METHOD, UNITREE_ROBOT_IP, UNITREE_AES_KEY, ...), see README."""
    try:
        from unitree_webrtc_sdk import ChannelFactoryInitialize, RobotConnection
        from unitree_webrtc_sdk.go2.sport.sport_client import SportClient
        from unitree_webrtc_sdk.go2.video.video_client import VideoClient
    except ImportError as e:
        raise SystemExit(f"webrtc backend needs unitree-webrtc-sdk (see README): {e}") from None
    conn = RobotConnection.from_env().connect()
    ChannelFactoryInitialize(conn)
    c = SportClient()
    c.SetTimeout(SDK_TIMEOUT_S)
    c.Init()
    v = VideoClient()
    v.SetTimeout(SNAPSHOT_TIMEOUT_S)
    v.Init()
    _watch_mode(conn)
    return SportBackend(c, "webrtc", closer=conn.close, camera_source=WebRtcSource(conn, v))


class FakeSportClient:
    """Stands in for SportClient. Thread-safe call log of (monotonic time, method, args)."""

    def __init__(self) -> None:
        self.calls: List[Tuple[float, str, tuple]] = []
        self._lock = threading.Lock()

    def _rec(self, name: str, *args: float) -> int:
        with self._lock:
            self.calls.append((time.monotonic(), name, args))
        return 0

    def snapshot(self) -> List[Tuple[float, str, tuple]]:
        with self._lock:
            return list(self.calls)

    def Move(self, vx: float, vy: float, vyaw: float) -> int:  # noqa: N802 (SDK names)
        return self._rec("Move", vx, vy, vyaw)

    def StopMove(self) -> int:  # noqa: N802
        return self._rec("StopMove")

    def StandUp(self) -> int:  # noqa: N802
        return self._rec("StandUp")

    def StandDown(self) -> int:  # noqa: N802
        return self._rec("StandDown")

    def BalanceStand(self) -> int:  # noqa: N802
        return self._rec("BalanceStand")

    def RecoveryStand(self) -> int:  # noqa: N802
        return self._rec("RecoveryStand")

    def Hello(self) -> int:  # noqa: N802
        return self._rec("Hello")

    def Sit(self) -> int:  # noqa: N802
        return self._rec("Sit")

    def RiseSit(self) -> int:  # noqa: N802
        return self._rec("RiseSit")

    def Stretch(self) -> int:  # noqa: N802
        return self._rec("Stretch")

    def Heart(self) -> int:  # noqa: N802
        return self._rec("Heart")

    def Dance1(self) -> int:  # noqa: N802
        return self._rec("Dance1")


def open_fake() -> SportBackend:
    return SportBackend(FakeSportClient(), "fake", camera_source=FakeSource())
