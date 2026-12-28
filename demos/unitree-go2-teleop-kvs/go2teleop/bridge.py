"""Robot side: MQTT commands in, SportClient calls out, with the safety rules in code.

Rules, whatever the operator sends:
  - speeds are clamped to Limits;
  - Move is re-sent at TICK_HZ while commands keep arriving; if none arrives for
    cmd_timeout_s (default 0.3 s), or the MQTT link drops, the bridge sends StopMove once;
  - one operator session holds the controls at a time; another session can take them
    only after the holder has been silent for lease_s. Any session can send "stop";
  - commands older than the last one seen from the same session (seq) are dropped;
  - nothing here ever cuts the motors (no Damp). Standing up is always explicit;
  - one built-in move (hello, sit, stretch, heart, dance1) at a time. No Move goes out
    while it runs or while the robot sits. "stop" always goes out at once, but the real
    Go2 finishes the move anyway, so the bridge waits for its full length after a stop.

SDK calls happen on the bridge's own control thread, so a slow StandUp never blocks the
MQTT client's thread. Built-in moves can take 18 s to answer, so each one gets its own
thread and the control thread stays free to stop the robot.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Callable, Dict, Optional, Tuple

from . import protocol
from .backends import GESTURE_S, GESTURES, MAY_STILL_MOVE, SportBackend
from .camera import Camera
from .steps import step

log = logging.getLogger(__name__)
TICK_HZ = 20
# SDK call of each action, for the log
CALLS = {"stop": "StopMove()", "stand_up": "StandUp()", "stand_down": "StopMove(), StandDown()",
         "balance_stand": "BalanceStand()", "recovery_stand": "RecoveryStand()",
         "photo": "camera: photo requested", "video_start": "camera: video start requested",
         "video_stop": "camera: video stop requested"}


def _v(t: Tuple[float, float, float]) -> str:
    return f"vx {t[0]:+.2f}, vy {t[1]:+.2f}, vyaw {t[2]:+.2f}"


class Bridge:
    def __init__(
        self,
        backend: SportBackend,
        thing: str,
        limits: protocol.Limits = protocol.Limits(),
        cmd_timeout_s: float = 0.3,
        lease_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        camera: Optional[Camera] = None,
    ) -> None:
        self.backend = backend
        self.thing = protocol.check_thing(thing)
        self.limits = limits
        self.cmd_timeout_s = cmd_timeout_s
        self.lease_s = lease_s
        self.clock = clock
        self.camera = camera
        self._lock = threading.Lock()
        self._actions: "queue.Queue[Tuple[str, int, str]]" = queue.Queue()   # action, diagram step, reason
        self._target = (0.0, 0.0, 0.0)
        self._target_at = float("-inf")
        self._moving = False
        self._owner: Optional[str] = None
        self._owner_at = float("-inf")
        self._last_seq: Dict[str, int] = {}
        self._refused: Dict[str, Tuple[float, int]] = {}       # reason -> (last logged at, count since)
        self._logged_move: Optional[Tuple[float, float, float]] = None
        self._logged_move_at = float("-inf")
        self._moves_since = 0
        self._gesture: Optional[Tuple[str, int]] = None        # running built-in move and its number
        self._gesture_n = 0
        self._gesture_ends = float("-inf")                     # when its full length has passed
        self._sitting = False
        self._held_at = float("-inf")
        self.counters = {"accepted": 0, "rejected_lease": 0, "rejected_stale": 0, "rejected_invalid": 0,
                         "moves_sent": 0, "watchdog_stops": 0}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- input side (MQTT callback thread) ---------------------------------------------
    def handle(self, topic: str, payload: bytes) -> bool:
        """Validate one MQTT message; True if it was accepted."""
        try:
            session = protocol.session_of(topic, self.thing)
            cmd = protocol.decode(payload)
        except ValueError as e:
            self._count("rejected_invalid")
            log.warning("dropped message on %s: %s", topic, e)
            return False
        now = self.clock()
        reason = took_over = None
        with self._lock:
            held_by_other = self._owner not in (None, session) and now - self._owner_at <= self.lease_s
            if held_by_other and cmd.action == "stop":
                # any operator allowed to drive may also stop the robot, lease or not
                self.counters["accepted"] += 1
                self._target, self._target_at = (0.0, 0.0, 0.0), float("-inf")
                self._actions.put(("stop", 25, f"asked by {session}, which does not hold the controls"))
                return True
            if held_by_other:
                self.counters["rejected_lease"] += 1
                reason = f"controls held by {self._owner}"
            else:
                if self._owner != session:
                    took_over = True
                    self._owner = session
                    self._last_seq.pop(session, None)
                if cmd.seq <= self._last_seq.get(session, -1):
                    self.counters["rejected_stale"] += 1
                    reason = "late or repeated seq"
            if reason is None:
                self._last_seq[session] = cmd.seq
                self._owner_at = now
                self.counters["accepted"] += 1
                before = self._target
                if cmd.action == "stop":
                    self._target, self._target_at = (0.0, 0.0, 0.0), float("-inf")
                elif cmd.action is None:
                    self._target = self.limits.clamp(cmd.vx, cmd.vy, cmd.vyaw)
                    self._target_at = now
                target = self._target
        if took_over:
            step(22, "controls now held by %s", session)
        if reason is not None:
            self._log_refused(reason, session, cmd.seq, now)
            return False
        if cmd.action is not None:
            step(24, "ctl: seq %d action %s accepted", cmd.seq, cmd.action)
            self._actions.put((cmd.action, 25, f"asked by {session}"))
        else:
            asked = (cmd.vx, cmd.vy, cmd.vyaw)
            step(22, "cmd: seq %d %s%s", cmd.seq, _v(target), "" if target == asked else f" (clamped from {_v(asked)})",
                 level=logging.INFO if target != before else logging.DEBUG)
        return True

    def _log_refused(self, reason: str, session: str, seq: int, now: float) -> None:
        """One line per reason and second: a refused operator still sends 20 commands per second."""
        at, n = self._refused.get(reason, (float("-inf"), 0))
        if now - at < 1.0:
            self._refused[reason] = (at, n + 1)
            return
        step(22, "REFUSED seq %d from %s: %s%s", seq, session, reason, f" ({n} more since the last line)" if n else "",
             level=logging.WARNING)
        self._refused[reason] = (now, 0)

    def link_lost(self) -> None:
        """The MQTT connection dropped: stop now, do not wait for the watchdog."""
        with self._lock:
            self._target, self._target_at = (0.0, 0.0, 0.0), float("-inf")
        self._actions.put(("stop", 28, "MQTT link lost"))
        if self.camera:
            self.camera.stop_video()

    def session_lost(self, session: str) -> None:
        """One operator's own link dropped (a KVS peer connection): stop if it held the controls."""
        with self._lock:
            holder = self._owner == session and self.clock() - self._owner_at <= self.lease_s
            if holder:
                self._target, self._target_at = (0.0, 0.0, 0.0), float("-inf")
                self._owner_at = float("-inf")
        if holder:
            step(27, "%s lost its link while holding the controls: target cleared, controls released", session)
            self._actions.put(("stop", 28, "operator link lost"))
            if self.camera:                          # nobody is left to stop the recording
                self.camera.stop_video()

    # -- output side (worker thread) ------------------------------------------------------
    def tick(self) -> None:
        """One control step: run queued actions, then refresh or stop the motion."""
        while True:
            try:
                action, n, why = self._actions.get_nowait()
            except queue.Empty:
                break
            if action in protocol.CAMERA_ACTIONS:
                self._run_camera(action, n, why)
                continue
            if action in protocol.GESTURE_ACTIONS:
                self._start_gesture(action, n, why)
                continue
            running = self._gesture                  # one read: its own thread clears it at any time
            if action != "stop" and running:
                self._log_not_run(n, CALLS[action], f"{running[0]} is still running, press x first")
                continue
            code = self._run_action(action)
            self._log_call(n, CALLS[action], code, why)
            if code == 0:
                self._after_action(action, n)
        now = self.clock()
        with self._lock:
            target, fresh = self._target, now - self._target_at <= self.cmd_timeout_s
            busy = (f"{self._gesture[0]} is running" if self._gesture
                    else self._stopped_early(now) or ("sitting, 2 gets up" if self._sitting else None))
        wanted = fresh and target != (0.0, 0.0, 0.0)
        if wanted and busy:
            if now - self._held_at >= 1.0:
                self._held_at = now
                self._log_not_run(23, f"Move({_v(target)})", busy)
        elif wanted:
            code = self.backend.move(*target)
            self._moving = True
            self._count("moves_sent")
            self._log_move(target, code, now)
        elif self._moving:
            if not fresh:
                self._count("watchdog_stops")
            code = self.backend.stop_move()
            self._moving = False
            self._logged_move = None
            if fresh:
                self._log_call(23, "StopMove()", code, "zero speed received")
            else:
                self._log_call(26, "StopMove()", code, f"watchdog: no command for {self.cmd_timeout_s * 1000:.0f} ms")

    # -- built-in moves -----------------------------------------------------------------------
    def _start_gesture(self, action: str, n: int, why: str) -> None:
        """Stop walking, then run the move on its own thread. One at a time."""
        name = "rise_sit" if action == "sit" and self._sitting else action
        call = f"{GESTURES[name]}()"
        running = self._gesture                      # one read: its own thread clears it at any time
        if running:
            self._log_not_run(n, call, f"{running[0]} is still running")
            return
        if wait := self._stopped_early(self.clock()):
            self._log_not_run(n, call, wait)
            return
        if self._sitting and name != "rise_sit":
            self._log_not_run(n, call, "sitting, 2 gets up")
            return
        with self._lock:                             # the last arrow command must not outlive this key
            self._target, self._target_at = (0.0, 0.0, 0.0), float("-inf")
        if self._moving:
            code = self.backend.stop_move()
            self._log_call(n, "StopMove()", code, f"before {call}")
            if code != 0:                            # never start a move on top of a walk that did not stop
                return
            self._moving = False
            self._logged_move = None
        with self._lock:
            self._gesture_n += 1
            job = self._gesture = (name, self._gesture_n)
            self._gesture_ends = self.clock() + GESTURE_S[name]
        step(n, "%s sent, %s", call, why)
        threading.Thread(target=self._run_gesture, args=(job, n, call), name=f"go2-{name}", daemon=True).start()

    def _run_gesture(self, job: Tuple[str, int], n: int, call: str) -> None:
        if self._gesture != job:                     # stopped before it was sent
            return
        t0, code = time.monotonic(), None
        try:
            code = self.backend.gesture(job[0])
        except Exception:
            log.exception("%s failed", call)
        with self._lock:
            current = self._gesture == job           # False once a stop has ended it
            if current:
                self._gesture = None
                if code not in MAY_STILL_MOVE:       # the robot said that it ended
                    self._gesture_ends = float("-inf")
                if job[0] == "sit":
                    self._sitting = code == 0 or code in MAY_STILL_MOVE
                elif job[0] == "rise_sit" and code != 3102:
                    self._sitting = False            # refused means it was not sitting: do not hold Move forever
        took = f"after {time.monotonic() - t0:.1f} s" + ("" if current else ", already stopped")
        if code in MAY_STILL_MOVE:
            step(n, "%s: no end reported (SDK code %d) %s, the robot may still be moving", call, code, took,
                 level=logging.WARNING)
        elif code is not None:
            self._log_call(n, call, code, took)

    def _stopped_early(self, now: float) -> Optional[str]:
        left = self._gesture_ends - now
        return f"the last move may still be running, {left:.0f} s left" if left > 0 else None

    def _after_action(self, action: str, n: int) -> None:
        """A stop or a posture call that the robot accepted."""
        with self._lock:
            ended, self._gesture = self._gesture, None
            if action != "stop":
                self._sitting = False
        if ended:
            step(n, "%s() was running: the Go2 may finish it, arrows wait up to %.0f s", GESTURES[ended[0]],
                 max(0.0, self._gesture_ends - self.clock()), level=logging.WARNING)

    @staticmethod
    def _log_not_run(n: int, call: str, why: str) -> None:
        step(n, "%s NOT SENT: %s", call, why, level=logging.WARNING)

    def _log_move(self, target: Tuple[float, float, float], code: int, now: float) -> None:
        """Every change of speed, then one line per second while it holds."""
        self._moves_since += 1
        if target != self._logged_move:
            step(23, "Move(%s) sent (SDK code %d), re-sent every %d ms", _v(target), code, 1000 // TICK_HZ)
        elif now - self._logged_move_at >= 1.0:
            step(23, "Move(%s) x%d in the last %.1f s", _v(target), self._moves_since, now - self._logged_move_at)
        else:
            return
        self._logged_move, self._logged_move_at, self._moves_since = target, now, 0

    @staticmethod
    def _log_call(n: int, call: str, code: int, why: str) -> None:
        if code == 0:
            step(n, "%s done, %s", call, why)
        else:
            step(n, "%s FAILED with SDK code %d, %s", call, code, why, level=logging.ERROR)

    def _run_camera(self, action: str, n: int, why: str) -> None:
        if self.camera is None:
            step(n, "%s REFUSED, no camera with backend %s", CALLS[action], self.backend.name, level=logging.WARNING)
            return
        step(n, "%s, %s", CALLS[action], why)
        {"photo": self.camera.photo, "video_start": self.camera.start_video,
         "video_stop": self.camera.stop_video}[action]()

    def _run_action(self, action: str) -> int:
        """Returns the SDK code of the call, or of the first one that failed."""
        self._logged_move = None
        if action == "stop":
            self._moving = False
            return self.backend.stop_move()
        if action == "stand_up":
            return self.backend.stand_up()
        if action == "stand_down":
            self._moving = False
            stopped = self.backend.stop_move()
            return self.backend.stand_down() or stopped
        if action == "balance_stand":
            return self.backend.balance_stand()
        return self.backend.recovery_stand()

    def status(self) -> dict:
        now = self.clock()
        with self._lock:
            age = now - self._target_at
            return {
                "state": "online",
                "backend": self.backend.name,
                "owner": self._owner if now - self._owner_at <= self.lease_s else None,
                "moving": self._moving,
                "gesture": self._gesture[0] if self._gesture else None,
                "sitting": self._sitting,
                "target": list(self._target),
                "last_cmd_ms": None if age == float("inf") else round(age * 1000),
                "limits": [self.limits.vx, self.limits.vy, self.limits.vyaw],
                **self.counters,
                **(self.camera.status() if self.camera else {}),
            }

    def _count(self, key: str) -> None:
        with self._lock:
            self.counters[key] += 1

    # -- thread ---------------------------------------------------------------------------
    def start(self, publish_status: Optional[Callable[[bytes], None]] = None) -> None:
        def loop() -> None:
            period, next_tick, next_status = 1.0 / TICK_HZ, time.monotonic(), 0.0
            while not self._stop.is_set():
                try:
                    self.tick()
                except Exception:  # keep the watchdog alive whatever the SDK does
                    log.exception("tick failed")
                now = time.monotonic()
                if publish_status and now >= next_status:
                    try:
                        publish_status(json.dumps(self.status()).encode())
                    except Exception:
                        log.exception("status publish failed")
                    next_status = now + 1.0
                next_tick = max(next_tick + period, now)
                self._stop.wait(max(0.0, next_tick - time.monotonic()))
            try:
                self.backend.stop_move()
            except Exception:
                log.exception("final StopMove failed")

        self._thread = threading.Thread(target=loop, name="go2-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
