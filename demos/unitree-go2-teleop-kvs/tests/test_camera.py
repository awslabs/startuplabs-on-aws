"""Photos and videos: real files, checked by decoding them; a stuck camera never holds up driving."""
import threading
import time

import av
import pytest

from go2teleop import protocol as p
from go2teleop.backends import open_fake
from go2teleop.bridge import Bridge
from go2teleop.camera import Camera, FakeSource

THING = "go2-test"


def wait_for(cond, s=5.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def cam(tmp_path):
    made = []

    def make(source=None, **kw):
        c = Camera(source or FakeSource(), tmp_path / "captures", **kw)
        made.append(c)
        return c
    yield make
    for c in made:
        c.close()


def decode(path):
    with av.open(str(path)) as f:
        frames = [(float(x.time), x.width, x.height) for x in f.decode(video=0)]
    return frames


@pytest.mark.parametrize("answers", [True, False], ids=["robot snapshot", "falls back to a video frame"])
def test_photo_is_a_readable_jpeg(cam, answers):
    src = FakeSource(answers_snapshot=answers)
    c = cam(src)
    c.photo()
    assert wait_for(lambda: c.last_file)
    f = c.folder / c.last_file
    assert f.read_bytes()[:2] == b"\xff\xd8" and f.name.endswith("_photo_fake.jpg")
    assert decode(f)[0][1:] == (640, 360)
    assert wait_for(lambda: not src._on.is_set()), "the robot's video must be off again"
    assert (c.folder.stat().st_mode & 0o777) == 0o700


def test_video_has_the_real_duration_and_photo_works_meanwhile(cam):
    src = FakeSource()
    c = cam(src)
    c.start_video()
    c.start_video()                                    # a repeated request does not start a second file
    time.sleep(1.0)
    assert c.status()["recording_s"] is not None
    c.photo()
    assert wait_for(lambda: c.last_file and c.last_file.endswith(".jpg"))
    assert src._on.is_set(), "taking a photo must not stop the recording"
    time.sleep(1.0)
    c.stop_video()
    assert c.status()["recording_s"] is None
    assert wait_for(lambda: c.last_file.endswith(".mp4"))
    assert len(list(c.folder.glob("*.mp4"))) == 1
    frames = decode(c.folder / c.last_file)
    assert len(frames) >= 20 and 1.7 < frames[-1][0] < 2.6, (len(frames), frames[-1])
    assert not src._on.is_set()


def test_close_finishes_the_file_being_recorded(cam):
    c = cam()
    c.start_video()
    time.sleep(0.6)
    c.close()
    assert decode(next(c.folder.glob("*.mp4")))


def test_video_stops_by_itself_at_the_limit(cam):
    c = cam(max_video_s=0.5)
    c.start_video()
    assert wait_for(lambda: c.last_file) and c.status()["recording_s"] is None


def test_no_video_from_the_robot_is_reported(cam):
    class Dark(FakeSource):
        def switch(self, on):
            pass
    c = cam(Dark(), first_frame_s=0.3)
    c.photo()
    assert wait_for(lambda: c.error and "no video from the robot" in c.error)
    c.error = None
    c.start_video()
    assert wait_for(lambda: c.error and c.error.startswith("video failed"))
    assert c.status()["recording_s"] is None and not c.folder.exists()


def test_a_stuck_camera_does_not_delay_driving(cam):
    gate = threading.Event()

    class Stuck(FakeSource):
        def snapshot(self):
            gate.wait(10)
            return -1, None
    backend = open_fake()
    b = Bridge(backend, THING, camera=cam(Stuck()))
    topic = p.cmd_topic(THING, "a")
    b.start()
    try:
        b.handle(topic, p.encode_action(1, "photo"))
        b.handle(topic, p.encode_action(2, "photo"))
        t0 = time.monotonic()
        for i in range(10):
            b.handle(topic, p.encode_move(3 + i, 0.2, 0, 0))
            time.sleep(0.05)
        last = time.monotonic()
        assert wait_for(lambda: any(c[1] == "StopMove" for c in backend._c.snapshot()), 1)
        moves = [c[0] for c in backend._c.snapshot() if c[1] == "Move"]
        assert moves[0] - t0 < 0.15 and max(y - x for x, y in zip(moves, moves[1:])) < 0.15
        assert time.monotonic() - last < 0.5 and not gate.is_set()
    finally:
        gate.set()
        b.stop()


def test_losing_the_operator_ends_the_recording(cam):
    c = cam()
    b = Bridge(open_fake(), THING, camera=c)
    b.handle(p.cmd_topic(THING, "a"), p.encode_action(1, "video_start"))
    b.tick()
    assert b.status()["recording_s"] is not None
    b.session_lost("a")
    assert b.status()["recording_s"] is None


def test_without_a_camera_the_request_is_refused_and_nothing_moves():
    b = Bridge(open_fake(), THING)
    assert b.handle(p.cmd_topic(THING, "a"), p.encode_action(1, "photo"))
    b.tick()
    assert b.backend._c.snapshot() == [] and "recording_s" not in b.status()
