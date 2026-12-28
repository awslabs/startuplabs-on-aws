#!/usr/bin/env python3
"""Check the KVS WebRTC command path end to end, with no robot: a fake bridge as KVS master
(credentials from the robot certificate) and `drive`'s viewer (operator role), through the real
signaling channel.

  .venv/bin/python scripts/live_check_kvs.py --thing go2-lab --region sa-east-1
"""

from __future__ import annotations

import argparse
import asyncio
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
from go2teleop.__main__ import HOME, AssumedRole, stack_name  # noqa: E402
from go2teleop.backends import open_fake  # noqa: E402
from go2teleop.bridge import Bridge  # noqa: E402
from go2teleop.drive import Sender  # noqa: E402
from go2teleop.kvs import IotCredentials, KvsMaster, KvsViewer, SessionCredentials, presign_wss, resolve  # noqa: E402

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


def ws_refused(creds, arn, region, role, client_id=None) -> str:
    """Try the signaling WebSocket in `role` with these credentials; return how it ended."""
    from websockets.asyncio.client import connect

    async def go():
        try:
            ch = resolve(arn, region, creds.get(), role)
        except Exception as e:
            return f"endpoint refused: {type(e).__name__}"
        q = {"X-Amz-ChannelARN": arn}
        if client_id:
            q["X-Amz-ClientId"] = client_id
        try:
            async with connect(presign_wss(ch.wss, region, creds.get(), q), open_timeout=10):
                return "CONNECTED"
        except Exception as e:
            return f"handshake refused: {getattr(getattr(e, 'response', None), 'status_code', type(e).__name__)}"
    return asyncio.run(go())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--thing", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile")
    a = ap.parse_args()
    thing, d = a.thing, HOME / a.thing
    cfg = json.loads((d / "config.json").read_text())
    base = boto3.Session(profile_name=a.profile, region_name=a.region)
    out = {o["OutputKey"]: o["OutputValue"] for o in
           base.client("cloudformation").describe_stacks(StackName=stack_name(thing))["Stacks"][0]["Outputs"]}
    arn = out["SignalingChannelArn"]
    op_creds = SessionCredentials(AssumedRole(base, out["OperatorRoleArn"], f"go2-teleop-check-{secrets.token_hex(3)}"))
    robot_creds = IotCredentials(cfg["credentials_endpoint"], cfg["role_alias"], thing, str(d / "certificate.pem"),
                                 str(d / "private.key"), str(d / "AmazonRootCA1.pem"))

    backend = open_fake()
    fake = backend._c
    bridge = Bridge(backend, thing)
    arrived, lock = {}, threading.Lock()
    real_handle = bridge.handle

    def handle(topic, payload):
        try:
            with lock:
                arrived[(topic, json.loads(payload).get("seq"))] = time.monotonic()
        except ValueError:
            pass
        return real_handle(topic, payload)
    bridge.handle = handle
    bridge.start()
    master = KvsMaster(bridge, arn, a.region, robot_creds, bridge.status)
    check("robot connects to signaling as master (cert -> IoT credentials provider)", master.connected.wait(20),
          master.last_error or "")

    seen = []
    vid = f"go2-op-{secrets.token_hex(4)}"
    t_conn = time.monotonic()
    viewer = KvsViewer(arn, a.region, op_creds, vid, lambda t, b: seen.append(json.loads(b)))
    ok = viewer.wait(30)
    check("operator viewer opens the WebRTC data channel", ok, f"{time.monotonic() - t_conn:.1f} s" if ok
          else viewer.last_error or "")
    if not ok:
        master.stop(); bridge.stop(); viewer.stop()
        print("FAIL"); return 1
    check("viewer receives robot status over the data channel",
          wait_for(lambda: any(s.get("state") == "online" for s in seen), 5))

    send = Sender(lambda body, qos: viewer.publish("", body, qos))
    topic = p.cmd_topic(thing, vid)
    sent = {}
    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.0:
        sent[send.seq + 1] = time.monotonic()
        send.move(0.3, 0, 0)
        time.sleep(0.05)
    t_last = time.monotonic()
    wait_for(lambda: any(c[1] == "StopMove" and c[0] > t_last for c in fake.snapshot()), 3)
    with lock:
        lat = sorted((arrived[(topic, s)] - t) * 1000 for s, t in sent.items() if (topic, s) in arrived)
    check("speed commands arrive over the unreliable channel", len(lat) >= 0.9 * len(sent), f"{len(lat)}/{len(sent)}")
    if lat:
        print(f"     viewer -> master latency: p50 {statistics.median(lat):.0f} ms, "
              f"p95 {lat[int(0.95 * (len(lat) - 1))]:.0f} ms, max {lat[-1]:.0f} ms")
    calls = fake.snapshot()
    moves = [c for c in calls if c[1] == "Move"]
    check("bridge sends Move", len(moves) >= 40 and all(c[2] == (0.3, 0.0, 0.0) for c in moves), f"{len(moves)}")
    stop = next((c[0] for c in calls if c[1] == "StopMove" and c[0] > t_last), None)
    check("watchdog stops after the last command", stop is not None and stop - t_last < 1.0,
          f"{(stop - t_last) * 1000:.0f} ms" if stop else "none")
    check("status shows this viewer holding the controls", wait_for(lambda: seen[-1].get("owner") == vid, 3))

    send.move(5.0, -5.0, 5.0)
    check("bridge clamps an over-limit command",
          wait_for(lambda: any(c[1] == "Move" and c[2] == (0.5, -0.3, 0.8) for c in fake.snapshot()), 3))
    n = len([c for c in fake.snapshot() if c[1] == "StandUp"])
    send.action("stand_up")
    check("reliable channel carries actions",
          wait_for(lambda: len([c for c in fake.snapshot() if c[1] == "StandUp"]) == n + 1, 3))

    t_close = time.monotonic()
    viewer.stop()
    released = wait_for(lambda: bridge.status()["owner"] is None, 10)
    check("closing the viewer releases the controls (no 2 s lease wait)", released,
          f"{time.monotonic() - t_close:.1f} s")

    r = ws_refused(op_creds, arn, a.region, "MASTER")
    check("operator role cannot connect as master", r != "CONNECTED", r)
    r = ws_refused(robot_creds, arn, a.region, "VIEWER", "go2-op-robot")
    check("robot credentials cannot connect as viewer", r != "CONNECTED", r)
    wrong = IotCredentials(cfg["credentials_endpoint"], cfg["role_alias"], "another-thing", str(d / "certificate.pem"),
                           str(d / "private.key"), str(d / "AmazonRootCA1.pem"))
    try:
        wrong.get()
        check("certificate cannot get credentials for another thing name", False)
    except Exception as e:
        check("certificate cannot get credentials for another thing name", True, getattr(e, "code", type(e).__name__))

    master.stop()
    bridge.stop()
    print("PASS" if not fails else f"FAIL: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
