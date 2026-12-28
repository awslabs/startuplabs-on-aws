"""The step log: numbers follow the diagram, nothing secret, and it never blocks the bridge."""
import logging
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from go2teleop import protocol as p
from go2teleop import steps
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge

PUML = Path(__file__).parents[1] / "docs/diagrams/seq-kvs-teleop.puml"
THING = "go2-test"


@pytest.fixture
def clean_logging():
    root, ours = logging.getLogger(), logging.getLogger("go2teleop")
    saved = root.handlers[:], root.level, ours.level
    yield
    root.handlers[:], _, _ = saved
    root.setLevel(saved[1])
    ours.setLevel(saved[2])


def test_steps_match_the_sequence_diagram():
    found, phase = {}, 0
    for line in PUML.read_text().splitlines():
        if m := re.match(r"== (\d)\. (.+) ==", line):
            phase = int(m[1])
            assert m[2].startswith(steps.PHASES[phase].split(". ")[1])
        elif m := re.match(r"\s*(\w+)\s+(?:<->|->>|-->|->)\s+(\w+)\s*:", line):
            found[len(found) + 1] = (phase, m[1], m[2])
    assert found == steps.STEPS


def test_presigned_url_parameters_are_redacted():
    url = "wss://x/?X-Amz-Credential=AKIDEXAMPLE%2F2026&X-Amz-Security-Token=tok%2Fen&X-Amz-Date=1&X-Amz-Signature=beef"
    r = logging.LogRecord("go2teleop.kvs", logging.WARNING, "f", 1, "signaling: %s", (url,), None)
    out = steps.StepFormatter("bridge").format(r)
    assert not any(s in out for s in ("AKIDEXAMPLE", "tok%2Fen", "beef")) and "X-Amz-Date=1" in out


def test_phase_header_once_even_with_verbose_status_lines():
    f = steps.StepFormatter("drive")

    def line(n, level=logging.INFO):
        r = logging.LogRecord("go2teleop.steps", level, "f", 1, "x", (), None)
        r.step = n
        return f.format(r)
    out = [line(19), line(21), line(19, logging.DEBUG), line(21), line(29)]
    assert ["----" in x for x in out] == [True, True, False, False, True]


def test_bridge_logs_each_step_once_and_throttles(caplog):
    caplog.set_level(logging.INFO, "go2teleop")
    t = [100.0]
    b = Bridge(open_fake(), THING, clock=lambda: t[0])
    mine, other = p.cmd_topic(THING, "a"), p.cmd_topic(THING, "b")
    for seq in range(1, 41):                          # 2 s at 20 Hz, same speed
        b.handle(mine, p.encode_move(seq, 9.0, 0, 0))
        b.handle(other, p.encode_move(seq, 0.1, 0, 0))
        b.tick()
        t[0] += 0.05
    b.handle(mine, p.encode_action(41, "stand_up")); b.tick()
    t[0] += 1.0; b.tick()                             # watchdog
    got = [(r.step, r.getMessage()) for r in caplog.records if hasattr(r, "step")]
    n = [s for s, _ in got]
    assert n.count(24) == n.count(25) == n.count(26) == 1
    assert n.index(24) < n.index(25) < n.index(26)
    assert sum("clamped from vx +9.00" in m for _, m in got) == 1
    assert 2 <= sum("REFUSED" in m and "controls held by a" in m for _, m in got) <= 3
    assert 2 <= n.count(23) <= 3, "one line per change of speed, then one per second"


def test_a_failed_stop_is_never_logged_as_done(caplog):
    caplog.set_level(logging.INFO, "go2teleop")
    b = Bridge(open_fake(), THING)
    b.backend._c.StopMove = lambda: 3102             # what the SDK returns when the robot link is down
    b.backend._c.Move = lambda *a: 3102
    b.handle(p.cmd_topic(THING, "a"), p.encode_move(1, 0.2, 0, 0))
    for _ in range(5):
        b.tick()
    b.handle(p.cmd_topic(THING, "a"), p.encode_action(2, "stop"))
    b.tick()
    text = [r.getMessage() for r in caplog.records]
    assert any("StopMove() FAILED with SDK code 3102" in m for m in text) and not any("done" in m for m in text)
    assert sum(m.startswith("Move returned 3102") for m in text) == 1, "one warning per second, not one per tick"


def test_a_blocked_terminal_does_not_delay_the_bridge(clean_logging, monkeypatch, tmp_path):
    gate = threading.Event()

    class Frozen:                                     # a terminal under Ctrl-S
        def write(self, s):
            gate.wait(10)

        def flush(self):
            pass
    monkeypatch.setattr(sys, "stderr", Frozen())
    stop_log = steps.setup_bridge(tmp_path)
    backend = open_fake()
    b = Bridge(backend, THING)
    try:
        steps.step(1, "blocks the writer")
        b.start()
        b.handle(p.cmd_topic(THING, "a"), p.encode_move(1, 0.3, 0, 0))
        t0 = time.monotonic()
        while not any(c[1] == "StopMove" for c in backend._c.snapshot()) and time.monotonic() - t0 < 3:
            time.sleep(0.01)
        assert time.monotonic() - t0 < 0.6, "watchdog late with the terminal frozen"
        assert not gate.is_set()
    finally:
        gate.set()
        b.stop()
        stop_log()
    assert "watchdog" in (tmp_path / "bridge.log").read_text()


def test_screen_holds_lines_during_curses_then_prints_them(clean_logging, capsys, tmp_path):
    screen = steps.setup_drive(tmp_path)
    steps.step(7, "before")
    screen.pause()
    steps.step(20, "during")
    assert "during" not in capsys.readouterr().err and any("during" in x for x in screen.recent)
    screen.resume()
    steps.step(29, "after")
    err = capsys.readouterr().err
    assert err.index("during") < err.index("after")
    assert "during" in (tmp_path / "drive.log").read_text()
