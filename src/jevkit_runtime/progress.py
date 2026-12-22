"""One live line on a terminal while a run works: how far, how fast, how long is left, and what it costs.

    with Progress("jgrep", unit="records", total=5000, err=err, show=args.stats is not False) as progress:
        progress.attach(client)
        out, err = progress.over(out), progress.over(err)     # printing clears the line first
        ...
        progress.advance()

    jgrep: 1,240/5,000 records (24%); 212/s; 18s left; $0.0134, about $0.054 in all

The line is drawn on `err` only when that is a terminal, so pipes, logs and tests never see it, and only
once a run has lasted DELAY seconds, so a quick or cached one shows nothing. It is erased on leaving the
block. A thread draws it, so it keeps moving while the event loop is busy or every request is waiting on a
slow provider. When the budget will not cover the run, the line says how far it will get.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import TextIO

from .client import Client

DELAY = 0.5  # seconds before the line first appears
TICK = 0.1  # seconds between redraws
WINDOW = 10.0  # seconds of history the rate is measured over
SETTLED = 2.0  # seconds of history before the time left and the projected cost are worth showing


def _terminal(stream) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _money(amount: float) -> str:
    return f"${amount:.2f}" if amount >= 1 else f"${amount:.4f}"


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(max(0, round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


class _Over:
    """A stream on the same terminal as the line: writing to it clears the line first."""

    def __init__(self, stream: TextIO, progress: Progress):
        self._stream, self._progress = stream, progress

    def write(self, text: str) -> int:
        with self._progress._lock:
            self._progress._erase()
            written = self._stream.write(text)
            if text:  # an unfinished line must not be drawn over; `print` writes its newline separately
                self._progress._midline = not text.endswith("\n")
                if not self._progress._midline:
                    self._stream.flush()
            return written

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name):
        return getattr(self._stream, name)


class Progress:
    """The live line of one run. Every method is safe to call whether or not the line is showing."""

    def __init__(
        self,
        tool: str,
        *,
        unit: str,
        total: int | None = None,
        err: TextIO,
        show: bool = True,
        clock=time.monotonic,
    ):
        self.tool, self.unit, self.total, self.done = tool, unit, total, 0
        self.showing = show and _terminal(err) and os.environ.get("TERM") != "dumb"
        self._err, self._clock = err, clock
        self._clients: list[tuple[Client, float, int, int]] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._drawn = 0  # characters of the line now on the terminal
        self._midline = False
        self._started = clock()
        self._history: deque[tuple[float, int, float]] = deque([(self._started, 0, 0.0)])

    # ---- what a tool calls ------------------------------------------------------------------------------

    def attach(self, client: Client) -> None:
        """Count this client's calls, retries and cost from now on. A run may have several."""
        meter = client.meter
        self._clients.append((client, meter.cost, meter.calls, meter.retries))

    def advance(self, n: int = 1) -> None:
        self.done += n

    def update(self, done: int, total: int | None = None) -> None:
        """Set how many are done, and the total when it has become known or has changed."""
        self.done = done
        if total is not None:
            self.total = total

    def over(self, stream: TextIO) -> TextIO:
        """`stream`, clearing the line before each write if it is a terminal; otherwise unchanged."""
        return _Over(stream, self) if self.showing and _terminal(stream) else stream

    def __enter__(self) -> Progress:
        return self.start()

    def start(self) -> Progress:
        """Begin timing and drawing, for a run that is not a `with` block; `close` ends it."""
        self._started = self._clock()
        self._history = deque([(self._started, self.done, 0.0)])
        if self.showing:
            self._thread = threading.Thread(target=self._run, name="jev-progress", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        with self._lock:
            self._erase()

    # ---- the line ---------------------------------------------------------------------------------------

    def parts(self) -> list[str]:
        """The line's parts, most important first."""
        now, done, total = self._clock(), self.done, self.total
        cost = sum(c.meter.cost - before for c, before, _, _ in self._clients)
        history = self._history  # what the last WINDOW seconds did, so a cached start does not skew the rest
        if done < history[-1][1]:  # a new stage started counting again
            history.clear()
        history.append((now, done, cost))
        while len(history) > 2 and now - history[1][0] >= WINDOW:
            history.popleft()
        span = now - history[0][0]
        lately = done - history[0][1]
        rate = lately / span if span > 0 else 0.0
        each = (cost - history[0][2]) / lately if lately else 0.0
        settled = now - self._started >= SETTLED and span >= SETTLED / 2

        if total:
            shown = [f"{done:,}/{total:,} {self.unit} ({min(done / total, 1):.0%})"]
        else:
            shown = [f"{done:,} {self.unit}"]
        if rate > 0:
            shown.append(f"{rate:,.0f}/s" if rate >= 10 else f"{rate:.1f}/s")
        left = max(total - done, 0) if total else 0
        if settled and left and rate > 0:
            shown.append(f"{_duration(left / rate)} left")

        calls = sum(c.meter.calls - before for c, _, before, _ in self._clients)
        retries = sum(c.meter.retries - before for c, _, _, before in self._clients)
        if calls:
            shown.append(self._spending(cost, each if settled else 0.0, done, left))
        if retries:
            shown.append(f"{retries:,} retries")
        return shown

    def _spending(self, cost: float, each: float, done: int, left: int) -> str:
        if not left or each <= 0:
            return _money(cost)
        budgets = {id(c.budget): c.budget for c, *_ in self._clients}.values()
        room = sum(b.limit - b.spent for b in budgets)
        if each * left > room:
            reach = min((done + max(room, 0) / each) / (done + left), 1)
            return f"{_money(cost)}, the budget ends near {reach:.0%}"
        return f"{_money(cost)}, about {_money(cost + each * left)} in all"

    def _run(self) -> None:
        if self._stop.wait(DELAY):
            return
        while not self._stop.is_set():
            try:
                self._draw()
            except (OSError, ValueError):  # the terminal has gone; the run has not
                return
            self._stop.wait(TICK)

    def _draw(self) -> None:
        with self._lock:
            if self._midline:
                return
            try:
                width = os.get_terminal_size(self._err.fileno()).columns or 80
            except (AttributeError, OSError, ValueError):
                width = 80
            shown = self.parts()
            line = f"{self.tool}: " + "; ".join(shown)
            while len(line) >= width and len(shown) > 1:  # a narrow terminal loses the last parts
                shown.pop()
                line = f"{self.tool}: " + "; ".join(shown)
            line = line[: width - 1]
            self._err.write("\r" + line + " " * (min(self._drawn, width - 1) - len(line)))
            self._err.flush()
            self._drawn = len(line)

    def _erase(self) -> None:
        if not self._drawn:
            return
        drawn, self._drawn = self._drawn, 0
        try:
            self._err.write("\r" + " " * drawn + "\r")
            self._err.flush()
        except (OSError, ValueError):
            pass
