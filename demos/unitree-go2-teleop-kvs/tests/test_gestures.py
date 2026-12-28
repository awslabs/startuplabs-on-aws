"""Built-in moves (keys 1 to 5): one at a time, never in the way of a stop."""
import logging
import threading
import time

import pytest
from test_bridge import names, setup, topic

from go2teleop import protocol as p
from go2teleop.backends import ModeLog


class Op:
    """An operator that numbers its messages."""

    def __init__(self, b):
        self.b, self.seq = b, 0

    def act(self, name):
        self.seq += 1
        assert self.b.handle(topic(), p.encode_action(self.seq, name))
        self.b.tick()

    def move(self, vx=0.3):
        self.seq += 1
        assert self.b.handle(topic(), p.encode_move(self.seq, vx, 0, 0))
        self.b.tick()


def idle(b):
    end = time.monotonic() + 3
    while b.status()["gesture"] and time.monotonic() < end:
        time.sleep(0.005)
    assert b.status()["gesture"] is None


@pytest.fixture
def slow():
    """A bridge whose robot does not answer Dance1 or Sit until told to."""
    b, fake, clock = setup()
    gate, sent, code = threading.Event(), threading.Event(), [0]

    def blocked(name):
        def call():
            fake._rec(name)
            sent.set()
            gate.wait(5)
            return code[0]
        return call
    fake.Dance1, fake.Sit = blocked("Dance1"), blocked("Sit")
    b.gate, b.sent, b.code = gate, sent, code
    yield b, fake, clock
    gate.set()


@pytest.mark.parametrize("action,method", [("hello", "Hello"), ("sit", "Sit"), ("stretch", "Stretch"),
                                           ("heart", "Heart"), ("dance1", "Dance1")])
def test_each_action_calls_its_sdk_method(action, method):
    b, fake, _ = setup()
    Op(b).act(action)
    idle(b)
    assert names(fake) == [method]


def test_walking_stops_before_the_move_starts():
    b, fake, _ = setup()
    op = Op(b)
    op.move()
    op.act("hello")
    idle(b)
    b.tick()
    assert names(fake) == ["Move", "StopMove", "Hello"]


def test_no_move_on_top_of_a_walk_that_did_not_stop():
    b, fake, _ = setup()
    op = Op(b)
    op.move()
    stops = []
    fake.StopMove = lambda: stops.append(1) or 3102
    op.act("hello")
    assert b.status()["gesture"] is None and names(fake) == ["Move"]
    assert len(stops) == 2, "the same tick tries to stop again"


def test_stop_goes_out_while_a_dance_runs_and_arrows_wait_for_its_full_length(slow):
    b, fake, clock = slow
    op = Op(b)
    op.act("dance1")
    assert b.sent.wait(2)
    op.move()
    op.act("heart")
    op.act("stand_up")
    assert names(fake) == ["Dance1"] and b.status()["gesture"] == "dance1", "nothing else while it runs"
    t0 = time.monotonic()
    op.act("stop")
    assert time.monotonic() - t0 < 0.2 and names(fake) == ["Dance1", "StopMove"]
    b.gate.set()                                     # the real Go2 answers Dance1 right after the stop...
    time.sleep(0.1)
    clock.t += 10
    op.move(); op.act("heart")
    assert names(fake) == ["Dance1", "StopMove"], "...and keeps dancing"
    op.act("balance_stand")
    assert names(fake)[-1] == "BalanceStand", "posture keys are free after x"
    clock.t += 8.1
    op.move()
    assert names(fake)[-1] == "Move"


def test_a_refused_stop_keeps_the_move_marked_as_running(slow):
    b, fake, _ = slow
    op = Op(b)
    op.act("dance1")
    assert b.sent.wait(2)
    fake.StopMove = lambda: -1
    op.act("stop")
    assert b.status()["gesture"] == "dance1"


def test_late_answer_of_a_stopped_move_does_not_end_the_next_one(slow):
    b, fake, clock = slow
    op = Op(b)
    op.act("sit")
    assert b.sent.wait(2)
    op.act("stop")
    clock.t += 5.1
    gate2, sent2 = threading.Event(), threading.Event()
    fake.Heart = lambda: (sent2.set(), gate2.wait(5), 0)[2]
    op.act("heart")
    assert sent2.wait(2)
    b.gate.set()                                     # now Sit answers
    time.sleep(0.1)
    st = b.status()
    assert st["gesture"] == "heart" and not st["sitting"]
    gate2.set()
    idle(b)


def test_operator_link_lost_during_a_move_stops_the_robot(slow):
    b, fake, _ = slow
    Op(b).act("dance1")
    assert b.sent.wait(2)
    b.session_lost("s1")
    b.tick()
    assert names(fake) == ["Dance1", "StopMove"]


def test_sit_key_toggles_and_walking_waits_for_it():
    b, fake, _ = setup()
    op = Op(b)
    op.act("sit"); idle(b)
    assert b.status()["sitting"]
    op.move(); op.act("hello")
    assert names(fake) == ["Sit"], "no walk and no other move while sitting"
    op.act("sit"); idle(b)
    assert not b.status()["sitting"]
    op.move()
    assert names(fake) == ["Sit", "RiseSit", "Move"]


def test_get_up_refused_by_the_robot_does_not_hold_walking_forever():
    b, fake, _ = setup()                             # someone got it up with the Unitree remote
    op = Op(b)
    op.act("sit"); idle(b)
    fake.RiseSit = lambda: -1
    op.act("sit"); idle(b)
    op.move()
    assert names(fake)[-1] == "Move"


def test_result_is_logged_as_it_was(slow, caplog):
    caplog.set_level(logging.INFO, "go2teleop")
    b, fake, clock = slow
    op = Op(b)
    b.code[0] = 4201
    b.gate.set()
    op.act("dance1"); idle(b)
    clock.t += 18.1                                  # it may still be moving until then
    fake.Heart = lambda: -1
    op.act("heart"); idle(b)

    def boom():
        raise RuntimeError("link closed")
    fake.Stretch = boom
    op.act("stretch"); idle(b)
    time.sleep(0.05)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Dance1(): no end reported (SDK code 4201)" in text and "Heart() FAILED with SDK code -1" in text
    assert "Stretch() failed" in text and "done" not in text


def test_robot_mode_is_logged_only_when_it_changes(caplog):
    caplog.set_level(logging.INFO, "go2teleop")
    seen = ModeLog({1006: "Hello", 100: "FreeWalk"})
    for m in ({"error_code": 100}, {"error_code": 1006}, {"error_code": 1006}, {"error_code": 7}):
        seen(m)
    assert [r.getMessage() for r in caplog.records] == [
        "robot reports mode 100 (FreeWalk)", "robot reports mode 1006 (Hello)", "robot reports mode 7 (unknown)"]
