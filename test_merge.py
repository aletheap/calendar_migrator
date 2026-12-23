import io
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import merge

TZ = "America/Los_Angeles"


def calendar(text, color="#38a09bFF"):
    return (
        "BEGIN:VCALENDAR\nVERSION:2.0\nX-WR-CALNAME:Friends & Family\n"
        + ("X-APPLE-CALENDAR-COLOR:" + color + "\n" if color else "")
        + text
        + "END:VCALENDAR\n"
    )


a = calendar("""BEGIN:VEVENT
UID:one
SUMMARY:Dinner
DTSTART;TZID=America/Los_Angeles:20261025T180000
DTEND;TZID=America/Los_Angeles:20261025T190000
RRULE:FREQ=WEEKLY;COUNT=9
EXDATE;TZID=America/Los_Angeles:20261115T180000
ATTENDEE:mailto:nobody@example.com
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER:-PT15M
DESCRIPTION:Reminder
END:VALARM
END:VEVENT
BEGIN:VEVENT
UID:one
RECURRENCE-ID;TZID=America/Los_Angeles:20261101T180000
DTSTART;TZID=America/Los_Angeles:20261101T190000
DTEND;TZID=America/Los_Angeles:20261101T200000
END:VEVENT
BEGIN:VEVENT
UID:one
RECURRENCE-ID;TZID=America/Los_Angeles:20261108T180000
STATUS:CANCELLED
END:VEVENT
""")
b = calendar(
    """BEGIN:VEVENT
UID:one
SUMMARY:Trip
DTSTART;VALUE=DATE:20261123
DTEND;VALUE=DATE:20261126
END:VEVENT
BEGIN:VEVENT
UID:two
SUMMARY:Lunch
DTSTART:20261210T120000
DURATION:PT45M
END:VEVENT
""",
    "#E43370",
)


class Fake:
    gate = None

    def worker(self):
        return nullcontext(self)

    def __init__(self):
        self.cal = {
            "id": "mock@example.org",
            "summary": "Original",
            "timeZone": "Europe/Paris",
            "etag": "calendar-etag",
            "labelProperties": {
                "eventLabels": [
                    {
                        "id": "existing",
                        "name": "Friends & Family",
                        "backgroundColor": "#111111",
                    }
                ]
            },
        }
        self.events = {}
        self.writes = []

    def request(self, path="", body=None, *, method=None, etag=None, **params):
        assert path
        if body:
            self.writes.append((path, method, body))
        if path in ("/primary", "/mock%40example.org"):
            if body:
                assert method == "PATCH" and etag == self.cal["etag"]
                assert set(body) == {"labelProperties"}
                self.cal.update(body)
            return self.cal
        if path.endswith("/events/import"):
            assert "id" not in body and params == {"eventLabelVersion": 1}
            assert body["iCalUID"].endswith("@tavicalendar.invalid")
            key = "google-" + body["iCalUID"]
            self.events[key] = {"id": key, **body}
            return self.events[key]
        if not path.endswith("/events"):
            assert method == "PATCH" and etag == "event-etag"
            assert set(body) == {"eventLabelId"}
            assert params == dict(eventLabelVersion=1, sendUpdates="none")
            event = self.events[path.split("/")[-1]]
            event.update(body)
            return event
        if body:
            assert body["id"] not in self.events
            assert params == dict(eventLabelVersion=1, sendUpdates="none")
            self.events[body["id"]] = dict(body)
            return body
        return {"items": list(self.events.values())}


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        Path("a.ics").write_text(a)
        Path("b.ics").write_text(b)

    def rows(self):
        rows, notes, errors = merge.plan(Path("."), TZ)
        self.assertEqual(errors, [])
        return rows

    def test_recurrence(self):
        master, moved = self.rows()[0]["events"]
        self.assertEqual(
            master["recurrence"],
            [
                "RRULE:FREQ=WEEKLY;COUNT=9",
                "EXDATE:20261102T020000Z,20261109T020000Z,20261116T020000Z",
            ],
        )
        self.assertEqual(moved["start"]["dateTime"], "2026-11-01T19:00:00-08:00")
        self.assertEqual(master["start"]["dateTime"], "2026-10-25T18:00:00-07:00")
        self.assertEqual(moved["summary"], "Dinner")
        self.assertEqual(master["reminders"]["overrides"][0]["minutes"], 15)
        self.assertEqual(master["attendees"], moved["attendees"])
        self.assertEqual(master["attendees"][0]["email"], "nobody@example.com")

    def test_resume_empty_series_preserves_edits_and_plan(self):
        Path("a.ics").write_text(
            a.replace("COUNT=9", "COUNT=4").replace(
                "EXDATE;TZID=America/Los_Angeles:20261115T180000",
                "EXDATE;TZID=America/Los_Angeles:20261025T180000,20261115T180000",
            )
        )
        rows = self.rows()
        master, moved = rows[0]["events"]
        api = Fake()
        legacy = {
            "plan": merge.digest(["primary-v2", TZ, None, rows]),
            "id": api.cal["id"],
        }
        merge.save(merge.STATE, legacy)
        api.events[master["id"]] = dict(master, status="cancelled")
        out = io.StringIO()
        with patch("merge.sys.stdout", out), patch("merge.time.sleep"):
            for mode in ("audit", "sample", "apply", "verify"):
                merge.upload(api, rows, TZ, None, mode, include_owner=True)
        self.assertEqual(
            out.getvalue().count("Empty recurring series — safely skipped: 1"), 4
        )
        self.assertIn("Verified 3/3", out.getvalue())
        self.assertEqual(api.events[master["id"]]["status"], "cancelled")
        self.assertIn(
            merge.inventory_key(moved),
            {merge.inventory_key(e) for e in api.events.values()},
        )
        self.assertEqual(len(api.events), 4)
        self.assertEqual(merge.json.loads(merge.STATE.read_text()), legacy)
        self.assertEqual(merge.json.loads(Path("failed-events.json").read_text()), [])
        self.assertEqual(rows, self.rows())

    def test_empty_series_proof(self):
        zone = merge.ZoneInfo(TZ)
        trip = self.rows()[1]["events"][0]
        dates = "EXDATE;VALUE=DATE:20261123,20261124"

        def empty(*lines):
            return merge.empty_series(dict(trip, recurrence=[*lines, dates]), zone)

        self.assertTrue(empty("RRULE:FREQ=DAILY;COUNT=2"))
        self.assertTrue(empty("RDATE;VALUE=DATE:20261124"))
        self.assertFalse(empty("RRULE:FREQ=DAILY;COUNT=3"))
        self.assertFalse(empty("RRULE:FREQ=DAILY"))
        self.assertFalse(empty("RRULE:FREQ=DAILY;COUNT=2", "RDATE;VALUE=DATE:20261125"))
        self.assertFalse(empty("RRULE:FREQ=INVALID"))
        self.assertFalse(empty("RRULE:FREQ=DAILY;COUNT=2", "EXRULE:FREQ=DAILY"))
        self.assertFalse(merge.empty_series(trip, zone))
        self.assertFalse(merge.empty_series(self.rows()[0]["events"][0], zone))

    def test_only_empty_series_no_writes(self):
        rows = self.rows()[:1]
        event = rows[0]["events"][0]
        event["recurrence"] = ["RRULE:FREQ=DAILY;COUNT=1", "EXDATE:20261026T010000Z"]
        rows[0]["events"] = [event]
        api = Fake()
        for mode in ("apply", "verify"):
            merge.upload(api, rows, TZ, None, mode)
        self.assertFalse(api.writes)
        self.assertEqual(merge.json.loads(Path("failed-events.json").read_text()), [])
        self.assertEqual(merge.eligible_rows(rows, TZ, [{"record": event["id"]}])[1], 0)
        self.assertEqual(
            merge.eligible_rows(rows, TZ, approved={event["id"]: "hash"})[1], 0
        )

    def test_colors(self):
        r = self.rows()
        self.assertEqual(
            [x["label"]["backgroundColor"] for x in r], ["#38A09B", "#E43370"]
        )
        self.assertNotEqual(r[0]["label"]["id"], r[1]["label"]["id"])
        for row in r:
            for e in row["events"]:
                self.assertEqual(e["eventLabelId"], row["label"]["id"])
        self.assertEqual(len({e["id"] for row in r for e in row["events"]}), 4)

    def test_dates(self):
        trip, lunch = self.rows()[1]["events"]
        self.assertEqual(trip["end"], {"date": "2026-11-26"})
        self.assertEqual(lunch["end"]["dateTime"], "2026-12-10T12:45:00-08:00")

    def test_missing_color(self):
        Path("a.ics").write_text(a.replace("#38a09bFF", "invalid"))
        r, n, err = merge.plan(Path("."), TZ)
        self.assertTrue(err)
        merge.preview(r, n, err, TZ)
        self.assertIn("Missing", Path("preview.html").read_text())
        merge.save(merge.COLORS, {"a.ics": "#abcdef"})
        self.assertEqual(self.rows()[0]["label"]["backgroundColor"], "#ABCDEF")

    def test_range(self):
        Path("a.ics").write_text(
            a.replace("RECURRENCE-ID;", "RECURRENCE-ID;RANGE=THISANDFUTURE;")
        )
        self.assertTrue(merge.plan(Path("."), TZ)[2])

    @patch("merge.time.sleep")
    def test_resume(self, sleep):
        api = Fake()
        for mode, n in [("sample", 2), ("apply", 4), ("apply", 4), ("verify", 4)]:
            merge.upload(api, self.rows(), TZ, None, mode, include_owner=True)
            self.assertEqual(len(api.events), n)
        with self.assertRaises(ValueError):
            merge.upload(api, self.rows(), "UTC", None, "apply", include_owner=True)
        next(iter(api.events.values()))["eventLabelId"] = "wrong"
        with self.assertRaises(RuntimeError):
            merge.upload(api, self.rows(), TZ, None, "verify", include_owner=True)

    @patch("merge.time.sleep")
    def test_primary_recolor(self, sleep):
        # Make the second file's UID distinct to avoid ambiguous cross-calendar duplicates.
        Path("b.ics").write_text(b.replace("UID:one", "UID:trip"))
        api = Fake()
        api.events["native"] = {
            "id": "native",
            "iCalUID": "one",
            "etag": "event-etag",
            "summary": "Existing invitation",
            "attendees": [{"email": "friend@example.org"}],
        }
        api.events["exception"] = {
            "id": "exception",
            "iCalUID": "one",
            "etag": "event-etag",
            "originalStartTime": {"dateTime": "2026-11-01T18:00:00-08:00"},
        }
        api.events["unrelated"] = {
            "id": "unrelated",
            "iCalUID": "other",
            "eventLabelId": "existing",
        }
        rows = self.rows()
        merge.upload(api, rows, TZ, "a.ics", "apply", include_owner=True)
        self.assertEqual(len(api.events), 5)
        self.assertEqual(api.events["native"]["summary"], "Existing invitation")
        self.assertEqual(
            api.events["native"]["attendees"], [{"email": "friend@example.org"}]
        )
        self.assertEqual(api.events["native"]["eventLabelId"], rows[0]["label"]["id"])
        self.assertEqual(
            api.events["exception"]["eventLabelId"], rows[0]["label"]["id"]
        )
        self.assertEqual(api.events["unrelated"]["eventLabelId"], "existing")
        self.assertEqual(api.cal["summary"], "Original")
        self.assertEqual(api.cal["timeZone"], "Europe/Paris")
        labels = api.cal["labelProperties"]["eventLabels"]
        self.assertEqual(labels[0]["id"], "existing")
        self.assertEqual(len({x["name"] for x in labels}), 3)
        before = len(api.writes)
        merge.upload(api, rows, TZ, "a.ics", "apply", include_owner=True)
        merge.upload(api, rows, TZ, "a.ics", "verify", include_owner=True)
        self.assertEqual(len(api.writes), before)
        api.cal["id"] = "wrong@example.org"
        with self.assertRaises(ValueError):
            merge.upload(api, rows, TZ, "a.ics", "apply", include_owner=True)

    @patch("merge.time.sleep")
    def test_resume_counts_before_confirmation_and_progress(self, sleep):
        Path("b.ics").write_text(b.replace("UID:one", "UID:trip"))
        rows = self.rows()
        api = Fake()
        api.events["native"] = {
            "id": "native",
            "iCalUID": "one",
            "etag": "event-etag",
            "eventLabelId": rows[0]["label"]["id"],
        }
        api.events["exception"] = {
            "id": "exception",
            "iCalUID": "one",
            "etag": "event-etag",
            "originalStartTime": {"dateTime": "2026-11-01T18:00:00-08:00"},
        }
        copied = rows[1]["events"][0]
        api.events[copied["id"]] = dict(copied)
        out, err = io.StringIO(), io.StringIO()

        def confirm(_):
            self.assertIn(
                "Already imported: 1\nAlready correctly colored: 1\nRemaining writes: 2 (new events: 1, recolors: 1)",
                out.getvalue(),
            )
            self.assertFalse(api.writes)
            return True

        with patch("merge.sys.stdout", out), patch("merge.sys.stderr", err):
            merge.upload(api, rows, TZ, "a.ics", "apply", confirm=confirm)
        self.assertIn("2/2 ETA", err.getvalue())
        self.assertEqual(
            len([path for path, _, _ in api.writes if "/events" in path]), 2
        )
        api.writes.clear()
        for mode in ("apply", "verify", "audit"):
            with patch("merge.sys.stdout", new_callable=io.StringIO) as log:
                merge.upload(api, rows, TZ, "a.ics", mode)
            self.assertIn(
                "Already imported: 2\nAlready correctly colored: 2\nRemaining writes: 0",
                log.getvalue(),
            )
            self.assertFalse(api.writes)

    def test_sample_counts_only_selected_events(self):
        api = Fake()
        rows = self.rows()
        with patch("merge.sys.stdout", new_callable=io.StringIO) as log:
            merge.upload(
                api,
                rows,
                TZ,
                None,
                "sample",
                include_owner=True,
                confirm=lambda _: False,
            )
        self.assertIn("Selected sample: 2", log.getvalue())
        self.assertIn(
            "Remaining writes: 2 (new events: 2, recolors: 0)", log.getvalue()
        )
        self.assertFalse(api.writes)

    def test_counts_exclude_gmail_unresolved_and_invalid_copies(self):
        api = Fake()
        rows = self.rows()
        api.events["native"] = {
            "id": "native",
            "iCalUID": "one",
            "eventType": "fromGmail",
            "eventLabelId": rows[0]["label"]["id"],
        }
        with patch("merge.sys.stdout", new_callable=io.StringIO) as log:
            merge.upload(api, rows, TZ, "a.ics", "audit")
        self.assertIn("Unresolved records: 2", log.getvalue())
        self.assertIn(
            "Already imported: 0\nAlready correctly colored: 0\nRemaining writes: 1",
            log.getvalue(),
        )
        self.assertIn("Keeping 1 Gmail-generated", log.getvalue())
        merge.save(
            Path("skip-reviewed.json"),
            merge.json.loads(Path("matching-review.json").read_text()),
        )
        event = rows[1]["events"][1]
        api.events[event["id"]] = dict(event, eventLabelId="wrong")
        with patch("merge.sys.stdout", new_callable=io.StringIO) as log:
            merge.upload(
                api,
                rows,
                TZ,
                "a.ics",
                "apply",
                skip_reviewed=True,
                confirm=lambda _: False,
            )
        self.assertIn("Existing copies needing review: 1", log.getvalue())
        self.assertIn(
            "Already imported: 0\nAlready correctly colored: 0\nRemaining writes: 0",
            log.getvalue(),
        )
        self.assertFalse(api.writes)

    def test_verification_sources_on_resume_and_sample(self):
        rows = self.rows()
        rows.append(dict(rows[0], file="No eligible records.ics", events=[]))
        api = Fake()
        for mode, count in [("sample", 1), ("apply", 2), ("verify", 2)]:
            api.writes.clear()
            with (
                patch("merge.sys.stdout", new_callable=io.StringIO) as output,
                patch("merge.time.sleep"),
            ):
                merge.upload(api, rows, TZ, None, mode, include_owner=True, plain=True)
            summary = output.getvalue().split("Verification by source · 3 files")[-1]
            self.assertIn("Checked  Verified  Unresolved  Source file", summary)
            self.assertRegex(summary, rf"{count} +{count} +0  a\.ics")
            self.assertRegex(summary, rf"{count} +{count} +0  b\.ics")
            self.assertRegex(summary, r"0 +0 +0  No eligible records\.ics")
            self.assertNotIn("Dinner", summary)
            if mode == "verify":
                self.assertFalse(api.writes)

    def test_verify_reports_missing_writes_without_executing_them(self):
        rows = self.rows()
        api = Fake()
        api.cal["labelProperties"]["eventLabels"] = merge.merged_labels(api.cal, rows)
        merge.save(
            merge.STATE,
            {"plan": merge.digest(["primary-v2", TZ, None, rows]), "id": api.cal["id"]},
        )
        with (
            patch("merge.sys.stdout", new_callable=io.StringIO) as log,
            self.assertRaises(merge.CompletedWithFailures),
        ):
            merge.upload(api, rows, TZ, None, "verify")
        self.assertIn(
            "Remaining writes: 4 (new events: 4, recolors: 0)", log.getvalue()
        )
        self.assertRegex(log.getvalue(), r"2 +0 +2  a\.ics")
        self.assertRegex(log.getvalue(), r"2 +0 +2  b\.ics")
        self.assertFalse(api.writes)

    def test_overlap_blocks_writes(self):
        api = Fake()
        api.events["native"] = {"id": "native", "iCalUID": "one", "etag": "event-etag"}
        with self.assertRaises(ValueError):
            merge.upload(api, self.rows(), TZ, None, "sample", include_owner=True)
        self.assertEqual(api.writes, [])
        self.assertFalse(merge.STATE.exists())

    def test_cancel_blocks_writes(self):
        api = Fake()
        merge.upload(
            api,
            self.rows(),
            TZ,
            None,
            "sample",
            confirm=lambda _: False,
            include_owner=True,
        )
        self.assertEqual(api.writes, [])
        self.assertFalse(merge.STATE.exists())

    def test_label_limit(self):
        api = Fake()
        api.cal["labelProperties"]["eventLabels"] = [
            {"id": str(i), "name": str(i), "backgroundColor": "#111111"}
            for i in range(199)
        ]
        with self.assertRaises(ValueError):
            merge.upload(api, self.rows(), TZ, None, "apply", include_owner=True)
        self.assertEqual(api.writes, [])

    def test_icloud(self):
        try:
            from icloud_export import export_one
        except ModuleNotFoundError:
            self.skipTest("Optional caldav missing")
        remote = Mock()
        remote.get_property.return_value = "#234567FF"
        remote.get_events.return_value = [Mock(data=a)]
        cal = export_one(remote, "Friends")
        self.assertEqual(str(cal["X-APPLE-CALENDAR-COLOR"]), "#234567FF")
        self.assertEqual(len(cal.walk("VEVENT")), 3)

    def test_pages(self):
        api = Mock()
        api.request.side_effect = [
            {"items": [{"id": "a"}], "nextPageToken": "tok"},
            {"items": [{"id": "b"}]},
        ]
        self.assertEqual(set(merge.inventory(api, "/events")), {"a", "b"})
        self.assertEqual(api.request.call_args.kwargs["pageToken"], "tok")

    def test_fixed_offset(self):
        Path("a.ics").write_text(a.replace("America/Los_Angeles", "GMT-0700"))
        master, moved = self.rows()[0]["events"]
        self.assertEqual(master["start"]["timeZone"], "Etc/GMT+7")
        self.assertEqual(moved["start"]["dateTime"], "2026-11-01T19:00:00-07:00")
        self.assertIn("20261102T010000Z", master["recurrence"][1])

    def test_missing_master(self):
        Path("a.ics").write_text(
            calendar(
                a[
                    a.index("BEGIN:VEVENT", a.index("END:VEVENT")) : a.index(
                        "END:VCALENDAR"
                    )
                ]
            )
        )
        events = self.rows()[0]["events"]
        self.assertEqual(len(events), 1)
        self.assertNotIn("recurrence", events[0])
        self.assertEqual(events[0]["start"]["dateTime"], "2026-11-01T19:00:00-08:00")
        self.assertEqual(
            events[0]["extendedProperties"]["private"]["sourceOccurrence"],
            "20261102T020000Z",
        )
        self.assertIn(
            "Cancelled occurrences without a master",
            Path("series-review.json").read_text(),
        )

    def test_identical_master(self):
        first = (
            b[b.index("BEGIN:VEVENT") : b.index("END:VEVENT") + len("END:VEVENT")]
            + "\n"
        )
        Path("b.ics").write_text(b.replace("END:VCALENDAR", first + "END:VCALENDAR"))
        self.assertEqual(len(self.rows()[1]["events"]), 2)

    def test_conflicting_master(self):
        Path("b.ics").write_text(b.replace("UID:two", "UID:one"))
        errors = merge.plan(Path("."), TZ)[2]
        self.assertIn("2 distinct masters", errors[0])
        self.assertNotIn("Lunch", Path("series-review.json").read_text())

    def test_missing_master_conflicting_exception(self):
        first = a[
            a.index("BEGIN:VEVENT", a.index("END:VEVENT")) : a.index("END:VCALENDAR")
        ]
        Path("a.ics").write_text(calendar(first + first.replace("T190000", "T193000")))
        self.assertIn("conflicting copies", merge.plan(Path("."), TZ)[2][0])

    @patch("merge.time.sleep")
    def test_import_people(self, sleep):
        Path("a.ics").write_text(
            a.replace(
                "ATTENDEE:mailto:",
                "ORGANIZER;CN=Host:mailto:host@example.org\nATTENDEE;CN=Guest;ROLE=OPT-PARTICIPANT;PARTSTAT=ACCEPTED:mailto:",
            )
        )
        rows = self.rows()
        event = rows[0]["events"][0]
        self.assertEqual(
            event["attendees"],
            [
                {
                    "email": "nobody@example.com",
                    "optional": True,
                    "responseStatus": "accepted",
                    "displayName": "Guest",
                }
            ],
        )
        self.assertEqual(event["organizer"]["email"], "host@example.org")
        api = Fake()
        merge.upload(api, rows, TZ, None, "sample", include_owner=True)
        self.assertTrue(any(p.endswith("/events/import") for p, _, _ in api.writes))
        meeting = next(e for e in api.events.values() if e.get("attendees"))
        meeting["attendees"] = []
        with self.assertRaises(merge.CompletedWithFailures):
            merge.upload(api, rows, TZ, None, "apply", include_owner=True)
        self.assertIn("every guest", Path("failed-events.json").read_text())

    def test_missing_email_description(self):
        Path("a.ics").write_text(a.replace("mailto:nobody@example.com", "urn:uuid:abc"))
        for event in self.rows()[0]["events"]:
            self.assertIn("Guest: urn:uuid:abc", event["description"])
            self.assertNotIn("attendees", event)

    def test_local_mapping(self):
        Path("a.ics").write_text(
            a.replace(
                "ATTENDEE:mailto:nobody@example.com",
                "ORGANIZER;CN=Host:urn:uuid:xyz\nATTENDEE;CN=Alex:urn:uuid:abc",
            )
        )
        self.rows()
        review = merge.json.loads(merge.REVIEW.read_text())
        self.assertEqual(len(review), 2)
        for item in review.values():
            item["email"] = item["name"] + "@example.org"
        merge.save(merge.REVIEW, review)
        for event in self.rows()[0]["events"]:
            self.assertEqual(event["organizer"]["email"], "Host@example.org")
            self.assertEqual(event["attendees"][0]["email"], "Alex@example.org")
        self.assertEqual(review, merge.json.loads(merge.REVIEW.read_text()))

    def test_local_only(self):
        Path("a.ics").write_text(
            a.replace(
                "ATTENDEE:mailto:", "ATTENDEE;CN=Alex:urn:uuid:abc\nATTENDEE:mailto:"
            )
        )
        self.rows()
        review = merge.json.loads(merge.REVIEW.read_text())
        next(iter(review.values()))["email"] = "LOCAL_ONLY"
        merge.save(merge.REVIEW, review)
        for event in self.rows()[0]["events"]:
            self.assertEqual(len(event["attendees"]), 1)
            self.assertNotIn("urn:uuid", str(event))

    def test_email_parameter(self):
        Path("a.ics").write_text(
            a.replace(
                "ATTENDEE:mailto:nobody@example.com",
                'ATTENDEE;EMAIL="mailto:alex@example.org":urn:uuid:abc',
            )
        )
        self.assertEqual(
            self.rows()[0]["events"][0]["attendees"][0]["email"], "alex@example.org"
        )

    @patch("merge.time.sleep")
    def test_mixed_guest_description(self, sleep):
        Path("a.ics").write_text(
            a.replace(
                "ATTENDEE:mailto:",
                "DESCRIPTION:Keep & save\nORGANIZER;CN=Host:urn:uuid:abc\nATTENDEE;CN=Alex <A>;PARTSTAT=TENTATIVE:urn:uuid:def\nATTENDEE:mailto:",
            )
        )
        rows = self.rows()
        api = Fake()
        merge.upload(api, rows, TZ, None, "sample", include_owner=True)
        meeting = next(e for e in api.events.values() if e.get("attendees"))
        for event in [*rows[0]["events"], meeting]:
            self.assertEqual(
                [g["email"] for g in event["attendees"]],
                ["nobody@example.com"]
                + (["mock@example.org"] if event is meeting else []),
            )
            self.assertNotIn("organizer", event)
            self.assertEqual(
                event["description"],
                "Keep &amp; save<br><br>Participants without email<br>Organizer: Host<br>Guest: Alex &lt;A&gt; (TENTATIVE)",
            )

    def test_audit_all_issues_no_writes(self):
        api = Fake()
        api.events["native"] = {"id": "native", "iCalUID": "one"}
        merge.upload(
            api,
            self.rows(),
            TZ,
            "a.ics",
            "audit",
            confirm=lambda _: self.fail(),
            include_owner=True,
        )
        report = merge.json.loads(Path("matching-review.json").read_text())
        self.assertEqual(
            [x["reason"] for x in report],
            [
                "primary UID found without matching occurrence",
                "other source overlaps a primary UID",
            ],
        )
        self.assertFalse(api.writes)
        self.assertFalse(merge.STATE.exists())
        with self.assertRaises(ValueError):
            merge.upload(api, self.rows(), TZ, "a.ics", "apply", include_owner=True)
        self.assertFalse(api.writes)

    def test_audit_missing_and_duplicate(self):
        api = Fake()
        for k in ("x", "y"):
            api.events[k] = {"id": k, "iCalUID": "one"}
        merge.upload(api, self.rows(), TZ, "b.ics", "audit", include_owner=True)
        reasons = [
            x["reason"]
            for x in merge.json.loads(Path("matching-review.json").read_text())
        ]
        self.assertIn("multiple exact primary matches", reasons)
        self.assertIn("primary UID absent", reasons)
        self.assertFalse(api.writes)

    @patch("merge.time.sleep")
    def test_reviewed_skip(self, sleep):
        api = Fake()
        api.events["native"] = {"id": "native", "iCalUID": "one", "etag": "event-etag"}
        rows = self.rows()
        merge.upload(api, rows, TZ, "a.ics", "audit", include_owner=True)
        Path("skip-reviewed.json").write_bytes(
            Path("matching-review.json").read_bytes()
        )
        for mode in ("sample", "apply", "verify"):
            merge.upload(
                api, rows, TZ, "a.ics", mode, skip_reviewed=True, include_owner=True
            )
            self.assertEqual(len(api.events), 2)
            self.assertIn(rows[1]["events"][1]["id"], api.events)
            self.assertNotIn(rows[1]["events"][0]["id"], api.events)
            self.assertNotIn(rows[0]["events"][1]["id"], api.events)
        with self.assertRaises(ValueError):
            merge.upload(api, rows, TZ, "a.ics", "apply", include_owner=True)

    def test_changed_review_blocks(self):
        api = Fake()
        rows = self.rows()
        merge.upload(api, rows, TZ, "a.ics", "audit", include_owner=True)
        Path("skip-reviewed.json").write_bytes(
            Path("matching-review.json").read_bytes()
        )
        api.events["native"] = {"id": "native", "iCalUID": "one"}
        with self.assertRaisesRegex(ValueError, "issues changed"):
            merge.upload(
                api, rows, TZ, "a.ics", "sample", skip_reviewed=True, include_owner=True
            )
        self.assertFalse(api.writes)
        self.assertFalse(merge.STATE.exists())

    def test_owner_roles(self):
        user = "test@example.com"
        for e in [
            {"iCalUID": "a", "organizer": {"email": user.upper()}},
            {
                "iCalUID": "b",
                "attendees": [{"email": user, "responseStatus": "declined"}],
            },
            {},
        ]:
            self.assertIs(merge.include_calendar_owner(e, user), e)
        e = {"iCalUID": "abc", "organizer": {"email": "other@example.com"}}
        added = merge.include_calendar_owner(e, user)
        self.assertEqual(
            added["attendees"], [{"email": user, "responseStatus": "needsAction"}]
        )
        self.assertNotIn("attendees", e)
        self.assertEqual(added["organizer"], e["organizer"])

    @patch("merge.time.sleep")
    def test_resume_owner_error(self, sleep):
        api = Fake()
        rows = self.rows()
        merge.save(
            merge.STATE,
            {"plan": merge.digest(["primary-v2", TZ, None, rows]), "id": api.cal["id"]},
        )
        api.events[rows[1]["events"][0]["id"]] = rows[1]["events"][0]
        with self.assertRaisesRegex(ValueError, "include-owner"):
            merge.upload(api, rows, TZ, None, "sample")
        self.assertFalse(api.writes)
        for _ in range(2):
            merge.upload(api, rows, TZ, None, "sample", include_owner=True)
            self.assertEqual(len(api.events), 2)
        meeting = next(e for e in api.events.values() if e.get("attendees"))
        self.assertEqual(
            meeting["attendees"][-1],
            {"email": "mock@example.org", "responseStatus": "needsAction"},
        )

    @patch("merge.time.sleep")
    def test_refresh_recolor(self, sleep):
        old = {"id": "e", "iCalUID": "u", "etag": "v1"}
        api = Mock()
        api.request.side_effect = [
            merge.StaleVersion(),
            dict(old, etag="v2", summary="changed"),
            {"eventLabelId": "blue"},
        ]
        self.assertTrue(merge.recolor_event(api, "/e", old, "blue"))
        self.assertEqual(api.request.call_args.kwargs["etag"], "v2")
        self.assertEqual(api.request.call_args.kwargs["body"], {"eventLabelId": "blue"})

    @patch("merge.time.sleep")
    def test_refresh_guards(self, sleep):
        old = {"id": "e", "iCalUID": "u", "etag": "v1"}
        for change in [
            {"status": "cancelled"},
            {"colorId": "7"},
            {"eventLabelId": "red"},
            {"iCalUID": "other"},
        ]:
            api = Mock()
            api.request.side_effect = [merge.StaleVersion(), dict(old, **change)]
            with self.assertRaises(RuntimeError):
                merge.recolor_event(api, "/e", old, "blue")
            self.assertEqual(api.request.call_count, 2)
        api = Mock()
        api.request.side_effect = [merge.StaleVersion(), dict(old, eventLabelId="blue")]
        self.assertFalse(merge.recolor_event(api, "/e", old, "blue"))

    @patch("merge.time.sleep")
    def test_calendar_refresh(self, sleep):
        cal = Fake().cal
        api = Mock()
        api.request.side_effect = [merge.StaleVersion(), dict(cal, etag="new"), {}]
        self.assertEqual(len(merge.update_labels(api, "/cal", cal, self.rows())), 3)
        self.assertEqual(api.request.call_args.kwargs["etag"], "new")

    def test_http_412(self):
        api = merge.Google.__new__(merge.Google)
        api.session = Mock()
        api.session.request.return_value = Mock(
            status_code=412, text="failedPrecondition"
        )
        with self.assertRaises(merge.StaleVersion):
            api.request(
                "/events/e", body={"eventLabelId": "blue"}, method="PATCH", etag="old"
            )
        with self.assertRaisesRegex(RuntimeError, "meeting import"):
            api.request("/events/import", body={"iCalUID": "x"})

    @patch("merge.time.sleep")
    def test_preserve_gmail_resume(self, sleep):
        api = Fake()
        Path("b.ics").write_text(b.replace("UID:one", "UID:trip"))
        rows = self.rows()
        original = {
            "id": "mail",
            "iCalUID": "one",
            "eventType": "fromGmail",
            "visibility": "private",
            "eventLabelId": "existing",
            "attendees": [{"email": "test@example.org"}],
        }
        api.events["mail"] = dict(original)
        api.events["exception"] = {
            "id": "exception",
            "iCalUID": "one",
            "eventType": "default",
            "etag": "event-etag",
            "originalStartTime": {"dateTime": "2026-11-01T18:00:00-08:00"},
        }
        merge.save(
            merge.STATE,
            {
                "plan": merge.digest(["primary-v2", TZ, "a.ics", rows]),
                "id": api.cal["id"],
            },
        )
        for mode in ("apply", "verify", "apply"):
            merge.upload(api, rows, TZ, "a.ics", mode, include_owner=True)
            self.assertEqual(api.events["mail"], original)
            self.assertEqual(
                api.events["exception"]["eventLabelId"], rows[0]["label"]["id"]
            )
            self.assertEqual(len(api.events), 4)
        self.assertFalse(any(path.endswith("/mail") for path, _, _ in api.writes))

    def test_inventory_fetches_event_type(self):
        api = Mock()
        api.request.return_value = {"items": []}
        merge.inventory(api, "/events")
        self.assertIn("eventType", api.request.call_args.kwargs["fields"])

    @patch("merge.time.sleep")
    def test_continue_then_retry(self, sleep):
        api = Fake()
        rows = self.rows()
        original = api.request

        def fail_two(path="", body=None, **kwargs):
            if path.endswith("/import") and body:
                raise RuntimeError("Google HTTP 400 invalid guest")
            return original(path, body=body, **kwargs)

        api.request = fail_two
        with self.assertRaises(merge.CompletedWithFailures):
            merge.upload(api, rows, TZ, None, "apply", include_owner=True)
        self.assertEqual(len(api.events), 2)
        self.assertEqual(len(Path("event-errors.jsonl").read_text().splitlines()), 2)
        failures = merge.json.loads(Path("failed-events.json").read_text())
        self.assertEqual(len(failures), 2)
        self.assertIn("invalid guest", failures[0]["error"])
        api.request = original
        merge.upload(api, rows, TZ, None, "apply", include_owner=True)
        self.assertEqual(len(api.events), 4)
        self.assertEqual(merge.json.loads(Path("failed-events.json").read_text()), [])

    @patch("merge.time.sleep")
    def test_failure_after_write(self, sleep):
        api = Fake()
        original = api.request

        def post_error(path="", body=None, **kwargs):
            result = original(path, body=body, **kwargs)
            if path.endswith("/import"):
                raise RuntimeError("ambiguous result")
            return result

        api.request = post_error
        merge.upload(api, self.rows(), TZ, None, "apply", include_owner=True)
        self.assertEqual(len(api.events), 4)
        self.assertEqual(merge.json.loads(Path("failed-events.json").read_text()), [])

    @patch("merge.time.sleep")
    def test_quota_stops(self, sleep):
        api = merge.Google.__new__(merge.Google)
        api.session = Mock()
        api.session.request.return_value = Mock(status_code=429, ok=False, text="quota")
        with self.assertRaises(merge.SystemFailure):
            api.request("/events/import", body={"iCalUID": "x"})

    @patch("merge.time.sleep")
    def test_continue_failed_recolor(self, sleep):
        api = Fake()
        Path("b.ics").write_text(b.replace("UID:one", "UID:trip"))
        api.events["native"] = {"id": "native", "iCalUID": "one"}
        api.events["exception"] = {
            "id": "exception",
            "iCalUID": "one",
            "etag": "event-etag",
            "originalStartTime": {"dateTime": "2026-11-01T18:00:00-08:00"},
        }
        with self.assertRaises(merge.CompletedWithFailures):
            merge.upload(api, self.rows(), TZ, "a.ics", "apply", include_owner=True)
        self.assertEqual(len(api.events), 4)
        self.assertEqual(
            merge.json.loads(Path("failed-events.json").read_text())[0]["operation"],
            "recolor",
        )

    def test_eight_workers_independent_sessions_and_shared_gate(self):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.credentials import Credentials

        api = merge.Google.__new__(merge.Google)
        api.gate = merge.RequestGate()
        credentials = merge.SharedCredentials(Credentials("mock-token"))
        api.session = self.enterContext(AuthorizedSession(credentials))
        events = [
            {
                "id": str(i),
                "eventLabelId": "a",
                "extendedProperties": {"private": {"appleSource": "fake"}},
            }
            for i in range(16)
        ]
        actions = {e["id"]: ("insert", e["id"]) for e in events}
        barrier = threading.Barrier(8, timeout=6)
        sessions = {}
        completed = []
        sent = []
        lock = threading.Lock()

        def send(session, request, **kwargs):
            payload = merge.json.loads(request.body)
            self.assertEqual(request.headers["authorization"], "Bearer mock-token")
            with lock:
                sent.append(payload["id"])
                sessions.setdefault(threading.get_ident(), set()).add(session)
            barrier.wait()
            return reply(data=payload)

        def complete(event, future):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertTrue(future.result())
            completed.append(event["id"])

        with (
            patch("requests.Session.send", send),
            patch.object(api.gate, "acquire", wraps=api.gate.acquire) as starts,
        ):
            merge.write_pending(api, "/cal/events", {}, actions, events, 8, complete)
        self.assertEqual(starts.call_count, 16)
        self.assertCountEqual(sent, actions.keys())
        self.assertCountEqual(completed, actions.keys())
        self.assertEqual(len(sessions), 8)
        self.assertTrue(all(len(values) == 1 for values in sessions.values()))
        clients = set.union(*sessions.values())
        self.assertEqual(len(clients), 8)
        self.assertNotIn(api.session, clients)
        self.assertTrue(all(s.credentials is credentials for s in clients))

    def test_series_recolors_are_ordered_with_parallel_writes(self):
        api = Fake()
        existing = {
            "series": {"id": "series"},
            "instance": {"id": "instance", "recurringEventId": "series"},
            "other": {"id": "other"},
        }
        actions = {i: ("recolor", i) for i in existing}
        barrier = threading.Barrier(2, timeout=3)
        master_done = threading.Event()

        def write(client, path, inventory, event, action, eid):
            if eid == "instance":
                self.assertTrue(master_done.is_set())
            else:
                barrier.wait()
                if eid == "series":
                    master_done.set()
            return True

        with patch("merge.write_event", write):
            merge.write_pending(
                api,
                "/events",
                existing,
                actions,
                list(existing.values()),
                4,
                lambda e, f: f.result(),
            )

    def test_concurrent_failures_logged_once_and_resumed_serially(self):
        api = Fake()
        rows = self.rows()
        barrier = threading.Barrier(4, timeout=3)
        original = api.request

        def request(path="", body=None, **kwargs):
            if "/events" in path and body:
                barrier.wait()
                raise RuntimeError("test rejection")
            return original(path, body=body, **kwargs)

        api.request = request
        with self.assertRaises(merge.CompletedWithFailures):
            merge.upload(api, rows, TZ, None, "apply", include_owner=True)
        errors = [merge.json.loads(line) for line in merge.LOG.read_text().splitlines()]
        ids = [event["id"] for row in rows for event in row["events"]]
        self.assertCountEqual([e["record"] for e in errors], ids)
        self.assertEqual(
            len(merge.json.loads(Path("failed-events.json").read_text())), 4
        )
        api.request = original
        merge.upload(api, rows, TZ, None, "apply", include_owner=True, threads=1)
        self.assertEqual(len(api.events), 4)
        before = len(api.writes)
        merge.upload(api, rows, TZ, None, "apply", include_owner=True, threads=8)
        self.assertEqual(len(api.writes), before)
        self.assertEqual(merge.json.loads(Path("failed-events.json").read_text()), [])

    def test_fatal_failure_wakes_waiting_peer_and_stops_scheduling(self):
        api = Fake()
        api.gate = merge.RequestGate()
        barrier = threading.Barrier(2, timeout=3)
        started = []

        def write(*args):
            started.append(args[-1])
            barrier.wait()
            if args[-1] == "0":
                raise merge.SystemFailure("quota exhausted")
            api.gate.sleep(4)
            self.fail("worker was not interrupted")

        events = [{"id": str(i)} for i in range(20)]
        actions = {e["id"]: ("insert", e["id"]) for e in events}
        with (
            patch("merge.write_event", write),
            self.assertRaisesRegex(merge.SystemFailure, "quota exhausted"),
        ):
            merge.write_pending(
                api, "/events", {}, actions, events, 2, lambda e, f: f.result()
            )
        self.assertCountEqual(started, ["0", "1"])
        self.assertTrue(api.gate.stopped.is_set())

    def test_duplicate_destinations_rejected_before_writes(self):
        api = Fake()
        rows = self.rows()
        rows[0]["events"].append(rows[0]["events"][0])
        with self.assertRaisesRegex(ValueError, "Duplicate destination"):
            merge.upload(api, rows, TZ, None, "apply", include_owner=True)
        self.assertFalse(api.writes)

    def test_thread_flag(self):
        argv = ["merge.py", "apply", "--tz", TZ, "--primary-not-exported"]
        with (
            patch.object(merge.sys, "argv", argv),
            patch("merge.plan", return_value=([], {}, [])),
            patch("merge.preview"),
            patch("merge.Google"),
            patch("merge.upload") as upload,
            patch("merge.sys.stderr", io.StringIO()),
        ):
            merge.migrate()
            self.assertEqual(upload.call_args.kwargs["threads"], 4)
            argv.extend(["--threads", "8"])
            merge.migrate()
            self.assertEqual(upload.call_args.kwargs["threads"], 8)
            for arg in ["0", "-1", "x"]:
                argv[-1] = arg
                with self.assertRaises(SystemExit):
                    merge.migrate()
            self.assertEqual(upload.call_count, 2)

    def test_eta(self):
        with (
            patch("merge.sys.stderr", io.StringIO()) as stream,
            patch("merge.time.monotonic", side_effect=[0, 10]),
        ):
            merge.Progress(200).show(100, 2)
            self.assertIn("ETA 00:00:10", stream.getvalue())
            self.assertNotIn("\r", stream.getvalue())
            self.assertTrue(stream.getvalue().endswith("errors 2\n"))

    def test_progress_overwrites_longer_initial_eta(self):
        with (
            patch("merge.sys.stderr", io.StringIO()) as stream,
            patch.object(stream, "isatty", return_value=True),
            patch("merge.time.monotonic", side_effect=[0, 0, 56, 7200]),
        ):
            progress = merge.Progress(9981)
            progress.show(0, 0)
            progress.show(82, 13)
            progress.show(9981, 13)

        # A carriage return moves the cursor but leaves the old suffix visible.
        _, initial, update, final = stream.getvalue().split("\r")
        self.assertIn("ETA calculating", initial)
        visible = update + initial[len(update) :]
        self.assertIn("82/9981", visible)
        self.assertTrue(visible.rstrip().endswith("errors 13"), visible)
        self.assertTrue(final.endswith("\n"))
        self.assertIn("100.0%", final)

    def test_killed_error_writer(self):
        import subprocess, sys

        code = r"""
import sys,os
sys.path.insert(0,sys.argv[1])
import requests

import merge
real=merge.os.replace
def replace(src,dst):
    if dst==merge.LOG:
        if sys.argv[2]=="before": os._exit(77)
        real(src,dst)
        os._exit(77)
    real(src,dst)
merge.os.replace=replace
original=merge.os.fdopen
class Partial:
    def __init__(self,f):
        self.f=f
    def __enter__(self):return self
    def __exit__(self,*args):self.f.close()
    def write(self,data):
        self.f.write(data[:len(data)//2])
        self.f.flush()
        os._exit(77)
def open_file(fd,mode):
    f=original(fd,mode)
    if sys.argv[2]=="mid" and merge.PENDING.exists():return Partial(f)
    return f
merge.os.fdopen=open_file
with merge.single_writer():
    merge.append_error({"error":"new"})
"""
        for stage in ("before", "mid", "after"):
            merge.LOG.write_bytes(b'{"error":"old"}\n')
            proc = subprocess.run(
                [sys.executable, "-c", code, str(Path(merge.__file__).parent), stage]
            )
            self.assertEqual(proc.returncode, 77)
            self.assertTrue(merge.PENDING.exists())
            previous = [
                merge.json.loads(x)["error"]
                for x in merge.LOG.read_bytes().splitlines()
            ]
            self.assertEqual(previous, ["old", "new"] if stage == "after" else ["old"])
            with merge.single_writer():
                merge.recover_error()
                self.assertFalse(merge.PENDING.exists())
            self.assertEqual(
                [
                    merge.json.loads(x)["error"]
                    for x in merge.LOG.read_bytes().splitlines()
                ],
                ["old", "new"],
            )

    def test_atomic_report_write_failure(self):
        report = Path("failed-events.json")
        merge.save(report, [1])
        with (
            patch("merge.os.replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            merge.save(report, [2])
        self.assertEqual(merge.json.loads(report.read_bytes()), [1])

    def test_summary_redaction(self):

        data = [
            {
                "error": 'Google HTTP 400 {"reason":"private@example.com"}',
                "summary": "SECRET",
            },
            {"error": 'Google HTTP 403 {"reason":"forbiddenForNonOrganizer"}'},
            {"error": "SECRET", "stage": "verify"},
        ]
        for item in data:
            merge.append_error(item)
        merge.save(Path("failed-events.json"), data)
        for unresolved in (False, True):
            with patch("merge.sys.stdout", io.StringIO()) as stream:
                merge.summarize_errors(unresolved)
                text = stream.getvalue()
                self.assertNotIn("private", text)
                self.assertNotIn("SECRET", text)
                self.assertIn("HTTP 403 / forbiddenForNonOrganizer", text)

    def test_partial_legacy_line(self):
        merge.LOG.write_bytes(b'{"error":"ok"}\n{"erro')
        merge.append_error({"error": "new"})
        self.assertEqual(
            merge.LOG.read_bytes().splitlines(),
            [b'{"error":"ok"}', b'{"erro', b'{"error": "new"}'],
        )

    @unittest.skipUnless(os.name == "posix", "POSIX lock")
    def test_writers_locked(self):
        with merge.single_writer():
            with self.assertRaises(SystemExit), merge.single_writer():
                self.fail("second writer entered")

    @patch("merge.time.sleep")
    def test_resume_with_one_new_absent_primary(self, sleep):
        api = Fake()
        rows = self.rows()
        skip = Path("skip-reviewed.json")

        def run(mode="apply", **kwargs):
            merge.upload(
                api,
                rows,
                TZ,
                "a.ics",
                mode,
                skip_reviewed=True,
                include_owner=True,
                **kwargs,
            )

        rows[1]["events"][0]["extendedProperties"]["private"]["sourceUIDHash"] = (
            merge.digest("other")
        )
        # One missing occurrence initially, then one more missing event during resume.
        api.events["native"] = {"id": "native", "iCalUID": "one", "etag": "event-etag"}
        api.events["second"] = {"id": "second", "iCalUID": "two", "etag": "event-etag"}
        rows[0]["events"].append(rows[1]["events"].pop())
        merge.upload(api, rows, TZ, "a.ics", "audit")
        skip.write_bytes(Path("matching-review.json").read_bytes())
        initial = skip.read_bytes()
        run("sample")
        old = merge.STATE.read_bytes()
        del api.events["second"]
        count = len(api.writes)
        with self.assertRaisesRegex(ValueError, "issues changed"):
            run()
        with self.assertRaisesRegex(ValueError, "declined"):
            run(review_new=lambda items: False)
        run(review_new=lambda items: True, confirm=lambda _: False)
        self.assertEqual(old, merge.STATE.read_bytes())
        self.assertEqual(count, len(api.writes))
        callback = Mock(return_value=True)
        run(review_new=callback)
        self.assertEqual(len(callback.call_args.args[0]), 1)
        self.assertEqual(skip.read_bytes(), initial)
        self.assertEqual(
            merge.json.loads(old)["plan"],
            merge.json.loads(merge.STATE.read_bytes())["plan"],
        )
        run("verify")
        run()
        self.assertNotIn("second", api.events)
        api.events["second"] = {"id": "second", "iCalUID": "two"}
        with self.assertRaisesRegex(ValueError, "disappeared"):
            run(review_new=callback)
        self.assertEqual(callback.call_count, 1)


def reply(status=200, data=None, retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    res = Mock(status_code=status, headers=headers, text=merge.json.dumps(data))
    res.json.return_value = data
    return res


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.api = merge.Google.__new__(merge.Google)
        self.api.session = Mock()
        self.send = self.api.session.request
        self.sleep = self.enterContext(patch("merge.time.sleep"))
        self.enterContext(patch("merge.random.random", return_value=0.25))
        self.stderr = self.enterContext(patch("merge.sys.stderr"))

    def methods(self):
        return [call.args[0] for call in self.send.call_args_list]

    def delays(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def test_limits_on_reads_and_all_writes(self):
        for path, kwargs in [
            ("/primary", {}),
            ("/cal/events", {"pageToken": "private"}),
            ("/cal/events", {"body": {"id": "private"}, "sendUpdates": "none"}),
            ("/cal/events/import", {"body": {"iCalUID": "private"}}),
            (
                "/cal/events/private",
                {"body": {"eventLabelId": "red"}, "method": "PATCH", "etag": "v1"},
            ),
            (
                "/cal",
                {"body": {"labelProperties": {}}, "method": "PATCH", "etag": "v2"},
            ),
        ]:
            with self.subTest(path=path):
                self.sleep.reset_mock()
                self.send.reset_mock()
                self.send.side_effect = [
                    reply(429, retry_after="9"),
                    reply(
                        403,
                        {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}},
                    ),
                    reply(
                        403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
                    ),
                    reply(data={"id": "ok"}),
                ]
                self.assertEqual(self.api.request(path, **kwargs), {"id": "ok"})
                self.assertEqual(self.delays(), [9, 2.25, 4.25])
                self.assertEqual(self.send.call_args_list, [self.send.call_args] * 4)
                self.assertNotIn("private", str(self.stderr.mock_calls))

    def test_read_outage_bounded(self):
        self.send.side_effect = requests.ReadTimeout()
        with self.assertRaises(merge.SystemFailure):
            self.api.request("/primary")
        self.assertEqual(self.send.call_count, 8)
        self.assertEqual(self.delays(), [1.25, 2.25, 4.25, 8.25, 16.25, 32.25, 64.25])

    def test_read_recovers(self):
        self.send.side_effect = [
            requests.ConnectionError(),
            reply(503, retry_after="bad"),
            requests.ReadTimeout(),
            reply(data={"id": "ok"}),
        ]
        self.assertEqual(self.api.request("/cal"), {"id": "ok"})
        self.assertEqual(self.delays(), [1.25, 2.25, 4.25])

    def test_http_date(self):
        with patch("merge.datetime") as clock:
            from datetime import datetime

            clock.now.return_value = datetime(2026, 1, 1, tzinfo=merge.UTC)
            self.assertEqual(
                merge.retry_after_seconds(
                    reply(429, retry_after="Thu, 01 Jan 2026 00:00:35 GMT")
                ),
                35,
            )

    def test_permanent_errors_without_retry(self):
        for status, reason, error in [
            (400, "invalid", RuntimeError),
            (401, "authError", merge.SystemFailure),
            (403, "forbidden", merge.SystemFailure),
            (403, "dailyLimitExceeded", merge.SystemFailure),
        ]:
            self.send.return_value = reply(status, {"reason": reason})
            with self.assertRaises(error):
                self.api.request("/cal/events/import", body={"iCalUID": "x"})
        self.sleep.assert_not_called()

    def test_recolor_lost_response(self):
        old = {"id": "event", "etag": "v1", "iCalUID": "uid"}
        self.send.side_effect = [
            requests.ReadTimeout(),
            reply(data=dict(old, etag="v2", eventLabelId="red")),
        ]
        merge.recolor_event(self.api, "/cal/events/event", old, "red")
        self.assertEqual(self.methods(), ["PATCH", "GET"])
        self.assertEqual(self.delays(), [1.25])

    def test_recolor_refreshes_before_retry(self):
        old = {"id": "event", "etag": "v1", "iCalUID": "uid"}
        self.send.side_effect = [
            reply(503, retry_after="10"),
            reply(data=dict(old, etag="v2")),
            reply(data={"eventLabelId": "blue"}),
        ]
        self.assertTrue(merge.recolor_event(self.api, "/cal/events/event", old, "blue"))
        self.assertEqual(self.methods(), ["PATCH", "GET", "PATCH"])
        self.assertEqual(self.send.call_args.kwargs["headers"], {"If-Match": "v2"})
        self.assertEqual(self.delays(), [10])

    def test_recolor_respects_concurrent_edit(self):
        old = {"id": "event", "etag": "v1"}
        self.send.side_effect = [
            requests.ReadTimeout(),
            reply(data=dict(old, etag="v2", colorId="7")),
        ]
        with self.assertRaisesRegex(RuntimeError, "color changed"):
            merge.recolor_event(self.api, "/cal/events/event", old, "red")
        self.assertEqual(self.methods(), ["PATCH", "GET"])

    def test_label_update_final_response_lost(self):
        cal = {"id": "cal", "etag": "v1"}
        label = {"id": "blue", "name": "Blue", "backgroundColor": "#112233"}
        changed = dict(cal, etag="v2", labelProperties={"eventLabels": [label]})
        self.send.side_effect = [
            requests.ReadTimeout(),
            reply(data=cal),
            requests.ReadTimeout(),
            reply(data=cal),
            requests.ReadTimeout(),
            reply(data=changed),
        ]
        self.assertEqual(
            merge.update_labels(self.api, "/cal", cal, [{"label": label}]), [label]
        )
        self.assertEqual(self.methods(), ["PATCH", "GET"] * 3)
        self.assertEqual(self.delays(), [1.25, 2.25, 4.25])

    def test_insert_committed(self):
        body = {"id": "stable"}
        self.send.side_effect = [requests.ReadTimeout(), reply(data=body)]
        self.assertEqual(self.api.request("/cal/events", body=body), body)
        self.assertEqual(self.methods(), ["POST", "GET"])
        self.assertTrue(self.send.call_args.args[1].endswith("/cal/events/stable"))

    def test_insert_missing_then_conflict(self):
        body = {"id": "stable"}
        self.send.side_effect = [
            requests.ReadTimeout(),
            reply(404),
            reply(409),
            reply(data=body),
        ]
        self.assertEqual(self.api.request("/cal/events", body=body), body)
        self.assertEqual(self.methods(), ["POST", "GET", "POST", "GET"])
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[2])

    def test_meeting_recovery_with_pagination(self):
        body = {"iCalUID": "uid"}
        copy = dict(body, id="google")
        self.send.side_effect = [
            requests.ConnectTimeout(),
            requests.ReadTimeout(),
            reply(data={}),
            reply(data={"nextPageToken": "p"}),
            reply(data={"items": [copy]}),
        ]
        self.assertEqual(self.api.request("/cal/events/import", body=body), copy)
        self.assertEqual(self.methods(), ["POST", "POST", "GET", "GET", "GET"])
        self.assertEqual(self.send.call_args.kwargs["params"]["iCalUID"], "uid")
        self.assertEqual(self.send.call_args.kwargs["params"]["pageToken"], "p")

    def test_uncertain_meeting_no_replay(self):
        self.send.side_effect = [
            reply(504),
            reply(data={}),
            reply(data={}),
            reply(data={}),
        ]
        with self.assertRaisesRegex(RuntimeError, "Unconfirmed meeting import") as ctx:
            self.api.request("/cal/events/import", body={"iCalUID": "uid"})
        self.assertNotIsInstance(ctx.exception, merge.SystemFailure)
        self.assertEqual(self.methods(), ["POST", "GET", "GET", "GET"])
        self.assertEqual(self.delays(), [1.25, 2.25, 4.25])

    def test_cooldown_after_lost_insert_retries_only_lookup(self):
        self.api.cooldowns = 2
        event = {"id": "stable"}
        self.send.side_effect = [
            requests.ReadTimeout(),
            *[requests.ConnectionError() for _ in range(9)],
            reply(data=event),
        ]
        self.assertEqual(self.api.request("/cal/events", body=event), event)
        self.assertEqual(self.methods(), ["POST"] + ["GET"] * 10)
        calls = self.send.call_args_list[1:]
        self.assertEqual(calls, [calls[0]] * 10)
        self.assertTrue(calls[0].args[1].endswith("/cal/events/stable"))
        self.assertEqual(self.delays()[-3:], [64.25, 900, 900])
        self.assertIn("GET cooldown 2/2", str(self.stderr.mock_calls))
        self.assertNotIn("stable", str(self.stderr.mock_calls))

    def test_cooldown_during_meeting_lookup(self):
        self.api.cooldowns = 1
        body = {"iCalUID": "uid"}
        copy = dict(body, id="assigned")
        self.send.side_effect = [
            requests.ReadTimeout(),
            *[reply(503) for _ in range(8)],
            reply(data={"items": [copy]}),
        ]
        self.assertEqual(self.api.request("/cal/events/import", body=body), copy)
        self.assertEqual(self.methods(), ["POST"] + ["GET"] * 9)
        self.assertEqual(self.delays()[-1], 900)

    def test_cooldown_respects_retry_after_and_resets_per_request(self):
        self.api.cooldowns = 1
        for _ in range(2):
            self.send.side_effect = [reply(429)] * 7 + [
                reply(429, retry_after="1200"),
                reply(data={"id": "ok"}),
            ]
            self.assertEqual(
                self.api.request("/cal/events/import", body={"iCalUID": "uid"}),
                {"id": "ok"},
            )
        self.assertEqual(self.delays().count(1200), 2)
        self.assertEqual(self.send.call_args_list, [self.send.call_args] * 18)

    def test_cooldowns_exhausted(self):
        self.api.cooldowns = 2
        self.send.side_effect = requests.ConnectionError()
        with self.assertRaisesRegex(merge.SystemFailure, "Retry limit reached for GET"):
            self.api.request("/cal/events")
        self.assertEqual(self.send.call_count, 10)
        self.assertEqual(self.delays()[-3:], [64.25, 900, 900])

    def test_permanent_failure_during_cooldown(self):
        self.api.cooldowns = 32
        self.send.side_effect = [reply(429)] * 8 + [reply(401)]
        with self.assertRaisesRegex(merge.SystemFailure, "401"):
            self.api.request("/primary")
        self.assertEqual(self.delays().count(900), 1)

    def test_refresh_transport_outage_during_cooldown(self):
        from google.auth.exceptions import TransportError

        self.api.cooldowns = 2
        failure = TransportError("refresh failed")
        failure.__cause__ = requests.ConnectionError()
        self.send.side_effect = [reply(503)] * 8 + [failure, reply(data={"id": "ok"})]
        self.assertEqual(self.api.request("/primary"), {"id": "ok"})
        self.assertEqual(self.delays()[-2:], [900, 900])
        failure.__cause__ = requests.exceptions.SSLError()
        self.send.side_effect = failure
        with self.assertRaises(TransportError):
            self.api.request("/primary")
        self.assertEqual(self.send.call_count, 11)

    def test_cli_cooldowns(self):
        argv = [
            "merge.py",
            "apply",
            "--tz",
            TZ,
            "--primary-source",
            "a.ics",
            "--skip-reviewed",
            "--include-owner",
            "--review-new",
            "--cooldowns",
            "32",
        ]
        with (
            patch.object(merge.sys, "argv", argv),
            patch("merge.plan", return_value=([], {}, [])),
            patch("merge.preview"),
            patch("merge.Google") as google,
            patch("merge.upload") as upload,
        ):
            merge.migrate()
            self.assertEqual(upload.call_args.args[0].cooldowns, 32)
            argv[-1] = "-1"
            with self.assertRaises(SystemExit):
                merge.migrate()
            google.assert_called_once()

    def test_global_request_pacing_throttle_and_recovery(self):
        clock = [0.0]

        def advance(seconds):
            clock[0] += seconds

        gate = merge.RequestGate()
        with (
            patch("merge.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(gate, "sleep", side_effect=advance),
        ):
            gate.acquire()
            gate.acquire()
            self.assertEqual(clock[0], merge.MIN_INTERVAL)
            gate.throttle(10)
            gate.throttle(5)
            gate.acquire()
            self.assertEqual(clock[0], 10 + merge.MIN_INTERVAL)
            self.assertEqual(gate.interval, 2 * merge.MIN_INTERVAL)
            gate.acquire()
            self.assertEqual(clock[0], 10 + 3 * merge.MIN_INTERVAL)
            for _ in range(20):
                gate.success()
            self.assertLess(gate.interval, 2 * merge.MIN_INTERVAL)
            for _ in range(100):
                gate.success()
            self.assertEqual(gate.interval, merge.MIN_INTERVAL)

    def test_limit_responses_slow_all_clients(self):
        for code in (403, 429):
            self.api.gate = Mock()
            self.send.side_effect = [
                reply(code, {"reason": "rateLimitExceeded"}, retry_after="27"),
                reply(data={"id": "ok"}),
            ]
            self.api.request("/cal/events", body={"id": "new"})
            self.api.gate.throttle.assert_called_once_with(27)
            self.assertEqual(self.api.gate.acquire.call_count, 2)
            self.api.gate.success.assert_called_once()

    def test_rate_limit_cooldown_pauses_all_workers(self):
        self.api.gate = Mock()
        self.api.cooldowns = 1
        self.send.side_effect = [reply(429)] * 8 + [reply(data={})]
        self.api.request("/cal/events")
        self.api.gate.throttle.assert_called_with(900)
        self.api.gate.sleep.assert_called_with(900)


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        Path("exports").mkdir()
        Path("exports/secret-source.ics").write_text(a)
        Path("exports/trips.ics").write_text(b.replace("UID:one", "UID:trip"))
        self.rows, _, errors = merge.plan(Path("exports"), TZ)
        self.assertFalse(errors)
        self.meeting, self.exception = self.rows[0]["events"]
        self.trip, self.lunch = self.rows[1]["events"]
        self.owner = "private-owner@example.com"
        self.state = {
            "id": self.owner,
            "plan": merge.digest(["primary-v2", TZ, None, self.rows]),
        }
        merge.save(merge.STATE, self.state)
        self.args = [
            "merge.py",
            "diagnose",
            "--tz",
            TZ,
            "--primary-not-exported",
            "--include-owner",
        ]
        self.api = Mock()
        self.out = io.StringIO()

    def log(self, event, operation="insert", run="latest"):
        merge.append_error(
            {
                "record": event["id"],
                "operation": operation,
                "run": run,
                "error": "Private error text",
                "summary": "Private title",
            }
        )

    def invoke(self, *flags):
        with (
            patch.object(merge.sys, "argv", self.args + list(flags)),
            patch.object(merge.sys, "stdout", self.out),
            patch.object(merge.sys, "stderr", self.out),
            patch("merge.Google", return_value=self.api) as google,
        ):
            merge.main()
        return google

    def snapshot(self):
        return {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in Path(".").rglob("*")
            if p.is_file()
        }

    def test_diagnose_old_empty_failures_offline(self):
        self.meeting["recurrence"] = [
            "RRULE:FREQ=DAILY;COUNT=1",
            "EXDATE:20261026T010000Z",
        ]
        self.state["plan"] = merge.plan_identity(self.rows, TZ, None, False)[0]
        merge.save(merge.STATE, self.state)
        self.log(self.meeting)
        before = self.snapshot()
        with patch("merge.plan", return_value=(self.rows, {}, [])):
            self.invoke().assert_not_called()
        self.assertIn("Empty recurring series — safely skipped: 1", self.out.getvalue())
        self.assertEqual(self.snapshot(), before)

    def test_cancelled_profiles(self):
        for event in (self.meeting, self.exception, self.trip, self.lunch):
            self.log(event)
        self.api.request.side_effect = [
            {"id": self.owner},
            {
                "items": [
                    dict(self.meeting, status="cancelled"),
                    dict(
                        id=self.exception["id"],
                        status="cancelled",
                        recurringEventId="hidden",
                    ),
                    dict(
                        id=self.trip["id"],
                        status="cancelled",
                        description="secret-description",
                    ),
                    dict(id=self.lunch["id"], status="cancelled"),
                ]
            },
        ]
        self.invoke()
        output = self.out.getvalue()
        for key in ("summary", "start", "end", "description", "location", "recurrence"):
            self.assertIn(key, self.api.request.call_args.kwargs["fields"])
        for phrase in (
            "cancelled or deleted (4)",
            "Recurring series masters: 1",
            "Edited occurrences: 1",
            "Standalone events: 2",
            "All-day: 1",
            "Timed: 3",
            "1  Title matches plan",
            "1  Start and end match plan",
            "1  Partial event details",
            "1  Deletion marker only",
            "1  Metadata only",
            "1  Linked to a Google recurring series",
        ):
            self.assertIn(phrase, output)
        for secret in ("hidden", "secret-description", "Dinner", self.owner, "2026"):
            self.assertNotIn(secret, output)

    def test_diagnostic_history(self):
        zone = merge.ZoneInfo(TZ)

        def check(event, date):
            return merge.historical(event, merge.datetime.fromisoformat(date), zone)

        self.assertFalse(check(self.meeting, "2026-12-01T00:00:00Z"))
        self.assertTrue(check(self.meeting, "2027-01-01T00:00:00Z"))
        self.assertFalse(check(self.trip, "2026-11-26T07:59:59Z"))
        self.assertTrue(check(self.trip, "2026-11-26T08:00:00Z"))
        self.assertFalse(
            check(
                dict(self.trip, recurrence=["RRULE:FREQ=YEARLY"]),
                "2027-01-01T00:00:00Z",
            )
        )
        series = dict(
            self.trip,
            recurrence=["RDATE;VALUE=DATE:20271123", "EXDATE;VALUE=DATE:20271123"],
        )
        self.assertTrue(check(series, "2027-01-01T00:00:00Z"))
        self.assertIsNone(
            check(
                dict(self.trip, recurrence=["EXRULE:FREQ=DAILY"]),
                "2027-01-01T00:00:00Z",
            )
        )

    def test_tentative_orphan(self):
        with patch("merge.sys.stdout", self.out):
            merge.diagnostic_profile(
                "test",
                [(dict(self.exception, status="tentative"), None)],
                set(),
                merge.datetime(2030, 1, 1, tzinfo=merge.UTC),
                merge.ZoneInfo(TZ),
            )
        for phrase in (
            "Tentative: 1",
            "Occurrences recovered without master: 1",
            "Exclusively historical: yes",
        ):
            self.assertIn(phrase, self.out.getvalue())

    def test_live_readonly_with_lock_held(self):
        self.log(self.exception, run="previous")
        for e in [self.trip, self.lunch, self.meeting, self.meeting]:
            self.log(e)
        meeting = merge.include_calendar_owner(self.meeting, self.owner)
        self.api.request.side_effect = [
            {"id": self.owner},
            {
                "items": [
                    dict(meeting, id="google-server-id"),
                    dict(self.trip, eventLabelId="other", extendedProperties={}),
                ],
                "nextPageToken": "page2",
            },
            {"items": [{"id": self.lunch["id"], "status": "cancelled"}]},
        ]
        with merge.single_writer():
            merge.PENDING.write_bytes(b"uncommitted")
            before = self.snapshot()
            with (
                patch("merge.save", side_effect=AssertionError),
                patch("merge.single_writer", side_effect=AssertionError),
            ):
                self.invoke().assert_called_once_with(readonly=True)
            self.assertEqual(before, self.snapshot())
        self.assertEqual(self.api.request.call_count, 3)
        self.api.session.close.assert_called_once()
        for call in self.api.request.call_args_list:
            self.assertEqual(len(call.args), 1)
            self.assertNotIn("body", call.kwargs)
            self.assertEqual(call.kwargs.get("method", "GET"), "GET")
        self.assertEqual(self.api.request.call_args.kwargs["pageToken"], "page2")
        self.assertEqual(self.api.request.call_args.kwargs["showDeleted"], "true")
        out = self.out.getvalue()
        for expected in [
            "distinct records: 3",
            "Now passing verification: 1",
            "Still unresolved: 2",
            "Color label differs",
            "Source filename metadata missing",
            "Cancelled or deleted",
            "error is being saved",
        ]:
            self.assertIn(expected, out)
        for private in [
            self.owner,
            self.trip["id"],
            "Private title",
            "Private error",
            "google-server-id",
            "secret-source",
            "trips.ics",
            "2026",
            "nobody@example.com",
            "Dinner",
            "Trip",
        ]:
            self.assertNotIn(private, out)

    def test_saved_exclusions_and_primary_occurrence(self):
        self.args.remove("--primary-not-exported")
        self.args.extend(["--primary-source", "secret-source.ics", "--skip-reviewed"])
        merge.save(Path("skip-reviewed.json"), [{"record": "skipped"}])
        fingerprint, _ = merge.plan_identity(self.rows, TZ, "secret-source.ics", True)
        merge.save(
            merge.STATE,
            dict(self.state, plan=fingerprint, additional_exclusions={"another": "x"}),
        )
        self.log(self.trip)
        merge.save(
            Path("failed-events.json"),
            [{"record": self.exception["id"], "operation": "recolor"}],
        )
        self.api.request.side_effect = [
            {"id": self.owner},
            {
                "items": [
                    {"id": "primary", "iCalUID": "one", "eventLabelId": "wrong"},
                    {
                        "id": "occurrence",
                        "iCalUID": "one",
                        "recurringEventId": "primary",
                        "originalStartTime": {"dateTime": "2026-11-01T18:00:00-08:00"},
                        "eventLabelId": self.exception["eventLabelId"],
                    },
                ]
            },
        ]
        self.invoke("--unresolved")
        self.assertIn("Now passing verification: 1", self.out.getvalue())
        self.assertNotIn("secret-source", self.out.getvalue())

    def test_missing_and_ambiguous_records_and_metadata_fallback(self):
        self.log(self.lunch)
        self.log(self.trip)
        self.log(self.meeting)
        self.api.request.side_effect = [
            {"id": self.owner},
            {
                "items": [
                    dict(self.meeting, id="one"),
                    dict(self.meeting, id="two"),
                    dict(self.lunch, id="other"),
                ]
            },
        ]
        self.invoke()
        for text in [
            "No matching record found",
            "Multiple matching records",
            "Migration identity differs",
            "Still unresolved: 3",
        ]:
            self.assertIn(text, self.out.getvalue())

    def test_grouped_fields_and_attendees(self):
        expected = dict(self.meeting, organizer={"email": "private@example.org"})
        changed = dict(
            expected,
            iCalUID="x",
            eventLabelId=None,
            attendees=[],
            organizer={},
            extendedProperties={"private": {"appleSource": "diff"}},
        )
        self.assertEqual(
            merge.diagnostic_fields(expected, "insert", {"one": changed}),
            {
                "Color label missing",
                "Meeting UID differs",
                "Source filename metadata differs",
                "Expected attendee missing",
                "Organizer missing or different",
            },
        )
        self.assertEqual(
            merge.diagnostic_fields(
                expected, "preserve", {"one": {"eventType": "fromGmail"}}
            ),
            set(),
        )

    def test_no_entries_or_stale_plan_no_sign_in(self):
        self.invoke().assert_not_called()
        self.log(self.trip)
        merge.save(merge.STATE, dict(self.state, plan="different"))
        with (
            patch("merge.Google") as google,
            self.assertRaisesRegex(SystemExit, "Saved plan differs"),
            patch.object(merge.sys, "argv", self.args),
            patch.object(merge.sys, "stdout", self.out),
        ):
            merge.main()
        google.assert_not_called()

    def test_wrong_account_and_private_exception(self):
        self.log(self.trip)
        self.api.request.side_effect = [
            {"id": "wrong@example.com"},
            RuntimeError("private@example.com"),
        ]
        with self.assertRaisesRegex(SystemExit, "Wrong Google account"):
            self.invoke()
        self.assertEqual(self.api.request.call_count, 1)
        with self.assertRaises(SystemExit) as error:
            self.invoke()
        self.assertNotIn("@", str(error.exception) + self.out.getvalue())

    def test_oauth_and_request_guard(self):
        with (
            patch(
                "google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file"
            ) as factory,
            patch("google.auth.transport.requests.AuthorizedSession"),
        ):
            api = merge.Google(readonly=True)
            self.assertEqual(
                set(factory.call_args.kwargs["scopes"]),
                {
                    "https://www.googleapis.com/auth/calendar.calendars.readonly",
                    "https://www.googleapis.com/auth/calendar.events.owned.readonly",
                },
            )
            self.assertIsNone(
                factory.return_value.run_local_server.call_args.kwargs[
                    "authorization_prompt_message"
                ]
            )
            for kwargs in [
                {"body": {}},
                {"method": "PATCH"},
                {"method": "DELETE"},
                {"method": "POST"},
            ]:
                with self.assertRaises(merge.SystemFailure):
                    api.request("/events", **kwargs)
            api.session.request.assert_not_called()
