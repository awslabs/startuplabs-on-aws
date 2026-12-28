"""Operator -> MQTT -> bridge -> fake SportClient, over a real broker with per-user ACLs."""
import json
import threading
import time
from pathlib import Path

import pytest

from go2teleop import protocol as p
from go2teleop import transport
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge
from go2teleop.drive import Sender

THING = "go2-test"


def local(broker, user, link, client_id=None, **kw):
    return transport.connect_local(link, host=broker["host"], port=broker["port"], client_id=client_id or user,
                                   username=user, password=Path(broker["pwfile"][user]).read_text(), **kw)


def wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def robot(broker):
    backend = open_fake()
    bridge = Bridge(backend, THING)
    link = transport.Link([p.cmd_filter(THING)], bridge.handle, on_down=bridge.link_lost)
    local(broker, THING, link)
    assert link.wait(5), link.last_error
    bridge.start(lambda body: link.publish(p.status_topic(THING), body))
    yield bridge, backend._c, link
    bridge.stop()
    link.stop()


def operator(broker, session="op1", on_message=None, user="operator"):
    got = []
    link = transport.Link([p.status_topic(THING)], on_message or (lambda t, b: got.append(json.loads(b))))
    local(broker, user, link, client_id=f"go2-op-{session}")
    assert link.wait(5), link.last_error
    topic = p.cmd_topic(THING, session)
    return link, Sender(lambda body, qos: link.publish(topic, body, qos)), got


def test_drive_then_watchdog_stop(robot, broker):
    bridge, fake, _ = robot
    link, send, status = operator(broker)
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.5:      # hold forward for 0.5 s at 20 Hz
            send.move(0.3, 0, 0)
            time.sleep(0.05)
        t_release = time.monotonic()
        assert wait_for(lambda: any(c[1] == "StopMove" for c in fake.snapshot()), 2)
        calls = fake.snapshot()
        moves = [c for c in calls if c[1] == "Move"]
        stop_at = next(c[0] for c in calls if c[1] == "StopMove")
        assert len(moves) >= 8, len(moves)
        assert all(c[2] == (0.3, 0.0, 0.0) for c in moves)
        assert 0.2 < stop_at - t_release < 0.5, stop_at - t_release   # 0.3 s watchdog, 50 ms tick
        assert wait_for(lambda: any(s.get("owner") == "op1" for s in status), 3)
    finally:
        link.stop()


def test_bridge_clamps_what_the_operator_sends(robot, broker):
    bridge, fake, _ = robot
    link, send, _ = operator(broker, "op2")
    try:
        time.sleep(2.2)                          # let a previous test's lease expire
        send.move(5.0, -5.0, 5.0)
        assert wait_for(lambda: any(c[1] == "Move" for c in fake.snapshot()), 2)
        assert next(c for c in fake.snapshot() if c[1] == "Move")[2] == (0.5, -0.3, 0.8)
        send.action("stop")
    finally:
        link.stop()


def test_acl_operator_cannot_publish_status_and_robot_cannot_command(robot, broker):
    """Block AND allow paths, mirroring the IoT/IAM policies."""
    bridge, fake, robot_link = robot
    seen = []
    spy = transport.Link([p.status_topic(THING)], lambda t, b: seen.append(b))
    local(broker, "operator", spy, client_id="go2-op-spy")
    assert spy.wait(5)
    link, send, _ = operator(broker, "op3")
    try:
        time.sleep(1.2)
        before = sum(1 for b in seen if b == b'{"state":"forged"}')
        link.publish(p.status_topic(THING), b'{"state":"forged"}')    # operator -> status: blocked
        robot_link.publish(p.cmd_topic(THING, "evil"), p.encode_move(1, 0.4, 0, 0))  # robot -> cmd: blocked
        time.sleep(0.5)
        assert sum(1 for b in seen if b == b'{"state":"forged"}') == before
        assert not any(c[1] == "Move" and c[2][0] == 0.4 for c in fake.snapshot())
        assert any(json.loads(b).get("state") == "online" for b in seen)  # allow path: real status arrives
    finally:
        link.stop()
        spy.stop()


def test_unknown_user_cannot_read_status_or_command(broker, robot):
    """Mosquitto grants the SUBACK but delivers nothing (IoT Core refuses the subscribe instead)."""
    bridge, fake, _ = robot
    got = []
    link = transport.Link([p.status_topic(THING)], lambda t, b: got.append(b))
    local(broker, "intruder", link, client_id="intruder")
    assert link.wait(5), link.last_error
    link.publish(p.cmd_topic(THING, "x"), p.encode_move(1, 0.45, 0, 0))
    time.sleep(1.5)                              # the bridge publishes status every second
    assert got == []
    assert not any(c[1] == "Move" and c[2][0] == 0.45 for c in fake.snapshot())
    link.stop()


def test_bad_password_rejected(broker):
    link = transport.Link([], lambda t, b: None)
    transport.connect_local(link, host=broker["host"], port=broker["port"], client_id="x",
                            username="operator", password="wrong")  # pragma: allowlist secret (made-up value)
    assert not link.wait(1.5)
    assert "connect failed" in (link.last_error or "")
    link.stop()


def test_local_mode_refuses_non_loopback():
    with pytest.raises(ValueError, match="this machine"):
        transport.connect_local(transport.Link([], lambda t, b: None), host="10.0.0.5", port=1883,
                                client_id="x", username="u", password="p")
