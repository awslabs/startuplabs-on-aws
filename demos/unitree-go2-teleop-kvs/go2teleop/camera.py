"""Photos and video from the robot's front camera, saved on the machine that runs the bridge.

  photo   videohub GetImageSample (one JPEG from the robot); if the robot does not answer,
          one frame of the live video track
  video   the live video track, re-encoded to H.264 in an .mp4 that stays playable if the
          process dies halfway (fragmented mp4)
  live    watch(): every frame of the track, for the viewers of live.py. Nothing is saved

Nothing here may hold up driving. The bridge's control thread only posts requests, and the
frame callback, which runs on the thread that also sends Move, only drops frames in a queue.
RPC, encoding and disk writes happen on this module's own threads.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple

import av

log = logging.getLogger(__name__)
FIRST_FRAME_S = 8.0       # how long the robot may take to start its video
MAX_VIDEO_S = 600.0       # a forgotten recording stops by itself
MS = Fraction(1, 1000)


class WebRtcSource:
    """The Go2's camera over the bridge's own WebRTC connection."""

    tag = ""

    def __init__(self, conn: Any, client: Any) -> None:
        self._conn = conn
        self._client = client

    def snapshot(self) -> Tuple[int, Optional[bytes]]:
        return self._client.GetImageSample()

    def listen(self, callback: Callable[[Any], None]) -> None:
        self._conn.add_frame_listener("video", callback)

    def switch(self, on: bool) -> None:
        self._conn.set_media_channel("video", on)


class FakeSource:
    """Moving colour bars for the fake backend. Files are tagged _fake."""

    tag = "_fake"

    def __init__(self, fps: int = 15, answers_snapshot: bool = False) -> None:
        self.fps = fps
        self.answers_snapshot = answers_snapshot
        self._cb: Optional[Callable[[Any], None]] = None
        self._on = threading.Event()

    def _frame(self, n: int) -> Any:
        w, h = 640, 360
        f = av.VideoFrame(w, h, "yuv420p")
        for i, plane in enumerate(f.planes):
            row = bytes(((x // 16 + n) * (13 + 40 * i)) % 256 for x in range(plane.line_size))
            plane.update(row * plane.height)
        return f

    def snapshot(self) -> Tuple[int, Optional[bytes]]:
        return (0, to_jpeg(self._frame(0))) if self.answers_snapshot else (-1, None)

    def listen(self, callback: Callable[[Any], None]) -> None:
        self._cb = callback

    def switch(self, on: bool) -> None:
        if not on:
            self._on.clear()
        elif not self._on.is_set():
            self._on.set()
            threading.Thread(target=self._run, name="go2-fake-camera", daemon=True).start()

    def _run(self) -> None:
        n = 0
        while self._on.is_set():
            if self._cb:
                self._cb(self._frame(n))
            n += 1
            time.sleep(1 / self.fps)


def to_jpeg(frame: Any) -> bytes:
    c = av.CodecContext.create("mjpeg", "w")
    c.width, c.height, c.pix_fmt, c.time_base = frame.width, frame.height, "yuvj420p", Fraction(1, 25)
    c.options = {"qmin": "2", "qmax": "3"}
    f = frame.reformat(format="yuvj420p")
    f.pts, f.time_base = 0, c.time_base
    return b"".join(bytes(p) for p in [*c.encode(f), *c.encode(None)])


class _Recording:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.frames: "queue.Queue[Tuple[float, Any]]" = queue.Queue(maxsize=90)
        self.stop = threading.Event()
        self.dropped = 0
        self.since = time.monotonic()
        self.thread: Optional[threading.Thread] = None


class Camera:
    """photo(), start_video() and stop_video() return at once; results go to the log and status()."""

    def __init__(self, source: Any, folder: Path, max_video_s: float = MAX_VIDEO_S,
                 first_frame_s: float = FIRST_FRAME_S) -> None:
        self.source = source
        self.folder = Path(folder).absolute()
        self.max_video_s = max_video_s
        self.first_frame_s = first_frame_s
        self.last_file: Optional[str] = None
        self.error: Optional[str] = None
        self._lock = threading.Lock()
        self._users: Set[object] = set()          # who needs the video track right now
        self._rec: Optional[_Recording] = None
        self._recs: Set[_Recording] = set()       # still writing, the stopped ones included
        self._waiter: Optional["queue.Queue[Any]"] = None
        self._live: Dict[object, Callable[[Any], None]] = {}
        self._photos: "queue.Queue[bool]" = queue.Queue(maxsize=1)
        source.listen(self._on_frame)
        self._worker = threading.Thread(target=self._photo_loop, name="go2-camera", daemon=True)
        self._worker.start()

    # -- requests, from the bridge's control thread -----------------------------------------
    def photo(self) -> None:
        try:
            self._photos.put_nowait(True)
        except queue.Full:
            log.info("photo ignored, the previous one is not finished")

    def start_video(self) -> None:
        with self._lock:
            if self._rec is not None:
                return
            rec = self._rec = _Recording(self._path("video", "mp4"))
            self._recs.add(rec)
            rec.thread = threading.Thread(target=self._record, args=(rec,), name="go2-video", daemon=True)
        rec.thread.start()

    def stop_video(self) -> None:
        with self._lock:
            rec, self._rec = self._rec, None
        if rec is not None:
            rec.stop.set()

    def watch(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """Calls back with every frame, from the connection's thread, until the returned function is called.
        The robot sends video only while somebody uses it."""
        who = object()
        self._live[who] = callback

        def off() -> None:
            if self._live.pop(who, None) is not None:
                self._use_video(who, False)
        try:
            self._use_video(who, True)
        except Exception:
            self._live.pop(who, None)
            self._users.discard(who)
            raise
        return off

    def status(self) -> dict:
        rec = self._rec
        return {"recording_s": None if rec is None else round(time.monotonic() - rec.since), "last_file": self.last_file,
                "camera_error": self.error}

    def close(self) -> None:
        """Finish the file being recorded, then stop."""
        self.stop_video()
        for rec in list(self._recs):
            rec.thread.join(timeout=10)
        try:
            self._photos.put(False, timeout=1)
        except queue.Full:
            pass
        self._worker.join(timeout=5)

    # -- frames, from the connection's thread: never block here -----------------------------
    def _on_frame(self, frame: Any) -> None:
        waiter, rec = self._waiter, self._rec
        for callback in list(self._live.values()):
            callback(frame)
        if waiter is not None:
            try:
                waiter.put_nowait(frame)
            except queue.Full:
                pass
        if rec is not None:
            try:
                rec.frames.put_nowait((time.monotonic(), frame))
            except queue.Full:
                rec.dropped += 1

    def _use_video(self, who: object, on: bool) -> None:
        with self._lock:
            before = bool(self._users)
            (self._users.add if on else self._users.discard)(who)
            if bool(self._users) != before:
                self.source.switch(on)

    # -- work, on this module's threads -----------------------------------------------------
    def _path(self, kind: str, ext: str) -> Path:
        now = time.time()
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
        return self.folder / f"{stamp}_{kind}{self.source.tag}.{ext}"

    def _saved(self, path: Path, detail: str) -> None:
        self.last_file, self.error = path.name, None
        log.info("saved %s (%.1f MB, %s)", path, path.stat().st_size / 1e6, detail)

    def _failed(self, what: str, why: object) -> None:
        self.error = f"{what} failed: {why}"
        log.error(self.error)

    def _photo_loop(self) -> None:
        while self._photos.get():
            try:
                self._take_photo()
            except Exception as e:
                self._failed("photo", f"{type(e).__name__}: {e}")

    def _take_photo(self) -> None:
        t0 = time.monotonic()
        path = self._path("photo", "jpg")
        try:
            code, jpeg = self.source.snapshot()
        except Exception as e:
            code, jpeg = type(e).__name__, None
        how = "robot snapshot"
        if not jpeg or not jpeg.startswith(b"\xff\xd8"):
            log.info("no snapshot from the robot (code %s), using a frame of the video", code)
            jpeg, how = to_jpeg(self._one_frame()), "video frame"
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(jpeg)
        self._saved(path, f"{how}, {time.monotonic() - t0:.1f} s")

    def _one_frame(self) -> Any:
        self._waiter = waiter = queue.Queue(maxsize=1)
        self._use_video(waiter, True)
        try:
            return waiter.get(timeout=self.first_frame_s)
        except queue.Empty:
            raise TimeoutError(f"no video from the robot in {self.first_frame_s:.0f} s") from None
        finally:
            self._waiter = None
            self._use_video(waiter, False)

    def _record(self, rec: _Recording) -> None:
        out = stream = enc = None
        n, first, last_ms = 0, 0.0, -1
        try:
            self._use_video(rec, True)
            log.info("recording to %s", rec.path)
            while True:
                try:
                    at, frame = rec.frames.get(timeout=0.2)
                except queue.Empty:
                    if rec.stop.is_set():
                        break
                    if n == 0 and time.monotonic() - rec.since > self.first_frame_s:
                        raise TimeoutError(f"no video from the robot in {self.first_frame_s:.0f} s") from None
                    continue
                if out is None:
                    self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    out = av.open(str(rec.path), "w", format="mp4",
                                  options={"movflags": "frag_keyframe+empty_moov+default_base_moof"})
                    stream = out.add_stream("libx264", rate=30, options={"preset": "veryfast", "crf": "23", "g": "30"})
                    enc = stream.codec_context
                    enc.width, enc.height, enc.pix_fmt = frame.width & ~1, frame.height & ~1, "yuv420p"
                    enc.time_base = MS
                    first = at
                ms = max(last_ms + 1, round((at - first) * 1000))
                f = frame.reformat(width=enc.width, height=enc.height, format="yuv420p")
                f.pts, f.time_base = ms, MS
                f.pict_type = 0                  # let the encoder choose, not the source stream
                out.mux(stream.encode(f))
                n, last_ms = n + 1, ms
                if ms > self.max_video_s * 1000:
                    log.warning("recording reached %.0f s, stopping it", self.max_video_s)
                    break
        except Exception as e:
            self._failed("video", f"{type(e).__name__}: {e}")
        finally:
            with self._lock:
                if self._rec is rec:
                    self._rec = None
            try:
                self._use_video(rec, False)
            except Exception as e:
                log.warning("could not switch the robot's video off: %s", e)
            if out is not None:
                try:
                    out.mux(stream.encode(None))
                    out.close()
                    self._saved(rec.path, f"{last_ms / 1000:.1f} s, {n} frames"
                                          + (f", {rec.dropped} dropped" if rec.dropped else ""))
                except Exception as e:
                    self._failed("video", f"{type(e).__name__}: {e}")
            elif rec.stop.is_set() and self.error is None:
                log.info("recording stopped before the first frame, nothing saved")
            self._recs.discard(rec)
