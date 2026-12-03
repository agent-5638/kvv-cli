#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only

"""Show a KVV departure board for a station code and optional platform."""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from shutil import get_terminal_size
from textwrap import wrap
from urllib.parse import urlencode

try:
    from zoneinfo import ZoneInfo

    BERLIN = ZoneInfo("Europe/Berlin")
except (ImportError, KeyError):
    BERLIN = None

DEPARTURES_URL = "https://projekte.kvv-efa.de/oeffi/XSLT_DM_REQUEST"
CANCELLED = {"CANCELLED", "TRIP_CANCELLED", "STOP_CANCELLED"}


def get_departures(station, limit):
    query = urlencode(dict(type_dm="stop", name_dm=station, mode="direct", outputFormat="RapidJSON",
                           locationServerActive=1, stateless=1, useRealtime=1, limit=limit))
    url = f"{DEPARTURES_URL}?{query}"
    if sys.platform == "emscripten":
        from pyodide.http import open_url

        response = open_url(url)
    else:
        from urllib.request import urlopen

        response = urlopen(url, timeout=15)
    with response:
        return json.load(response)


def local_time(stamp):
    utc = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    if BERLIN is not None:
        return utc.astimezone(BERLIN)

    # Current German DST rules for runtimes without a timezone database.
    def last_sunday(month):
        day = datetime(utc.year, month, 31, 1, tzinfo=timezone.utc)
        return day - timedelta(days=(day.weekday() + 1) % 7)

    hours = 2 if last_sunday(3) <= utc < last_sunday(10) else 1
    return utc.astimezone(timezone(timedelta(hours=hours)))


def clean(value):
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())


def print_board(events, station, platform_filter, columns, colored):
    day = None
    for event in events:
        location = event.get("location") or {}
        props = location.get("properties") or {}
        station_ids = (str(props.get("stopId")), (location.get("parent") or {}).get("id"), location.get("id"))
        platform_code = str(props.get("platform", ""))
        platform_name = clean(props.get("platformName") or platform_code)
        if station not in station_ids:
            continue
        if platform_filter and platform_filter not in (platform_code.casefold(), platform_name.casefold()):
            continue

        planned = event.get("departureTimePlanned")
        stamp = event.get("departureTimeEstimated") or planned
        if not stamp:
            continue
        departure = local_time(stamp)
        if departure.date() != day:
            day = departure.date()
            print(day)
        delay = round((departure - local_time(planned)).total_seconds() / 60) if planned else 0
        clock = departure.strftime("%H:%M") + (f" {delay:+d}m" if delay else "")

        ride = event.get("transportation") or {}
        line = clean(ride.get("number") or ride.get("name") or "?") or "?"
        destination = clean((ride.get("destination") or {}).get("name") or "") or "Unknown destination"
        if event.get("isCancelled") or CANCELLED.intersection(event.get("realtimeStatus") or []):
            destination = f"CANCELLED  {destination}"
        if platform_name:
            destination += f"  [{platform_name}]"

        badge = f"[ {line:^4} ]"
        if colored:
            fg, bg = ("0;0;0", "0;167;108") if line in {"S1", "S11", "S12"} else ("255;255;255", "74;91;145")
            painted = f"\033[38;2;{fg};48;2;{bg}m{badge}\033[0m"
        else:
            painted = badge
        prefix = f"{clock:10} {painted}  "
        indent = " " * len(f"{clock:10} {badge}  ")
        if columns - len(indent) < 12:
            print(prefix.rstrip())
            prefix = indent = "  "
        first, *rest = wrap(destination, max(1, columns - len(indent)))
        print(prefix + first)
        for extra in rest:
            print(indent + extra)

    if day is None:
        print("No departures found.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("station", help="local KVV code or global stop ID")
    parser.add_argument("--platform", help="platform code or displayed name")
    parser.add_argument("--limit", type=int, default=30, help="departures to fetch before filtering (default: 30)")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")

    try:
        data = get_departures(args.station, args.limit)
    except (OSError, ValueError) as error:
        parser.exit(1, f"tinydepart: {error}\n")
    colored = sys.stdout.isatty() and not os.getenv("NO_COLOR") and os.getenv("TERM") != "dumb"
    print_board(data.get("stopEvents") or [], args.station, (args.platform or "").strip().casefold(),
                get_terminal_size().columns, colored)


if __name__ == "__main__":
    main()
