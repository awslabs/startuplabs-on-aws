"""The real CLIs as subprocesses: `drive` typed in a pseudo-terminal, `bridge` started and stopped."""
import curses
import json
import os
import pty
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from go2teleop import protocol as p
from go2teleop import transport
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge
from go2teleop.camera import Camera
from go2teleop.drive import ACTION_KEYS, GESTURE_KEYS, KEYS, PHOTO_KEY, VIDEO_KEYS

THING = "go2-test"
UP = b"\x1bOA"       # up arrow in keypad mode, what curses asks the terminal for
LEFT = b"\x1bOD"


def local_args(broker, user):
    return ["--local", f"127.0.0.1:{broker['port']}", "--local-user", user,
            "--local-password-file", broker["pwfile"][user]]


def start_bridge(broker, captures):
    backend = open_fake()
    bridge = Bridge(backend, THING, camera=Camera(backend.camera_source, captures))
    link = transport.Link([p.cmd_filter(THING)], bridge.handle, on_down=bridge.link_lost)
    transport.connect_local(link, host="127.0.0.1", port=broker["port"], client_id=THING, username=THING,
                            password=Path(broker["pwfile"][THING]).read_text())
    assert link.wait(5), link.last_error
    bridge.start(lambda body: link.publish(p.status_topic(THING), body))
    return bridge, backend._c, link


def test_key_map_arrows_walk_and_wasd_steers():
    assert {k: KEYS[k] for k in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_LEFT, curses.KEY_RIGHT)} == {
        curses.KEY_UP: ("vx", 1), curses.KEY_DOWN: ("vx", -1), curses.KEY_LEFT: ("vy", 1), curses.KEY_RIGHT: ("vy", -1)}
    for keys, want in (("wW", ("vx", 1)), ("sS", ("vx", -1)), ("aA", ("vyaw", 1)), ("dD", ("vyaw", -1))):
        assert all(KEYS[ord(k)] == want for k in keys)
    assert {chr(k): v for k, v in GESTURE_KEYS.items()} == {
        "1": "hello", "2": "sit", "3": "stretch", "4": "heart", "5": "dance1"}
    assert not set(GESTURE_KEYS) & {*KEYS, *ACTION_KEYS, PHOTO_KEY, *VIDEO_KEYS}
    assert not set(KEYS) & {*ACTION_KEYS, PHOTO_KEY, *VIDEO_KEYS} and not set(ACTION_KEYS) & {PHOTO_KEY, *VIDEO_KEYS}, "a key cannot both move and trigger an action"


def test_drive_keys_hold_release_stop_quit(broker, tmp_path):
    time.sleep(2.2)                                  # earlier tests' leases expire
    bridge, fake, link = start_bridge(broker, tmp_path / "captures")
    master, slave = pty.openpty()
    env = {**os.environ, "TERM": "xterm-256color", "LINES": "30", "COLUMNS": "140", "GO2_TELEOP_HOME": str(tmp_path)}
    proc = subprocess.Popen([sys.executable, "-m", "go2teleop", "drive", "--thing", THING, *local_args(broker, "operator")],
                            stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)

    screen = []

    def drain():                                     # keep reading the screen or curses blocks
        while proc.poll() is None:
            try:
                screen.append(os.read(master, 65536))
            except OSError:
                return
    threading.Thread(target=drain, daemon=True).start()
    try:
        time.sleep(1.5)
        t_press = time.monotonic()
        os.write(master, UP)                         # press, macOS repeat delay, then 30/s for 1 s
        time.sleep(0.5)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.0:
            os.write(master, UP)
            time.sleep(0.033)
        t_release = time.monotonic()
        time.sleep(0.9)
        os.write(master, LEFT)                       # a tap: walk left briefly
        time.sleep(0.8)
        os.write(master, b"a")                       # a tap: turn left briefly
        time.sleep(0.8)
        os.write(master, b"v")                       # record while driving
        time.sleep(1.2)
        for _ in range(8):                           # space held down: one stop and one photo, not eight
            os.write(master, b" ")
            time.sleep(0.05)
        time.sleep(1.2)
        os.write(master, b"v")                       # stop recording
        time.sleep(0.6)
        os.write(master, b"x")                       # stop
        time.sleep(0.4)
        os.write(master, b"u")                       # stand up
        time.sleep(0.4)
        for _ in range(8):                           # 1 held down: one hello, not eight
            os.write(master, b"1")
            time.sleep(0.05)
        time.sleep(0.4)
        os.write(master, b"q")
        assert proc.wait(timeout=10) == 0
        time.sleep(0.3)
        calls = fake.snapshot()
    finally:
        if proc.poll() is None:
            proc.kill()
        bridge.stop()
        bridge.camera.close()
        link.stop()

    saved = sorted(f.name.split("_", 2)[2] for f in (tmp_path / "captures").iterdir())
    assert saved == ["photo_fake.jpg", "video_fake.mp4"]
    moves = [c for c in calls if c[1] == "Move"]
    held = [c for c in moves if t_press + 0.1 < c[0] < t_release]
    assert held and all(c[2][0] > 0 and c[2][2] == 0 for c in held), held[:3]
    gap = max(b[0] - a[0] for a, b in zip(held, held[1:]))
    assert gap < 0.2, f"Move gap {gap:.3f}s while the key was held (repeat delay not bridged)"
    rate = len(held) / (t_release - t_press - 0.1)
    assert 15 <= rate <= 24, f"{rate:.1f} Move/s"
    stop_after = next(c[0] for c in calls if c[1] == "StopMove" and c[0] > t_release)
    assert stop_after - t_release < 0.6, f"stopped {stop_after - t_release:.2f}s after release"
    assert any(c[2][1] > 0 and c[2][0] == c[2][2] == 0 for c in moves), "left arrow should walk left (vy > 0)"
    assert any(c[2][2] > 0 and c[2][0] == c[2][1] == 0 for c in moves), "a should turn left (vyaw > 0)"
    names = [c[1] for c in calls]
    assert "StandUp" in names
    assert names.count("Hello") == 1
    assert names[-1] == "StopMove", "quit must leave the robot stopped"
    assert all(abs(c[2][0]) <= 0.5 for c in moves)
    text = b"".join(screen).decode(errors="replace")
    after = text.rpartition("\x1b[?1049l")[2]         # curses gave the terminal back: the session is replayed
    for want in ("[20] operator -> drive     keys: forward", "[21] drive -> bridge", "[24] drive -> bridge",
                 "[29] operator -> drive     key q", "[30] drive -> bridge", "[32] drive"):
        assert want in after, f"{want!r} missing from the terminal log"
    assert "steps (number" in text, "no log pane while driving"


def test_bridge_process_reports_online_then_offline(broker, tmp_path):
    seen = []
    spy = transport.Link([p.status_topic(THING)], lambda t, b: seen.append(json.loads(b)))
    transport.connect_local(spy, host="127.0.0.1", port=broker["port"], client_id="go2-op-spy2", username="operator",
                            password=Path(broker["pwfile"]["operator"]).read_text())
    assert spy.wait(5)
    env = {**os.environ, "GO2_TELEOP_HOME": str(tmp_path)}
    proc = subprocess.Popen([sys.executable, "-m", "go2teleop", "bridge", "--thing", THING, "--backend", "fake",
                             *local_args(broker, THING)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        end = time.monotonic() + 8
        while time.monotonic() < end and not any(s.get("state") == "online" for s in seen):
            time.sleep(0.05)
        online = [s for s in seen if s.get("state") == "online"]
        assert online and online[-1]["backend"] == "fake" and online[-1]["limits"] == [0.5, 0.3, 0.8]
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
        assert proc.returncode == 0, out.decode()[-500:]
        assert "[ 1] bridge -> Go2" in out.decode() and "bridge up" in out.decode()
        time.sleep(0.3)
        assert seen[-1] == {"state": "offline"}
    finally:
        if proc.poll() is None:
            proc.kill()
        spy.stop()
