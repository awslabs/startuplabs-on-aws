import json
import math

import pytest

from go2teleop import protocol as p


def test_round_trip_move_and_action():
    c = p.decode(p.encode_move(7, 0.3, -0.1, 0.5))
    assert (c.seq, c.vx, c.vy, c.vyaw, c.action) == (7, 0.3, -0.1, 0.5, None)
    a = p.decode(p.encode_action(8, "stand_up"))
    assert (a.seq, a.action) == (8, "stand_up")


@pytest.mark.parametrize("payload", [
    b"not json", b"[]", b'{"v":2,"seq":1}', b'{"v":1}', b'{"v":1,"seq":-1}', b'{"v":1,"seq":true}',
    b'{"v":1,"seq":1.5}', b'{"v":1,"seq":1,"vx":"fast"}', b'{"v":1,"seq":1,"vx":true}',
    b'{"v":1,"seq":1,"vx":NaN}', b'{"v":1,"seq":1,"vx":Infinity}', b'{"v":1,"seq":1,"action":"damp"}',
    b'{"v":1,"seq":1,"action":"Damp"}', b"\xff\xfe",
])
def test_rejects_bad_payloads(payload):
    with pytest.raises(ValueError):
        p.decode(payload)


def test_rejects_oversized_payload():
    big = json.dumps({"v": 1, "seq": 1, "pad": "x" * 600}).encode()
    with pytest.raises(ValueError, match="over"):
        p.decode(big)


def test_damp_is_not_an_action():
    assert "damp" not in p.ACTIONS
    with pytest.raises(ValueError):
        p.encode_action(1, "damp")


def test_clamp():
    lim = p.Limits(0.5, 0.3, 0.8)
    assert lim.clamp(9, -9, 0.2) == (0.5, -0.3, 0.2)


def test_topics_and_session_parsing():
    assert p.cmd_topic("go2-lab", "ab12") == "go2/go2-lab/cmd/ab12"
    assert p.session_of("go2/go2-lab/cmd/ab12", "go2-lab") == "ab12"
    for bad in ("go2/other/cmd/ab12", "go2/go2-lab/status", "go2/go2-lab/cmd/a/b", "go2/go2-lab/cmd/"):
        with pytest.raises(ValueError):
            p.session_of(bad, "go2-lab")
    for bad in ("", "a/b", "a+b", "a#", "x" * 200):
        with pytest.raises(ValueError):
            p.check_thing(bad)
