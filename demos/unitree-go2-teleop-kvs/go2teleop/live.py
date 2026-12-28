"""The robot's camera as a live WebRTC video track, one per viewer.

Only the newest frame is kept: a slow viewer or network skips frames instead of falling behind.
Copying and encoding run on worker threads, never on the bridge's control thread.
"""

from __future__ import annotations

import asyncio
import time
from fractions import Fraction
from typing import Any

import av
from aiortc.mediastreams import MediaStreamError, MediaStreamTrack

from .camera import Camera

CLOCK = 90_000


def _copy(frame: Any) -> Any:
    """The original is shared with the recorder, and the encoder writes to the frame that it gets."""
    return av.VideoFrame.from_ndarray(frame.to_ndarray(format="yuv420p"), format="yuv420p")


class LiveTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self, camera: Camera) -> None:
        super().__init__()
        self._loop = asyncio.get_running_loop()
        self._new = asyncio.Event()
        self._frame: Any = None
        self._t0, self._pts = time.monotonic(), -1
        self._off = camera.watch(self._on_frame)

    def _on_frame(self, frame: Any) -> None:            # the robot connection's thread
        self._frame = frame
        try:
            self._loop.call_soon_threadsafe(self._new.set)
        except RuntimeError:                            # the bridge is shutting down
            pass

    async def recv(self) -> Any:
        await self._new.wait()
        if self.readyState != "live":
            raise MediaStreamError
        self._new.clear()
        frame = await self._loop.run_in_executor(None, _copy, self._frame)
        self._pts = max(self._pts + 1, round((time.monotonic() - self._t0) * CLOCK))
        frame.pts, frame.time_base = self._pts, Fraction(1, CLOCK)
        return frame

    def stop(self) -> None:
        if self.readyState == "live":
            super().stop()
            self._off()
            self._new.set()
