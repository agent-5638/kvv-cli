#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# License text: https://www.gnu.org/licenses/gpl-3.0.html

"""Look up KVV stops, departures, and connections through its EFA API."""

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, time
from html import unescape
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from shutil import get_terminal_size
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


API_BASE = "https://projekte.kvv-efa.de/oeffi/"
KVV_TIME_ZONE = "Europe/Berlin"


def request(endpoint, **params):
    query = urlencode({"outputFormat": "RapidJSON", "locationServerActive": "1",
                       "stateless": "1", **params})
    with urlopen(f"{API_BASE}{endpoint}?{query}", timeout=15) as response:
        return json.load(response)


def search_stops(term):
    return request("XML_STOPFINDER_REQUEST", type_sf="stop", name_sf=term)


def resolve_stop(code, search, label):
    term = code if code is not None else search
    matches = []
    for location in search_stops(term).get("locations", []):
        local_code = location.get("properties", {}).get("stopId")
        if not local_code:
            continue
        if code is None or code in (local_code, location.get("id")):
            matches.append((local_code, location["name"]))

    if not matches:
        raise ValueError(f"No KVV stop found for {term!r}")
    if code is None and len(matches) > 1:
        print(f"{len(matches)} stops matched {term!r}. Using the first. "
              "Use the search command to list all matches.", file=sys.stderr)

    local_code, name = matches[0]
    print(f"{label}: {name} ({local_code})", file=sys.stderr)
    return local_code


def time_details(row, field, zone):
    planned = row.get(f"{field}TimePlanned")
    estimated = row.get(f"{field}TimeEstimated")
    details = {}
    for key, value in ((field, estimated or planned), (f"scheduled_{field}", planned)):
        if value:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
            details[key] = instant.astimezone(zone).isoformat(sep=" ", timespec="minutes")
    if details.get(f"scheduled_{field}") == details.get(field):
        details.pop(f"scheduled_{field}", None)
    return details


def stop_details(location):
    properties = location.get("properties") or {}
    platform = properties.get("platformName") or properties.get("platform")
    scheduled_platform = properties.get("plannedPlatformName") or properties.get("stoppingPointPlanned")
    details = {"stop": location.get("name")}
    if platform:
        details["platform"] = platform
    if scheduled_platform and scheduled_platform != platform:
        details["scheduled_platform"] = scheduled_platform
    return details


def service_details(row):
    transport = row.get("transportation") or {}
    mode = (transport.get("product") or {}).get("name")
    service = transport.get("name") or transport.get("number") or mode
    direction = (transport.get("destination") or {}).get("name")
    details = {"service": "Walk" if mode == "footpath" else service}
    if direction:
        details["towards"] = direction
    statuses = row.get("realtimeStatus") or []
    if row.get("isCancelled") or {"CANCELLED", "TRIP_CANCELLED", "STOP_CANCELLED"}.intersection(statuses):
        details["cancelled"] = True

    notices = []
    for info in row.get("infos") or []:
        for link in info.get("infoLinks") or []:
            title = link.get("subtitle") or link.get("title") or link.get("urlText")
            if title:
                notice = unescape(title)
                if notice not in notices:
                    notices.append(notice)
    if notices:
        details["notices"] = notices
    return details


def summarize_leg(leg, zone):
    origin = leg["origin"]
    destination = leg["destination"]
    return {
        **service_details(leg),
        "from": {**time_details(origin, "departure", zone), **stop_details(origin)},
        "to": {**time_details(destination, "arrival", zone), **stop_details(destination)},
    }


def summarize_response(command, result):
    if command == "search":
        summary = {"stops": [
            {"name": stop["name"], "code": stop["properties"]["stopId"]}
            for stop in result.get("locations") or []
            if (stop.get("properties") or {}).get("stopId")
        ]}
    else:
        zone = ZoneInfo(KVV_TIME_ZONE)
        if command == "departures":
            summary = {"departures": [
                {**time_details(event, "departure", zone), **service_details(event),
                 **stop_details(event.get("location") or {})}
                for event in result.get("stopEvents") or []
            ]}
        else:
            summary = {"connections": [
                {"transfers": trip.get("interchanges"),
                 "legs": [summarize_leg(leg, zone) for leg in trip.get("legs") or []]}
                for trip in result.get("journeys") or []
            ]}
    errors = [message["text"] for message in result.get("systemMessages") or []
              if message.get("type") == "error" and message.get("text")]
    if errors:
        summary["errors"] = errors
    return summary


def format_summary(result):
    vendor = Path(__file__).resolve().parent / "vendor"
    source = vendor / "compact-json" / "src" / "compact_json" / "formatter.py"
    wcwidth = vendor / "wcwidth"
    if not source.is_file() or not (wcwidth / "wcwidth" / "__init__.py").is_file():
        return json.dumps(result, indent=2, ensure_ascii=False)

    # Import the module directly because the package initializer expects pip metadata.
    spec = spec_from_file_location("_kvv_compact_json", source)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    sys.path.insert(0, str(wcwidth))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)

    formatter = module.Formatter(
        indent_spaces=2,
        max_inline_length=max(1, get_terminal_size().columns - 12),
        max_inline_complexity=1,
        multiline_compact_dict=True,
        table_dict_minimum_similarity=101,  # Keep the original field order.
        table_list_minimum_similarity=101,
        east_asian_string_widths=True,
        ensure_ascii=False,
        omit_trailing_whitespace=True,
    )
    return formatter.serialize(result)


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def parse_date_expression(expression, zone):
    # GNU date handles relative dates and its own standard output format.
    try:
        parsed = subprocess.run(
            ["date", f"--date={expression}", "+%s"],
            env={**os.environ, "TZ": KVV_TIME_ZONE, "LC_ALL": "C"},
            capture_output=True, text=True, timeout=5,
        )
    except FileNotFoundError as error:
        raise ValueError("GNU date is needed for date expressions. Use an ISO date/time instead.") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError("GNU date took too long to parse the date expression.") from error
    if parsed.returncode:
        message = parsed.stderr.strip()
        raise ValueError(f"Invalid date or time {expression!r}: {message}")
    return datetime.fromtimestamp(int(parsed.stdout), zone)


def query_time_parameters(day, clock):
    zone = ZoneInfo(KVV_TIME_ZONE)
    now = datetime.now(zone)
    if any(value is not None and not value.strip() for value in (day, clock)):
        raise ValueError("Date and time values cannot be empty.")
    try:
        moment = datetime.combine(
            date.fromisoformat(day) if day is not None else now.date(),
            time.fromisoformat(clock) if clock is not None else now.time(),
        )
    except ValueError:
        expression = " ".join(value.strip() for value in (day, clock) if value is not None)
        try:
            moment = datetime.fromisoformat(expression.replace("Z", "+00:00"))
        except ValueError:
            moment = parse_date_expression(expression, zone)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    local = moment.astimezone(zone)
    return {"itdDate": local.strftime("%Y%m%d"), "itdTime": local.strftime("%H%M")}


def add_time_options(parser):
    parser.add_argument("--date", metavar="DATE",
                        help="ISO date or GNU date expression, such as 'tomorrow'")
    parser.add_argument("--time", metavar="TIME",
                        help="HH:MM, ISO timestamp, or GNU date expression, such as 'tomorrow 18:30'")


def add_output_options(parser):
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--summary", action="store_true", default=argparse.SUPPRESS,
                        help="print a compact JSON summary (default)")
    output.add_argument("--raw", "--no-summary", dest="summary", action="store_false",
                        default=argparse.SUPPRESS, help="print the full KVV JSON response")


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Run 'git submodule update --init' to enable terminal-width formatting.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser("search", help="list stops matching a name")
    search.add_argument("term", help="stop name or part of it")

    departures = commands.add_parser("departures", help="show upcoming departures")
    stop = departures.add_mutually_exclusive_group(required=True)
    stop.add_argument("--stop-code", "--code", help="local KVV code or global stop ID")
    stop.add_argument("--search", help="search for the stop by name")
    departures.add_argument("--limit", type=positive_int, default=5,
                            help="number of departures to request (default: 5)")
    add_time_options(departures)

    connections = commands.add_parser("connections", help="plan a trip between two stops")
    origin = connections.add_mutually_exclusive_group(required=True)
    origin.add_argument("--from-code", help="origin stop code")
    origin.add_argument("--from-search", help="search for the origin by name")
    destination = connections.add_mutually_exclusive_group(required=True)
    destination.add_argument("--to-code", help="destination stop code")
    destination.add_argument("--to-search", help="search for the destination by name")
    add_time_options(connections)
    connections.add_argument("--arrive-by", action="store_true",
                             help="use the specified time as the arrival time")
    for command in (parser, search, departures, connections):
        add_output_options(command)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    summary = getattr(args, "summary", True)
    try:
        if args.command == "search":
            result = search_stops(args.term)
        elif args.command == "departures":
            when = {}
            if args.date is not None or args.time is not None:
                when = query_time_parameters(args.date, args.time)
            stop_code = resolve_stop(args.stop_code, args.search, "Stop")
            result = request("XSLT_DM_REQUEST", type_dm="stop", name_dm=stop_code,
                             mode="direct", useRealtime="1", limit=args.limit, **when)
        else:
            when = query_time_parameters(args.date, args.time)
            origin = resolve_stop(args.from_code, args.from_search, "From")
            destination = resolve_stop(args.to_code, args.to_search, "To")
            result = request(
                "XSLT_TRIP_REQUEST2", sessionID="0", requestID="0", useRealtime="1",
                type_origin="stop", name_origin=origin,
                type_destination="stop", name_destination=destination,
                itdTripDateTimeDepArr="arr" if args.arrive_by else "dep",
                **when,
            )
        if summary:
            result = summarize_response(args.command, result)
    except ZoneInfoNotFoundError:
        parser.exit(1, "kvv: Europe/Berlin time zone unavailable. Install system time-zone data.\n")
    except (OSError, OverflowError, ValueError) as error:
        parser.exit(1, f"kvv: {error}\n")

    print(format_summary(result) if summary else json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
