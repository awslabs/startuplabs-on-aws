"""Step log: every hop of docs/diagrams/seq-kvs-teleop.puml as one numbered terminal line.

  14:03:01.123 bridge [ 6] bridge -> KVS          signaling open as master (212 ms)

The number and the route are those of the sequence diagram (a test keeps both in sync), so
the two terminals can be read against it. Lines with [ -] are not a step of the diagram.

What is never logged: credentials, presigned URLs, SDP bodies, TURN passwords. Messages say
what happened, how many and how long; redact() is the backstop for text from libraries.
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
import re
import sys
import time
from collections import deque
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

PHASES = {1: "1. Bridge boot", 2: "2. Operator joins", 3: "3. Drive", 4: "4. Quit"}
NAMES = {"op": "operator", "drive": "drive", "sts": "STS", "kvs": "KVS", "cp": "IoT creds", "bridge": "bridge",
         "go2": "Go2"}
# step -> (phase, from, to)
STEPS: Dict[int, Tuple[int, str, str]] = {
    1: (1, "bridge", "go2"), 2: (1, "bridge", "cp"), 3: (1, "cp", "bridge"), 4: (1, "bridge", "kvs"),
    5: (1, "kvs", "bridge"), 6: (1, "bridge", "kvs"),
    7: (2, "op", "drive"), 8: (2, "drive", "sts"), 9: (2, "sts", "drive"), 10: (2, "drive", "kvs"),
    11: (2, "drive", "kvs"), 12: (2, "drive", "drive"), 13: (2, "drive", "kvs"), 14: (2, "kvs", "bridge"),
    15: (2, "bridge", "bridge"), 16: (2, "bridge", "kvs"), 17: (2, "kvs", "drive"), 18: (2, "drive", "bridge"),
    19: (2, "bridge", "drive"),
    20: (3, "op", "drive"), 21: (3, "drive", "bridge"), 22: (3, "bridge", "bridge"), 23: (3, "bridge", "go2"),
    24: (3, "drive", "bridge"), 25: (3, "bridge", "go2"), 26: (3, "bridge", "go2"), 27: (3, "bridge", "bridge"),
    28: (3, "bridge", "go2"),
    29: (4, "op", "drive"), 30: (4, "drive", "bridge"), 31: (4, "bridge", "go2"), 32: (4, "drive", "drive"),
}
_log = logging.getLogger("go2teleop.steps")
_SECRET = re.compile(r"(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s'\"]+", re.I)


def step(n: int, msg: str, *args, level: int = logging.INFO) -> None:
    """Log one step of the sequence diagram."""
    _log.log(level, msg, *args, extra={"step": n})


def ms(since: float) -> str:
    """Time elapsed since a time.monotonic() value, for the end of a line."""
    d = time.monotonic() - since
    return f"{d * 1000:.0f} ms" if d < 1 else f"{d:.1f} s"


def redact(text: str) -> str:
    return _SECRET.sub(r"\1***", text)


class StepFormatter(logging.Formatter):
    def __init__(self, side: str, date: bool = False) -> None:
        super().__init__()
        self.side = side
        self.date = date
        self._phase: Optional[int] = None

    def format(self, r: logging.LogRecord) -> str:
        t = time.strftime("%Y-%m-%d %H:%M:%S" if self.date else "%H:%M:%S", time.localtime(r.created))
        head = f"{t}.{int(r.msecs):03d} {self.side:<6}"
        text = r.getMessage()
        if r.exc_info:
            text += "\n" + self.formatException(r.exc_info)
        text = redact(text)
        flag = f"{r.levelname}: " if r.levelno >= logging.WARNING else ""
        n = getattr(r, "step", None)
        if n is None:
            return f"{head} [ -] {r.name.rpartition('.')[2]:<21} {flag}{text}"
        phase, src, dst = STEPS[n]
        route = NAMES[src] if src == dst else f"{NAMES[src]} {'<->' if n == 18 else '->'} {NAMES[dst]}"
        line = f"{head} [{n:>2}] {route:<21} {flag}{text}"
        if phase != self._phase and r.levelno > logging.DEBUG:      # -v repeats step 19 while driving
            self._phase = phase
            line = f"{head} ---- {PHASES[phase]} ----\n{line}"
        return line


def _levels(verbose: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO if verbose else logging.WARNING)      # libraries; never DEBUG, it prints signed URLs
    logging.getLogger("go2teleop").setLevel(logging.DEBUG if verbose else logging.INFO)


def _file(home: Path, side: str) -> logging.Handler:
    h = logging.handlers.RotatingFileHandler(home / f"{side}.log", maxBytes=5_000_000, backupCount=2)
    h.setFormatter(StepFormatter(side, date=True))
    return h


def setup_bridge(home: Path, verbose: bool = False) -> Callable[[], None]:
    """Terminal and bridge.log. Returns the function that flushes and stops the log.

    Records go through an unbounded queue to a writer thread: a terminal that stops reading
    (Ctrl-S, a text selection) must never hold up the thread that sends StopMove."""
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(StepFormatter("bridge"))
    q: "queue.SimpleQueue" = queue.SimpleQueue()
    listener = logging.handlers.QueueListener(q, _file(home, "bridge"), console)
    root = logging.getLogger()
    root.handlers[:] = [logging.handlers.QueueHandler(q)]
    _levels(verbose)
    listener.start()
    return listener.stop


class Screen(logging.Handler):
    """drive's terminal log: plain lines before and after curses, a pane (`recent`) during it.

    Lines logged while curses owns the terminal are printed when it gives the terminal back,
    so the scrollback ends up with the whole session in order."""

    def __init__(self) -> None:
        super().__init__()
        self.recent: Deque[str] = deque(maxlen=200)
        self._held: Optional[Deque[str]] = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            lines: List[str] = self.format(record).split("\n")
            self.recent.extend(lines)
            if self._held is None:
                print("\n".join(lines), file=sys.stderr, flush=True)
            else:
                self._held.extend(lines)
        except Exception:
            self.handleError(record)

    def pause(self) -> None:
        with self.lock:
            self._held = deque(maxlen=20_000)

    def resume(self) -> None:
        with self.lock:
            held, self._held = self._held, None
            if held:
                print("\n".join(held), file=sys.stderr, flush=True)


def setup_drive(home: Path, verbose: bool = False, side: str = "drive") -> Screen:
    """Terminal (through Screen) and <side>.log."""
    screen = Screen()
    screen.setFormatter(StepFormatter(side))
    logging.getLogger().handlers[:] = [_file(home, side), screen]
    _levels(verbose)
    return screen
