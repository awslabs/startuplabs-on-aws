"""Live video through the real KvsMaster and KvsViewer. Only KVS itself is replaced, by a local relay."""
import asyncio
import json
import threading
import time
import urllib.parse

import av
import pytest

from go2teleop import kvs
from go2teleop import protocol as p
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge
from go2teleop.camera import Camera
from go2teleop.watch import Latest


def wait(cond, s=8.0):
    end = time.monotonic() + s
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    return cond()


class Source:
    """A 720p camera at 15 fps that turns from black to white on demand."""

    tag = "_test"

    def __init__(self):
        self.on = threading.Event()
        self.luma, self.cb = 16, None

    def listen(self, cb):
        self.cb = cb

    def switch(self, on):
        if on:
            self.on.set()
            threading.Thread(target=self._run, daemon=True).start()
        else:
            self.on.clear()

    def snapshot(self):
        return -1, None

    def _run(self):
        while self.on.is_set():
            f = av.VideoFrame(1280, 720, "yuv420p")
            for i, plane in enumerate(f.planes):
                plane.update(bytes([self.luma if i == 0 else 128]) * plane.buffer_size)
            self.cb(f)
            time.sleep(1 / 15)


@pytest.fixture
def signaling(monkeypatch):
    """What KVS does with signaling messages: viewer to master, master to the named viewer."""
    from websockets.asyncio.server import serve
    peers, ready, port = {}, threading.Event(), []

    async def handler(ws):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(ws.request.path).query))
        me = q.get("X-Amz-ClientId", "MASTER")
        peers[me] = ws
        async for raw in ws:
            m = json.loads(raw)
            to = peers[m.get("recipientClientId", "MASTER")]
            await to.send(json.dumps({"messageType": m["action"], "messagePayload": m["messagePayload"],
                                      "senderClientId": me}))
    loop = asyncio.new_event_loop()

    async def main():
        async with serve(handler, "127.0.0.1", 0) as s:
            port.append(s.sockets[0].getsockname()[1])
            ready.set()
            await asyncio.Future()
    threading.Thread(target=lambda: loop.run_until_complete(main()), daemon=True).start()
    assert ready.wait(5)
    monkeypatch.setattr(kvs, "resolve", lambda arn, region, c, role: kvs.Channel(arn, region, "wss://x", ""))
    monkeypatch.setattr(kvs, "ice_servers", lambda *a: [])
    monkeypatch.setattr(kvs, "presign_wss", lambda e, r, c, params:
                        f"ws://127.0.0.1:{port[0]}/?{urllib.parse.urlencode(params)}")


class NoCreds:
    def get(self):
        return None


def start(camera):
    backend = open_fake()
    b = Bridge(backend, "go2-test", camera=camera)
    b.start()
    m = kvs.KvsMaster(b, "arn", "sa-east-1", NoCreds(), b.status)
    assert m.connected.wait(5)
    return b, m, backend._c


def viewer(name, latest, status=None):
    return kvs.KvsViewer("arn", "sa-east-1", NoCreds(), name, lambda t, body: status is not None and
                         status.update(json.loads(body)), on_frame=latest.put)


def test_video_arrives_quickly_and_never_disturbs_driving(signaling, tmp_path):
    src = Source()
    cam = Camera(src, tmp_path)
    b, m, fake = start(cam)
    assert not src.on.is_set(), "no video leaves the robot before somebody watches"
    latest, second, status = Latest(), Latest(), {}
    v = viewer("go2-watch-a", latest, status)
    w = None
    try:
        assert v.wait(10) and wait(lambda: latest.count > 5), v.last_error
        assert (latest.get()[1].width, latest.get()[1].height) == (1280, 720)

        def white():
            return latest.get()[1].to_ndarray(format="gray").mean() > 128
        assert not white()
        t0, src.luma = time.monotonic(), 235
        assert wait(white, 3)
        assert time.monotonic() - t0 < 0.5, "camera to viewer"

        # drive over MQTT (another session) with two viewers and a recording at the same time
        w = viewer("go2-watch-b", second)
        assert w.wait(10) and wait(lambda: second.count > 5)
        cam.start_video()
        topic, seq = p.cmd_topic("go2-test", "go2-op-mqtt"), 0
        n0, t0 = latest.count, time.monotonic()
        while time.monotonic() - t0 < 2:
            seq += 1
            assert b.handle(topic, p.encode_move(seq, 0.2, 0, 0)), "a viewer must not hold the controls"
            time.sleep(0.05)
        last = time.monotonic()
        assert wait(lambda: any(c[1] == "StopMove" for c in fake.snapshot()), 2)
        stop = next(c[0] for c in fake.snapshot() if c[1] == "StopMove")
        assert stop - last < 0.45, "watchdog late while streaming"
        moves = [c[0] for c in fake.snapshot() if c[1] == "Move"]
        gap = max(y - x for x, y in zip(moves, moves[1:]))
        assert gap < 0.15, f"Move gap {gap:.3f} s while streaming"
        assert latest.count - n0 > 20, "at least 10 fps"
        cam.stop_video()
        assert wait(lambda: status.get("owner") == "go2-op-mqtt" or status.get("owner") is None)
        w.stop()
        time.sleep(0.3)
        assert src.on.is_set(), "one viewer left"
        v.stop()
        assert wait(lambda: not src.on.is_set()), "the robot's video goes off with the last viewer"
        assert wait(lambda: cam.last_file), "the recording was saved"
    finally:
        for x in (v, w):
            if x:
                x.stop()
        m.stop(); b.stop(); cam.close()


def test_robot_without_a_camera_still_sends_status(signaling):
    b, m, _ = start(None)
    status = {}
    v = viewer("go2-watch-a", Latest(), status)
    try:
        assert v.wait(10) and wait(lambda: status.get("state") == "online")
    finally:
        v.stop(); m.stop(); b.stop()


def test_a_frozen_picture_is_announced():
    t = [10.0]
    x = Latest(clock=lambda: t[0])
    assert x.label() == ("WAITING FOR VIDEO", False)
    for _ in range(30):
        x.put(object()); t[0] += 1 / 15
    assert x.label() == ("live 15 fps", True)
    t[0] += 3
    assert x.label() == ("NO VIDEO FOR 3 s", False)
