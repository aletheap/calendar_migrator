"""Offline integration tests for mapping, calendar inventory and conditional color repair."""

import copy
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import merge
from test_merge import Fake, TZ, a, b


class ColorFake(Fake):
    def request(self, path="", **kwargs):
        result = super().request(
            path.replace("%40tavicalendar.invalid", "@tavicalendar.invalid"), **kwargs
        )

        if kwargs.get("body") == {"eventLabelId": ""}:
            result.pop("eventLabelId", None)
            result.pop("colorId", None)
        return result


class ColorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        Path("a.ics").write_text(a)
        Path("b.ics").write_text(b)
        self.rows, _, errors = merge.plan(Path("."), TZ)
        self.assertFalse(errors)
        self.api = ColorFake()
        self.api.session = Mock()
        self.args = SimpleNamespace(
            mode="color-fix",
            clear_only=False,
            folder=Path("."),
            primary_source=None,
            tz=TZ,
            threads=3,
            cooldowns=0,
            skip_reviewed=False,
        )
        self.config = {
            "colors": {"Orange": "#ff7537"},
            "files": {"a.ics": "Orange", "b.ics": "Orange"},
        }
        self.saved = {
            "id": self.api.cal["id"],
            "plan": merge.plan_identity(self.rows, TZ, None, False)[0],
        }
        merge.save(merge.STATE, self.saved)

    def setup_copies(self):
        with patch("merge.time.sleep"):
            merge.upload(self.api, self.rows, TZ, None, "apply", include_owner=True)
        for e in self.api.events.values():
            e["etag"] = "event-etag"
        self.api.writes.clear()

    def command(self, mode="color-fix", confirm="RECOLOR"):
        self.args.mode = mode
        with (
            patch("merge.Google", return_value=self.api) as google,
            patch("builtins.input", return_value=confirm),
            patch("merge.sys.stdout", new_callable=io.StringIO),
        ):
            merge.color_command(self.args)
        google.assert_called_once_with(readonly=mode == "color-audit")
        return merge.json.loads(merge.COLOR_REPORT.read_text())

    def test_shared_color_and_defaults(self):
        self.assertIs(merge.mapped_rows(self.rows), self.rows)
        self.config["files"].pop("b.ics")
        merge.save(merge.COLOR_MAP, self.config)
        mapped = merge.mapped_rows(self.rows)
        self.assertEqual(mapped[0]["label"]["backgroundColor"], "#FF7537")
        self.assertEqual(mapped[1], self.rows[1])
        self.assertEqual(
            merge.plan_identity(self.rows, TZ, None, False)[0], self.saved["plan"]
        )
        with patch("merge.time.sleep"):
            merge.upload(self.api, self.rows, TZ, None, "apply", include_owner=True)
        self.assertEqual(
            {e["eventLabelId"] for e in self.api.events.values()},
            {r["label"]["id"] for r in mapped},
        )

    def test_init_without_zone_or_event_parsing(self):
        folder = Path("exports")
        folder.mkdir()
        (folder / "Custom.ICS").write_bytes(
            b"BEGIN:VCALENDAR\r\nCOLOR:#FFFFFF\r\n"
            b"X-APPLE-CALENDAR-COLOR:#ff75\r\n 37FF\r\n"
            b"BEGIN:VEVENT\r\nCOLOR:#123456\r\nDTSTART:invalid\xff\r\n"
        )
        (folder / "Other.ics").write_bytes(
            b"BEGIN:VCALENDAR\nX-WR-CALNAME:Long\n continuation\ncolor;VALUE=TEXT:#123456\nBEGIN:VTIMEZONE\n"
        )
        with (
            patch.object(merge.sys, "argv", ["merge.py", "color-init"]),
            patch("merge.plan", side_effect=AssertionError),
            patch("merge.Calendar.from_ical", side_effect=AssertionError),
            patch("merge.Google", side_effect=AssertionError),
            patch("merge.ZoneInfo", side_effect=AssertionError),
        ):
            merge.main()
        config = merge.json.loads(merge.COLOR_MAP.read_bytes())
        self.assertEqual(
            {f: config["colors"][n] for f, n in config["files"].items()},
            {"Custom.ICS": "#FF7537", "Other.ics": "#123456"},
        )

    def test_init_cached_colors_skip_file_reads_and_accept_legacy_tz(self):
        merge.save(merge.COLORS, {"a.ics": "#abcdef", "b.ics": "#ABCDEF"})
        with (
            patch.object(
                merge.sys,
                "argv",
                ["merge.py", "color-init", "--folder", ".", "--tz", TZ],
            ),
            patch("merge.export_header_color", side_effect=AssertionError),
        ):
            merge.main()
        config = merge.json.loads(merge.COLOR_MAP.read_bytes())
        self.assertEqual(list(config["colors"].values()), ["#ABCDEF"])
        self.assertEqual(config["files"]["a.ics"], config["files"]["b.ics"])

    def test_init_ignores_event_color(self):
        merge.COLORS.unlink()
        Path("a.ics").write_text(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nCOLOR:#112233\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        with self.assertRaisesRegex(ValueError, "a.ics needs"):
            merge.init_colors(Path("."))
        self.assertFalse(merge.COLOR_MAP.exists())

    def test_other_modes_still_require_zone(self):
        for mode in ("preview", "apply", "color-audit", "color-fix"):
            with (
                patch.object(merge.sys, "argv", ["merge.py", mode]),
                patch("merge.sys.stderr", new_callable=io.StringIO) as err,
                self.assertRaises(SystemExit),
            ):
                merge.main()
            self.assertIn("--tz is required", err.getvalue())

    def test_clear_only_ignores_other_color_changes(self):
        self.setup_copies()
        before = copy.deepcopy(self.api.events)
        palette = copy.deepcopy(self.api.cal)
        self.config["files"]["a.ics"] = None
        merge.save(merge.COLOR_MAP, self.config)
        self.args.clear_only = True
        audit = self.command("color-audit")
        self.assertCountEqual(
            [e["status"] for e in audit],
            ["clear color"] * 2 + ["outside clear-only selection"] * 2,
        )
        self.command(confirm="")
        self.assertFalse(self.api.writes)
        final = self.command()
        self.assertEqual(self.api.cal, palette)
        self.assertEqual(len(self.api.writes), 2)
        self.assertTrue(
            all(
                method == "PATCH" and body == {"eventLabelId": ""}
                for _, method, body in self.api.writes
            )
        )
        for e in final:
            if e["source"] == "a.ics":
                self.assertEqual(e["status"], "correct")
                self.assertEqual(e["expected"]["name"], "Calendar default")
                del before[e["google_id"]]["eventLabelId"]
        self.assertEqual(self.api.events, before)
        self.api.writes.clear()
        self.command()
        self.assertFalse(self.api.writes)
        self.args.clear_only = False
        self.assertEqual(
            sum(e["status"] == "recolor" for e in self.command("color-audit")), 2
        )

    def test_clear_and_recolor_together_then_verify(self):
        self.setup_copies()
        self.config["files"]["b.ics"] = None
        merge.save(merge.COLOR_MAP, self.config)
        for item in self.api.events.values():
            if item["extendedProperties"]["private"]["appleSource"] == "b.ics":
                item.pop("eventLabelId")
                item["colorId"] = "6"
        report = self.command()
        self.assertTrue(all(e["status"] == "correct" for e in report))
        self.assertTrue(
            all(l["id"] for l in self.api.cal["labelProperties"]["eventLabels"])
        )
        self.api.writes.clear()
        merge.upload(self.api, self.rows, TZ, None, "verify")
        self.assertFalse(self.api.writes)
        self.assertFalse(merge.event_color_matches({"colorId": "2"}, ""))
        self.assertTrue(merge.event_color_matches({"eventLabelId": ""}, ""))

    def test_clear_new_copies_and_meetings_omit_label(self):
        merge.save(
            merge.COLOR_MAP, {"colors": {}, "files": {"a.ics": None, "b.ics": None}}
        )
        with patch("merge.time.sleep"):
            merge.upload(self.api, self.rows, TZ, None, "apply", include_owner=True)
        self.assertEqual(len(self.api.writes), 4)
        self.assertTrue(
            all("eventLabelId" not in body for _, _, body in self.api.writes)
        )
        self.api.writes.clear()
        merge.upload(self.api, self.rows, TZ, None, "verify")
        self.assertTrue(all(e["status"] == "correct" for e in self.command()))
        self.assertFalse(self.api.writes)

    def test_clear_only_requires_explicit_null(self):
        self.args.clear_only = True
        with (
            patch("merge.Google") as google,
            self.assertRaisesRegex(ValueError, "null"),
        ):
            merge.color_command(self.args)
        google.assert_not_called()
        merge.save(merge.COLOR_MAP, {"colors": {}, "files": {"a.ics": "null"}})
        with self.assertRaisesRegex(ValueError, "Unknown color"):
            merge.mapped_rows(self.rows)

    def test_primary_default_unchanged_and_protected(self):
        self.args.primary_source = "a.ics"
        self.saved["plan"] = merge.plan_identity(self.rows, TZ, "a.ics", False)[0]
        merge.save(merge.STATE, self.saved)
        merge.save(merge.COLOR_MAP, {"colors": {}, "files": {"a.ics": None}})
        self.api.events = {
            "original": {
                "id": "original",
                "iCalUID": "one",
                "eventLabelId": "old",
                "etag": "event-etag",
            },
            "protected": {
                "id": "protected",
                "iCalUID": "one",
                "recurringEventId": "original",
                "originalStartTime": {"dateTime": "2026-11-02T02:00:00Z"},
                "eventType": "fromGmail",
                "eventLabelId": "old",
            },
            "other": {"id": "other", "eventLabelId": "old"},
        }
        report = self.command()
        self.assertEqual(
            [r["status"] for r in report],
            ["correct", "protected event type", "unknown source"],
        )
        self.assertEqual(len(self.api.writes), 1)
        self.assertNotIn("eventLabelId", self.api.events["original"])
        self.assertEqual(self.api.events["other"]["eventLabelId"], "old")
        self.assertEqual(self.api.events["protected"]["eventLabelId"], "old")

    def test_creator_validates(self):
        merge.init_colors(Path("."))
        self.assertEqual(
            [r["label"]["backgroundColor"] for r in merge.mapped_rows(self.rows)],
            [r["label"]["backgroundColor"] for r in self.rows],
        )
        with self.assertRaises(ValueError):
            merge.init_colors(Path("."))
        for bad in [
            {"colors": {}, "files": {"a.ics": "Blue"}},
            {"colors": {"Blue": "bad"}, "files": {}},
            {"colors": {"Blue": "#001122"}, "files": {"x.ics": "Blue"}},
            {"colors": {"Blue": "#001122", "blue": "#002222"}, "files": {}},
        ]:
            merge.save(merge.COLOR_MAP, bad)
            with self.assertRaises(ValueError):
                merge.mapped_rows(self.rows)
        merge.COLOR_MAP.write_text('{"colors":{},"files":{},"files":{}}')
        with self.assertRaises(ValueError):
            merge.mapped_rows(self.rows)

    def test_repair_meetings_copies_and_changed_hex_idempotent(self):
        self.setup_copies()
        prior_state = merge.STATE.read_bytes()
        prior_colors = merge.COLORS.read_bytes()
        merge.save(merge.COLOR_MAP, self.config)
        self.api.events["unrelated"] = {"id": "unrelated", "summary": "private title"}
        report = self.command("color-audit")
        self.assertEqual(len(report), 5)
        self.assertEqual(sum(e["status"] == "recolor" for e in report), 4)
        self.command(confirm="")
        self.assertFalse(self.api.writes)
        report = self.command()
        self.assertEqual(sum(e["status"] == "correct" for e in report), 4)
        self.assertEqual(report[-1]["status"], "unknown source")
        self.assertEqual(len(self.api.writes), 5)
        self.assertTrue(all(method == "PATCH" for _, method, _ in self.api.writes))
        self.assertEqual(len(list(Path(".").glob("color-before-*.json"))), 1)
        self.assertEqual(
            len({e["eventLabelId"] for e in report if e["status"] == "correct"}), 1
        )
        self.assertEqual(merge.STATE.read_bytes(), prior_state)
        self.assertEqual(merge.COLORS.read_bytes(), prior_colors)
        self.api.writes.clear()
        self.command()
        merge.upload(self.api, self.rows, TZ, None, "verify")
        self.assertFalse(self.api.writes)
        self.config["colors"]["Orange"] = "#FF8811"
        merge.save(merge.COLOR_MAP, self.config)
        report = self.command()
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(report[0]["current"]["backgroundColor"], "#FF8811")
        self.api.events["unrelated"]["eventLabelId"] = report[0]["eventLabelId"]
        self.config["colors"]["Orange"] = "#FF9900"
        merge.save(merge.COLOR_MAP, self.config)
        with self.assertRaisesRegex(ValueError, "protected"):
            self.command()

    def test_native_and_exceptions(self):
        self.args.primary_source = "a.ics"
        self.saved["plan"] = merge.plan_identity(self.rows, TZ, "a.ics", False)[0]
        merge.save(merge.STATE, self.saved)
        for i in range(3):
            item = {"id": str(i), "iCalUID": "one", "etag": "event-etag"}
            if i:
                item.update(
                    recurringEventId="0",
                    originalStartTime={"dateTime": f"2026-11-0{i + 1}T02:00:00Z"},
                )
            self.api.events[str(i)] = item
        merge.save(merge.COLOR_MAP, self.config)
        report = self.command()
        self.assertEqual(
            [r["match"] for r in report],
            ["primary UID and occurrence", "primary UID and occurrence", "series"],
        )
        self.assertEqual([r["status"] for r in report], ["correct"] * 3)
        self.api.events["extra"] = dict(self.api.events["0"], id="extra")
        self.assertEqual(
            [r["status"] for r in self.command("color-audit")],
            ["ambiguous match", "correct", "ambiguous match", "ambiguous match"],
        )

    def test_protection_and_unmapped_repair(self):
        self.setup_copies()
        first, second, third, fourth = self.api.events.values()
        first["eventType"] = "fromGmail"
        second["extendedProperties"] = {}
        fourth["eventLabelId"] = "bad"
        excluded = {merge.inventory_key(third)}
        with patch("builtins.input", return_value="RECOLOR"):
            merge.run_colors(self.api, self.rows, self.saved, excluded, self.args)
        report = merge.json.loads(merge.COLOR_REPORT.read_text())
        self.assertCountEqual(
            [r["status"] for r in report],
            [
                "protected event type",
                "conflicting source metadata",
                "excluded",
                "correct",
            ],
        )
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(
            self.api.writes[0][2], {"eventLabelId": self.rows[1]["label"]["id"]}
        )

    def test_account_and_plan_guard(self):
        self.api.cal["id"] = "wrong"
        with self.assertRaisesRegex(ValueError, "Wrong destination"):
            self.command()
        self.args.tz = "UTC"
        with patch("merge.Google") as google, self.assertRaises(ValueError):
            self.command()
        google.assert_not_called()
        self.assertFalse(self.api.writes)

    def test_local_search_shows_source_and_overlap(self):
        self.setup_copies()
        merge.save(merge.COLOR_MAP, self.config)
        self.command("color-audit")
        with (
            patch("builtins.input", return_value="dINner"),
            patch("merge.sys.stdout", new_callable=io.StringIO) as out,
            patch("merge.Google") as google,
        ):
            merge.find_colors()
        google.assert_not_called()
        self.assertIn("a.ics", out.getvalue())
        self.assertIn("b.ics", out.getvalue())
        self.assertIn("Orange", out.getvalue())
        self.assertNotIn("Trip", out.getvalue())

    def test_individual_failure_verified_and_retried(self):
        self.setup_copies()
        merge.save(merge.COLOR_MAP, self.config)
        first = next(iter(self.api.events))
        request = self.api.request

        def one_failure(path, **kwargs):
            if kwargs.get("method") == "PATCH" and merge.unquote(path).endswith(
                "/" + first
            ):
                raise RuntimeError("blocked")
            return request(path, **kwargs)

        with (
            patch.object(self.api, "request", side_effect=one_failure),
            self.assertRaises(merge.CompletedWithFailures),
        ):
            self.command()
        report = merge.json.loads(merge.COLOR_REPORT.read_text())
        self.assertEqual(sum(r["status"] == "correct" for r in report), 3)
        self.assertEqual(report[0]["write_error"], "blocked")
        self.api.writes.clear()
        self.command()
        self.assertEqual(len(self.api.writes), 1)

    def test_pagination(self):
        api = Mock()
        api.request.side_effect = [
            {
                "items": [{"id": "a"}, {"id": "b", "status": "cancelled"}],
                "nextPageToken": "next",
            },
            {"items": [{"id": "c"}]},
        ]
        self.assertEqual(set(merge.color_inventory(api, "/events")), {"a", "c"})
        self.assertEqual(api.request.call_args.kwargs["pageToken"], "next")
        for request in api.request.call_args_list:
            self.assertEqual(
                request.kwargs["fields"],
                "nextPageToken,items(id,iCalUID,etag,status,eventType,summary,start,"
                "eventLabelId,colorId,recurringEventId,originalStartTime,extendedProperties)",
            )

    def test_duplicate_rows_within_and_across_pages(self):
        api = Mock()
        a = {"id": "a", "iCalUID": "shared"}
        b = dict(a, id="b")
        api.request.side_effect = [
            {"items": [a, dict(a)], "nextPageToken": "p2"},
            {"items": [dict(a), b]},
        ]
        self.assertEqual(merge.color_inventory(api, "/events"), {"a": a, "b": b})
        self.assertEqual(api.request.call_count, 2)

    def test_conflicting_rows_use_one_direct_read_after_paging(self):
        api = Mock()
        old = {"id": "a", "etag": "old", "eventLabelId": "wrong"}
        fresh = dict(old, etag="current", eventLabelId="right")
        api.request.side_effect = [
            {"items": [old], "nextPageToken": "p2"},
            {"items": [dict(old, etag="other"), old], "nextPageToken": "p3"},
            {"items": [dict(old, status="cancelled")]},
            fresh,
        ]
        self.assertEqual(merge.color_inventory(api, "/events"), {"a": fresh})
        self.assertEqual(api.request.call_count, 4)
        self.assertEqual(api.request.call_args.args, ("/events/a",))
        self.assertIn("eventLabelId", api.request.call_args.kwargs["fields"])

    def test_conflicting_rows_dropped_only_if_gone_or_cancelled(self):
        for current in (
            merge.MissingResource("404"),
            {"id": "a", "status": "cancelled"},
        ):
            api = Mock()
            api.request.side_effect = [
                {
                    "items": [
                        {"id": "a", "status": "cancelled"},
                        {"id": "a"},
                        {"id": "b"},
                    ]
                },
                current,
            ]
            self.assertEqual(merge.color_inventory(api, "/events"), {"b": {"id": "b"}})

    def test_inconsistent_refresh_and_pagination_fail_closed(self):
        api = Mock()
        api.request.side_effect = [
            {"items": [{"id": "a"}, {"id": "a", "etag": "changed"}]},
            {"id": "wrong"},
        ]
        with self.assertRaisesRegex(ValueError, "different event ID"):
            merge.color_inventory(api, "/events")
        api.request.side_effect = [{"nextPageToken": "cycle"}] * 2
        with self.assertRaisesRegex(ValueError, "page token"):
            merge.color_inventory(api, "/events")

    def test_repeated_ids_do_not_duplicate_writes_or_final_counts(self):
        self.setup_copies()
        merge.save(merge.COLOR_MAP, self.config)
        request = self.api.request

        def repeat(path, **kwargs):
            page = request(path, **kwargs)
            if path.endswith("/events") and not kwargs.get("body"):
                page["items"] *= 2
            return page

        with patch.object(self.api, "request", side_effect=repeat):
            report = self.command()
        self.assertEqual(len(report), 4)
        self.assertEqual(sum("/events/" in path for path, _, _ in self.api.writes), 4)
        self.assertTrue(all(r["status"] == "correct" for r in report))
