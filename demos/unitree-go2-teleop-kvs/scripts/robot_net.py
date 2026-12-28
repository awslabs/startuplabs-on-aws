"""Move the bridge from the Ethernet cable to Wi-Fi: find the robot's Wi-Fi address, then check it.

  ip              ask the robot, over the cable, which address it has on each network
  check <ip>      can this Mac open the robot's WebRTC signaling port at that address?

Neither one moves the robot. Stop the bridge before `ip`: both use the robot's WebRTC service.
"""
from __future__ import annotations

import argparse
import ipaddress
import socket
import sys

CABLE_IP = "192.168.123.161"
SIGNALING_PORT = 9991


def wifi_ips(info: object) -> dict:
    """Interface -> address, for the wlan interfaces that have one."""
    found = {}
    for name, ip in (info.items() if isinstance(info, dict) else ()):
        try:
            if name.startswith("wlan") and not ipaddress.ip_address(str(ip).strip()).is_unspecified:
                found[name] = str(ip).strip()
        except ValueError:
            pass
    return found


def ask_robot(ip: str) -> object:
    from unitree_webrtc_sdk import RobotConnection
    from unitree_webrtc_sdk.go2.bashrunner.bashrunner_client import BashRunnerClient
    conn = RobotConnection.from_env(method="LocalSTA", ip=ip).connect()
    try:
        c = BashRunnerClient(conn)
        c.SetTimeout(5.0)
        c.Init()
        code, info = c.GetIpAddress()
    finally:
        conn.close()
    if code != 0:
        raise RuntimeError(f"the robot answered SDK code {code}")
    return info


def check(ip: str, port: int = SIGNALING_PORT, timeout: float = 3.0) -> str:
    """Empty when the port opens, otherwise what the failure means."""
    try:
        socket.create_connection((ip, port), timeout).close()
        return ""
    except ConnectionRefusedError:
        return "a device answers there but the port is closed: probably not the robot"
    except TimeoutError:
        return ("no answer: the Mac is on another network, or this Wi-Fi blocks traffic between devices "
                "(client isolation)")
    except OSError as e:
        return f"{e}: check that the Mac is on the robot's Wi-Fi and run this from the Terminal app"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ip").add_argument("--robot", default=CABLE_IP)
    sub.add_parser("check").add_argument("ip", type=lambda s: str(ipaddress.ip_address(s)))
    a = ap.parse_args(argv)
    if a.cmd == "check":
        problem = check(a.ip)
        print(f"{a.ip}:{SIGNALING_PORT} " + (f"NOT reachable. {problem}" if problem else
              f"open. Use it with: export UNITREE_CONNECTION_METHOD=LocalSTA UNITREE_ROBOT_IP={a.ip}"))
        return 1 if problem else 0
    try:
        info = ask_robot(a.robot)
    except Exception as e:
        print(f"cannot ask the robot at {a.robot}: {e}", file=sys.stderr)
        return 1
    print(f"robot reports: {info}")
    for name, ip in wifi_ips(info).items():
        print(f"{name}: {ip}   next: just robot-check {ip}")
    if not wifi_ips(info):
        print("no Wi-Fi address yet: join the network in the Unitree app first", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
