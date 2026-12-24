"""Merge Mac Calendar exports into the signed-in Google primary calendar. Offline by default."""

import argparse
import copy
import errno
import functools
import hashlib
import html
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

from icalendar import Calendar

UTC = timezone.utc
API = "https://www.googleapis.com/calendar/v3/calendars"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.calendars",
    "https://www.googleapis.com/auth/calendar.events.owned",
]
COLORS = Path("colors.json")
STATE = Path("destination.json")
HEX = re.compile(r"#[0-9a-fA-F]{6}")


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def many(obj, key):
    value = obj.get(key, [])
    return value if isinstance(value, list) else [value]


def read_time(prop, zone):
    dt = prop.dt
    if not isinstance(dt, datetime):
        if not hasattr(dt, "year"):
            raise ValueError("Unsupported date or RDATE period")
        return dt
    tzid = str(prop.params.get("TZID", "")).lstrip("/")
    if tzid:
        if "Tzfile/" in tzid:
            tzid = tzid.split("Tzfile/")[-1]
        fixed = re.fullmatch(r"(?:GMT|UTC)([+-])(\d{1,2})(?::?(\d{2}))?", tzid, re.I)
        if fixed:
            sign, hours, mins = fixed.groups()
            if int(mins or 0) or int(hours) > 14:
                raise ValueError(
                    "Unsupported fixed offset for recurrence-safe conversion: " + tzid
                )
            # IANA Etc/GMT names use POSIX signs, opposite to ISO offsets.
            offset = int(hours) * (1 if sign == "-" else -1)
            tzid = f"Etc/GMT{offset:+d}" if offset else "UTC"
        z = ZoneInfo(tzid)
        if dt.tzinfo and dt.utcoffset() != dt.replace(tzinfo=z).utcoffset():
            raise ValueError("Timezone offset disagrees with " + tzid)
        dt = dt.replace(tzinfo=z)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    elif not isinstance(dt.tzinfo, ZoneInfo):
        dt = dt.astimezone(ZoneInfo("UTC"))
    if dt.astimezone(UTC).astimezone(dt.tzinfo).replace(tzinfo=None) != dt.replace(
        tzinfo=None
    ):
        raise ValueError("Nonexistent local time during DST transition")
    return dt


def google_time(dt):
    if isinstance(dt, datetime):
        return {"dateTime": dt.isoformat(), "timeZone": dt.tzinfo.key}
    return {"date": dt.isoformat()}


def stamp(dt):
    if isinstance(dt, datetime):
        return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return dt.strftime("%Y%m%d")


def alarms(event, notes):
    minutes = set()
    for alarm in event.walk("VALARM"):
        trigger = alarm.get("TRIGGER")
        delta = getattr(trigger, "dt", None)
        if (
            str(alarm.get("ACTION", "")).upper() in ("DISPLAY", "AUDIO")
            and isinstance(delta, timedelta)
            and trigger.params.get("RELATED", "START") == "START"
            and -2419200 <= delta.total_seconds() <= 0
            and delta.total_seconds() % 60 == 0
            and "REPEAT" not in alarm
        ):
            minutes.add(int(-delta.total_seconds() / 60))
        else:
            notes["Unsupported alarms omitted"] += 1
    if len(minutes) > 5:
        notes["Extra alarms omitted"] += len(minutes) - 5
    result = {"useDefault": False}
    if minutes:
        result["overrides"] = [
            {"method": "popup", "minutes": n} for n in sorted(minutes)[:5]
        ]
    return result


REVIEW = Path("participant-review.json")


def email_for(value):
    for raw in (str(value), str(value.params.get("EMAIL", ""))):
        raw = raw.strip()
        if raw.lower().startswith("mailto:"):
            raw = unquote(raw[7:].split("?")[0]).strip()
        if re.fullmatch(r"[^@\s<>:,;]+@[^@\s<>:,;]+", raw):
            return raw
    return None


def collect_people(component, src, uid, previous, review):
    for role in ("ORGANIZER", "ATTENDEE"):
        for value in many(component, role):
            value.params.pop("X-TAVI-LOCAL-ONLY", None)
            if email_for(value):
                continue
            raw = str(value)
            name = str(value.params.get("CN", ""))
            identity = [src, uid, role, raw, name, str(value.params.get("EMAIL", ""))]
            token = digest(identity)
            prior = previous.get(token, {})
            replacement = str(prior.get("email", "")).strip()
            review.setdefault(
                token,
                {
                    "file": src,
                    "uid": uid,
                    "role": role,
                    "name": name,
                    "event": str(component.get("SUMMARY", "")),
                    "original": raw,
                    "original_email": identity[-1],
                    "email": replacement,
                },
            )
            if replacement:
                if replacement == "LOCAL_ONLY":
                    value.params["X-TAVI-LOCAL-ONLY"] = "TRUE"
                else:
                    value.params["EMAIL"] = replacement
            else:
                value.params.pop("X-TAVI-LOCAL-ONLY", None)


def participants(e, master, event, notes):
    fallback = []

    def entries(key):
        items = many(e if key in e or master is None else master, key)
        keep = []
        for value in items:
            if not email_for(value) and value.params.get("X-TAVI-LOCAL-ONLY") == "TRUE":
                notes["Participant records retained locally only"] += 1
            elif not email_for(value):
                role = "Organizer" if key == "ORGANIZER" else "Guest"
                name = (
                    str(value.params.get("CN", "")).strip()
                    or str(value).strip()
                    or "Unknown"
                )
                status = str(value.params.get("PARTSTAT", "")).strip()
                line = f"{role}: {name}"
                if status:
                    line += f" ({status})"
                fallback.append(line)
                notes["Participant entries added to descriptions"] += 1
            else:
                keep.append(value)
        return keep

    def person(value):
        email = email_for(value)
        if not email:
            raise ValueError(
                "Participant lacks a usable email address. Edit participant-review.json locally."
            )
        result = {"email": email}
        if value.params.get("CN"):
            result["displayName"] = str(value.params["CN"])
        return result

    organizers = entries("ORGANIZER")
    if len(organizers) > 1:
        raise ValueError("Multiple organizers on an event")
    if organizers:
        event["organizer"] = person(organizers[0])
    guests = {}
    for value in entries("ATTENDEE"):
        guest = person(value)
        status = str(value.params.get("PARTSTAT", "NEEDS-ACTION")).upper()
        mapping = {
            "ACCEPTED": "accepted",
            "TENTATIVE": "tentative",
            "DECLINED": "declined",
            "NEEDS-ACTION": "needsAction",
        }
        if status not in mapping:
            notes["Unsupported RSVP values mapped to needsAction"] += 1
        guest["responseStatus"] = mapping.get(status, "needsAction")
        if str(value.params.get("ROLE", "")).upper() == "OPT-PARTICIPANT":
            guest["optional"] = True
        if str(value.params.get("CUTYPE", "")).upper() in ("ROOM", "RESOURCE"):
            guest["resource"] = True
        key = guest["email"].casefold()
        if key in guests and guests[key] != guest:
            raise ValueError("Conflicting guest records for the same email")
        guests[key] = guest
    if guests:
        event["attendees"] = list(guests.values())
        notes["Records with guest lists"] += 1
    if guests or organizers:
        event["iCalUID"] = event["id"] + "@tavicalendar.invalid"
    return fallback


def inventory_key(item):
    uid = item.get("iCalUID", "")
    if not item.get("recurringEventId") and re.fullmatch(
        r"ac[0-9a-f]{64}@tavicalendar\.invalid", uid
    ):
        return uid.split("@")[0]
    return item["id"]


def make_event(e, zone, label, source, uid, key, notes, master=None):
    start = read_time(e["DTSTART"], zone)
    timed = isinstance(start, datetime)
    if "DTEND" in e:
        end = read_time(e["DTEND"], zone)
    elif "DURATION" in e:
        end = start + e.decoded("DURATION")
    elif master is not None and "DTSTART" in master and "DTEND" in master:
        end = start + (
            read_time(master["DTEND"], zone) - read_time(master["DTSTART"], zone)
        )
    elif master is not None and "DURATION" in master:
        end = start + master.decoded("DURATION")
    else:
        end = start + timedelta(minutes=1) if timed else start + timedelta(days=1)
    if timed != isinstance(end, datetime):
        raise ValueError("Date and time types differ")
    if timed and end.astimezone(UTC) == start.astimezone(UTC):
        end = (start.astimezone(UTC) + timedelta(minutes=1)).astimezone(start.tzinfo)
        notes["Zero-length events set to one minute"] += 1
    elif timed and "DTEND" not in e and "DURATION" not in e and master is None:
        notes["Missing timed end set to one minute"] += 1
    if end.astimezone(UTC) <= start.astimezone(UTC) if timed else end <= start:
        raise ValueError("Nonpositive duration")

    def val(k):
        return str(e.get(k, master.get(k, "") if master is not None else ""))

    desc = val("DESCRIPTION")
    if val("URL") and val("URL") not in desc:
        desc = (desc + "\n" + val("URL")).strip()
    if "ATTACH" in e:
        notes["Events copied without attachments"] += 1
    eid = "ac" + digest([source, uid, key])
    event = {
        "id": eid,
        "summary": val("SUMMARY") or "(Untitled)",
        "start": google_time(start),
        "end": google_time(end),
        "eventLabelId": label["id"],
        "reminders": alarms(e, notes),
        "extendedProperties": {
            "private": {
                "appleSource": source,
                "sourceUIDHash": digest(uid),
                "sourceOccurrence": key or "master",
            }
        },
    }
    fallback = participants(e, master, event, notes)
    if fallback:
        section = "Participants without email" + "\n" + "\n".join(fallback)
        desc = desc + "\n\n" + section if desc else section
    if desc:
        event["description"] = html.escape(desc, quote=False).replace("\n", "<br>")
    if val("LOCATION"):
        event["location"] = val("LOCATION")
    if val("TRANSP").upper() == "TRANSPARENT":
        event["transparency"] = "transparent"
    if val("CLASS").upper() in ("PRIVATE", "CONFIDENTIAL"):
        event["visibility"] = "private"
    if val("STATUS").upper() == "TENTATIVE":
        event["status"] = "tentative"
    return event


def series(group, zone, label, source, uid, notes):
    for item in group:
        if item.errors:
            raise ValueError(str(item.errors))
    if len(group) > 1:
        unique = {e.to_ical(): e for e in group}
        if len(unique) < len(group):
            notes["Identical duplicate components collapsed"] += len(group) - len(
                unique
            )
            group = list(unique.values())
    roots = [e for e in group if "RECURRENCE-ID" not in e]
    if not roots:
        copies = []
        seen = set()
        for e in group:
            rid = e["RECURRENCE-ID"]
            if "RANGE" in rid.params or any(
                k in e for k in ("RRULE", "RDATE", "EXRULE", "EXDATE")
            ):
                raise ValueError(
                    "Missing master with range or recurrence rules; cannot infer the series"
                )
            key = stamp(read_time(rid, zone))
            if key in seen:
                raise ValueError(
                    "Missing master with conflicting copies of the same occurrence"
                )
            seen.add(key)
            if str(e.get("STATUS", "")).upper() == "CANCELLED":
                notes["Cancelled occurrences without a master skipped"] += 1
                continue
            if "DTSTART" not in e:
                raise ValueError(
                    "Missing master and no DTSTART on an active occurrence"
                )
            copies.append(make_event(e, zone, label, source, uid, key, notes))
        if copies:
            notes["Occurrences without a master recovered individually"] += len(copies)
        return copies
    if len(roots) > 1:
        raise ValueError(
            f"{len(roots)} distinct masters for one UID; cannot safely pick one"
        )
    root = roots[0]
    if str(root.get("STATUS", "")).upper() == "CANCELLED":
        notes["Cancelled events or series skipped"] += 1
        return []
    body = make_event(root, zone, label, source, uid, "", notes)
    start = read_time(root["DTSTART"], zone)
    timed = isinstance(start, datetime)
    local = start.tzinfo if timed else zone

    def dtkey(prop):
        value = read_time(prop, local)
        if isinstance(value, datetime) != timed:
            raise ValueError("Recurrence date type mismatch")
        return stamp(value)

    lines = []
    for k in ("RRULE", "EXRULE"):
        for rule in many(root, k):
            lines.append(k + ":" + rule.to_ical().decode())
    dates = {"RDATE": set(), "EXDATE": set()}
    for k in dates:
        for v in many(root, k):
            for p in v.dts:
                dates[k].add(dtkey(p))
    copies = []
    seen = set()
    for e in group:
        if e is root:
            continue
        rid = e["RECURRENCE-ID"]
        if "RANGE" in rid.params or "RRULE" in e:
            raise ValueError("Unsupported range exception")
        key = dtkey(rid)
        if key in seen:
            raise ValueError("Duplicate recurrence exception")
        seen.add(key)
        dates["EXDATE"].add(key)
        if str(e.get("STATUS", "")).upper() != "CANCELLED":
            copies.append(make_event(e, local, label, source, uid, key, notes, root))
            notes["Edited occurrences become standalone events"] += 1
        else:
            notes["Cancelled occurrences excluded"] += 1
    if (dates["EXDATE"] or lines) and not ("RRULE" in root or dates["RDATE"]):
        raise ValueError("Exclusions without recurrence")
    for k, values in dates.items():
        if values:
            lines.append(
                k + (":" if timed else ";VALUE=DATE:") + ",".join(sorted(values))
            )
    if lines:
        if timed and body["end"]["timeZone"] != body["start"]["timeZone"]:
            body["end"] = google_time(
                datetime.fromisoformat(body["end"]["dateTime"]).astimezone(local)
            )
        body["recurrence"] = lines
    return [body] + copies


def export_files(folder):
    files = sorted(
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".ics"
    )
    if not files:
        raise ValueError("No .ics files found in " + str(folder))
    return files


def calendar_rgb(raw):
    value = str(raw).strip()
    if re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?", value):
        return value[:7].upper()
    return ""


def plan(folder, tz, *, persist=True):
    zone = ZoneInfo(tz)
    files = export_files(folder)
    if len(files) > 200:
        raise ValueError("Google allows 200 labels per calendar")
    colors = json.loads(COLORS.read_text("utf8")) if COLORS.exists() else {}
    rows = []
    problems = []
    notes = Counter()
    diagnostics = []
    owners = {}
    previous = json.loads(REVIEW.read_text("utf8")) if REVIEW.exists() else {}
    review = {}
    names = set()
    for path in files:
        src = path.name
        try:
            cal = Calendar.from_ical(path.read_bytes())
            if cal.name != "VCALENDAR" or cal.errors:
                raise ValueError("Invalid VCALENDAR")
        except Exception as exc:
            problems.append(f"{src}: {exc}")
            continue
        name = (
            str(cal.get("X-WR-CALNAME") or cal.get("NAME") or path.stem).strip()[:50]
            or "Calendar"
        )
        base = name
        n = 1
        while name.casefold() in names:
            n += 1
            name = base[:44] + f" ({n})"
        names.add(name.casefold())
        apple = calendar_rgb(
            cal.get("X-APPLE-CALENDAR-COLOR") or cal.get("COLOR") or ""
        )
        colors.setdefault(src, apple)
        color = str(colors[src]).strip().upper()
        if not HEX.fullmatch(color):
            problems.append(f"{src} needs a #RRGGBB value in colors.json")
            color = ""
        label = {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "apple-calendar/" + src)),
            "name": name,
            "backgroundColor": color,
        }
        groups = defaultdict(list)
        for i, e in enumerate(cal.walk("VEVENT"), 1):
            uid = str(e.get("UID", "")).strip()
            if not uid:
                problems.append(f"{src} event {i} has no UID")
                continue
            collect_people(e, src, uid, previous, review)
            groups[uid].append(e)
        events = []
        for uid, group in groups.items():
            if uid in owners:
                notes["UIDs in multiple calendars kept separately"] += 1
            owners[uid] = src
            try:
                local_notes = Counter()
                recovered = series(group, zone, label, src, uid, local_notes)
                events.extend(recovered)
                notes.update(local_notes)
                if any(
                    "without a master" in k or "duplicate components" in k
                    for k in local_notes
                ):
                    diagnostics.append(
                        {"file": src, "uid": uid, "handled": dict(local_notes)}
                    )
            except Exception as exc:
                problems.append(f"{src} • {uid} • {exc}")
                diagnostics.append(
                    {
                        "file": src,
                        "uid": uid,
                        "blocked": str(exc),
                        "components": [
                            {
                                "kind": "exception"
                                if "RECURRENCE-ID" in item
                                else "master",
                                "status": str(item.get("STATUS", "unspecified")),
                                "sequence": str(item.get("SEQUENCE", "unspecified")),
                                "has_start": "DTSTART" in item,
                                "has_rule": "RRULE" in item,
                            }
                            for item in group
                        ],
                    }
                )
        rows.append(dict(file=src, apple=apple, label=label, events=events))
    if not any(r["events"] for r in rows):
        problems.append("No events to import")
    if not persist:
        return rows, notes, problems
    if review:
        save(REVIEW, {**previous, **review})
        print(
            f"{len(review)} participant entries for optional local review in participant-review.json. Keep this file private."
        )
    save(Path("series-review.json"), diagnostics)
    save(COLORS, colors)
    return rows, notes, problems


LOG = Path("event-errors.jsonl")
PENDING = Path(".event-error.pending.json")


def sync_directory(directory):
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
            warn_sync()
    finally:
        os.close(fd)


@functools.lru_cache(maxsize=1)
def warn_sync():
    print(
        "Full disk synchronization unavailable on this filesystem. Using best-effort durability.",
        file=sys.stderr,
    )


def atomic_write(path, data):
    # Build a complete replacement in the same directory, never edit the live file.
    fd, name = tempfile.mkstemp(
        dir=path.parent, prefix="." + path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if sys.platform == "darwin":
                import fcntl

                try:
                    fcntl.fcntl(f.fileno(), getattr(fcntl, "F_FULLFSYNC", 51))
                except OSError as exc:
                    if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOTTY):
                        raise
                    warn_sync()
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def save(path, data):
    atomic_write(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def read_history():
    try:
        return LOG.read_bytes()
    except FileNotFoundError:
        return b""


def recover_error():
    if not PENDING.exists():
        return
    pending = json.loads(PENDING.read_bytes())
    current = read_history()
    line = (json.dumps(pending["entry"], ensure_ascii=False) + "\n").encode()
    size = pending["length"]
    if (
        len(current) < size
        or hashlib.sha256(current[:size]).hexdigest() != pending["before"]
    ):
        raise RuntimeError(
            "Error history changed outside the importer. Keep the log and pending file for recovery."
        )
    suffix = (b"\n" if size and current[size - 1 : size] != b"\n" else b"") + line
    if len(current) == size:
        atomic_write(LOG, current + suffix)
    elif current[size:] != suffix:
        raise RuntimeError(
            "Unexpected error history suffix. Keep the log and pending file for recovery."
        )
    # A crash after replace but before unlink must not duplicate the record.
    sync_directory(LOG.parent)
    PENDING.unlink()
    sync_directory(LOG.parent)


def append_error(entry):
    recover_error()
    old = read_history()
    save(
        PENDING,
        {"length": len(old), "before": hashlib.sha256(old).hexdigest(), "entry": entry},
    )
    recover_error()


@contextmanager
def single_writer():
    with Path(".tavi-writer.lock").open("a+b") as f:
        if os.name == "posix":
            import fcntl

            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(
                    "Another migration is running in this directory."
                ) from None
        elif os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        recover_error()
        yield


def category(item):
    if not isinstance(item, dict) or not isinstance(item.get("error"), str):
        return "Unreadable entry"
    msg = item["error"]
    code = re.search(r"HTTP ([1-5][0-9]{2})\b", msg)
    reason = re.search(r'"reason"\s*:\s*"([^"]+)"', msg)
    known = {
        "eventTypeRestriction",
        "invalid",
        "invalidParameter",
        "participantIsNeitherOrganizerNorAttendee",
        "forbiddenForNonOrganizer",
        "notFound",
        "duplicate",
        "failedPrecondition",
        "conditionNotMet",
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "quotaExceeded",
        "invalidAttendeeEmail",
        "timeRangeEmpty",
        "badRequest",
        "forbidden",
        "invalidOrganizer",
        "invalidRecurrence",
        "backendError",
        "required",
        "deleted",
    }
    if code:
        return (
            "HTTP "
            + code[1]
            + (" / " + reason[1] if reason and reason[1] in known else "")
        )
    for phrase, label in [
        ("Unconfirmed meeting import", "Unconfirmed meeting import"),
        ("every guest", "Guest mismatch"),
        ("different organizer", "Organizer mismatch"),
        ("existing event label", "Label mismatch"),
        ("record and color", "Record or color mismatch"),
        ("Event color changed", "Concurrent color change"),
        ("ETag", "Missing version"),
        ("identity or cancellation", "Changed or cancelled event"),
    ]:
        if phrase in msg:
            return label
    return "Verification error" if item.get("stage") == "verify" else "Other error"


def summarize_errors(unresolved):
    counts = Counter()
    if unresolved:
        data = json.loads(Path("failed-events.json").read_bytes())
        if not isinstance(data, list):
            raise ValueError()
        counts.update(category(x) for x in data)
    else:
        for line in read_history().splitlines():
            try:
                counts[category(json.loads(line))] += 1
            except (ValueError, RecursionError):
                counts["Incomplete or unreadable entry"] += 1
    for label, n in counts.most_common():
        print(f"{n:6}  {label}")
    print(
        f"{sum(counts.values()):6}  "
        + (
            "Unresolved in last completed apply/verify"
            if unresolved
            else "Total log entries across runs"
        )
    )
    if PENDING.exists():
        print("A pending write may not yet be reflected in the log.")


def preview(rows, notes, problems, tz):
    esc = html.escape

    def chip(c):
        return f'<i style="background:{c}"></i>{c}' if c else "<b>Missing</b>"

    total = sum(len(r["events"]) for r in rows)
    page = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Calendar import review</title><style>body{font:16px/1.55 system-ui;margin:6vh auto;padding:0 4%;max-width:980px;color:#192b39}
    table{width:100%;text-align:left;border-collapse:collapse}th,td{padding:14px 8px;border-bottom:1px solid #dae3eb}
    th{background:#f0f6f8}i{display:inline-block;width:20px;height:20px;border-radius:50%;margin-right:8px;vertical-align:middle;border:1px solid #0002}
    b{color:#a03021}small{color:#506876}h1{letter-spacing:-1px;margin:0}section{overflow:auto}</style>
    <small>LOCAL PREVIEW &nbsp; / &nbsp; APPLE TO GOOGLE</small><h1>Calendar import review</h1>"""
    page += f"<p>{len(rows)} calendars · {total} Google event records · {esc(tz)}</p>"
    page += "<section><table><tr><th>Source / Google label</th><th>Apple</th><th>Google</th><th>Records</th><th>Series</th></tr>"
    for r in rows:
        label = r["label"]
        events = r["events"]
        count = sum("recurrence" in e for e in events)
        print(
            r["file"],
            label["name"]
            if label["id"] == ""
            else label["backgroundColor"] or "MISSING",
            len(events),
            "records,",
            count,
            "series",
        )
        google_color = (
            "Calendar default" if label["id"] == "" else chip(label["backgroundColor"])
        )
        page += f"<tr><td>{esc(label['name'])}<br><small>{esc(r['file'])}</small></td><td>{chip(r['apple'])}</td><td>{google_color}</td><td>{len(events)}</td><td>{count}</td></tr>"
    page += "</table></section><p>Each series counts once. Edited occurrences count separately. To change a Google color, edit colors.json and run the preview again.</p>"
    if problems:
        page += "<h2><b>Resolve before import</b></h2>"
    for p in problems:
        page += "<p>" + esc(p) + "</p>"
    if notes:
        page += "<h2>Items to review</h2>"
    for k, v in notes.items():
        page += f"<p>{esc(k)} · {v}</p>"
    page += "<p>These are independent copies. Copied meetings include exported guests and organizer when available. Live invitation updates and attachments do not transfer. Check reminders and recurring exceptions before switching.</p></html>"
    Path("preview.html").write_text(page, encoding="utf8")
    print(f"{total} planned records. See preview.html for details.")
    for k, v in notes.items():
        print(k, v)
    print(f"{len(problems)} blocking issues. Series details in series-review.json.")
    for p in problems:
        print("BLOCKED:", p)


class MissingResource(RuntimeError):
    """A lookup returned HTTP 404."""


class UncertainWrite(RuntimeError):
    """Refresh the resource before retrying a conditional write."""

    def __init__(self, reason, retry_after):
        super().__init__(reason)
        self.retry_after = retry_after


MAX_RETRIES = 7
COOLDOWN_SECONDS = 15 * 60


DEFAULT_THREADS = 4
MIN_INTERVAL = 0.125  # At most eight Calendar request starts per second across workers.
OUTPUT_LOCK = threading.Lock()


def status(message, end="\n"):
    with OUTPUT_LOCK:
        print(message, file=sys.stderr, flush=True, end=end)


class RequestGate:
    """Space request starts, including retries, across all authenticated sessions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.dashboard = None
        self.next_start = self.pause_until = 0.0
        self.interval = MIN_INTERVAL
        self.successes = 0

    def sleep(self, delay):
        display = self.dashboard
        if display:
            display.wait(delay)
        try:
            if self.stopped.wait(delay):
                raise SystemFailure("Import stopped.")
        finally:
            if display:
                display.wait(None)

    def acquire(self):
        while True:
            with self.lock:
                if self.stopped.is_set():
                    raise SystemFailure("Import stopped.")
                now = time.monotonic()
                delay = max(self.next_start, self.pause_until) - now
                if delay <= 0:
                    self.next_start = now + self.interval
                    return
            # Recheck after waking in case another worker extended the pause.
            self.sleep(delay)

    def throttle(self, seconds):
        with self.lock:
            now = time.monotonic()
            if now >= self.pause_until:
                self.interval = min(5.0, self.interval * 2)
            self.pause_until = max(self.pause_until, now + seconds)
            self.successes = 0

    def success(self):
        with self.lock:
            if self.interval > MIN_INTERVAL and time.monotonic() >= self.pause_until:
                self.successes += 1
                if self.successes >= 20:
                    self.interval = max(MIN_INTERVAL, self.interval * 0.8)
                    self.successes = 0


class SharedCredentials:
    """Serialize OAuth token access while allowing concurrent Calendar requests."""

    def __init__(self, credentials):
        self.credentials = credentials
        self.lock = threading.Lock()

    def before_request(self, *args, **kwargs):
        with self.lock:
            self.credentials.before_request(*args, **kwargs)

    def refresh(self, request):
        with self.lock:
            self.credentials.refresh(request)


def retry_after_seconds(response):
    value = response.headers.get("Retry-After") if response is not None else None
    if not isinstance(value, str):
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(
                0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            )
        except (ValueError, TypeError, OverflowError):
            return 0


def backoff(attempt, reason, action, retry_after=0, gate=None):
    delay = max(2 ** min(attempt, 6) + random.random(), retry_after)
    status(f"\n{reason}. Waiting {delay:.1f}s before {action}.")
    (gate.sleep if gate else time.sleep)(delay)


def refresh_after_conflict(api, path, attempt, exc):
    if isinstance(exc, UncertainWrite):
        backoff(attempt, str(exc), "checking the write", exc.retry_after, api.gate)
    else:
        delay = 0.4 * (attempt + 1)
        if isinstance(api.gate, RequestGate):
            api.gate.sleep(delay)
        else:
            time.sleep(delay)
    return api.request(path)


def rate_limited(response):
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    return bool(
        re.search(
            r'"reason"\s*:\s*"(?:userRateLimitExceeded|rateLimitExceeded|quotaExceeded)"',
            response.text,
            re.IGNORECASE,
        )
    )


class StaleVersion(RuntimeError):
    """A conditional Google write returned HTTP 412."""


def event_color_matches(actual, label):
    # Google may omit the cleared field or return an empty string. A remaining
    # legacy palette color still overrides the calendar default.
    if label == "":
        return not actual.get("eventLabelId") and not actual.get("colorId")
    return actual.get("eventLabelId") == label


def recolor_event(api, path, old, label):
    current = old
    for attempt in range(3):
        if event_color_matches(current, label):
            return False
        if not current.get("etag"):
            raise ValueError("Missing event ETag; refusing to edit existing event.")
        try:
            result = api.request(
                path,
                body={"eventLabelId": label},
                method="PATCH",
                etag=current["etag"],
                eventLabelVersion=1,
                sendUpdates="none",
            )
        except (StaleVersion, UncertainWrite) as exc:
            fresh = refresh_after_conflict(api, path, attempt, exc)
            if (
                fresh.get("status") == "cancelled"
                or any(
                    fresh.get(k) != old.get(k)
                    for k in ("id", "iCalUID", "recurringEventId")
                )
                or occurrence(fresh) != occurrence(old)
            ):
                raise RuntimeError(
                    "Event identity or cancellation changed during recolor. Inspect "
                    + old["id"]
                ) from exc
            if source_key(
                fresh.get("extendedProperties", {}).get("private", {})
            ) != source_key(old.get("extendedProperties", {}).get("private", {})):
                raise RuntimeError(
                    "Source metadata changed during recolor. Run a fresh audit."
                ) from exc
            if event_color_matches(fresh, label):
                return False
            if any(fresh.get(k) != old.get(k) for k in ("eventLabelId", "colorId")):
                raise RuntimeError(
                    "Event color changed during import. Inspect " + old["id"]
                ) from exc
            current = fresh
            continue
        if not event_color_matches(result, label):
            raise RuntimeError(
                "Google failed to return the expected existing-event label."
            )
        return True
    raise RuntimeError(
        "Could not confirm event recolor after three conditional attempts. Event ID "
        + old["id"]
    )


def update_labels(api, path, cal, rows):
    initial = cal.get("labelProperties", {}).get("eventLabels", [])
    for attempt in range(3):
        merged = merged_labels(cal, rows)
        old = cal.get("labelProperties", {}).get("eventLabels", [])
        if old == merged:
            return merged
        if old != initial:
            raise RuntimeError(
                "Calendar labels changed concurrently. Review them before resuming."
            )
        if not cal.get("etag"):
            raise ValueError(
                "Missing calendar ETag; refusing to overwrite existing labels."
            )
        try:
            api.request(
                path,
                body={"labelProperties": {"eventLabels": merged}},
                method="PATCH",
                etag=cal["etag"],
            )
            return merged
        except (StaleVersion, UncertainWrite) as exc:
            fresh = refresh_after_conflict(api, path, attempt, exc)
            if fresh.get("id") != cal.get("id"):
                raise RuntimeError("Calendar identity changed during label update.")
            if fresh.get("labelProperties", {}).get("eventLabels", []) == merged:
                return merged
            cal = fresh
    raise RuntimeError(
        "Could not confirm calendar labels after three conditional attempts."
    )


class Google:
    cooldowns = 0
    gate = None
    readonly = False

    def __init__(self, *, readonly=False):
        from google.auth.transport.requests import AuthorizedSession
        from google_auth_oauthlib.flow import InstalledAppFlow

        self.readonly = readonly
        scopes = [scope + ".readonly" for scope in SCOPES] if readonly else SCOPES
        flow = InstalledAppFlow.from_client_secrets_file(
            "credentials.json", scopes=scopes
        )
        creds = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            prompt="select_account",
            timeout_seconds=300,
            **({"authorization_prompt_message": None} if readonly else {}),
        )
        self.session = AuthorizedSession(SharedCredentials(creds))
        self.gate = RequestGate()
        if readonly:
            self.gate.interval = 1.0  # Leave room for an active import.

    @contextmanager
    def worker(self):
        from google.auth.transport.requests import AuthorizedSession

        client = copy.copy(self)
        with AuthorizedSession(self.session.credentials) as client.session:
            yield client

    def request(self, path="", body=None, *, method=None, etag=None, **params):
        import requests
        from google.auth.exceptions import TransportError

        method = method or ("POST" if body is not None else "GET")
        if self.readonly and (method != "GET" or body is not None):
            raise SystemFailure("Diagnostic requests must be read-only.")
        # Each request has its own budget. A read checking a timed-out POST
        # must resume that read, without replaying the outer POST.
        for attempt in range(MAX_RETRIES + self.cooldowns + 1):
            res = None
            uncertain = False
            limited = False
            if self.gate:
                self.gate.acquire()
            try:
                res = self.session.request(
                    method,
                    API + path,
                    params=params,
                    headers={"If-Match": etag} if etag else {},
                    json=body,
                    timeout=60,
                )
                if res.status_code == 412 and method == "PATCH" and etag:
                    if self.gate and self.gate.dashboard:
                        self.gate.dashboard.retry()
                    raise StaleVersion("Google HTTP 412 on conditional patch")
                if 200 <= res.status_code < 300:
                    result = res.json()
                    if self.gate:
                        self.gate.success()
                    return result
            except requests.exceptions.SSLError as exc:
                raise SystemFailure(
                    "TLS connection failed. Check the network and certificates."
                ) from exc
            except requests.ConnectTimeout:
                # The connection was never established, so even an import can retry.
                reason = "Connection timed out"
            except TransportError as exc:
                # The access token may need refreshing after a long outage.
                cause = exc.__cause__
                if isinstance(cause, requests.exceptions.SSLError) or not isinstance(
                    cause, (requests.ConnectionError, requests.Timeout)
                ):
                    raise
                reason = "Network error during Google credential refresh"
            except (
                requests.Timeout,
                requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.JSONDecodeError,
            ) as exc:
                reason = f"Network or response error ({type(exc).__name__})"
                uncertain = method != "GET"
            else:
                if (
                    res.status_code == 409
                    and method == "POST"
                    and path.endswith("/events")
                ):
                    return self.request(path + "/" + quote(body["id"], safe=""))
                if rate_limited(res):
                    limited = True
                    reason = f"Google HTTP {res.status_code} rate limit"
                elif res.status_code in (408, 500, 502, 503, 504):
                    reason = f"Google HTTP {res.status_code}"
                    uncertain = method != "GET"
                else:
                    self._raise_error(res, method, path)

            if self.gate and self.gate.dashboard:
                self.gate.dashboard.retry(limited)
            wait = retry_after_seconds(res)
            if limited and self.gate:
                pause = (
                    COOLDOWN_SECONDS
                    if MAX_RETRIES <= attempt < MAX_RETRIES + self.cooldowns
                    else 2 ** min(attempt, 6)
                )
                self.gate.throttle(max(wait, pause))
            if uncertain:
                if method == "PATCH" and etag:
                    # Callers compare identity, colors and the new ETag before retrying.
                    raise UncertainWrite(reason, wait)
                if path.endswith("/import"):
                    return self._find_import(path, body["iCalUID"], reason, wait)
                if not (
                    method == "POST" and path.endswith("/events") and body.get("id")
                ):
                    raise SystemFailure(f"{reason}. Cannot safely repeat this write.")
                backoff(attempt, reason, "checking the new event", wait, self.gate)
                try:
                    return self.request(path + "/" + quote(body["id"], safe=""))
                except MissingResource:
                    # Retry only with the original deterministic event ID.
                    pass
            if attempt >= MAX_RETRIES:
                used = attempt - MAX_RETRIES
                if used == self.cooldowns:
                    raise SystemFailure(f"{reason}. Retry limit reached for {method}.")
                delay = max(COOLDOWN_SECONDS, wait)
                status(
                    f"\n{reason}. {method} cooldown {used + 1}/{self.cooldowns}. "
                    f"Retrying automatically in {delay / 60:.1f} minutes. "
                    "Press Ctrl-C to stop.",
                )
                (self.gate.sleep if self.gate else time.sleep)(delay)
            elif not uncertain:
                backoff(
                    attempt,
                    reason,
                    f"{method} retry {attempt + 1}/{MAX_RETRIES}",
                    wait,
                    self.gate,
                )

    def _find_import(self, path, uid, reason, wait):
        # Google assigns the ID. A lost response is not proof that the POST failed.
        for attempt in range(3):
            backoff(
                attempt,
                reason,
                "checking the meeting import",
                wait if attempt == 0 else 0,
                self.gate,
            )
            copies = inventory(self, path.removesuffix("/import"), iCalUID=uid)
            matches = [
                e
                for e in copies.values()
                if e.get("iCalUID") == uid and not e.get("recurringEventId")
            ]
            if len(matches) == 1:
                return matches[0]
            if matches:
                raise RuntimeError(
                    "Multiple copies found after uncertain meeting import."
                )
        raise RuntimeError(
            f"Unconfirmed meeting import after {reason}. Deferred to verification."
        )

    @staticmethod
    def _raise_error(res, method, path):
        detail = res.text[:480]
        status = res.status_code
        if status == 404 and method == "GET":
            raise MissingResource(f"Google HTTP 404 {detail}")
        if (
            status == 401
            or status >= 500
            or (
                status == 403
                and not any(
                    code in res.text
                    for code in (
                        "forbiddenForNonOrganizer",
                        "eventTypeRestriction",
                        "lockedEvent",
                        "privateExtendedProperty",
                    )
                )
            )
        ):
            raise SystemFailure(f"Google HTTP {status} {detail}")
        if method == "GET":
            operation = "read"
        elif path.endswith("/import"):
            operation = "meeting import"
        elif path.endswith("/events"):
            operation = "event insertion"
        elif "/events/" in path:
            operation = "event label update"
        else:
            operation = "calendar metadata update"
        raise RuntimeError(f"Google HTTP {status} during {operation}: {detail}")


def inventory_items(api, path, *, include_deleted=False, **filters):
    extra = (
        ",summary,start,end,recurrence,location,description" if include_deleted else ""
    )
    params = {
        **filters,
        "maxResults": 2500,
        "singleEvents": "false",
        "showDeleted": "true" if include_deleted else "false",
        "fields": f"nextPageToken,items(id,eventType,eventLabelId,colorId,status,extendedProperties,iCalUID,originalStartTime,recurringEventId,etag,attendees(email,responseStatus),organizer(email){extra})",
    }
    while True:
        data = api.request(path, **params)
        yield from data.get("items", [])
        if not data.get("nextPageToken"):
            return
        params["pageToken"] = data["nextPageToken"]


def inventory(api, path, **filters):
    found = {}
    for e in inventory_items(api, path, **filters):
        key = inventory_key(e)
        if key in found and found[key]["id"] != e["id"]:
            raise ValueError("Duplicate migration identity in destination")
        found[key] = e
    return found


def check(expected, actual):
    if (
        not actual
        or actual.get("status") == "cancelled"
        or inventory_key(actual) != expected["id"]
        or not event_color_matches(actual, expected["eventLabelId"])
        or actual.get("extendedProperties", {}).get("private", {}).get("appleSource")
        != expected["extendedProperties"]["private"]["appleSource"]
    ):
        raise RuntimeError(
            "Could not verify record and color for "
            + expected["id"]
            + ". Inspect Google Calendar before continuing."
        )

    if expected.get("iCalUID"):
        if actual.get("iCalUID") != expected["iCalUID"]:
            raise RuntimeError(
                "Existing copy predates participant support. Inspect it before resuming."
            )
        guests = {g.get("email", "").casefold(): g for g in actual.get("attendees", [])}
        for guest in expected.get("attendees", []):
            found = guests.get(guest["email"].casefold())
            if not found:
                raise RuntimeError(
                    "Google did not return every guest for " + expected["id"]
                )
            if found.get("responseStatus", "needsAction") != guest["responseStatus"]:
                status("\nRSVP differs in Google for " + expected["id"])
        if (
            "organizer" in expected
            and actual.get("organizer", {}).get("email", "").casefold()
            != expected["organizer"]["email"].casefold()
        ):
            raise RuntimeError(
                "Google returned a different organizer for " + expected["id"]
            )


def occurrence(event):
    original = event.get("originalStartTime")
    if not original:
        return "master"
    if "date" in original:
        return original["date"].replace("-", "")
    return stamp(datetime.fromisoformat(original["dateTime"].replace("Z", "+00:00")))


def merged_labels(cal, rows):
    existing = cal.get("labelProperties", {}).get("eventLabels", [])
    merged = [dict(item) for item in existing]
    by_id = {item["id"]: item for item in merged}
    names = {item.get("name", "").casefold() for item in merged}
    for row in rows:
        label = row["label"]
        if label["id"] == "":
            continue
        if label["id"] in by_id:
            old = by_id[label["id"]]
            if row.get("mapped") and old.get("name") != label["name"]:
                raise ValueError("Mapped label changed. Run color-audit and color-fix.")
            if old.get("backgroundColor", "").upper() != label["backgroundColor"]:
                raise ValueError(
                    "Existing migration label has a different color: " + label["name"]
                )
            continue
        label = dict(label)
        base = label["name"]
        n = 1
        if row.get("mapped") and label["name"].casefold() in names:
            raise ValueError(
                f"Google already uses {label['name']!r}. Choose a unique color name."
            )
        while label["name"].casefold() in names:
            n += 1
            label["name"] = base[:44] + f" ({n})"
        names.add(label["name"].casefold())
        merged.append(label)
        by_id[label["id"]] = label
    if len(merged) > 200:
        raise ValueError(
            "Existing and new labels together exceed Google's 200-label limit."
        )
    return merged


def prepare_actions(
    rows,
    existing,
    primary_source,
    *,
    audit=False,
    reviewed=None,
    approved=None,
    review_new=None,
):
    native = defaultdict(list)
    for item in existing.values():
        if item.get("status") == "cancelled" or not item.get("iCalUID"):
            continue
        native[digest(item["iCalUID"])].append(item)
    actions = {}
    issues = []
    counts = Counter()
    for row in rows:
        primary = row["file"] == primary_source
        for event in row["events"]:
            private = event["extendedProperties"]["private"]
            eid = event["id"]
            key = private["sourceOccurrence"]
            matches = native.get(private["sourceUIDHash"], [])
            reason = None
            if eid in existing:
                try:
                    check(event, existing[eid])
                except RuntimeError:
                    if audit:
                        reason = "existing copy failed verification"
                    else:
                        # Never reinsert an existing record that failed validation.
                        actions[eid] = ("review", eid)
                else:
                    actions[eid] = ("copied", eid)
            elif primary:
                exact = [item for item in matches if occurrence(item) == key]
                if len(exact) == 1:
                    action = (
                        "preserve"
                        if exact[0].get("eventType") == "fromGmail"
                        else "recolor"
                    )
                    actions[eid] = (action, exact[0]["id"])
                elif len(exact) > 1:
                    reason = "multiple exact primary matches"
                elif not matches:
                    reason = "primary UID absent"
                elif key == "master":
                    reason = "primary UID found without matching master"
                else:
                    reason = "primary UID found without matching occurrence"
            elif matches:
                reason = "other source overlaps a primary UID"
            else:
                actions[eid] = ("insert", eid)
            if reason:
                counts[reason] += 1
                issues.append(
                    {
                        "file": row["file"],
                        "record": eid,
                        "summary": event["summary"],
                        "start": event["start"],
                        "reason": reason,
                        "source_occurrence": key,
                        "same_uid_count": len(matches),
                        "google_occurrences": [occurrence(m) for m in matches],
                    }
                )
    save(Path("matching-review.json"), issues)
    totals = Counter(action for action, _ in actions.values())
    print("Matching summary")
    print(
        f"Primary export records: {sum(len(r['events']) for r in rows if r['file'] == primary_source)}"
    )
    print(f"Exact primary matches: {totals['recolor'] + totals['preserve']}")
    print(f"Existing Gmail-generated events left unchanged: {totals['preserve']}")
    for reason, n in sorted(counts.items()):
        print(f"{reason}: {n}")
    print(f"Unresolved records: {len(issues)}")
    if reviewed is not None:
        expected = {item["record"]: digest(item) for item in reviewed}
        approved = approved if approved is not None else {}
        if set(expected).intersection(approved):
            raise ValueError("Duplicate excluded records. No Google changes made.")
        expected.update(approved)
        current = {item["record"]: digest(item) for item in issues}
        if any(current.get(key) != value for key, value in expected.items()):
            raise ValueError(
                "Matching issues changed. A previous exclusion changed or disappeared. Inspect matching-review.json. No Google changes made."
            )
        additions = [item for item in issues if item["record"] not in expected]
        if additions:
            if review_new is None or any(
                item["reason"] != "primary UID absent" for item in additions
            ):
                raise ValueError(
                    "Matching issues changed. Inspect matching-review.json. Only new missing primary records can be approved with --review-new. No Google changes made."
                )
            if not review_new(additions):
                raise ValueError("New exclusions declined. No Google changes made.")
            approved.update({item["record"]: digest(item) for item in additions})
        print(
            f"Excluding {len(issues)} reviewed records from this run and its verification."
        )
    if issues:
        print("Keep matching-review.json private. It contains event titles and dates.")
        if not audit and reviewed is None:
            raise ValueError(
                "Resolve matching issues before import. No Google changes made."
            )
    return actions


def missing_owner(event, owner):
    if "iCalUID" not in event:
        return False
    people = [event.get("organizer", {}), *event.get("attendees", [])]
    return all(
        p.get("email", "").strip().casefold() != owner.casefold() for p in people
    )


def include_calendar_owner(event, owner):
    # Build a separate upload body so earlier destination.json fingerprints remain valid.
    if not missing_owner(event, owner):
        return event
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", owner):
        raise ValueError("Primary calendar ID is not an email address.")
    return {
        **event,
        "attendees": [
            *event.get("attendees", []),
            {"email": owner, "responseStatus": "needsAction"},
        ],
    }


def summarize_writes(target, actions, existing, mode):
    """Report the selected records and return the exact event write queue."""
    counts = Counter()
    pending = []
    for event in target:
        action, eid = actions[event["id"]]
        if action == "recolor" and event_color_matches(
            existing[eid], event["eventLabelId"]
        ):
            action = "colored"
        counts[action] += 1
        if action in ("insert", "recolor"):
            pending.append(event)

    heading = {
        "sample": "Selected sample",
        "audit": "Eligible records (read-only audit)",
        "verify": "Eligible records (read-only verification)",
    }.get(mode, "Selected records")
    print(f"{heading}: {len(target)}")
    print(f"Already imported: {counts['copied']}")
    print(f"Already correctly colored: {counts['colored']}")
    print(
        f"Remaining writes: {len(pending)} "
        f"(new events: {counts['insert']}, recolors: {counts['recolor']})"
    )
    if counts["preserve"]:
        print(
            f"Keeping {counts['preserve']} Gmail-generated events in place with their existing colors and privacy settings."
        )
    if counts["review"]:
        print(f"Existing copies needing review: {counts['review']}")
    return pending


# The empty ID is Google's clear-label PATCH value, never a palette entry.
DEFAULT_LABEL = {"id": "", "name": "Calendar default", "backgroundColor": ""}
EVENT_CHANGES = ("recolor", "clear color")
COLOR_CHANGES = (*EVENT_CHANGES, "repair label")
COLOR_CHECKED = ("correct", *COLOR_CHANGES)
COLOR_MAP = Path("color-map.json")
COLOR_REPORT = Path("color-audit.json")


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"Duplicate key in color-map.json: {key!r}")
        result[key] = value
    return result


def export_header_color(path):
    # VCALENDAR properties precede its components. Stop at the first component
    # so even a large or malformed event body never reaches the parser.
    from icalendar.parser import Contentline

    header = {}
    with path.open("rb") as stream:
        if (
            stream.readline().removeprefix(b"\xef\xbb\xbf").strip().upper()
            != b"BEGIN:VCALENDAR"
        ):
            raise ValueError(f"{path.name}: missing VCALENDAR header")
        pending = b""
        for line in stream:
            if line.startswith((b" ", b"\t")):
                if pending:
                    pending += line[1:].rstrip(b"\r\n")
                continue
            if pending:
                name, _, value = Contentline(pending.decode("utf8")).parts()
                header[name.upper()] = value
            if line.upper().startswith((b"BEGIN:", b"END:")):
                break
            pending = (
                line.rstrip(b"\r\n")
                if line.upper().startswith((b"X-APPLE-CALENDAR-COLOR", b"COLOR"))
                else b""
            )
    return calendar_rgb(
        header.get("X-APPLE-CALENDAR-COLOR") or header.get("COLOR") or ""
    )


def init_colors(folder):
    import colorsys

    if COLOR_MAP.exists():
        raise ValueError("Keeping existing color-map.json. Edit it directly.")
    colors = json.loads(COLORS.read_text("utf8")) if COLORS.exists() else {}
    palette, files, by_hex = {}, {}, {}
    for path in export_files(folder):
        if path.name in colors:
            value = str(colors[path.name]).strip().upper()
        else:
            value = export_header_color(path)
        if not HEX.fullmatch(value):
            raise ValueError(f"{path.name} needs a #RRGGBB value in colors.json")
        if value not in by_hex:
            h, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in bytes.fromhex(value[1:])))
            name = next(
                name
                for limit, name in [
                    (15, "Red"),
                    (42, "Orange"),
                    (68, "Yellow"),
                    (158, "Green"),
                    (180, "Teal"),
                    (197, "Cyan"),
                    (248, "Blue"),
                    (298, "Purple"),
                    (328, "Magenta"),
                    (348, "Pink"),
                    (361, "Red"),
                ]
                if h * 360 < limit
            )
            if s < 0.12:
                name = "Gray"
            elif name in ("Red", "Orange") and v < 0.65:
                name = "Brown"
            base = name
            index = 1
            while name in palette:
                index += 1
                name = f"{base} {index}"
            by_hex[value] = name
            palette[name] = value
        files[path.name] = by_hex[value]
    save(COLOR_MAP, {"colors": palette, "files": files})
    print(
        f"Created color-map.json with {len(palette)} suggested names for {len(files)} files. Review before use. No Google connection."
    )


def mapped_rows(rows):
    # Project display choices only AFTER computing the original plan fingerprint.
    if not COLOR_MAP.exists():
        return rows
    config = json.loads(COLOR_MAP.read_text("utf8"), object_pairs_hook=unique_keys)
    if (
        not isinstance(config, dict)
        or set(config) - {"colors", "files"}
        or not isinstance(config.get("colors"), dict)
        or not isinstance(config.get("files"), dict)
    ):
        raise ValueError("Expected colors and files objects in color-map.json.")
    files = config["files"]
    labels = {}
    folded = set()
    for name, value in config["colors"].items():
        if (
            not name
            or name.strip() != name
            or not name.isprintable()
            or len(name) > 50
            or name.casefold() in folded
        ):
            raise ValueError(f"Invalid or duplicate color name: {name!r}")
        if not isinstance(value, str) or not HEX.fullmatch(value):
            raise ValueError(f"Expected #RRGGBB for {name!r}")
        folded.add(name.casefold())
        labels[name] = {
            "id": str(
                uuid.uuid5(uuid.NAMESPACE_URL, "calendar-migrator/color/" + name)
            ),
            "name": name,
            "backgroundColor": value.upper(),
        }
    for key, name in files.items():
        if name is None:
            continue
        if not isinstance(name, str) or name not in labels:
            raise ValueError(f"Unknown color for {key!r} in color-map.json.")
    unknown = set(files) - {r["file"] for r in rows}
    if unknown:
        raise ValueError(
            f"Unknown source filename in color-map.json: {sorted(unknown)[0]!r}"
        )
    result = []
    for row in rows:
        if row["file"] not in files:
            result.append(row)
            continue
        name = files[row["file"]]
        label = DEFAULT_LABEL if name is None else labels[name]
        events = [dict(e, eventLabelId=label["id"]) for e in row["events"]]
        result.append(dict(row, events=events, label=label, mapped=True))
    return result


def color_inventory(api, path):
    # A Google event ID identifies a single resource on this calendar. Keep
    # distinct IDs separate even when they share a UID or migration key.
    items = {}
    conflicts = set()
    tokens = set()
    repeats = 0
    fields = (
        "id,iCalUID,etag,status,eventType,summary,start,eventLabelId,colorId,"
        "recurringEventId,originalStartTime,extendedProperties"
    )
    params = {
        "maxResults": 2500,
        "showDeleted": "false",
        "singleEvents": "false",
        "fields": f"nextPageToken,items({fields})",
    }
    while True:
        page = api.request(path, **params)
        for item in page.get("items", []):
            gid = item["id"]
            if gid in items:
                repeats += 1
                if items[gid] != item:
                    conflicts.add(gid)
            else:
                items[gid] = item
        token = page.get("nextPageToken")
        if not token:
            break
        if token in tokens:
            raise ValueError(
                "Google repeated a page token. Cannot verify a complete scan."
            )
        tokens.add(token)
        params["pageToken"] = token

    # Page order does not establish which version is current. Read each
    # conflicting resource once, including any live/cancelled disagreement.
    if repeats:
        print(
            f"Repeated Google rows: {repeats:,}. Rechecking {len(conflicts):,} IDs with differing details.",
            flush=True,
        )
    missing = 0
    for gid in sorted(conflicts):
        try:
            fresh = api.request(path + "/" + quote(gid, safe=""), fields=fields)
        except MissingResource:
            del items[gid]
            missing += 1
            continue
        if fresh.get("id") != gid:
            raise ValueError(
                "Google returned a different event ID during color recheck."
            )
        items[gid] = fresh
    if missing:
        print(f"Unavailable on recheck: {missing:,}. Excluded from color changes.")
    return {
        gid: item for gid, item in items.items() if item.get("status") != "cancelled"
    }


def color_scan(rows, primary, excluded, tz, cal, items, *, clear_only=False):
    # Match each Google record independently of the label it currently has.
    copies = {}
    native = defaultdict(list)
    labels = {r["label"]["id"]: r["label"] for r in rows}
    mapped = {r["label"]["id"] for r in rows if r.get("mapped")}
    remote = {
        label["id"]: label
        for label in cal.get("labelProperties", {}).get("eventLabels", [])
    }
    sources_by_uid = defaultdict(set)
    inactive = set(excluded)
    zone = ZoneInfo(tz)
    for row in rows:
        for event in row["events"]:
            key = source_key(event["extendedProperties"]["private"])
            sources_by_uid[key[1]].add(row["file"])
            if empty_series(event, zone):
                inactive.add(event["id"])
            if row["file"] == primary:
                native[key[1:]].append(event)
            else:
                copies[event["id"]] = event

    candidates = {}
    repeats = Counter()
    for gid, item in items.items():
        event = copies.get(inventory_key(item))
        matches = (
            native.get((digest(item["iCalUID"]), occurrence(item)), [])
            if item.get("iCalUID")
            else []
        )
        if event or matches:
            candidates[gid] = ([event] if event else []) + matches
            repeats.update(e["id"] for e in candidates[gid])

    result = {}
    for gid, item in items.items():
        choices = candidates.get(gid, [])
        inherited = False
        # Detached Google exceptions can belong to an imported master even
        # when they aren't standalone records in the source export.
        parent = item.get("recurringEventId")
        if not choices and parent:
            choices = candidates.get(parent, [])
            inherited = True
        expected = choices[0] if len(choices) == 1 else None
        record = expected["id"] if expected else None
        private = item.get("extendedProperties", {}).get("private", {})
        old = item.get("eventLabelId")
        entry = {
            "google_id": gid,
            "summary": item.get("summary", ""),
            "start": item.get("start"),
            "current": remote.get(old),
            "eventLabelId": old,
            "colorId": item.get("colorId"),
            "record": record,
            "source": None,
            "expected": None,
        }
        result[gid] = entry
        if expected:
            provenance = expected["extendedProperties"]["private"]
            entry["source"] = provenance["appleSource"]
            other_sources = sources_by_uid[provenance["sourceUIDHash"]] - {
                entry["source"]
            }
            if other_sources:
                entry["other_files_with_same_uid"] = sorted(other_sources)
            entry["expected"] = labels[expected["eventLabelId"]]
            entry["match"] = (
                "series"
                if inherited
                else ("import ID" if record in copies else "primary UID and occurrence")
            )
        if item.get("eventType", "default") != "default":
            reason = "protected event type"
        elif not choices:
            reason = "unknown source"
        elif not expected or repeats[record] != 1:
            reason = "ambiguous match"
        elif record in inactive:
            reason = "excluded"
        elif inherited and (
            items[parent].get("eventType", "default") != "default"
            or item.get("iCalUID") != items[parent].get("iCalUID")
        ):
            reason = "unverified series"
        elif record in copies and source_key(
            items[parent if inherited else gid]
            .get("extendedProperties", {})
            .get("private", {})
        ) != source_key(provenance):
            reason = "conflicting source metadata"
        elif any(k in private and private[k] != v for k, v in provenance.items()):
            reason = "conflicting source metadata"
        elif entry["expected"]["id"] == "":
            reason = "correct" if event_color_matches(item, "") else "clear color"
        elif clear_only:
            reason = "outside clear-only selection"
        elif old != entry["expected"]["id"]:
            reason = "recolor"
        elif not label_matches(
            remote.get(old), entry["expected"], row_name_required=old in mapped
        ):
            reason = "repair label"
        else:
            reason = "correct"
        entry["status"] = reason
    return result


def label_matches(actual, expected, *, row_name_required):
    return bool(
        actual
        and actual.get("backgroundColor", "").upper() == expected["backgroundColor"]
        and (not row_name_required or actual.get("name") == expected["name"])
    )


def color_report(results):
    save(COLOR_REPORT, list(results.values()))
    stats = Counter(entry["status"] for entry in results.values())
    print(
        f"Scanned {len(results):,} live Google records, including series masters and exceptions."
    )
    for status_name, count in sorted(stats.items()):
        print(f"{count:7,}  {status_name}")
    print("Private details in color-audit.json. Includes event titles and dates.")
    return sum(stats[k] for k in COLOR_CHANGES)


def repair_labels(cal, rows, results):
    old = cal.get("labelProperties", {}).get("eventLabels", [])
    by_id = {label["id"]: label for label in old}
    needed = {
        r["expected"]["id"]
        for r in results.values()
        if r["status"] in ("recolor", "repair label")
    }
    protected = {
        r["eventLabelId"] for r in results.values() if r["status"] not in COLOR_CHECKED
    }
    if not needed:
        return old
    changed = set()
    for row in rows:
        label = row["label"]
        key = label["id"]
        if key not in needed or key in changed:
            continue
        previous = by_id.get(key)
        if label_matches(previous, label, row_name_required=row.get("mapped", False)):
            continue
        if key in protected:
            raise ValueError(
                "A label definition would affect protected events. Choose another name in color-map.json."
            )
        if any(
            other["id"] != key
            and other.get("name", "").casefold() == label["name"].casefold()
            for other in old
        ) and row.get("mapped"):
            raise ValueError(
                f"Name already in use on Google. Choose another name for {label['name']!r}."
            )
        if previous:
            by_id[key] = dict(previous, backgroundColor=label["backgroundColor"])
            if row.get("mapped"):
                by_id[key]["name"] = label["name"]
        changed.add(key)
    base = dict(cal, labelProperties={"eventLabels": list(by_id.values())})
    return merged_labels(base, [r for r in rows if r["label"]["id"] in needed])


def run_colors(api, rows, saved, excluded, args):
    cal = api.request("/primary")
    if cal["id"] != saved["id"]:
        raise ValueError("Wrong destination account. No events requested.")
    path = "/" + quote(cal["id"], safe="")
    events_path = path + "/events"
    items = color_inventory(api, events_path)
    clear_only = args.clear_only
    results = color_scan(
        rows, args.primary_source, excluded, args.tz, cal, items, clear_only=clear_only
    )
    changes = Counter(
        r["source"] for r in results.values() if r["status"] in COLOR_CHANGES
    )
    for row in rows:
        label = row["label"]
        if clear_only and label["id"]:
            continue
        print(
            f"{row['file']!r} -> {label['name']!r} {label['backgroundColor']} ({changes[row['file']]:,} changes)"
        )
    count = color_report(results)
    if args.mode == "color-audit" or not count:
        print("No Google changes made.")
        return
    labels = repair_labels(cal, rows, results)
    prior = cal.get("labelProperties", {}).get("eventLabels", [])
    print(
        f"Primary calendar {cal['id']}. {count:,} records need color changes. Review color-audit.json first."
    )
    if input("Type RECOLOR to apply these changes: ").strip() != "RECOLOR":
        print("Cancelled. No Google changes made.")
        return
    save(
        Path("color-before-" + uuid.uuid4().hex + ".json"),
        {"labels": prior, "events": list(results.values())},
    )
    if labels != prior:
        if not cal.get("etag"):
            raise ValueError("Missing calendar ETag. No changes made.")
        api.request(
            path,
            body={"labelProperties": {"eventLabels": labels}},
            method="PATCH",
            etag=cal["etag"],
        )
        cal = api.request(path)
        current = {
            l["id"]: l for l in cal.get("labelProperties", {}).get("eventLabels", [])
        }
        if any(
            not label_matches(current.get(l["id"]), l, row_name_required=True)
            for l in labels
            if l not in prior
        ):
            raise RuntimeError(
                "Could not verify label definitions. Run color-audit before retrying."
            )
    # Always use actual Google IDs, including for imported meetings. No insert path.
    pending = [
        dict(id=gid, eventLabelId=r["expected"]["id"])
        for gid, r in results.items()
        if r["status"] in EVENT_CHANGES
    ]
    pending.sort(key=lambda e: bool(items[e["id"]].get("recurringEventId")))
    actions = {e["id"]: ("recolor", e["id"]) for e in pending}
    failures = {}
    if pending:
        progress = Progress(len(pending))
        progress.show(0, 0)
        done = 0

        def complete(event, future):
            nonlocal done
            try:
                future.result()
            except SystemFailure:
                raise
            except (RuntimeError, ValueError) as exc:
                failures[event["id"]] = str(exc)[:500]
            done += 1
            progress.show(done, len(failures))

        write_pending(api, events_path, items, actions, pending, args.threads, complete)
    print("Checking every live record again...")
    cal = api.request(path)
    final = color_scan(
        rows,
        args.primary_source,
        excluded,
        args.tz,
        cal,
        color_inventory(api, events_path),
        clear_only=clear_only,
    )
    for gid, reason in failures.items():
        if gid in final:
            final[gid]["write_error"] = reason
    remaining = color_report(final)
    lost = sum(
        r["status"] in COLOR_CHECKED
        and final.get(gid, {}).get("status") not in COLOR_CHECKED
        for gid, r in results.items()
    )
    if remaining or lost:
        raise CompletedWithFailures(
            f"Color verification incomplete. {remaining} mismatches and {lost} records no longer verifiable. See color-audit.json."
        )
    print("All matched, eligible records have the expected colors.")


INSPECT_FIELDS = (
    "id,iCalUID,status,start,recurringEventId,originalStartTime,recurrence,"
    "eventLabelId,colorId,extendedProperties"
)


def inspect_selection(report, unknown):
    if unknown:
        return [row for row in report if row.get("status") == "unknown source"]
    query = input("Event title or part of it (local search): ").strip().casefold()
    if not query:
        return []
    matches = [row for row in report if query in row["summary"].casefold()]
    if len(matches) <= 1:
        return matches
    for i, row in enumerate(matches, 1):
        print(
            f"{i:4}  {row['summary']!r}  {inspect_start(row.get('start'))}  {row['status']}"
        )
    answer = input("Choose a record number or press Return to cancel: ").strip()
    if not answer:
        return []
    if not answer.isdecimal() or not 1 <= int(answer) <= len(matches):
        raise DiagnosticError("Invalid selection. No Google connection.")
    return [matches[int(answer) - 1]]


def inspect_start(start):
    start = start or {}
    return repr(start.get("date", start.get("dateTime", "unavailable")))


def inspect_exports(folder):
    # Compare original UIDs directly, including files with overlapping UIDs.
    # A title is only a search hint. Never use it as migration identity.
    sources = []
    for path in export_files(folder):
        cal = Calendar.from_ical(path.read_bytes())
        if cal.name != "VCALENDAR" or cal.errors:
            raise DiagnosticError(
                "Could not read an original calendar. Check the export folder."
            )
        for event in cal.walk("VEVENT"):
            uid = str(event.get("UID", "")).strip()
            if not uid:
                continue
            start = getattr(event.get("DTSTART"), "dt", None)
            sources.append(
                (
                    path.name,
                    uid,
                    str(event.get("SUMMARY", "")).casefold(),
                    "RECURRENCE-ID" in event,
                    start.isoformat() if start else "unavailable",
                    [rule.to_ical().decode() for rule in many(event, "RRULE")],
                )
            )
    return sources


def inspect_get(api, path, gid):
    if not isinstance(gid, str) or not gid or gid in (".", ".."):
        raise DiagnosticError("Invalid event ID in audit or parent link.")
    try:
        item = api.request(path + "/" + quote(gid, safe=""), fields=INSPECT_FIELDS)
    except MissingResource:
        return None
    if item.get("id") != gid:
        raise DiagnosticError(
            "Google returned a different event ID. Inspection stopped."
        )
    return item


def describe_live(label, item, palette, exports):
    if item is None:
        print(f"{label} unavailable (not found or inaccessible).")
        return
    rules = item.get("recurrence", [])
    print(
        f"{label} · {item.get('status', 'unspecified')!r} · start {inspect_start(item.get('start'))}"
    )
    print("  Parent link", "present" if item.get("recurringEventId") else "absent")
    if item.get("originalStartTime"):
        print("  Original occurrence start", inspect_start(item["originalStartTime"]))
    print(
        "  Own recurrence rules",
        [r for r in rules if r.startswith(("RRULE:", "EXRULE:"))]
        or ("date list only" if rules else "none"),
    )
    lid = item.get("eventLabelId")
    if lid in palette:
        color = palette[lid]
        print(f"  Color label {color.get('name')!r} {color.get('backgroundColor')!r}")
    elif lid:
        print("  Label ID present but absent from the current palette")
    elif item.get("colorId"):
        print("  Legacy color", repr(item["colorId"]))
    else:
        print("  No explicit color returned")
    src, uid_hash, slot = source_key(
        item.get("extendedProperties", {}).get("private", {})
    )
    if any((src, uid_hash, slot)):
        print(
            f"  Migration metadata · file {src!r} · occurrence {slot!r} · UID hash {'present' if uid_hash else 'absent'}"
        )
        if uid_hash:
            files = {f for f, uid, *_ in exports if digest(uid) == uid_hash}
            print("  Source UID hash matches", sorted(files) or "no export")
    else:
        print("  Migration metadata absent")
    if item.get("iCalUID"):
        files = {f for f, uid, *_ in exports if item["iCalUID"] == uid}
        print("  Google iCalUID matches", sorted(files) or "no export")
    else:
        print("  Google iCalUID absent")


def inspect_record(api, path, row, by_id, palette, exports):
    print(
        f"Audit · {row['summary']!r} · {inspect_start(row.get('start'))} · {row['status']}"
    )
    item = inspect_get(api, path, row["google_id"])
    describe_live("Event", item, palette, exports)
    if not item:
        return
    parent = None
    parent_id = item.get("recurringEventId")
    if parent_id:
        audited = by_id.get(parent_id)
        print(
            "Parent in previous audit",
            f"{audited['status']} · source {audited.get('source')!r}"
            if audited
            else "no",
        )
        parent = inspect_get(api, path, parent_id)
        describe_live("Parent series", parent, palette, exports)
        if parent and item.get("iCalUID") and parent.get("iCalUID"):
            print(
                "  Event and parent iCalUIDs",
                "match" if item["iCalUID"] == parent["iCalUID"] else "differ",
            )
    live = [x for x in (item, parent) if x]
    uids = {x.get("iCalUID") for x in live}
    hashes = {
        source_key(x.get("extendedProperties", {}).get("private", {}))[1] for x in live
    }
    ids = {inventory_key(x) for x in live}
    for name, uid, title, exception, start, rules in exports:
        if exception:
            continue
        evidence = []
        if uid in uids:
            evidence.append("iCalUID")
        if hashes - {None} and digest(uid) in hashes:
            evidence.append("source UID hash")
        if "ac" + digest([name, uid, ""]) in ids:
            evidence.append("import ID")
        if not evidence and title != row["summary"].casefold():
            continue
        print(
            f"Export {name!r} · start {start} · RRULE {rules or 'none'} · {', '.join(evidence) or 'title only'}"
        )


def inspect_cli():
    p = argparse.ArgumentParser(
        description="Read-only event and parent lookup from the last color audit."
    )
    p.add_argument("--folder", type=Path, default=Path("exports"))
    p.add_argument(
        "--unknown",
        action="store_true",
        help="Inspect all unknown-source entries from the last color audit.",
    )
    args = p.parse_args(sys.argv[2:])
    if not COLOR_REPORT.exists() or not STATE.exists():
        raise SystemExit("Use the original migration folder and run color-audit first.")
    try:
        report = json.loads(COLOR_REPORT.read_bytes())
        selected = inspect_selection(report, args.unknown)
        if not selected:
            print("No records selected. No Google connection.")
            return
        by_id = {r["google_id"]: r for r in report}
        owner = json.loads(STATE.read_bytes())["id"]
        exports = inspect_exports(args.folder)
        print(
            f"Inspecting {len(selected)} records. Choose the original Google account for read-only access.",
            flush=True,
        )
        api = Google(readonly=True)
        try:
            cal = api.request("/primary", fields="id,labelProperties")
            if cal["id"] != owner:
                raise DiagnosticError("Wrong Google account. No events were requested.")
            palette = {
                l["id"]: l
                for l in cal.get("labelProperties", {}).get("eventLabels", [])
            }
            path = "/" + quote(owner, safe="") + "/events"
            for row in selected:
                inspect_record(api, path, row, by_id, palette, exports)
        finally:
            api.session.close()
        print("Read-only inspection finished. No changes made.")
    except DiagnosticError as exc:
        raise SystemExit(str(exc)) from None
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("Inspection cancelled.") from None
    except Exception as exc:
        raise SystemExit(
            f"Inspection stopped ({type(exc).__name__}). Check local files and Google access. No raw details printed."
        ) from None


def find_colors():
    if not COLOR_REPORT.exists():
        raise ValueError("Run color-audit first to build color-audit.json.")
    query = (
        input("Search private audit by event title (local only): ").strip().casefold()
    )
    if not query:
        return

    def description(label):
        if not label:
            return "no custom label"
        if label.get("id") == "":
            return "Calendar default"
        return f"{label.get('name', '')!r} {label.get('backgroundColor', '')!r}"

    matches = 0
    for row in json.loads(COLOR_REPORT.read_bytes()):
        if query not in row["summary"].casefold():
            continue
        matches += 1
        start = row["start"] or {}
        print(f"{row['summary']!r} {start.get('dateTime', start.get('date'))!r}")
        print(f"  Source {row['source']!r} ({row.get('match', 'no unique match')})")
        current = description(row["current"])
        if not row["current"] and row.get("colorId"):
            current = f"Legacy color {row['colorId']!r}"
        elif not row["current"] and not row.get("eventLabelId"):
            current = "Calendar default"
        print(
            f"  Current {current} · Expected {description(row['expected']) if row['expected'] else 'unknown'} · {row['status']}"
        )
        if row.get("other_files_with_same_uid"):
            print(
                f"  Also exported with the same UID in {row['other_files_with_same_uid']!r}"
            )
    print(f"{matches} matching records in the last local audit.")


def color_command(args):
    rows, _, problems = plan(args.folder, args.tz, persist=False)
    if problems:
        raise ValueError("Resolve export problems with preview first.")
    saved = json.loads(STATE.read_bytes())
    fingerprint, reviewed = plan_identity(
        rows, args.tz, args.primary_source, args.skip_reviewed
    )
    if saved.get("plan") != fingerprint:
        raise ValueError(
            "Use the original exports, colors.json, time zone, source selection and reviewed flags."
        )
    excluded = {r["record"] for r in reviewed or []} | set(
        saved.get("additional_exclusions", {})
    )
    rows = mapped_rows(rows)
    if args.clear_only and not any(r["label"]["id"] == "" for r in rows):
        raise ValueError(
            "Set at least one filename to null in color-map.json before using --clear-only."
        )
    print("Choose the original Google account in the browser.")
    api = Google(readonly=args.mode == "color-audit")
    api.cooldowns = args.cooldowns
    try:
        run_colors(api, rows, saved, excluded, args)
    finally:
        api.session.close()


def plan_identity(rows, tz, primary_source, skip_reviewed):
    if primary_source is not None and primary_source not in {r["file"] for r in rows}:
        raise ValueError("--primary-source must match an export filename exactly.")
    fingerprint = digest(["primary-v2", tz, primary_source, rows])
    reviewed = None
    if skip_reviewed:
        reviewed = json.loads(Path("skip-reviewed.json").read_text("utf8"))
        if not isinstance(reviewed, list) or not reviewed:
            raise ValueError(
                "Expected a nonempty copy of matching-review.json in skip-reviewed.json"
            )
        fingerprint = digest([fingerprint, reviewed])
    return fingerprint, reviewed


EMPTY_SERIES = "Empty recurring series — safely skipped"


def eligible_rows(rows, tz, reviewed=None, approved=None):
    # Preserve the original rows for plan_identity and the exact match checks
    # for previously reviewed exclusions. Never filter detached edits by UID.
    protected = {item["record"] for item in reviewed or []} | set(approved or {})
    zone = ZoneInfo(tz)
    result = []
    skipped = 0
    for row in rows:
        events = []
        for event in row["events"]:
            if event["id"] not in protected and empty_series(event, zone):
                skipped += 1
            else:
                events.append(event)
        result.append(dict(row, events=events))
    return result, skipped


def upload(
    api,
    rows,
    tz,
    primary_source,
    mode,
    confirm=None,
    skip_reviewed=False,
    include_owner=False,
    review_new=None,
    threads=DEFAULT_THREADS,
    plain=False,
):
    if threads < 1:
        raise ValueError("Thread count must be positive.")
    cal = api.request("/primary")
    calendar_id = cal["id"]
    fingerprint, reviewed = plan_identity(rows, tz, primary_source, skip_reviewed)
    state = {"plan": fingerprint, "id": calendar_id}
    approved = {}
    if review_new is not None and (
        not STATE.exists() or not skip_reviewed or mode != "apply"
    ):
        raise ValueError(
            "--review-new requires a previously confirmed apply or sample and apply --skip-reviewed."
        )
    if STATE.exists():
        saved = json.loads(STATE.read_text("utf8"))
        approved = saved.pop("additional_exclusions", {})
        if (
            saved != state
            or not isinstance(approved, dict)
            or (approved and not skip_reviewed)
        ):
            raise ValueError(
                "Destination account or import plan changed (or state is from the old script). Use the original account and inputs; do not reuse old secondary-calendar state."
            )
    elif mode == "verify":
        raise ValueError("No destination to verify")
    path = "/" + quote(calendar_id, safe="")
    events_path = path + "/events"
    rows, skipped = eligible_rows(mapped_rows(rows), tz, reviewed, approved)
    print(f"{EMPTY_SERIES}: {skipped}")
    existing = inventory(api, events_path)
    print(f"Primary calendar: {cal.get('summary', '')} ({calendar_id})")
    actions = prepare_actions(
        rows,
        existing,
        primary_source,
        audit=mode == "audit",
        reviewed=reviewed,
        approved=approved,
        review_new=review_new,
    )
    target = []
    for row in rows:
        eligible = [e for e in row["events"] if e["id"] in actions]
        if mode == "sample":
            eligible = sorted(eligible, key=lambda e: not bool(e.get("attendees")))[:1]
        target.extend(eligible)
    if mode == "audit":
        summarize_writes(target, actions, existing, mode)
        print("Read-only audit finished. No Google changes made.")
        return
    if not target and not skipped:
        raise ValueError("No eligible records. No Google changes made.")
    source_files = [row["file"] for row in rows]
    rows = [row for row in rows if row["events"]]
    merged = merged_labels(cal, rows) if target else []
    owner_count = sum(
        actions[e["id"]][0] == "insert" and missing_owner(e, calendar_id)
        for e in target
    )
    if owner_count and mode != "verify":
        if not include_owner:
            raise ValueError(
                f"{owner_count} selected meeting copies lack the calendar owner. Use --include-owner to add the owner as an attendee with no RSVP. No Google changes made in this run."
            )
        print(
            f"Adding {calendar_id} as an unanswered attendee to {owner_count} new meeting copies."
        )
        target = [
            include_calendar_owner(e, calendar_id)
            if actions[e["id"]][0] == "insert"
            else e
            for e in target
        ]
    pending = summarize_writes(target, actions, existing, mode)
    if mode != "verify":
        destinations = [actions[e["id"]][1] for e in pending]
        if len(set(destinations)) != len(destinations):
            raise ValueError(
                "Duplicate destination in write queue. No Google changes made."
            )
        if pending:
            print(f"Event writes will use up to {min(len(pending), threads)} workers.")
        if confirm is not None and not confirm(calendar_id):
            print("Cancelled. No changes made.")
            return
        if approved:
            state["additional_exclusions"] = approved
        save(STATE, state)
        if target:
            merged = update_labels(api, path, cal, rows)
            cal = api.request(path)
    remote = {l["id"]: l for l in cal.get("labelProperties", {}).get("eventLabels", [])}
    for label in merged:
        actual = remote.get(label["id"], {})
        if actual.get("backgroundColor", "").upper() != label.get(
            "backgroundColor", ""
        ).upper() or actual.get("name") != label.get("name"):
            raise ValueError("Google did not return the expected labels.")
    run_events(
        api,
        events_path,
        existing,
        target,
        actions,
        mode,
        pending,
        threads,
        plain=plain,
        source_files=source_files,
    )


class SystemFailure(RuntimeError):
    pass


class CompletedWithFailures(RuntimeError):
    pass


class Progress:
    def __init__(self, total):
        self.total = total
        self.start = time.monotonic()
        self.tty = sys.stderr.isatty()
        self.last = -1
        self.previous_width = 0

    def show(self, done, errors):
        now = time.monotonic()
        if done not in (0, self.total):
            if self.tty and now - self.last < 0.4:
                return
            if not self.tty and done % 100:
                return
        self.last = now
        fraction = done / self.total
        eta = "calculating"
        if done:
            seconds = round((now - self.start) * (self.total - done) / done)
            eta = f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
        bars = int(fraction * 18)
        line = f"[{'#' * bars}{'-' * (18 - bars)}] {fraction:5.1%} {done}/{self.total} ETA {eta} errors {errors}"
        if self.tty:
            # Overwrite any suffix left when the ETA or counts get shorter.
            width = len(line)
            line = "\r" + line.ljust(self.previous_width)
            self.previous_width = width
        status(
            line,
            end="" if self.tty and done < self.total else "\n",
        )


def failure(event, action, stage, exc):
    return {
        "record": event["id"],
        "file": event["extendedProperties"]["private"]["appleSource"],
        "summary": event["summary"],
        "start": event["start"],
        "operation": action,
        "stage": stage,
        "error": str(exc)[:1200],
    }


def write_event(api, path, existing, event, action, eid):
    if action == "recolor":
        return recolor_event(
            api, path + "/" + quote(eid, safe=""), existing[eid], event["eventLabelId"]
        )
    # Omit the override on new events. Use an explicit empty value only
    # when patching existing events.
    payload = dict(event)
    if payload["eventLabelId"] == "":
        del payload["eventLabelId"]
    if "iCalUID" in event:
        del payload["id"]
        result = api.request(path + "/import", body=payload, eventLabelVersion=1)
    else:
        result = api.request(
            path, body=payload, eventLabelVersion=1, sendUpdates="none"
        )
    check(event, result)
    return True


def write_pending(api, path, existing, actions, pending, threads, complete):
    # Keep a primary series and its exceptions in source order. Independent
    # inserts have distinct migration identities, even for edited occurrences.
    groups = defaultdict(deque)
    for event in pending:
        action, eid = actions[event["id"]]
        series = existing[eid].get("recurringEventId") if action == "recolor" else None
        groups[(action, series or eid)].append(event)
    ready = deque(groups.values())
    workers = min(threads, len(ready))
    local = threading.local()
    init_lock = threading.Lock()

    def initialize():
        with init_lock:
            local.api = sessions.enter_context(api.worker())

    display = api.gate.dashboard if api.gate else None
    if display:
        display.workers = workers

    def write(event):
        with display.worker(event) if display else nullcontext():
            return write_event(local.api, path, existing, event, *actions[event["id"]])

    # Only the coordinator updates the reports, error journal and progress.
    # Never enqueue the entire import: a fatal error must stop further writes.
    active = {}
    with (
        ExitStack() as sessions,
        ThreadPoolExecutor(max_workers=workers, initializer=initialize) as pool,
    ):
        try:
            while ready or active:
                while ready and len(active) < workers:
                    group = ready.popleft()
                    event = group.popleft()
                    active[pool.submit(write, event)] = event, group
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    event, group = active.pop(future)
                    complete(event, future)
                    if group:
                        ready.appendleft(group)
        except BaseException:
            if api.gate is not None:
                api.gate.stopped.set()
            for future in active:
                future.cancel()
            raise


def live_dashboard(pending, threads, gate, plain, source_files=()):
    if plain or gate is None or not sys.stderr.isatty() or not sys.stdout.isatty():
        return None
    try:
        from rich.console import Console
        from migration_dashboard import Dashboard
    except ImportError:
        status("Using plain progress. Install requirements.txt for the live dashboard.")
        return None
    console = Console(stderr=True, markup=False, highlight=False, emoji=False)
    if console.is_dumb_terminal:
        return None
    return Dashboard(pending, min(threads, len(pending)), gate, console, source_files)


def print_verification_sources(source_files, target, errors):
    checked = Counter(dict.fromkeys(source_files, 0))
    unresolved = Counter()
    for event in target:
        name = event["extendedProperties"]["private"]["appleSource"]
        checked[name] += 1
        if event["id"] in errors:
            unresolved[name] += 1

    print(f"Verification by source · {len(checked)} files")
    print(" Checked  Verified  Unresolved  Source file")
    for name, count in checked.items():
        failed = unresolved[name]
        label = "".join(c if c.isprintable() else " " for c in name)
        print(f"{count:8,}  {count - failed:8,}  {failed:10,}  {label}")


def run_events(
    api,
    events_path,
    existing,
    target,
    actions,
    mode,
    pending,
    threads,
    *,
    plain=False,
    source_files=(),
):
    if mode == "verify":
        pending = []
    added = recolored = 0
    errors = {}
    run_id = uuid.uuid4().hex

    def record(event, action, stage, exc):
        entry = failure(event, action, stage, exc)
        if event["id"] in errors:
            errors[event["id"]]["verification_error"] = entry["error"]
            return
        errors[event["id"]] = entry
        append_error(dict(entry, run=run_id, time=datetime.now(UTC).isoformat()))

    if pending:
        print(
            "Progress counts pending writes only. Final verification follows.",
            flush=True,
        )
        display = live_dashboard(pending, threads, api.gate, plain, source_files)
        if not display:
            progress = Progress(len(pending))
            progress.show(0, 0)
        finished = 0

        def complete(event, future):
            nonlocal added, recolored, finished
            action, _ = actions[event["id"]]
            changed = False
            try:
                changed = future.result()
            except SystemFailure:
                raise
            except (RuntimeError, ValueError) as exc:
                record(event, action, "write", exc)
            else:
                if action == "recolor":
                    recolored += int(changed)
                else:
                    added += 1
            finished += 1
            if display:
                display.complete(event, action, event["id"] not in errors, changed)
            else:
                progress.show(finished, len(errors))

        with display.live() if display else nullcontext():
            write_pending(
                api, events_path, existing, actions, pending, threads, complete
            )
        if display:
            print(
                f"Transient errors {display.transient} (rate limits {display.limits}). Recovered events {display.recovered}. Provisional write errors {len(errors)}."
            )
    write_errors = set(errors)
    print(f"Verifying {len(target)} selected records against Google...", flush=True)
    final = inventory(api, events_path) if pending else existing
    for event in target:
        action, eid = actions[event["id"]]
        actual = final.get(eid)
        try:
            if action == "preserve":
                if (
                    not actual
                    or actual.get("eventType") != "fromGmail"
                    or actual.get("status") == "cancelled"
                    or actual.get("iCalUID") != existing[eid].get("iCalUID")
                ):
                    raise RuntimeError("Could not verify preserved Gmail event")
            elif action == "recolor":
                if (
                    not actual
                    or actual.get("status") == "cancelled"
                    or not event_color_matches(actual, event["eventLabelId"])
                ):
                    raise RuntimeError("Could not verify existing event label")
            else:
                check(event, actual)
        except (RuntimeError, ValueError) as exc:
            record(event, action, "verify", exc)
        else:
            errors.pop(event["id"], None)
    report = Path("sample-failures.json" if mode == "sample" else "failed-events.json")
    save(report, list(errors.values()))
    if write_errors:
        print(
            f"Write errors cleared by verification: {len(write_errors - errors.keys())} of {len(write_errors)}."
        )
    print_verification_sources(source_files, target, errors)
    print(
        f"Added {added}, recolored {recolored}. Verified {len(target) - len(errors)}/{len(target)} including unchanged Gmail events. Unresolved: {len(errors)}."
    )
    if errors:
        raise CompletedWithFailures(
            f"Finished with {len(errors)} unresolved records. See {report} locally. Run python merge.py errors for counts."
        )


class DiagnosticError(Exception):
    """Only fixed, non-sensitive messages are safe to display."""


def diagnostic_failures(unresolved):
    if unresolved:
        path = Path("failed-events.json")
        if not path.exists():
            raise DiagnosticError("No completed apply or verify report found.")
        entries = json.loads(path.read_bytes())
        if not isinstance(entries, list):
            raise DiagnosticError("Invalid unresolved report.")
    else:
        # Atomic replacements give us a single snapshot even during apply.
        entries = []
        last = None
        skipped = 0
        for line in read_history().splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if not isinstance(entry, dict) or not entry.get("run"):
                skipped += 1
                continue
            if entry["run"] != last:
                last = entry["run"]
                entries.clear()
            entries.append(entry)
        if skipped:
            print(f"Skipped legacy or unreadable log lines: {skipped}")
        if PENDING.exists():
            print("An error is being saved and may appear in the next snapshot.")
    if any(
        e.get("operation") not in {"insert", "copied", "review", "recolor", "preserve"}
        for e in entries
    ):
        raise DiagnosticError("Unrecognized error report format.")
    return {e["record"]: e["operation"] for e in entries}


def source_key(private):
    return tuple(
        private.get(k) for k in ("appleSource", "sourceUIDHash", "sourceOccurrence")
    )


def diagnostic_matches(api, path, selected):
    # Match by stable migration identity first. Native primary events have
    # their original Google IDs and require a UID plus recurrence occurrence.
    native = defaultdict(list)
    metadata = defaultdict(list)
    for eid, (expected, action) in selected.items():
        key = source_key(expected["extendedProperties"]["private"])
        if action in ("preserve", "recolor"):
            native[key[1:]].append(eid)
        else:
            metadata[key].append(eid)
    matches = defaultdict(dict)
    for actual in inventory_items(api, path, include_deleted=True):
        ids = set()
        for key in (actual["id"], inventory_key(actual)):
            if key in selected:
                ids.add(key)
        if native and actual.get("iCalUID"):
            ids.update(native.get((digest(actual["iCalUID"]), occurrence(actual)), ()))
        private = actual.get("extendedProperties", {}).get("private", {})
        ids.update(metadata.get(source_key(private), ()))
        for key in ids:
            matches[key][actual["id"]] = actual
    return matches


def diagnostic_fields(expected, action, matches):
    if not matches:
        return {"No matching record found"}
    if len(matches) > 1:
        return {"Multiple matching records"}
    actual = next(iter(matches.values()))
    if actual.get("status") == "cancelled":
        # Deleted entries can be tombstones with no other fields.
        return {"Cancelled or deleted"}
    if action == "preserve":
        return (
            set()
            if actual.get("eventType") == "fromGmail"
            else {"Gmail event type changed"}
        )
    issues = set()
    if expected["eventLabelId"] == "":
        if not event_color_matches(actual, ""):
            issues.add("Unexpected event color override")
    elif not actual.get("eventLabelId"):
        issues.add("Color label missing")
    elif actual["eventLabelId"] != expected["eventLabelId"]:
        issues.add("Color label differs")
    if action == "recolor":
        return issues
    if inventory_key(actual) != expected["id"]:
        issues.add("Migration identity differs")
    private = actual.get("extendedProperties", {}).get("private", {})
    if not private.get("appleSource"):
        issues.add("Source filename metadata missing")
    elif (
        private["appleSource"]
        != expected["extendedProperties"]["private"]["appleSource"]
    ):
        issues.add("Source filename metadata differs")
    if expected.get("iCalUID"):
        if not actual.get("iCalUID"):
            issues.add("Meeting UID missing")
        elif expected["iCalUID"] != actual["iCalUID"]:
            issues.add("Meeting UID differs")
        guests = {g.get("email", "").casefold() for g in actual.get("attendees", [])}
        if any(
            g["email"].casefold() not in guests for g in expected.get("attendees", [])
        ):
            issues.add("Expected attendee missing")
        if (
            "organizer" in expected
            and actual.get("organizer", {}).get("email", "").casefold()
            != expected["organizer"]["email"].casefold()
        ):
            issues.add("Organizer missing or different")
    return issues


def diagnostic_time(value, zone):
    if "date" in value:
        return datetime.fromisoformat(value["date"]).replace(tzinfo=zone)
    instant = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
    if instant.tzinfo is None:
        return instant.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return instant.astimezone(
        ZoneInfo(value["timeZone"]) if value.get("timeZone") else zone
    )


def historical(event, now, zone):
    """True if all occurrences ended, False if any remain, else None."""
    return recurrence_exhausted(event, zone, cutoff=now)


def empty_series(event, zone):
    # DTSTART always participates in the planned series. Without an explicit
    # exclusion it survives, even if the rule generates no further dates.
    if not any(
        line.startswith(("EXDATE:", "EXDATE;")) for line in event.get("recurrence", ())
    ):
        return False
    return recurrence_exhausted(event, zone, cutoff=None) is True


def recurrence_exhausted(event, zone, *, cutoff):
    """With no cutoff, even one non-excluded occurrence disproves emptiness."""

    try:
        start = diagnostic_time(event["start"], zone)
        end = diagnostic_time(event["end"], zone)
        lines = event.get("recurrence", [])
        if not lines:
            return cutoff is not None and end.astimezone(UTC) <= cutoff
        from dateutil.rrule import rrulestr

        daily = "date" in event["start"]
        origin = start.replace(tzinfo=None) if daily else start
        duration = end - start if daily else end.astimezone(UTC) - start.astimezone(UTC)
        rules = []
        dates = {origin}
        excluded = set()
        for line in lines:
            kind, value = line.split(":", 1)
            if kind == "RRULE":
                if re.search(r"(?:^|;)(?:INTERVAL|COUNT)=(?:0+|-[0-9]+)(?:;|$)", value):
                    return None
                rules.append(rrulestr(line, dtstart=origin))
            elif kind.split(";")[0] in ("EXDATE", "RDATE"):
                target = excluded if kind.startswith("EXDATE") else dates
                for token in value.split(","):
                    if daily:
                        target.add(datetime.strptime(token, "%Y%m%d"))
                    else:
                        target.add(
                            datetime.strptime(token, "%Y%m%dT%H%M%SZ").replace(
                                tzinfo=UTC
                            )
                        )
            else:
                return None  # EXRULE or an unsupported recurrence
        for sequence in [dates, *rules]:
            for index, when in enumerate(sequence):
                if index >= 10000:
                    return None
                instant = when if daily else when.astimezone(UTC)
                if instant in excluded:
                    continue
                if cutoff is None:
                    return False
                finish = (
                    (when + duration).replace(tzinfo=zone)
                    if daily
                    else instant + duration
                )
                if finish.astimezone(UTC) > cutoff:
                    return False
        return True
    except (ValueError, KeyError, TypeError, OverflowError):
        return None


def retained_details(expected, actual, zone):
    """Report only fields present in the requested Google projection."""
    title = bool(actual.get("summary"))
    span = bool(actual.get("start") and actual.get("end"))
    if title and span:
        yield "Title and both endpoints returned"
    elif any(
        actual.get(k)
        for k in (
            "summary",
            "start",
            "end",
            "recurrence",
            "location",
            "description",
            "attendees",
            "organizer",
        )
    ):
        yield "Partial event details returned"
    elif any(
        actual.get(k)
        for k in (
            "iCalUID",
            "extendedProperties",
            "originalStartTime",
            "recurringEventId",
            "colorId",
            "eventLabelId",
        )
    ):
        yield "Metadata only"
    else:
        yield "Deletion marker only"
    if actual.get("recurringEventId"):
        yield "Linked to a Google recurring series"
    if title and actual["summary"] == expected["summary"]:
        yield "Title matches plan"
    if span:
        try:
            if all(
                ("date" in actual[k]) == ("date" in expected[k])
                and diagnostic_time(actual[k], zone).astimezone(UTC)
                == diagnostic_time(expected[k], zone).astimezone(UTC)
                for k in ("start", "end")
            ):
                yield "Start and end match plan"
        except (ValueError, KeyError, TypeError, OverflowError):
            pass


def diagnostic_profile(label, records, masters, now, zone):
    counts = Counter()
    details = Counter()
    for event, actual in records:
        source, uid, occurrence_id = source_key(event["extendedProperties"]["private"])
        if occurrence_id != "master":
            kind = (
                "Edited occurrences"
                if (source, uid) in masters
                else "Occurrences recovered without master"
            )
        else:
            kind = (
                "Recurring series masters"
                if event.get("recurrence")
                else "Standalone events"
            )
        counts[kind] += 1
        counts[
            "Tentative" if event.get("status") == "tentative" else "Not tentative"
        ] += 1
        counts["All-day" if "date" in event["start"] else "Timed"] += 1
        timing = {
            True: "Ended",
            False: "Ongoing or future",
            None: "Timing undetermined",
        }
        counts[timing[historical(event, now, zone)]] += 1
        if actual is not None:
            details.update(retained_details(event, actual, zone))
    print(f"Source profile — {label} ({len(records)})")
    for group in [
        (
            "Standalone events",
            "Recurring series masters",
            "Edited occurrences",
            "Occurrences recovered without master",
        ),
        ("Tentative", "Not tentative"),
        ("All-day", "Timed"),
        ("Ended", "Ongoing or future", "Timing undetermined"),
    ]:
        print("  " + " · ".join(f"{key}: {counts[key]}" for key in group))
    answer = (
        "no"
        if counts["Ongoing or future"]
        else "undetermined"
        if counts["Timing undetermined"]
        else "yes"
    )
    print(f"  Exclusively historical: {answer}")
    if details:
        print("Google fields on cancelled records (counts can overlap)")
        for key, n in sorted(details.items()):
            print(f"{n:6}  {key}")


def diagnose(args):
    failures = diagnostic_failures(args.unresolved)
    scope = (
        "Last completed apply/verify"
        if args.unresolved
        else "Latest run with logged errors"
    )
    print(f"{scope} — distinct records: {len(failures)}")
    if not failures:
        return
    if not STATE.exists():
        raise DiagnosticError(
            "Missing destination.json. Use the original migration folder."
        )
    saved = json.loads(STATE.read_bytes())
    rows, _, problems = plan(args.folder, args.tz, persist=False)
    if problems:
        raise DiagnosticError("Could not rebuild the original plan from these exports.")
    fingerprint, reviewed = plan_identity(
        rows, args.tz, args.primary_source, args.skip_reviewed
    )
    if saved.get("plan") != fingerprint:
        raise DiagnosticError(
            "Saved plan differs. Check exports, time zone, primary source and --skip-reviewed."
        )
    excluded = {item["record"] for item in reviewed or []} | set(
        saved.get("additional_exclusions", {})
    )
    selected = {}
    for row in mapped_rows(rows):
        for event in row["events"]:
            eid = event["id"]
            if eid not in failures or eid in excluded:
                continue
            if eid in selected:
                raise DiagnosticError("Duplicate record in migration plan.")
            operation = failures[eid]
            if args.include_owner and operation == "insert":
                event = include_calendar_owner(event, saved["id"])
            selected[eid] = event, operation
    if len(selected) != len(failures):
        raise DiagnosticError(
            "The selected report includes records outside this migration plan."
        )

    zone = ZoneInfo(args.tz)
    active = {
        eid: pair for eid, pair in selected.items() if not empty_series(pair[0], zone)
    }
    if len(active) != len(selected):
        print(f"{EMPTY_SERIES}: {len(selected) - len(active)}")
        selected = active
        if not selected:
            print("Still unresolved: 0")
            print("Only empty series in this report. No Google connection.")
            return

    print(
        "Choose the original Google account in the browser for read-only access.",
        flush=True,
    )
    api = Google(readonly=True)
    try:
        calendar_id = api.request("/primary", fields="id")["id"]
        if calendar_id != saved["id"]:
            raise DiagnosticError("Wrong Google account. No events were requested.")
        matches = diagnostic_matches(
            api, "/" + quote(calendar_id, safe="") + "/events", selected
        )
    finally:
        api.session.close()

    counts = Counter()
    kinds = Counter()
    profiles = defaultdict(list)
    masters = {
        key[:2]
        for row in rows
        for event in row["events"]
        if (key := source_key(event["extendedProperties"]["private"]))[2] == "master"
    }
    now = datetime.now(UTC)
    ok = 0
    for eid, (expected, operation) in selected.items():
        issues = diagnostic_fields(expected, operation, matches[eid])
        if not issues:
            ok += 1
            continue
        counts.update(issues)
        if "Cancelled or deleted" in issues:
            profiles["cancelled or deleted"].append(
                (expected, next(iter(matches[eid].values())))
            )
        else:
            profiles["other unresolved"].append((expected, None))
        if operation in ("preserve", "recolor"):
            kinds["Existing primary events"] += 1
        elif expected.get("iCalUID"):
            kinds["Meeting copies"] += 1
        else:
            kinds["Ordinary copies"] += 1
    print(f"Now passing verification: {ok}")
    print(f"Still unresolved: {len(selected) - ok}")
    for label, n in sorted(kinds.items()):
        print(f"{n:6}  {label}")
    if counts:
        print("Findings by field (one record can have several)")
        for label, n in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
            print(f"{n:6}  {label}")
    for label, records in sorted(profiles.items()):
        diagnostic_profile(label, records, masters, now, ZoneInfo(args.tz))
    print("Read-only check finished. No changes made.")


def diagnostic_cli():
    p = argparse.ArgumentParser(
        description="Check failed events with read-only Google access. Prints aggregate counts only."
    )
    p.add_argument("mode", choices=["diagnose"])
    p.add_argument("--tz", required=True)
    p.add_argument("--folder", type=Path, default=Path("exports"))
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--primary-source")
    source.add_argument("--primary-not-exported", action="store_true")
    p.add_argument("--skip-reviewed", action="store_true")
    p.add_argument("--include-owner", action="store_true")
    p.add_argument(
        "--unresolved",
        action="store_true",
        help="Use the last completed apply/verify report instead of the latest logged run",
    )
    args = p.parse_args()
    try:
        diagnose(args)
    except DiagnosticError as exc:
        raise SystemExit(str(exc)) from None
    except KeyboardInterrupt:
        raise SystemExit("Diagnostic cancelled.") from None
    except Exception:  # Raw API and file errors can contain private data.
        raise SystemExit(
            "Diagnostic stopped. Check local files, sign-in and Google access. No raw details printed."
        ) from None


def main():
    os.umask(0o077)
    if sys.argv[1:2] == ["color-inspect"]:
        return inspect_cli()
    if sys.argv[1:2] == ["color-find"]:
        argparse.ArgumentParser(
            description="Search the private local color audit."
        ).parse_args(sys.argv[2:])
        return find_colors()
    if sys.argv[1:2] == ["diagnose"]:
        return diagnostic_cli()
    if sys.argv[1:2] == ["errors"]:
        p = argparse.ArgumentParser(
            description="Local counts only. No Google connection."
        )
        p.add_argument("mode", choices=["errors"])
        p.add_argument("--unresolved", action="store_true")
        args = p.parse_args()
        try:
            summarize_errors(args.unresolved)
        except Exception:
            raise SystemExit(
                "Could not read the local report. No raw details printed."
            ) from None
        return
    with single_writer():
        migrate()


def migrate():
    p = argparse.ArgumentParser(
        description=__doc__,
        epilog="For local error counts run python merge.py errors [--unresolved]. For read-only Google checks run python merge.py diagnose --help or python merge.py color-inspect --help.",
    )
    p.add_argument(
        "mode",
        choices=[
            "preview",
            "audit",
            "sample",
            "apply",
            "verify",
            "color-init",
            "color-audit",
            "color-fix",
        ],
        nargs="?",
        default="preview",
    )
    p.add_argument(
        "--tz",
        help="IANA time zone for floating times (required except for color-init)",
    )
    p.add_argument("--folder", type=Path, default=Path("exports"))
    p.add_argument(
        "--cooldowns",
        type=int,
        default=0,
        metavar="N",
        help="Allow N extra retries per request, 15 minutes apart, after short retries run out (default 0)",
    )
    p.add_argument(
        "--threads",
        type=int,
        default=DEFAULT_THREADS,
        metavar="N",
        help="Maximum concurrent event writes (default %(default)s, use 1 for serial writes)",
    )
    p.add_argument(
        "--plain",
        action="store_true",
        help="Use compact progress without the live source and event feed",
    )
    source = p.add_mutually_exclusive_group()
    source.add_argument(
        "--primary-source", help="Filename of export of destination primary calendar"
    )
    source.add_argument(
        "--primary-not-exported",
        action="store_true",
        help="Confirm destination primary calendar is not among the exports",
    )
    p.add_argument(
        "--skip-reviewed",
        action="store_true",
        help="Exclude only the exact issues saved in skip-reviewed.json",
    )
    p.add_argument(
        "--include-owner",
        action="store_true",
        help="Add the primary email as an unanswered attendee to new meeting copies where absent",
    )
    p.add_argument(
        "--review-new",
        action="store_true",
        help="Review additional absent primary records on a resumed apply --skip-reviewed",
    )
    p.add_argument(
        "--clear-only",
        action="store_true",
        help="Limit color-audit or color-fix to files mapped to JSON null.",
    )
    args = p.parse_args()
    if args.clear_only and args.mode not in ("color-audit", "color-fix"):
        p.error("--clear-only requires color-audit or color-fix")
    if args.threads < 1:
        p.error("--threads must be positive")
    if args.cooldowns < 0:
        p.error("--cooldowns must be nonnegative")
    if args.review_new and (args.mode != "apply" or not args.skip_reviewed):
        p.error("--review-new requires apply --skip-reviewed")
    if args.mode == "color-init":
        return init_colors(args.folder)
    if not args.tz:
        p.error("--tz is required for this command")
    if args.mode.startswith("color-"):
        if not (args.primary_source or args.primary_not_exported):
            p.error("Use your original --primary-source or --primary-not-exported.")
        return color_command(args)
    rows, notes, problems = plan(args.folder, args.tz)
    preview_rows, skipped = eligible_rows(mapped_rows(rows), args.tz)
    if skipped:
        notes["Empty recurring series omitted from preview"] = skipped
    preview(preview_rows, notes, problems, args.tz)
    if problems:
        raise SystemExit(2)
    if args.mode == "preview":
        print("Offline preview only. No Google connection.")
        return
    if not args.primary_source and not args.primary_not_exported:
        p.error(
            "Specify --primary-source FILENAME or --primary-not-exported for online runs."
        )
    if args.mode == "sample":
        print(
            "One record per source with eligible records. This may include a whole series."
        )

    def review_new(items):
        print("Additional missing primary records (private details follow):")
        for item in items:
            start = item["start"]
            print(
                repr(item["summary"]),
                repr(start.get("dateTime", start.get("date"))),
                repr(item["file"]),
            )
        return (
            input(
                f"Type SKIP {len(items)} to exclude these records, or press Return to cancel: "
            )
            == f"SKIP {len(items)}"
        )

    def confirm(calendar_id):
        return (
            input(
                f"Review the account, counts and preview.html. Type IMPORT to write to {calendar_id}: "
            )
            == "IMPORT"
        )

    api = Google()
    api.cooldowns = args.cooldowns
    upload(
        api,
        rows,
        args.tz,
        args.primary_source,
        args.mode,
        threads=args.threads,
        plain=args.plain,
        confirm=confirm,
        skip_reviewed=args.skip_reviewed,
        include_owner=args.include_owner,
        review_new=review_new if args.review_new else None,
    )


if __name__ == "__main__":
    try:
        main()
    except CompletedWithFailures as exc:
        print(exc, file=sys.stderr)
        sys.exit(3)
    except (Exception, KeyboardInterrupt) as exc:
        sys.exit("\nStopped. Keep destination.json to resume. " + str(exc))
