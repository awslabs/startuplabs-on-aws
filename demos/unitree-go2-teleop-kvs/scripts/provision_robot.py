#!/usr/bin/env python3
"""Issue (or revoke) the robot's X.509 certificate for its IoT thing.

  provision_robot.py --thing go2-lab            create cert, attach policy and thing, write files
  provision_robot.py --thing go2-lab --revoke   detach, deactivate and delete the cert, remove files
  provision_robot.py --thing go2-lab --update-config   refresh endpoints/ARNs in config.json, same cert

The private key is created by AWS IoT, written once to ~/.go2teleop/<thing>/ with mode 600,
and never printed or stored anywhere else. Copy that directory to the robot-side computer.
Needs the go2-teleop-<thing> stack deployed first (infra/).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

import boto3

HOME = Path(os.environ.get("GO2_TELEOP_HOME", Path.home() / ".go2teleop"))
ROOT_CA_URL = "https://www.amazontrust.com/repository/AmazonRootCA1.pem"
FILES = ("certificate.pem", "private.key", "AmazonRootCA1.pem", "config.json")


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def outputs(session, thing: str) -> dict:
    stack = session.client("cloudformation").describe_stacks(StackName=f"go2-teleop-{thing}")["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def provision(session, thing: str, d: Path) -> None:
    out = outputs(session, thing)
    if out.get("ThingName") != thing:
        raise SystemExit(f"stack go2-teleop-{thing} has thing {out.get('ThingName')!r}")
    if any((d / f).exists() for f in FILES):
        raise SystemExit(f"{d} already has credentials; run --revoke first")
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    HOME.chmod(0o700)
    d.mkdir(mode=0o700, exist_ok=True)
    iot = session.client("iot")
    with urllib.request.urlopen(ROOT_CA_URL, timeout=15) as r:  # nosec B310 (fixed https URL)
        ca = r.read().decode()
    if "BEGIN CERTIFICATE" not in ca:
        raise SystemExit("unexpected Amazon Root CA download")
    c = iot.create_keys_and_certificate(setAsActive=True)
    arn = c["certificateArn"]
    try:
        write_private(d / "private.key", c["keyPair"]["PrivateKey"])
        write_private(d / "certificate.pem", c["certificatePem"])
        write_private(d / "AmazonRootCA1.pem", ca)
        iot.attach_policy(policyName=out["RobotPolicyName"], target=arn)
        iot.attach_thing_principal(thingName=thing, principal=arn)
        write_private(d / "config.json", json.dumps(config(session, thing, out, arn), indent=2))
    except Exception:
        print(f"failed after creating {arn}; cleaning up", file=sys.stderr)
        revoke(session, thing, d, arn)
        raise
    print(f"certificate {arn.rsplit('/', 1)[1][:12]}... active, attached to {thing}")
    print(f"files in {d} (mode 600). Copy the directory to the robot-side computer, e.g.")
    print(f"  scp -r {d} <robot-host>:.go2teleop/")


def config(session, thing: str, out: dict, arn: str) -> dict:
    iot = session.client("iot")
    return {
        "thing": thing,
        "region": session.region_name,
        "certificate_arn": arn,
        "endpoint": iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"],
        "credentials_endpoint": iot.describe_endpoint(endpointType="iot:CredentialProvider")["endpointAddress"],
        "role_alias": out["RobotRoleAliasName"],
        "channel_arn": out["SignalingChannelArn"],
    }


def update_config(session, thing: str, d: Path) -> None:
    path = d / "config.json"
    old = json.loads(path.read_text())
    new = config(session, thing, outputs(session, thing), old["certificate_arn"])
    tmp = d / "config.json.new"
    tmp.unlink(missing_ok=True)
    write_private(tmp, json.dumps(new, indent=2))
    tmp.replace(path)
    print(f"{path} updated: " + ", ".join(sorted(k for k in new if new[k] != old.get(k))))


def revoke(session, thing: str, d: Path, arn: str = "") -> None:
    iot = session.client("iot")
    if not arn:
        cfg = d / "config.json"
        if not cfg.exists():
            raise SystemExit(f"no {cfg}; nothing to revoke")
        arn = json.loads(cfg.read_text())["certificate_arn"]
    cert_id = arn.rsplit("/", 1)[1]
    for fn, kw in (
        (iot.detach_thing_principal, {"thingName": thing, "principal": arn}),
        (iot.detach_policy, {"policyName": outputs(session, thing).get("RobotPolicyName", ""), "target": arn}),
        (iot.update_certificate, {"certificateId": cert_id, "newStatus": "INACTIVE"}),
        (iot.delete_certificate, {"certificateId": cert_id}),
    ):
        try:
            fn(**kw)
        except Exception as e:  # keep going: each step is independent
            print(f"{fn.__name__}: {e}", file=sys.stderr)
    for f in FILES:
        (d / f).unlink(missing_ok=True)
    print(f"certificate {cert_id[:12]}... revoked and local files removed")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--thing", required=True)
    ap.add_argument("--profile")
    ap.add_argument("--region")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--revoke", action="store_true")
    g.add_argument("--update-config", action="store_true")
    a = ap.parse_args()
    session = boto3.Session(profile_name=a.profile, region_name=a.region)
    d = HOME / a.thing
    (revoke if a.revoke else update_config if a.update_config else provision)(session, a.thing, d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
