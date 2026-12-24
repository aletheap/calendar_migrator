"""Read-only inspection tests using synthetic exports and a mocked Google API."""

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import merge
from test_merge import calendar


class InspectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        Path("exports").mkdir()
        for name, uid, start in [
            ("First", "hidden-id", "20260923"),
            ("Second", "different-id", "20180820"),
        ]:
            Path(f"exports/{name}.ics").write_text(
                calendar(
                    f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:Daily job\nDTSTART;VALUE=DATE:{start}\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
                )
            )
        self.cal = {
            "id": "owner@example.org",
            "labelProperties": {
                "eventLabels": [
                    {"id": "color", "name": "Purple", "backgroundColor": "#AC1234"}
                ]
            },
        }
        merge.save(merge.STATE, {"id": self.cal["id"]})
        self.row = {
            "google_id": "instance",
            "summary": "Daily job",
            "status": "unknown source",
            "start": {"date": "2026-12-23"},
        }
        self.parent_row = {
            "google_id": "parent",
            "summary": "Daily job",
            "status": "correct",
            "source": "First.ics",
            "start": {"date": "2026-09-23"},
        }
        merge.save(merge.COLOR_REPORT, [self.parent_row, self.row])
        self.event = {
            "id": "instance",
            "iCalUID": "hidden-id",
            "status": "confirmed",
            "recurringEventId": "parent",
            "originalStartTime": {"date": "2026-12-22"},
            "start": self.row["start"],
            "eventLabelId": "stale",
            "extendedProperties": {"private": {"sensitive": "not for output"}},
        }
        self.parent = {
            "id": "parent",
            "status": "confirmed",
            "iCalUID": "hidden-id",
            "recurrence": ["RRULE:FREQ=DAILY"],
            "start": self.parent_row["start"],
            "eventLabelId": "color",
        }
        self.out = io.StringIO()
        self.api = Mock()
        self.api.request.side_effect = [self.cal, self.event, self.parent]

    def run_cli(self, *flags, answers=()):
        with (
            patch.object(merge.sys, "argv", ["merge.py", "color-inspect", *flags]),
            patch.object(merge.sys, "stdout", self.out),
            patch("builtins.input", side_effect=answers),
            patch("merge.Google", return_value=self.api) as google,
        ):
            merge.main()
        return google

    def test_parent_and_export_evidence_readonly(self):
        def snapshot():
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in Path(".").rglob("*")
                if p.is_file()
            }

        with merge.single_writer():
            before = snapshot()
            self.run_cli(answers=["jOB", "2"]).assert_called_once_with(readonly=True)
            self.assertEqual(before, snapshot())
        self.api.session.close.assert_called_once()
        calls = self.api.request.call_args_list
        self.assertEqual(
            [c.args[0] for c in calls],
            [
                "/primary",
                "/owner%40example.org/events/instance",
                "/owner%40example.org/events/parent",
            ],
        )
        for call in calls:
            self.assertEqual(set(call.kwargs), {"fields"})
            self.assertEqual(len(call.args), 1)
            self.assertNotIn("attendees", call.kwargs["fields"])
        out = self.out.getvalue()
        for text in (
            "Original occurrence start '2026-12-22'",
            "Parent link present",
            "Label ID present but absent",
            "Parent in previous audit correct",
            "Parent series",
            "start '2026-09-23'",
            "RRULE:FREQ=DAILY",
            "Google iCalUID matches ['First.ics']",
            "Event and parent iCalUIDs match",
            "Export 'Second.ics' · start 2018-08-20 · RRULE ['FREQ=DAILY'] · title only",
            "Migration metadata absent",
            "Purple",
        ):
            self.assertIn(text, out)
        for secret in (
            "owner@example.org",
            "hidden-id",
            "not for output",
            "different-id",
        ):
            self.assertNotIn(secret, out)

    def test_unknown_only_and_missing_parent(self):
        self.api.request.side_effect = [
            self.cal,
            self.event,
            merge.MissingResource("private"),
        ]
        self.run_cli("--unknown")
        self.assertIn("Inspecting 1 records", self.out.getvalue())
        self.assertIn("Parent series unavailable", self.out.getvalue())
        self.assertNotIn("private", self.out.getvalue())

    def test_no_parent_and_synthetic_meeting(self):
        synthetic = (
            "ac"
            + merge.digest(["First.ics", "hidden-id", ""])
            + "@tavicalendar.invalid"
        )
        private = {
            "appleSource": "First.ics",
            "sourceOccurrence": "master",
            "sourceUIDHash": merge.digest("hidden-id"),
        }
        self.api.request.side_effect = [
            self.cal,
            dict(
                self.parent,
                id="instance",
                iCalUID=synthetic,
                extendedProperties={"private": private},
            ),
        ]
        self.run_cli("--unknown")
        self.assertEqual(self.api.request.call_count, 2)
        out = self.out.getvalue()
        for msg in (
            "Parent link absent",
            "Google iCalUID matches no export",
            "Source UID hash matches ['First.ics']",
            "import ID",
            "Migration metadata · file 'First.ics'",
        ):
            self.assertIn(msg, out)
        self.assertNotIn(synthetic, out)
        self.assertNotIn(private["sourceUIDHash"], out)

    def test_no_match_and_cancellation_are_offline(self):
        self.run_cli(answers=["unrelated"]).assert_not_called()
        self.run_cli(answers=["daily", ""]).assert_not_called()

    def test_wrong_account_before_event_requests(self):
        self.api.request.side_effect = [{"id": "other"}]
        with self.assertRaisesRegex(SystemExit, "Wrong Google account"):
            self.run_cli("--unknown")
        self.assertEqual(self.api.request.call_count, 1)
        self.api.session.close.assert_called_once()

    def test_private_error_and_missing_event(self):
        self.api.request.side_effect = [
            self.cal,
            merge.MissingResource("sensitive error"),
        ]
        self.run_cli("--unknown")
        self.assertIn("Event unavailable", self.out.getvalue())
        self.api.request.side_effect = [self.cal, RuntimeError("sensitive error")]
        with self.assertRaises(SystemExit) as err:
            self.run_cli("--unknown")
        self.assertNotIn("sensitive error", str(err.exception) + self.out.getvalue())

    def test_unexpected_identity(self):
        self.api.request.side_effect = [self.cal, self.parent]
        with self.assertRaisesRegex(SystemExit, "different event ID"):
            self.run_cli("--unknown")
