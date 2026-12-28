"""go2-teleop: drive a Unitree Go2 from the keyboard through AWS IoT Core.

  go2-teleop bridge ...   on the robot side (Go2 EDU Jetson, or a companion computer)
  go2-teleop drive ...    on the operator's laptop
  go2-teleop watch ...    live camera of the robot, over KVS WebRTC
"""

from __future__ import annotations

import argparse
import curses
import json
import logging
import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, protocol, transport
from .backends import open_dds, open_fake, open_webrtc
from .bridge import Bridge
from .camera import Camera
from .drive import Sender, on_status, run
from .steps import ms, setup_bridge, setup_drive, step

log = logging.getLogger("go2teleop.cli")
HOME = Path(os.environ.get("GO2_TELEOP_HOME", Path.home() / ".go2teleop"))


def stack_name(thing: str) -> str:
    return f"go2-teleop-{thing}"


def add_local(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("local broker (development only, loopback)")
    g.add_argument("--local", metavar="HOST:PORT", help="use a local MQTT broker instead of AWS IoT Core")
    g.add_argument("--local-user", help="username on the local broker")
    g.add_argument("--local-password-file", help="file holding the local broker password")


def local_args(a) -> dict:
    host, _, port = a.local.rpartition(":")
    if not (a.local_user and a.local_password_file):
        raise SystemExit("--local needs --local-user and --local-password-file")
    return dict(host=host, port=int(port), username=a.local_user,
                password=Path(a.local_password_file).read_text().strip())


# -- bridge ------------------------------------------------------------------------------------
def cmd_bridge(a) -> int:
    stop_log = setup_bridge(HOME, a.verbose)
    try:
        return _bridge(a)
    finally:
        stop_log()


def _bridge(a) -> int:
    thing = protocol.check_thing(a.thing)
    limits = protocol.Limits(a.max_vx, a.max_vy, a.max_vyaw)
    t0 = time.monotonic()
    step(1, "connecting the %s backend", a.backend)
    if a.backend == "dds":
        backend = open_dds(a.interface, a.domain)
    elif a.backend == "webrtc":
        backend = open_webrtc()
    else:
        backend = open_fake()
    step(1, "backend %s ready (%s)%s", backend.name, ms(t0), ", no robot: calls are only recorded" if a.backend == "fake" else "")
    camera = Camera(backend.camera_source, a.captures) if backend.camera_source else None
    log.info("photos and videos go to %s", camera.folder if camera else "nowhere: no camera with this backend")
    bridge = Bridge(backend, thing, limits, cmd_timeout_s=a.cmd_timeout, camera=camera)
    via_iot = a.local or a.via in ("iot", "both")
    link = transport.Link([protocol.cmd_filter(thing)] if via_iot else [], bridge.handle, on_down=bridge.link_lost)
    status = protocol.status_topic(thing)
    offline = json.dumps({"state": "offline"}).encode()
    if a.local:
        transport.connect_local(link, client_id=thing, will_topic=status, will_payload=offline, **local_args(a))
    else:
        d = Path(a.creds or HOME / thing)
        cfg = json.loads((d / "config.json").read_text())
        transport.connect_mtls(link, endpoint=cfg["endpoint"], client_id=thing, cert=str(d / "certificate.pem"),
                               key=str(d / "private.key"), ca=str(d / "AmazonRootCA1.pem"),
                               will_topic=status, will_payload=offline)
    bridge.start(lambda body: link.publish(status, body) if link.connected.is_set() else None)
    master = None
    if not a.local and a.via in ("kvs", "both"):
        from .kvs import IotCredentials, KvsMaster
        missing = [k for k in ("credentials_endpoint", "role_alias", "channel_arn") if not cfg.get(k)]
        if missing:
            raise SystemExit(f"{d}/config.json lacks {missing}: run scripts/provision_robot.py --thing {thing} --update-config")
        creds = IotCredentials(cfg["credentials_endpoint"], cfg["role_alias"], thing, str(d / "certificate.pem"),
                               str(d / "private.key"), str(d / "AmazonRootCA1.pem"))
        master = KvsMaster(bridge, cfg["channel_arn"], cfg["region"], creds, bridge.status)
    done = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: done.set())
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    if not link.wait(15):
        log.error("IoT Core not connected after 15 s: %s", link.last_error)
    if master is not None and not master.connected.wait(15):
        log.error("KVS signaling not connected after 15 s: %s", master.last_error)
    log.info("bridge up: thing %s, backend %s, limits %s, kvs %s", thing, backend.name, limits,
                 "on" if master else "off")
    done.wait()
    log.info("stopping: StopMove, close links")
    if master is not None:
        master.stop()
    bridge.stop()
    if camera is not None:
        camera.close()
    if link.connected.is_set():
        link.publish_wait(status, offline)
    link.stop()
    backend.close()
    return 0


# -- drive -------------------------------------------------------------------------------------
class AssumedRole:
    """Session-like object with get_credentials() that re-assumes the role before expiry."""

    def __init__(self, base, role_arn: str, session_name: str) -> None:
        from botocore.credentials import RefreshableCredentials
        sts = base.client("sts")

        def refresh() -> dict:
            t0 = time.monotonic()
            step(8, "AssumeRole %s (1 h)", role_arn.rpartition("/")[2])
            c = sts.assume_role(RoleArn=role_arn, RoleSessionName=session_name, DurationSeconds=3600)["Credentials"]
            step(9, "temporary credentials (%s), renewed automatically", ms(t0))
            return {"access_key": c["AccessKeyId"], "secret_key": c["SecretAccessKey"],
                    "token": c["SessionToken"], "expiry_time": c["Expiration"].isoformat()}
        self._creds = RefreshableCredentials.create_from_metadata(refresh(), refresh, "sts-assume-role")

    def get_credentials(self):
        return self._creds


def _operator(a, thing: str, client_id: str):
    """AWS session, region, stack outputs and operator role of drive and watch."""
    import boto3
    base = boto3.Session(profile_name=a.profile, region_name=a.region)
    region = base.region_name
    if not region:
        raise SystemExit("no region: pass --region or set it in the profile")
    log.info("reading the outputs of stack %s in %s", stack_name(thing), region)
    out = {o["OutputKey"]: o["OutputValue"] for o in
           base.client("cloudformation").describe_stacks(StackName=stack_name(thing))["Stacks"][0]["Outputs"]}
    return base, region, out, AssumedRole(base, a.role_arn or out["OperatorRoleArn"], f"go2-teleop-{client_id}")


def cmd_watch(a) -> int:
    from .kvs import KvsViewer, SessionCredentials
    from .watch import Latest, show
    setup_drive(HOME, a.verbose, side="watch")
    thing = protocol.check_thing(a.thing)
    client_id = f"go2-watch-{secrets.token_hex(4)}"
    step(7, "watch --thing %s%s, session %s", thing, " --relay" if a.relay else "", client_id)
    _, region, out, creds = _operator(a, thing, client_id)
    latest, status = Latest(), {}
    link = KvsViewer(out["SignalingChannelArn"], region, SessionCredentials(creds), client_id, on_status(status),
                     on_frame=latest.put, relay=a.relay)
    try:
        if not link.wait(30):
            raise SystemExit(f"not connected after 30 s: {link.last_error}. Is the bridge running with kvs or both?")
        show(f"Go2 {thing}", latest, lambda: "" if link.connected.is_set() else "LINK DOWN")
    except KeyboardInterrupt:
        pass
    finally:
        link.stop()
        log.info("closed, %d frames received", latest.count)
    return 0


def cmd_drive(a) -> int:
    screen = setup_drive(HOME, a.verbose)
    thing = protocol.check_thing(a.thing)
    client_id = f"go2-op-{secrets.token_hex(4)}"
    session = client_id            # what the bridge sees as the session, on either path
    status = {"session": session}
    step(7, "drive --thing %s --via %s, session %s", thing, "local" if a.local else a.via, session)
    link = transport.Link([protocol.status_topic(thing)], on_status(status))
    if a.local:
        transport.connect_local(link, client_id=client_id, **local_args(a))
        where = f"local broker {a.local}"
    else:
        base, region, out, creds = _operator(a, thing, client_id)
        if a.via == "kvs":
            from .kvs import KvsViewer, SessionCredentials
            link = KvsViewer(out["SignalingChannelArn"], region, SessionCredentials(creds), client_id, on_status(status))
            where = f"KVS WebRTC {region}"
        else:
            endpoint = a.endpoint or base.client("iot").describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
            transport.connect_sigv4(link, endpoint=endpoint, region=region, client_id=client_id, session=creds)
            where = f"AWS IoT Core {region}"
    cmd = protocol.cmd_topic(thing, session)  # topic only matters on the IoT path

    def publish(body: bytes, qos: int) -> bool:
        if not link.connected.is_set():
            return False
        link.publish(cmd, body, qos)
        return True
    sender = Sender(publish)
    if not link.wait(30):
        link.stop()
        raise SystemExit(f"not connected after 30 s: {link.last_error}")
    limits = protocol.Limits(a.max_vx, a.max_vy, a.max_vyaw)
    title = f"Go2 {thing} over {where}  (session {session})"

    def link_state() -> str:
        return "connected" if link.connected.is_set() else f"DOWN ({link.last_error})"
    screen.pause()                  # curses owns the terminal; the log goes to its pane
    try:
        curses.wrapper(run, sender, status, limits, title, link_state, screen.recent)
    finally:
        sender.seq += 1
        ok = link.publish_wait(cmd, protocol.encode_action(sender.seq, "stop"))
        screen.resume()
        if ok:
            step(30, "ctl: seq %d action stop sent", sender.seq)
        else:
            step(30, "ctl: seq %d action stop NOT confirmed; the bridge watchdog stops the robot", sender.seq,
                 level=logging.WARNING)
        link.stop()
        step(32, "link closed")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="go2-teleop", description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("bridge", "drive"):
        p = sub.add_parser(name)
        p.add_argument("--thing", required=True, help="IoT thing name of the robot (e.g. go2-lab)")
        defaults = protocol.Limits()
        p.add_argument("--max-vx", type=float, default=defaults.vx, help="m/s (default %(default)s)")
        p.add_argument("--max-vy", type=float, default=defaults.vy, help="m/s (default %(default)s)")
        p.add_argument("--max-vyaw", type=float, default=defaults.vyaw, help="rad/s (default %(default)s)")
        p.add_argument("-v", "--verbose", action="store_true",
                       help="log every command and status, and the libraries (default: changes and one line per second)")
        add_local(p)
        if name == "bridge":
            p.add_argument("--backend", choices=("dds", "webrtc", "fake"), required=True)
            p.add_argument("--interface", default="eth0", help="dds: network interface to the robot")
            p.add_argument("--domain", type=int, default=0, help="dds: domain id (robot uses 0)")
            p.add_argument("--cmd-timeout", type=float, default=0.3, help="s without commands before StopMove")
            p.add_argument("--captures", type=Path, default=Path("captures"), metavar="DIR",
                           help="where photos and videos are saved (default ./captures)")
            p.add_argument("--creds", help=f"dir with config.json and certificates (default {HOME}/<thing>)")
            p.add_argument("--via", choices=("kvs", "iot", "both"), default="both",
                           help="command paths to serve (default both; --local implies iot)")
            p.set_defaults(fn=cmd_bridge)
        else:
            p.add_argument("--profile", help="AWS profile (default: the usual chain)")
            p.add_argument("--region", help="AWS region (default: the profile's)")
            p.add_argument("--role-arn", help="operator role (default: output of the go2-teleop-<thing> stack)")
            p.add_argument("--endpoint", help="IoT data endpoint (default: looked up)")
            p.add_argument("--via", choices=("kvs", "iot"), default="kvs",
                           help="command path: KVS WebRTC data channel (default) or IoT Core MQTT")
            p.set_defaults(fn=cmd_drive)
    w = sub.add_parser("watch", help="window with the robot's live camera")
    w.add_argument("--thing", required=True, help="IoT thing name of the robot (e.g. go2-lab)")
    w.add_argument("--profile", help="AWS profile (default: the usual chain)")
    w.add_argument("--region", help="AWS region (default: the profile's)")
    w.add_argument("--role-arn", help="operator role (default: output of the go2-teleop-<thing> stack)")
    w.add_argument("--relay", action="store_true",
                   help="send the video through KVS TURN in AWS even when a direct path exists")
    w.add_argument("-v", "--verbose", action="store_true")
    w.set_defaults(fn=cmd_watch)
    a = ap.parse_args(argv)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    HOME.chmod(0o700)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
