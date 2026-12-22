import io
import threading
import time

from jevkit_runtime import Backend, Budget, Client, Progress
from jevkit_runtime import progress as module


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def client(limit=None):
    backend = Backend("typesafe", "https://example.test", "jev", "key")
    return Client(backend, budget=Budget(limit) if limit is not None else None)


def screen(text):
    """What a terminal shows after `text`: a carriage return goes back to the start and overwrites."""
    lines = [[]]
    column = 0
    for char in text:
        if char == "\n":
            lines.append([])
            column = 0
        elif char == "\r":
            column = 0
        else:
            lines[-1][column : column + 1] = [char]
            column += 1
    return ["".join(line).rstrip() for line in lines]


def started(total=None, clients=()):
    clock, err = Clock(), Terminal()
    progress = Progress("jgrep", unit="records", total=total, err=err, clock=clock)
    for c in clients:
        progress.attach(c)
    return progress, clock, err


def spend(c, cost, calls=1):
    c.meter.calls += calls
    c.meter.cost += cost
    c.budget.spent += cost


def test_line_says_how_far_how_fast_how_long_and_what_it_will_cost():
    c = client()
    progress, clock, _ = started(1000, [c])
    clock.now, progress.done = 5.0, 250
    spend(c, 0.01, 250)
    c.meter.retries = 3
    assert progress.parts() == [
        "250/1,000 records (25%)",
        "50/s",
        "15s left",
        "$0.0100, about $0.0400 in all",
        "3 retries",
    ]


def test_a_budget_that_will_not_cover_the_run_says_where_it_ends():
    c = client(0.02)
    progress, clock, _ = started(1000, [c])
    clock.now, progress.done = 5.0, 250
    spend(c, 0.01, 250)
    assert progress.parts()[-1] == "$0.0100, the budget ends near 50%"


def test_a_cached_start_does_not_skew_the_projection():
    c = client()
    progress, clock, _ = started(2000, [c])
    clock.now, progress.done = 1.0, 1000  # all from the cache
    progress.parts()
    clock.now = 2.0
    progress.parts()
    clock.now, progress.done = 11.5, 1100
    spend(c, 0.1, 100)
    assert progress.parts()[-1] == "$0.1000, about $1.00 in all"


def test_without_a_total_there_is_no_percentage_or_time_left():
    progress, clock, _ = started()
    clock.now, progress.done = 5.0, 40
    assert progress.parts() == ["40 records", "8.0/s"]


def test_estimates_wait_until_there_is_something_to_go_on():
    c = client()
    progress, clock, _ = started(1000, [c])
    clock.now, progress.done = 0.5, 10
    spend(c, 0.001)
    assert progress.parts() == ["10/1,000 records (1%)", "20/s", "$0.0010"]


def test_only_what_a_client_does_after_it_is_attached_counts():
    c = client()
    spend(c, 5.0)
    progress, clock, _ = started(10, [c])
    assert progress.parts() == ["0/10 records (0%)"]


def test_nothing_is_drawn_off_a_terminal_or_when_not_shown(monkeypatch):
    monkeypatch.setattr(module, "DELAY", 0)
    for err, show in ((io.StringIO(), True), (Terminal(), False)):
        with Progress("jgrep", unit="records", err=err, show=show) as progress:
            assert progress.over(err) is err
            time.sleep(0.05)
        assert err.getvalue() == ""


def test_a_run_shorter_than_the_delay_shows_nothing():
    err = Terminal()
    with Progress("jgrep", unit="records", err=err) as progress:
        progress.advance()
    assert err.getvalue() == ""


def test_the_line_clears_before_output_and_at_the_end():
    progress, _, terminal = started(10)
    out = progress.over(terminal)
    progress._draw()
    assert screen(terminal.getvalue()) == ["jgrep: 0/10 records (0%)"]
    print("a match", file=out)
    assert screen(terminal.getvalue()) == ["a match", ""]
    progress._draw()
    progress.close()
    assert screen(terminal.getvalue()) == ["a match", ""]


def test_an_unfinished_line_of_output_is_not_drawn_over():
    progress, _, terminal = started(10)
    out = progress.over(terminal)
    out.write("half")
    progress._draw()
    assert screen(terminal.getvalue()) == ["half"]
    out.write(" a line\n")
    progress._draw()
    assert screen(terminal.getvalue()) == ["half a line", "jgrep: 0/10 records (0%)"]


def test_a_shorter_line_covers_a_longer_one():
    progress, _, terminal = started(10)
    progress._draw()
    progress.update(5, 5)
    progress.unit = "r"
    progress._draw()
    assert screen(terminal.getvalue()) == ["jgrep: 5/5 r (100%)"]


def test_a_narrow_terminal_loses_the_last_parts(monkeypatch):
    progress, clock, terminal = started(1000)
    terminal.fileno = lambda: 2
    monkeypatch.setattr(module.os, "get_terminal_size", lambda fd: module.os.terminal_size((36, 24)))
    clock.now, progress.done = 5.0, 250
    progress._draw()
    assert screen(terminal.getvalue()) == ["jgrep: 250/1,000 records (25%)"]


def test_the_thread_draws_while_the_run_is_busy_and_stops_with_it(monkeypatch):
    monkeypatch.setattr(module, "DELAY", 0)
    monkeypatch.setattr(module, "TICK", 0.005)
    err = Terminal()
    with Progress("jgrep", unit="records", total=3, err=err) as progress:
        progress.advance(2)
        deadline = time.monotonic() + 5
        while "2/3" not in err.getvalue() and time.monotonic() < deadline:
            time.sleep(0.005)
    assert "2/3 records (67%)" in err.getvalue()
    assert screen(err.getvalue()) == [""]
    assert not [t for t in threading.enumerate() if t.name == "jev-progress"]


def test_a_terminal_that_goes_away_does_not_stop_the_run(monkeypatch):
    monkeypatch.setattr(module, "DELAY", 0)

    class Gone(Terminal):
        def write(self, text):
            raise OSError("gone")

    with Progress("jgrep", unit="records", err=Gone()) as progress:
        progress._thread.join(5)
        assert not progress._thread.is_alive()
