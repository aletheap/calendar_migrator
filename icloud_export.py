"""Optional, read-only bulk download for calendars hosted in iCloud."""

import hashlib
import os
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from caldav import DAVClient
from caldav.elements.ical import CalendarColor
from icalendar import Calendar


def export_one(remote, name):
    out = Calendar()
    out.add("prodid", "-//TaviCalendar//iCloud export//EN")
    out.add("version", "2.0")
    out.add("X-WR-CALNAME", name)
    try:
        color = remote.get_property(CalendarColor())
    except Exception:
        color = None
    if color:
        out.add("X-APPLE-CALENDAR-COLOR", str(color))
    zones = {}
    for obj in remote.get_events():
        data = Calendar.from_ical(obj.data)
        if data.errors or not data.walk("VEVENT"):
            raise ValueError("Invalid iCloud data")
        for c in data.subcomponents:
            if c.name == "VTIMEZONE":
                tz = str(c["TZID"])
                if tz in zones:
                    continue
                zones[tz] = True
            if c.name in ("VTIMEZONE", "VEVENT"):
                out.add_component(c)
    return out


def main():
    os.umask(0o077)
    folder = Path("exports")
    if folder.exists() and any(folder.iterdir()):
        sys.exit("Use an empty exports folder to avoid overwriting files.")
    user = input("Apple Account email: ").strip()
    if not user or not sys.stdin.isatty():
        sys.exit("Run in an interactive terminal.")
    password = getpass(
        "Apple app-specific password (never the normal account password): "
    )
    if not password:
        sys.exit("Cancelled")
    with DAVClient(
        url="https://caldav.icloud.com/",
        username=user,
        password=password,
        features="icloud",
        timeout=120,
    ) as client:
        calendars = client.principal().calendars()
        names = [str(c.get_display_name() or "Calendar") for c in calendars]
        for i, name in enumerate(names, 1):
            print(i, repr(name))
        answer = input("Numbers separated by spaces, or ALL. Enter cancels: ").strip()
        if not answer:
            return
        chosen = (
            set(range(1, len(names) + 1))
            if answer == "ALL"
            else set(map(int, answer.split()))
        )
        if not chosen or min(chosen) < 1 or max(chosen) > len(names):
            sys.exit("Invalid selection")
        with TemporaryDirectory(dir=".") as tmp:
            for i in sorted(chosen):
                remote = calendars[i - 1]
                cal = export_one(remote, names[i - 1])
                ident = hashlib.sha256(str(remote.url).encode()).hexdigest()[:16]
                file = Path(tmp) / ("iCloud-" + ident + ".ics")
                file.write_bytes(cal.to_ical())
                print(
                    repr(names[i - 1]), len(cal.walk("VEVENT")), "components", file.name
                )
            folder.mkdir(exist_ok=True)
            for file in Path(tmp).glob("*.ics"):
                with (folder / file.name).open("xb") as dest:
                    dest.write(file.read_bytes())
    print("Download finished. Check counts against Apple Calendar and run the preview.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit(
            "iCloud download failed ("
            + type(exc).__name__
            + "). Check the app-specific password or use Mac exports."
        )
