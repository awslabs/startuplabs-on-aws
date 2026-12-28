"""Bridge safety rules, driven with a fake clock (no MQTT, no threads)."""
from go2teleop import protocol as p
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge

THING = "go2-test"


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def setup(**kw):
    clock = Clock()
    backend = open_fake()
    b = Bridge(backend, THING, p.Limits(0.5, 0.3, 0.8), clock=clock, **kw)
    return b, backend._c, clock


def topic(session="s1"):
    return p.cmd_topic(THING, session)


def names(fake):
    return [c[1] for c in fake.snapshot()]


def test_move_is_clamped_and_refreshed_then_watchdog_stops_once():
    b, fake, clock = setup()
    assert b.handle(topic(), p.encode_move(1, 9.0, -9.0, 0.2))
    for _ in range(5):                       # 5 ticks inside the 0.3 s window
        b.tick()
        clock.t += 0.05
    moves = [c for c in fake.snapshot() if c[1] == "Move"]
    assert len(moves) == 5 and all(c[2] == (0.5, -0.3, 0.2) for c in moves)
    clock.t += 0.2                           # now 0.45 s since the command
    b.tick(); b.tick(); b.tick()
    assert names(fake).count("StopMove") == 1
    assert b.counters["watchdog_stops"] == 1
    assert names(fake)[-1] == "StopMove"


def test_zero_command_stops_without_waiting():
    b, fake, clock = setup()
    b.handle(topic(), p.encode_move(1, 0.3, 0, 0)); b.tick()
    b.handle(topic(), p.encode_move(2, 0, 0, 0)); b.tick(); b.tick()
    assert names(fake) == ["Move", "StopMove"]
    assert b.counters["watchdog_stops"] == 0


def test_stale_and_replayed_seq_dropped():
    b, fake, clock = setup()
    assert b.handle(topic(), p.encode_move(5, 0.1, 0, 0))
    assert not b.handle(topic(), p.encode_move(5, 0.4, 0, 0))
    assert not b.handle(topic(), p.encode_move(3, 0.4, 0, 0))
    assert b.counters["rejected_stale"] == 2
    b.tick()
    assert fake.snapshot()[-1][2] == (0.1, 0, 0)


def test_lease_one_operator_at_a_time_then_handover():
    b, fake, clock = setup(lease_s=2.0)
    assert b.handle(topic("alice"), p.encode_move(1, 0.2, 0, 0))
    clock.t += 1.0
    assert not b.handle(topic("bob"), p.encode_move(1, -0.5, 0, 0))
    assert b.counters["rejected_lease"] == 1
    clock.t += 2.1                           # alice silent for 2.1 s
    assert b.handle(topic("bob"), p.encode_move(1, -0.5, 0, 0))
    assert b.status()["owner"] == "bob"


def test_any_operator_may_stop_even_without_the_lease():
    b, fake, clock = setup()
    b.handle(topic("alice"), p.encode_move(1, 0.3, 0, 0)); b.tick()
    assert b.handle(topic("bob"), p.encode_action(1, "stop"))
    b.tick()
    assert names(fake) == ["Move", "StopMove"]
    assert b.status()["owner"] == "alice"     # stopping does not take the controls


def test_link_lost_stops_immediately():
    b, fake, clock = setup()
    b.handle(topic(), p.encode_move(1, 0.3, 0, 0)); b.tick()
    b.link_lost(); b.tick()
    assert names(fake) == ["Move", "StopMove"]
    b.tick()
    assert names(fake) == ["Move", "StopMove"]


def test_actions_map_to_sdk_calls_and_never_damp():
    b, fake, clock = setup()
    for i, a in enumerate(p.MOTION_ACTIONS, 1):
        b.handle(topic(), p.encode_action(i, a))
    b.tick()
    assert names(fake) == ["StopMove", "StandUp", "StopMove", "StandDown", "BalanceStand", "RecoveryStand"]
    assert not hasattr(b.backend, "damp")


def test_invalid_messages_and_topics_rejected():
    b, fake, clock = setup()
    assert not b.handle("go2/other/cmd/s1", p.encode_move(1, 0.3, 0, 0))
    assert not b.handle(topic(), b'{"v":1,"seq":1,"action":"damp"}')
    assert not b.handle(topic(), b"garbage")
    assert b.counters["rejected_invalid"] == 3
    b.tick()
    assert names(fake) == []


def test_nothing_moves_on_start():
    b, fake, clock = setup()
    for _ in range(10):
        b.tick()
    assert names(fake) == []
