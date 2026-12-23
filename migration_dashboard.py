"""Terminal-only display for calendar writes. No event payloads are retained."""

import threading
import time
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from rich.console import Group
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text


def source(event):
    return event["extendedProperties"]["private"]["appleSource"]


def printable(value):
    # Keep filenames literal, including brackets, and avoid terminal control codes.
    return "".join(c if c.isprintable() else " " for c in value)


def event_time(start):
    if "date" in start:
        return start["date"] + "  all day"
    try:
        dt = datetime.fromisoformat(start["dateTime"])
        if dt.tzinfo and start.get("timeZone"):
            dt = dt.astimezone(ZoneInfo(start["timeZone"]))
        return dt.strftime("%Y-%m-%d %H:%M %Z").strip()
    except (ValueError, KeyError):
        return printable(start.get("dateTime", "Time unavailable"))


def duration(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes // 60:02}:{minutes % 60:02}:{seconds:02}"


class Dashboard:
    def __init__(self, pending, workers, gate, console, source_files=()):
        self.console = console
        self.printed_roster = False
        self.overflow = False
        self.workers = workers
        self.gate = gate
        self.total = len(pending)
        self.totals = Counter(dict.fromkeys(source_files, 0))
        self.totals.update(map(source, pending))
        self.counts = Counter()
        self.failed = Counter()
        self.recent = deque(maxlen=4)
        self.start = time.monotonic()
        self.done = self.errors = self.limits = self.transient = self.recovered = 0
        self.history = deque()
        self.active = {}
        self.waiting = {}
        self.retrying = set()
        self.lock = threading.Lock()

    def print_sources(self):
        # A Live region taller than the terminal gets cropped by Rich. Preserve
        # the complete list in scrollback instead of redrawing offscreen rows.
        self.console.print(
            f"All {len(self.totals)} sources · attempted / planned writes"
        )
        for name in self.totals:
            self.console.print(
                Text(
                    f"{self.source_status(name, self.counts, self.failed)}  {printable(name)}"
                )
            )

    def source_status(self, name, counts, failed):
        total = self.totals[name]
        if not total:
            return "No pending writes"
        return f"{counts[name]}/{total}" + (
            f"  !{failed[name]}" if failed[name] else ""
        )

    @contextmanager
    def live(self):
        self.overflow = len(self.totals) + 9 > self.console.height
        if self.overflow:
            self.print_sources()
            self.printed_roster = True
        self.gate.dashboard = self
        try:
            with Live(
                console=self.console,
                get_renderable=self.render,
                refresh_per_second=3,
                transient=True,
                redirect_stdout=False,
            ):
                yield
        finally:
            self.gate.dashboard = None
            if self.overflow:
                self.print_sources()

    @contextmanager
    def worker(self, event):
        tid = threading.get_ident()
        with self.lock:
            self.active[tid] = (event["id"], source(event))
        try:
            yield
        finally:
            with self.lock:
                self.active.pop(tid, None)
                self.waiting.pop(tid, None)

    def wait(self, seconds):
        with self.lock:
            tid = threading.get_ident()
            if seconds is None:
                self.waiting.pop(tid, None)
            else:
                self.waiting[tid] = time.monotonic() + seconds

    def retry(self, limited=False):
        with self.lock:
            self.transient += 1
            self.limits += int(limited)
            active = self.active.get(threading.get_ident())
            if active:
                self.retrying.add(active[0])

    def _expire(self, now):
        while self.history and self.history[0] <= now - 300:
            self.history.popleft()

    def complete(self, event, action, success, changed):
        name = source(event)
        with self.lock:
            self.done += 1
            self.counts[name] += 1
            now = time.monotonic()
            self.history.append(now)
            self._expire(now)
            if not success:
                self.failed[name] += 1
                self.errors += 1
            else:
                self.recovered += int(event["id"] in self.retrying)
                kind = (
                    "Imported"
                    if action == "insert"
                    else ("Recolored" if changed else "Confirmed")
                )
                self.recent.appendleft((name, event_time(event["start"]), kind))
            self.retrying.discard(event["id"])
            finished = self.counts[name] == self.totals[name]
        if self.printed_roster and finished:
            # Print outside the stats lock because Rich can trigger a refresh.
            self.console.print(
                Text(
                    f"{self.source_status(name, self.counts, self.failed)}  {printable(name)}"
                )
            )

    def render(self):
        width, height = self.console.size
        now = time.monotonic()
        elapsed = max(0, now - self.start)
        with self.gate.lock:
            interval = self.gate.interval
            paused = max(0, self.gate.pause_until - now)
        with self.lock:
            self._expire(now)
            buckets = Counter(max(0, int((now - t) // 10)) for t in self.history)
            done, errors, recovered = self.done, self.errors, self.recovered
            limits, transient = self.limits, self.transient
            waiting = len(self.waiting)
            busy = len(self.active) - waiting
            delay = paused or max(0, max(self.waiting.values(), default=0) - now)
            counts, failed, recent = (
                self.counts.copy(),
                self.failed.copy(),
                list(self.recent),
            )

        average = 60 * done / elapsed if elapsed else 0
        current = (
            60 * sum(buckets[i] for i in range(6)) / min(60, elapsed) if elapsed else 0
        )
        rows = []

        def line(value, style=""):
            rows.append(Text(value, style=style, no_wrap=True, overflow="ellipsis"))

        def bar(label, amount, total, suffix, color):
            grid = Table.grid(expand=True, padding=(0, 1))
            grid.add_column(
                width=min(max(36, len(label)), width // 2),
                no_wrap=True,
                overflow="ellipsis",
            )
            grid.add_column(ratio=1)
            grid.add_column(no_wrap=True)
            grid.add_row(
                Text(label, style="bold" if label == "Calendar migration" else ""),
                ProgressBar(
                    total=total,
                    completed=amount,
                    complete_style=color,
                    finished_style=color,
                ),
                Text(suffix),
            )
            rows.append(grid)

        if width >= 58:
            bar(
                "Calendar migration",
                done,
                self.total,
                f"{done:,}/{self.total:,}  {done / self.total:.1%}",
                "bright_cyan",
            )
        else:
            line(f"Writes  {done}/{self.total}  {done / self.total:.1%}", "bold cyan")
        timing = "ETA calculating"
        if done == self.total:
            timing = "Writes complete"
        elif average:
            eta = (self.total - done) * 60 / average + paused
            finish = (
                datetime.fromtimestamp(time.time() + eta)
                .astimezone()
                .strftime("%H:%M %Z")
            )
            timing = f"ETA {duration(eta)}  ·  Finish {finish}"
        line(f"{timing}  ·  Elapsed {duration(elapsed)}", "cyan")
        line(
            f"Last 60s {current:.0f}/min  ·  Average {average:.0f}/min  ·  Spacing {interval * 1000:.0f} ms"
        )
        history = [buckets[i] for i in reversed(range(min(30, int(elapsed // 10) + 1)))]
        peak = max(1, max(history))
        graph = "".join(" ▁▂▃▄▅▆▇█"[round(x * 8 / peak)] for x in history)
        line(f"Writes / 10s  {graph}   peak {max(history)}", "bright_cyan")
        line(
            f"Workers {self.workers}  ·  Active {busy}  ·  Waiting {waiting}  ·  Idle {self.workers - busy - waiting}"
        )
        if delay >= 1:
            line(
                f"{'Rate limit pause' if paused else 'Longest wait'}  {duration(delay)}",
                "bold yellow",
            )
        line(
            f"Transient {transient}  ·  Rate limits {limits}  ·  Recovered events {recovered}",
            "yellow" if transient else "dim",
        )
        line(
            f"Write errors {errors}  ·  Unresolved count follows verification",
            "bold red" if errors else "dim",
        )

        # Reserve four successes, both headings and at least three status rows.
        # Compact metrics before moving an oversized roster to scrollback.
        if len(self.totals) + 9 > height:
            self.overflow = True
            hint = (
                "full list in scrollback"
                if self.printed_roster
                else f"expand to {len(self.totals) + 9} rows for full list"
            )
            line(
                f"Sources · {len(self.totals)} files · {hint}",
                "bold blue",
            )
        else:
            available = height - len(self.totals) - 6
            if len(rows) > available:
                # Keep overall progress, ETA and errors even at minimum height.
                rows = rows[: available - 1] + rows[-1:]
            line(
                f"Sources  ·  {len(self.totals)} files  ·  attempted / planned writes",
                "bold blue",
            )
            for name, total in self.totals.items():
                suffix = self.source_status(name, counts, failed)
                if total and width >= 52:
                    bar(
                        printable(name),
                        counts[name],
                        total,
                        suffix,
                        "yellow" if failed[name] else "green",
                    )
                else:
                    line(f"{suffix}  {printable(name)}", "" if total else "dim")
        if len(rows) + 5 > height:
            rows = rows[: max(1, height - 7)] + rows[-2:]
        if recent or height > len(rows):
            line(
                "Latest successes  ·  source file : event start  ·  newest first",
                "bold green",
            )
            if not recent:
                line("Waiting for the first confirmed write…", "dim")
            label_width = max((len(name) for name, _, _ in recent), default=0)
            for name, start, kind in recent:
                suffix = f" : {start}" + (f"  {kind}" if width >= 64 else "")
                text = Text(
                    printable(name), style="green", no_wrap=True, overflow="ellipsis"
                )
                text.truncate(
                    min(label_width, max(1, width - (36 if width >= 64 else 26))),
                    overflow="ellipsis",
                    pad=True,
                )
                text.append(suffix, style="default")
                rows.append(text)
        return Group(*rows)
