#!/usr/bin/env python3
"""Check the deployed AWS side end to end, with no robot: a fake bridge (robot certificate)
and an operator (IAM role) talk through the real AWS IoT Core.

  .venv/bin/python scripts/live_check.py --thing go2-lab --region sa-east-1

Checks the allow paths (status, commands, clamp, watchdog), measures operator -> bridge
latency, and checks the deny paths: the operator role cannot connect with another client
id or publish status, and the robot certificate cannot publish commands.
"""

from __future__ import annotations

import argparse
import json
import secrets
import statistics
import sys
import threading
import time
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from go2teleop import protocol as p  # noqa: E402
from go2teleop import transport  # noqa: E402
from go2teleop.__main__ import HOME, AssumedRole, stack_name  # noqa: E402
from go2teleop.backends import open_fake  # noqa: E402
from go2teleop.bridge import Bridge  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    if not ok:
        fails.append(name)


def wait_for(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--thing", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile")
    a = ap.parse_args()
    thing = a.thing
    cfg_dir = HOME / thing
    cfg = json.loads((cfg_dir / "config.json").read_text())
    base = boto3.Session(profile_name=a.profile, region_name=a.region)
    out = {o["OutputKey"]: o["OutputValue"] for o in
           base.client("cloudformation").describe_stacks(StackName=stack_name(thing))["Stacks"][0]["Outputs"]}
    session = secrets.token_hex(4)
    creds = AssumedRole(base, out["OperatorRoleArn"], f"go2-teleop-check-{session}")

    # robot side: fake backend, real certificate
    backend = open_fake()
    fake = backend._c
    bridge = Bridge(backend, thing)
    arrived = {}
    lock = threading.Lock()

    def robot_handle(topic, payload):
        try:
            with lock:
                arrived[json.loads(payload).get("seq")] = time.monotonic()
        except ValueError:
            pass
        bridge.handle(topic, payload)

    robot = transport.Link([p.cmd_filter(thing)], robot_handle, on_down=bridge.link_lost)
    status_t = p.status_topic(thing)
    transport.connect_mtls(robot, endpoint=cfg["endpoint"], client_id=thing, cert=str(cfg_dir / "certificate.pem"),
                           key=str(cfg_dir / "private.key"), ca=str(cfg_dir / "AmazonRootCA1.pem"),
                           will_topic=status_t, will_payload=b'{"state":"offline"}')
    check("robot connects with its certificate (mTLS)", robot.wait(15), robot.last_error or "")
    bridge.start(lambda body: robot.publish(status_t, body) if robot.connected.is_set() else None)

    # operator side: IAM role over WebSockets
    seen = []
    op = transport.Link([status_t], lambda t, b: seen.append(json.loads(b)))
    transport.connect_sigv4(op, endpoint=cfg["endpoint"], region=a.region, client_id=f"go2-op-{session}",
                            session=creds)
    check("operator connects with the role (SigV4)", op.wait(15), op.last_error or "")
    cmd_t = p.cmd_topic(thing, session)
    check("operator receives robot status", wait_for(lambda: any(s.get("state") == "online" for s in seen), 5))

    seq, sent = 0, {}
    t0 = time.monotonic()
    while time.monotonic() - t0 < 2.0:                    # hold "forward" 2 s at 20 Hz
        seq += 1
        sent[seq] = time.monotonic()
        op.publish(cmd_t, p.encode_move(seq, 0.3, 0, 0))
        time.sleep(0.05)
    t_last = time.monotonic()
    wait_for(lambda: any(c[1] == "StopMove" for c in fake.snapshot()), 3)
    calls = fake.snapshot()
    with lock:
        lat = sorted((arrived[s] - sent[s]) * 1000 for s in sent if s in arrived)
    check("commands arrive through IoT Core", len(lat) >= 0.95 * len(sent), f"{len(lat)}/{len(sent)}")
    if lat:
        p95 = lat[int(0.95 * (len(lat) - 1))]
        print(f"     operator -> bridge latency: p50 {statistics.median(lat):.0f} ms, p95 {p95:.0f} ms, "
              f"max {lat[-1]:.0f} ms")
    moves = [c for c in calls if c[1] == "Move"]
    check("bridge sends Move to the robot", len(moves) >= 30 and all(c[2] == (0.3, 0.0, 0.0) for c in moves),
          f"{len(moves)} Move calls")
    stop = next((c[0] for c in calls if c[1] == "StopMove" and c[0] > t_last), None)
    check("watchdog stops after the last command", stop is not None and stop - t_last < 1.0,
          f"{(stop - t_last) * 1000:.0f} ms" if stop else "no StopMove")

    seq += 1
    op.publish(cmd_t, p.encode_move(seq, 5.0, -5.0, 5.0))
    wait_for(lambda: any(c[1] == "Move" and c[2][0] == 0.5 for c in fake.snapshot()), 3)
    check("bridge clamps an over-limit command",
          any(c[1] == "Move" and c[2] == (0.5, -0.3, 0.8) for c in fake.snapshot()))
    seq += 1
    op.publish(cmd_t, p.encode_action(seq, "stop"))
    time.sleep(0.5)

    # deny paths
    bad = transport.Link([], lambda t, b: None)
    transport.connect_sigv4(bad, endpoint=cfg["endpoint"], region=a.region, client_id=f"not-operator-{session}",
                            session=creds)
    check("role cannot connect with a client id outside go2-op-*", not bad.wait(4), bad.last_error or "")
    bad.stop()

    forged_before = sum(1 for s in seen if s.get("state") == "forged")
    spy_seen = []
    spy = transport.Link([status_t], lambda t, b: spy_seen.append(b))
    transport.connect_sigv4(spy, endpoint=cfg["endpoint"], region=a.region, client_id=f"go2-op-spy-{session}",
                            session=creds)
    spy.wait(10)
    op.publish(status_t, b'{"state":"forged"}')
    time.sleep(2.0)
    check("operator cannot publish robot status", not any(b == b'{"state":"forged"}' for b in spy_seen)
          and sum(1 for s in seen if s.get("state") == "forged") == forged_before)

    n_before = len([c for c in fake.snapshot() if c[1] == "Move"])
    robot.publish(p.cmd_topic(thing, "robot"), p.encode_move(1, 0.4, 0, 0))
    time.sleep(2.0)
    check("robot cannot publish commands", not any(c[1] == "Move" and c[2][0] == 0.4 for c in fake.snapshot()),
          f"Move calls before {n_before}")

    bridge.stop()
    for link in (op, spy, robot):
        link.stop()
    print("PASS" if not fails else f"FAIL: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
