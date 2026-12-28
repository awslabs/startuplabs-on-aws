"""Wire format between the operator CLI and the robot bridge.

Topics, with <thing> the IoT thing name of the robot:

  go2/<thing>/cmd/<session>   operator -> robot, JSON command, QoS 0
  go2/<thing>/status          robot -> operator, JSON heartbeat about once a second

<session> is a random id the CLI picks at start. The bridge uses it to give one
operator at a time the controls (a lease). It is coordination between operators who
are all allowed to drive, not authorization: who may publish to cmd/ at all is decided
by the IoT and IAM policies in infra/.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Optional

VERSION = 1
MAX_PAYLOAD = 512
MOTION_ACTIONS = ("stop", "stand_up", "stand_down", "balance_stand", "recovery_stand")
CAMERA_ACTIONS = ("photo", "video_start", "video_stop")
# built-in moves of the robot; "sit" also gets it up again when it is sitting
GESTURE_ACTIONS = ("hello", "sit", "stretch", "heart", "dance1")
ACTIONS = MOTION_ACTIONS + CAMERA_ACTIONS + GESTURE_ACTIONS
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_THING = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def check_thing(thing: str) -> str:
    if not _THING.match(thing or ""):
        raise ValueError(f"bad thing name {thing!r}: use letters, digits, _ and - only")
    return thing


def check_session(session: str) -> str:
    if not _ID.match(session or ""):
        raise ValueError(f"bad session id {session!r}")
    return session


def cmd_topic(thing: str, session: str) -> str:
    return f"go2/{check_thing(thing)}/cmd/{check_session(session)}"


def cmd_filter(thing: str) -> str:
    return f"go2/{check_thing(thing)}/cmd/+"


def status_topic(thing: str) -> str:
    return f"go2/{check_thing(thing)}/status"


def session_of(topic: str, thing: str) -> str:
    """The <session> segment of a cmd topic, or ValueError if the topic is not one."""
    prefix = f"go2/{thing}/cmd/"
    if not topic.startswith(prefix):
        raise ValueError(f"not a command topic: {topic!r}")
    return check_session(topic[len(prefix):])


@dataclass(frozen=True)
class Limits:
    """Hard speed caps the bridge applies to every command, whatever the operator sends."""

    vx: float = 0.5     # m/s forward and back
    vy: float = 0.3     # m/s sideways
    vyaw: float = 0.8   # rad/s turn

    def clamp(self, vx: float, vy: float, vyaw: float) -> tuple:
        return (_clip(vx, self.vx), _clip(vy, self.vy), _clip(vyaw, self.vyaw))


def _clip(v: float, cap: float) -> float:
    return max(-cap, min(cap, v))


@dataclass(frozen=True)
class Command:
    seq: int
    vx: float = 0.0
    vy: float = 0.0
    vyaw: float = 0.0
    action: Optional[str] = None

    @property
    def is_zero(self) -> bool:
        return self.vx == 0 and self.vy == 0 and self.vyaw == 0


def encode_move(seq: int, vx: float, vy: float, vyaw: float) -> bytes:
    return json.dumps({"v": VERSION, "seq": seq, "vx": round(vx, 3), "vy": round(vy, 3), "vyaw": round(vyaw, 3)}).encode()


def encode_action(seq: int, action: str) -> bytes:
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    return json.dumps({"v": VERSION, "seq": seq, "action": action}).encode()


def decode(payload: bytes) -> Command:
    """Parse and validate one command. Anything unexpected raises ValueError."""
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload of {len(payload)} bytes is over {MAX_PAYLOAD}")
    try:
        msg = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError(f"not JSON: {e}") from None
    if not isinstance(msg, dict):
        raise ValueError("not a JSON object")
    if msg.get("v") != VERSION:
        raise ValueError(f"unsupported version {msg.get('v')!r}")
    seq = msg.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise ValueError(f"bad seq {seq!r}")
    action = msg.get("action")
    if action is not None:
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        return Command(seq=seq, action=action)
    speeds = []
    for k in ("vx", "vy", "vyaw"):
        v = msg.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"bad {k} {v!r}")
        speeds.append(float(v))
    return Command(seq, *speeds)
