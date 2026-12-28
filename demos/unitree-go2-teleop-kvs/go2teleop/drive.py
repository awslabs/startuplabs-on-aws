"""Operator side: drive the Go2 with the keyboard, in any terminal (curses).

  up / down     walk forward / back        a / d    turn left / right
  left / right  walk sideways              w / s    walk forward / back, same as up / down
  + / -         speed (fraction of the bridge's limits)
  u             stand up                   l        lie down
  b             balance stand              r        recovery stand (after a fall)
  1 hello   2 sit / get up   3 stretch   4 heart   5 dance
  space         stop and take a photo      v        start / stop recording video
  x             stop now                   q        quit (sends stop first)

A terminal reports key presses, never releases, and repeats a held key after an
initial delay. Each key keeps its axis active for a short time after its last event:
long enough to bridge the first repeat delay, short enough to stop quickly on release.
"""

from __future__ import annotations

import curses
import json
import logging
import time
from typing import Callable, Dict, Iterable, Optional, Tuple

from . import protocol
from .steps import step

SEND_HZ = 20          # while a key is held; the bridge stops after 0.3 s without one
IDLE_HZ = 2           # zero speed while idle, so the bridge keeps this session's lease
FIRST_HOLD_S = 0.55   # covers macOS's delay before key repeat
REPEAT_HOLD_S = 0.12  # covers the gap between repeats (about 30 per second)

AXES = ("vx", "vy", "vyaw")
KEYS: Dict[int, Tuple[str, int]] = {
    curses.KEY_UP: ("vx", 1), curses.KEY_DOWN: ("vx", -1),
    curses.KEY_LEFT: ("vy", 1), curses.KEY_RIGHT: ("vy", -1),
    ord("w"): ("vx", 1), ord("s"): ("vx", -1),
    ord("a"): ("vyaw", 1), ord("d"): ("vyaw", -1),
}
KEYS.update({ord(chr(k).upper()): v for k, v in list(KEYS.items()) if k < 128})      # Caps Lock on
ACTION_KEYS = {ord("x"): "stop", ord("u"): "stand_up", ord("l"): "stand_down",
               ord("b"): "balance_stand", ord("r"): "recovery_stand"}
ACTION_KEYS.update({k - 32: v for k, v in list(ACTION_KEYS.items())})               # Caps Lock on
GESTURE_KEYS = {ord("1"): "hello", ord("2"): "sit", ord("3"): "stretch", ord("4"): "heart", ord("5"): "dance1"}
PHOTO_KEY, VIDEO_KEYS = ord(" "), (ord("v"), ord("V"))
ONCE_S = 0.7          # a held key repeats faster than this: one photo or move per press, not 30 per second
LABELS = {"vx": ("back", "forward"), "vy": ("right", "left"), "vyaw": ("right", "left")}


class Sender:
    """Numbers every message so the bridge can drop late or replayed ones.

    `publish` may return False to say the link is down and nothing was sent."""

    def __init__(self, publish: Callable[[bytes, int], Optional[bool]]) -> None:
        self._publish = publish
        self.seq = 0
        self._logged: Tuple[object, bool] = ((0.0, 0.0, 0.0), True)
        self._logged_at = 0.0
        self._since = 0

    def move(self, vx: float, vy: float, vyaw: float) -> None:
        self.seq += 1
        sent = self._publish(protocol.encode_move(self.seq, vx, vy, vyaw), 0) is not False
        self._log_move((vx, vy, vyaw), sent)

    def _log_move(self, v: Tuple[float, float, float], sent: bool) -> None:
        """Every change of speed, then one line per second while driving; idle zeros only with -v."""
        now = time.monotonic()
        self._since += 1
        text = f"cmd: seq {self.seq} vx {v[0]:+.2f}, vy {v[1]:+.2f}, vyaw {v[2]:+.2f}"
        if (v, sent) != self._logged:
            if sent:
                step(21, "%s", text)
            else:
                step(21, "%s NOT SENT, link down", text, level=logging.WARNING)
        elif any(v) and now - self._logged_at >= 1.0:
            step(21, "%s, %d %s in the last %.1f s", text, self._since, "sent" if sent else "not sent",
                 now - self._logged_at)
        else:
            step(21, "%s", text, level=logging.DEBUG)
            return
        self._logged, self._logged_at, self._since = (v, sent), now, 0

    def action(self, name: str) -> None:
        self.seq += 1
        if self._publish(protocol.encode_action(self.seq, name), 1) is False:
            step(24, "ctl: seq %d action %s NOT SENT, link down", self.seq, name, level=logging.WARNING)
        else:
            step(24, "ctl: seq %d action %s", self.seq, name)


def run(stdscr, sender: Sender, status: dict, limits: protocol.Limits, title: str,
        link_state: Callable[[], str], log_lines: Iterable[str] = ()) -> None:
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    hold: Dict[Tuple[str, int], float] = {}
    scale, next_send, last_action = 0.5, 0.0, "-"
    keys_down: Tuple[str, ...] = ()
    once_at: Dict[int, float] = {}                   # last event of each photo, video and move key
    caps = {"vx": limits.vx, "vy": limits.vy, "vyaw": limits.vyaw}
    while True:
        now = time.monotonic()
        while True:
            ch = stdscr.getch()
            if ch == -1:
                break
            if ch in (ord("q"), ord("Q")):
                step(29, "key q")
                if _recording(status):
                    sender.action("video_stop")
                return
            if ch in KEYS:
                key = KEYS[ch]
                for k in [k for k in hold if k[0] == key[0] and k != key]:
                    del hold[k]                      # the opposite direction on the same axis wins at once
                first = key not in hold or hold[key] < now
                hold[key] = now + (FIRST_HOLD_S if first else REPEAT_HOLD_S)
            elif ch in ACTION_KEYS:
                name = ACTION_KEYS[ch]
                step(20, "key %s", chr(ch))
                if name == "stop":
                    hold.clear()
                sender.action(name)
                last_action = f"{name} ({time.strftime('%H:%M:%S')})"
            elif ch == PHOTO_KEY or ch in VIDEO_KEYS or ch in GESTURE_KEYS:
                pressed, once_at[ch] = now - once_at.get(ch, float("-inf")) > ONCE_S, now
                if ch not in VIDEO_KEYS:
                    hold.clear()
                if not pressed:
                    continue
                if ch == PHOTO_KEY:
                    step(20, "key space")
                    sender.action("stop")            # space always stops; a still robot also gives a sharper photo
                    name = "photo"
                elif ch in GESTURE_KEYS:
                    step(20, "key %s", chr(ch))
                    name = GESTURE_KEYS[ch]
                else:
                    step(20, "key v")
                    name = "video_stop" if _recording(status) else "video_start"
                sender.action(name)
                last_action = f"{name} ({time.strftime('%H:%M:%S')})"
            elif ch in (ord("+"), ord("=")):
                scale = min(1.0, round(scale + 0.1, 1))
            elif ch == ord("-"):
                scale = max(0.1, round(scale - 0.1, 1))
        hold = {k: v for k, v in hold.items() if v >= now}
        speed = {a: 0.0 for a in AXES}
        for (axis, d) in hold:
            speed[axis] = d * caps[axis] * scale
        active = any(speed.values())
        down = tuple(LABELS[a][d > 0] if a == "vx" else f"{'turn' if a == 'vyaw' else 'strafe'} {LABELS[a][d > 0]}"
                     for a, d in sorted(hold))
        if down != keys_down:
            keys_down = down
            step(20, "keys: %s", " + ".join(down) or "released")
        if now >= next_send:
            sender.move(speed["vx"], speed["vy"], speed["vyaw"])
            period = 1 / SEND_HZ if active else 1 / IDLE_HZ
            next_send = max(next_send + period, now - period) if active else now + period
        elif active and next_send - now > 1 / SEND_HZ:
            next_send = now                          # a key went down during an idle wait: send at once

        _draw(stdscr, title, speed, scale, caps, last_action, status, link_state(), log_lines)
        time.sleep(0.01)


def _recording(status: dict) -> bool:
    return (status.get("value") or {}).get("recording_s") is not None


def _doing(st: dict) -> str:
    return st.get("gesture") or ("sitting" if st.get("sitting") else "yes" if st.get("moving") else "no")


def _camera_line(st: dict) -> Tuple[str, bool]:
    """Text of the camera line and whether it needs attention."""
    if "recording_s" not in st:
        return "camera: none", False
    if st["recording_s"] is not None:
        return f"camera: REC {st['recording_s'] // 60:02d}:{st['recording_s'] % 60:02d}  (v stops)", True
    if st.get("camera_error"):
        return f"camera: {st['camera_error']}", True
    return f"camera: ready  last saved: {st.get('last_file') or '-'}", False


def _draw(stdscr, title, speed, scale, caps, last_action, status, link, log_lines) -> None:
    stdscr.erase()
    w = max(20, curses.COLS - 1)
    stdscr.addstr(0, 0, title[:w], curses.A_BOLD)
    stdscr.addstr(1, 0, "arrows walk  a/d turn  w/s walk  u stand  l lie down  b balance  r recover  "
                        "SPACE stop+photo  v video  x stop  +/- speed  q quit"[:w])
    stdscr.addstr(2, 0, "1 hello  2 sit / get up  3 stretch  4 heart  5 dance"[:w])
    for i, axis in enumerate(AXES):
        v = speed[axis]
        label = LABELS[axis][0] if v < 0 else LABELS[axis][1] if v > 0 else "-"
        stdscr.addstr(3 + i, 2, f"{axis:<5} {label:<8} {v:+.2f}"[:w], curses.A_REVERSE if v else 0)
    stdscr.addstr(6, 2, f"speed {scale:.1f} x limits (vx {caps['vx']} m/s, vy {caps['vy']} m/s, "
                        f"vyaw {caps['vyaw']} rad/s)"[:w])
    stdscr.addstr(7, 2, f"last action  {last_action}"[:w])
    stdscr.addstr(9, 0, f"link: {link}"[:w], 0 if link == "connected" else curses.A_BOLD)
    st: Optional[dict] = status.get("value")
    if st is None:
        line, attr = "robot: no status yet (is the bridge running?)", curses.A_BOLD
    elif st.get("state") != "online":
        line, attr = f"robot: {st.get('state')}", curses.A_BOLD
    else:
        age = time.monotonic() - status.get("at", 0)
        mine = st.get("owner") == status.get("session")
        owner = "you" if mine else (st.get("owner") or "nobody")
        line = (f"robot: {st.get('backend')}  controls: {owner}  moving: {_doing(st)}  "
                f"accepted {st.get('accepted')}  refused {st.get('rejected_lease', 0) + st.get('rejected_stale', 0)}"
                + ("  (STALE)" if age > 3 else ""))
        attr = curses.A_BOLD if age > 3 or not mine else 0
    stdscr.addstr(10, 0, line[:w], attr)
    text, hot = _camera_line(st or {})
    stdscr.addstr(11, 0, text[:w], curses.A_BOLD if hot else 0)
    room = curses.LINES - 14                         # step log pane: whatever is left of the terminal
    if room > 0:
        stdscr.addstr(13, 0, "steps (number = docs/diagrams/seq-kvs-teleop.png)"[:w], curses.A_DIM)
        for i, text in enumerate(list(log_lines)[-room:]):
            stdscr.addstr(14 + i, 0, text[:w], curses.A_BOLD if "WARNING" in text or "ERROR" in text else 0)
    stdscr.refresh()


def on_status(status: dict) -> Callable[[str, bytes], None]:
    def handle(topic: str, payload: bytes) -> None:
        try:
            status["value"], status["at"] = json.loads(payload), time.monotonic()
        except ValueError:
            pass
    return handle
