"""Local dashboard tests with synthetic calendar data only."""

import io
import os
import threading
import unittest
from unittest.mock import patch

from rich.console import Console

import merge
from migration_dashboard import Dashboard, event_time


def event(i):
    return {
        "id": str(i),
        "summary": "PRIVATE TITLE",
        "attendees": [{"email": "private@example.org"}],
        "extendedProperties": {"private": {"appleSource": f"Plan [{i}].ics"}},
        "start": {"date": f"2025-07-{i:02}"},
    }


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.console = Console(file=self.output, width=88, height=34, color_system=None)
        self.events = [event(i) for i in range(1, 21)]
        self.gate = merge.RequestGate()
        self.board = Dashboard(self.events, 4, self.gate, self.console)

    def render(self):
        with self.console.capture() as output:
            self.console.print(self.board.render())
        return output.get()

    def test_complete_source_list_and_four_successes(self):
        self.console.height = 24
        names = [f"Plan [{i}].ics" for i in range(1, 15)]
        self.board = Dashboard(self.events[:10], 4, self.gate, self.console, names)
        for e in self.events[:8]:
            self.board.complete(e, "insert", True, True)
        output = self.render()
        roster, feed = output.split("Latest successes")
        self.assertLessEqual(len(output.splitlines()), 24)
        for name in names:
            self.assertIn(name, roster)
        self.assertEqual(roster.count("No pending writes"), 4)
        self.assertIn("8/10", roster)
        self.assertEqual(feed.count("Imported"), 4)
        self.assertNotIn("Plan [4].ics", feed)
        self.assertIn("Plan [8].ics", feed)

    def test_oversized_roster_in_scrollback(self):
        self.console.height = 12
        names = [f"Source-{i}.ics" for i in range(200)]
        self.board = Dashboard(self.events, 4, self.gate, self.console, names)
        with self.board.live():
            self.board.complete(self.events[0], "insert", True, True)
        output = self.output.getvalue()
        for name in names:
            self.assertIn(name, output)
        self.assertIn("1/1  Plan [1].ics", output)
        self.assertIn("scrollback", self.render())

    def test_success_feed_order_and_privacy(self):
        first, second, bad, latest = self.events[:4]
        second["start"] = {
            "dateTime": "2026-07-04T20:15:00+00:00",
            "timeZone": "America/Los_Angeles",
        }
        self.board.complete(first, "insert", True, True)
        self.board.complete(second, "recolor", True, True)
        self.board.complete(bad, "insert", False, False)
        self.board.complete(latest, "recolor", True, False)
        screen = self.render()
        feed = screen.split("Latest successes")[-1]
        self.assertLess(feed.index("Confirmed"), feed.index("Recolored"))
        self.assertLess(feed.index("Recolored"), feed.index("Imported"))
        self.assertIn("Plan [1].ics : 2025-07-01  all day", feed)
        self.assertIn("2026-07-04 13:15 PDT", feed)
        self.assertNotIn("2025-07-03", feed)
        self.assertNotIn("PRIVATE TITLE", screen)
        self.assertNotIn("private@example.org", screen)
        self.assertIn("Write errors 1", screen)
        self.assertIn("4/20", screen)
        self.assertIn("1/1  !1", screen)

    def test_file_names_are_literal_and_fit_small_windows(self):
        first = self.events[0]
        first["extendedProperties"]["private"]["appleSource"] = (
            "[red]\033[2J\n" + "X" * 120
        )
        self.console.width = 52
        self.console.height = 16
        self.board.complete(first, "insert", True, True)
        output = self.render()
        self.assertNotIn("\033", output)
        self.assertIn("[red]", output)
        self.assertIn("2025-07-01  all day", output)
        self.assertLessEqual(len(output.splitlines()), 16)
        self.assertTrue(all(len(line) <= 52 for line in output.splitlines()))
        self.assertEqual(
            event_time(
                {"dateTime": "2025-01-07T17:00:00+01:00", "timeZone": "missing/zone"}
            ),
            "2025-01-07T17:00:00+01:00",
        )

    def test_rates_and_bounded_history(self):
        self.board.start = 0
        with patch("migration_dashboard.time.monotonic", return_value=1):
            for e in self.events[:15]:
                self.board.complete(e, "insert", True, True)
        self.assertEqual(len(self.board.recent), 4)
        with patch("migration_dashboard.time.monotonic", return_value=120):
            self.board.complete(self.events[-1], "insert", True, True)
            result = self.render()
        self.assertIn("Last 60s 1/min", result)
        self.assertIn("Average 8/min", result)
        self.assertIn("ETA 00:00:30", result)
        self.assertIn("Finish", result)
        with patch("migration_dashboard.time.monotonic", return_value=430):
            self.assertIn("Last 60s 0/min", self.render())
            self.assertFalse(self.board.history)

    def test_retries_and_workers(self):
        api = merge.Google.__new__(merge.Google)
        api.gate = self.gate
        api.session = unittest.mock.Mock()
        api.session.request.side_effect = [
            unittest.mock.Mock(status_code=429, headers={}),
            unittest.mock.Mock(status_code=200),
        ]
        e = self.events[0]
        self.gate.dashboard = self.board
        with self.board.worker(e):
            self.assertIn("Active 1", self.render())
            with patch.object(self.gate, "acquire"), patch.object(self.gate, "sleep"):
                api.request("/cal/events", body=e)
            self.board.wait(90)
            self.assertIn("Waiting 1", self.render())
            self.board.retry()
        self.board.complete(e, "insert", True, True)
        self.assertIn(
            "Transient 2  ·  Rate limits 1  ·  Recovered events 1", self.render()
        )
        self.assertFalse(self.board.waiting)
        self.assertFalse(self.board.active)

    def test_concurrent_successes_and_failures(self):
        barrier = threading.Barrier(4, timeout=4)

        def work(e):
            with self.board.worker(e):
                self.board.retry()
                barrier.wait()
                self.board.complete(e, "insert", int(e["id"]) % 2 == 0, True)

        with merge.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(work, self.events))
        self.assertEqual(
            (self.board.transient, self.board.recovered, self.board.errors),
            (20, 10, 10),
        )
        self.assertFalse(self.board.retrying)
        self.assertEqual(len(self.board.recent), 4)

    def test_cleanup_after_interruption(self):
        with self.assertRaises(KeyboardInterrupt), self.board.live():
            self.assertIs(self.gate.dashboard, self.board)
            raise KeyboardInterrupt()
        self.assertIsNone(self.gate.dashboard)

    def test_interactive_only(self):
        with (
            patch("merge.sys.stderr", io.StringIO()) as err,
            patch("merge.sys.stdout", io.StringIO()) as out,
            patch.dict(os.environ, TERM="xterm-256color"),
        ):
            err.isatty = lambda: True
            self.assertIsNone(merge.live_dashboard(self.events, 4, self.gate, False))
            out.isatty = lambda: True
            self.assertIsNone(merge.live_dashboard(self.events, 4, self.gate, True))
            self.assertIsInstance(
                merge.live_dashboard(self.events, 4, self.gate, False), Dashboard
            )
            err.isatty = lambda: False
            self.assertIsNone(merge.live_dashboard(self.events, 4, self.gate, False))
