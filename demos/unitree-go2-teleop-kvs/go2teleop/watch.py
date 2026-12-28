"""Window with the robot's live camera (`just watch`). It only looks: it never sends a command.

A frozen picture is dangerous while driving, so the window says so when frames stop arriving.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Optional, Tuple

STALE_S = 1.0


class Latest:
    """The newest frame and the frame rate. Older frames are dropped."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.count = 0
        self._lock = threading.Lock()
        self._frame: Any = None
        self._times: Deque[float] = deque(maxlen=60)

    def put(self, frame: Any) -> None:
        with self._lock:
            self._frame = frame
            self.count += 1
            self._times.append(self.clock())

    def get(self) -> Tuple[int, Any]:
        with self._lock:
            return self.count, self._frame

    def label(self) -> Tuple[str, bool]:
        """Text for the window, and whether the picture is live."""
        now = self.clock()
        with self._lock:
            if not self._times:
                return "WAITING FOR VIDEO", False
            age = now - self._times[-1]
            recent = sum(now - t <= 2.0 for t in self._times)
        return (f"NO VIDEO FOR {age:.0f} s", False) if age > STALE_S else (f"live {recent / 2:.0f} fps", True)


def _import_cv2() -> Any:
    """OpenCV and PyAV each bring an FFmpeg, and macOS prints a warning about camera classes that
    neither one uses here. Hide only what is printed during this import."""
    saved, null = os.dup(2), os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 2)
        import cv2
        return cv2
    except ImportError:
        raise SystemExit("watch needs OpenCV: run just install") from None
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        os.close(null)


def show(title: str, latest: Latest, note: Callable[[], str], seconds: Optional[float] = None) -> None:
    """Runs the window on the main thread until q, Esc, or the window closes."""
    cv2 = _import_cv2()
    import numpy as np
    cv2.namedWindow(title, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
    cv2.resizeWindow(title, 960, 540)
    picture, seen, end = np.zeros((540, 960, 3), np.uint8), 0, seconds and time.monotonic() + seconds
    while end is None or time.monotonic() < end:
        n, frame = latest.get()
        if n != seen:
            seen, picture = n, frame.to_ndarray(format="bgr24")
        text, live = latest.label()
        view = picture.copy()
        size = view.shape[1] / 1280
        cv2.putText(view, f"{text}  {note()}", (int(20 * size), int(40 * size)), cv2.FONT_HERSHEY_SIMPLEX,
                    size, (255, 255, 255) if live else (0, 0, 255), max(1, round(2 * size)), cv2.LINE_AA)
        cv2.imshow(title, view)
        if cv2.waitKey(15) & 0xFF in (ord("q"), 27) or cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
            break
    cv2.destroyAllWindows()
