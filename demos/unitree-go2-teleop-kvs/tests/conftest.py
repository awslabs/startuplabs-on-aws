"""A throwaway Mosquitto on 127.0.0.1 whose ACL mirrors the IoT and IAM policies in infra/."""
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

THING = "go2-test"
USERS = {"robot": THING, "operator": "operator", "intruder": "intruder"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def broker(tmp_path_factory):
    mosq = shutil.which("mosquitto") or "/opt/homebrew/sbin/mosquitto"
    mpw = shutil.which("mosquitto_passwd") or "/opt/homebrew/bin/mosquitto_passwd"
    if not (os.path.exists(mosq) and os.path.exists(mpw)):
        pytest.skip("mosquitto not installed")
    d = tmp_path_factory.mktemp("broker")
    port = free_port()
    pwfile, acl = d / "passwd", d / "acl"
    secrets = {}
    for i, user in enumerate(USERS.values()):
        secrets[user] = os.urandom(12).hex()
        args = [mpw, "-b"] + (["-c"] if i == 0 else []) + [str(pwfile), user, secrets[user]]
        subprocess.run(args, check=True, capture_output=True)
        f = d / f"{user}.pw"
        f.write_text(secrets[user])
        f.chmod(0o600)
    acl.write_text(
        f"user {THING}\n"
        f"topic read go2/{THING}/cmd/#\n"
        f"topic write go2/{THING}/status\n\n"
        "user operator\n"
        f"topic write go2/{THING}/cmd/#\n"
        f"topic read go2/{THING}/status\n\n"
        "user intruder\n"
        "topic read nothing/#\n"
    )
    conf = d / "mosquitto.conf"
    conf.write_text(
        f"listener {port} 127.0.0.1\n"
        "allow_anonymous false\n"
        f"password_file {pwfile}\n"
        f"acl_file {acl}\n"
        "persistence false\n"
    )
    proc = subprocess.Popen([mosq, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    else:
        proc.kill()
        raise RuntimeError("mosquitto did not start")
    yield {"host": "127.0.0.1", "port": port, "dir": d, "secret": secrets,
           "pwfile": {u: str(d / f"{u}.pw") for u in secrets}}
    proc.terminate()
    proc.wait(5)
