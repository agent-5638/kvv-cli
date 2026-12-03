#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# License text: https://www.gnu.org/licenses/gpl-3.0.html

"""Look up KVV stops, departures, and connections through its EFA API."""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, time
from functools import cache
from html import unescape
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from shutil import get_terminal_size
from struct import Struct, error as StructError
from textwrap import wrap
from unicodedata import combining, normalize
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from zlib import crc32


API_BASE = "https://projekte.kvv-efa.de/oeffi/"
KVV_TIME_ZONE = "Europe/Berlin"
ANDROID_TZDATA_PATHS = (
    Path("/data/misc/zoneinfo/current/tzdata"),
    Path("/apex/com.android.tzdata/etc/tz/tzdata"),
    Path("/system/usr/share/zoneinfo/tzdata"),
)

# KVV line colors from Public Transport Enabler's KvvProvider.
# https://gitlab.com/oeffi/public-transport-enabler/-/blob/master/src/de/schildbach/pte/KvvProvider.java
STADTBAHN_COLORS = {
    "S1": "00a76c", "S11": "00a76c", "S12": "00a76c", "S2": "b286bc",
    "S31": "00a99d", "S32": "00a99d", "S4": "9f184c", "S41": "bed730",
    "S42": "0097bb", "S5": "f69795", "S51": "f69795", "S52": "f69795",
    "S6": "282268", "S7": "fff200", "S71": "fff200", "S8": "6e692a",
    "S81": "6e692a",
}
TRAM_COLORS = {
    "1": "ed1c24", "2": "0071bc", "3": "947139", "4": "ffcb04",
    "5": "00c0f3", "6": "80c342", "7": "58595b", "8": "f7931d",
    "10": "a4d7bb",
}
OTHER_LINE_COLORS = ("267d86", "915a9d", "b96d38", "526bb2", "ccaf5d", "4d7d4a", "964d65")


def android_zone(data, name):
    # Android's bionic tzdata packs individual TZif files behind a big-endian index.
    header = Struct(">12sIII")
    entry = Struct(">40sIII")
    version, index_start, data_start, data_end = header.unpack_from(data)
    if not version.startswith(b"tzdata") or not header.size <= index_start <= data_start <= data_end <= len(data):
        raise ValueError("Invalid Android tzdata header")

    key = name.encode("ascii")
    for zone, offset, length, _ in entry.iter_unpack(data[index_start:data_start]):
        if zone.split(b"\0", 1)[0] == key:
            start = data_start + offset
            end = start + length
            if end > data_end:
                raise ValueError("Invalid Android tzdata entry")
            return ZoneInfo.from_file(BytesIO(data[start:end]), key=name)
    raise ValueError(f"No Android tzdata entry for {name}")


@cache
def kvv_zone():
    try:
        return ZoneInfo(KVV_TIME_ZONE)
    except ZoneInfoNotFoundError:
        for path in ANDROID_TZDATA_PATHS:
            try:
                return android_zone(path.read_bytes(), KVV_TIME_ZONE)
            except (OSError, ValueError, StructError):
                continue
        raise


def request(endpoint, **params):
    query = urlencode({"outputFormat": "RapidJSON", "locationServerActive": "1",
                       "stateless": "1", **params})
    with urlopen(f"{API_BASE}{endpoint}?{query}", timeout=15) as response:
        return json.load(response)


def search_stops(term):
    term = " ".join(term.split())
    if not term:
        raise ValueError("Enter a stop name or code")
    endpoint = "XML_STOPFINDER_REQUEST"
    if term.isdecimal() or re.fullmatch(r"[a-z]{2}:[\w:-]+", term, re.IGNORECASE):
        return request(endpoint, type_sf="stop", name_sf=term)

    queries = [term]
    town, _, stop = term.partition(" ")
    if stop and "," not in term:
        queries.append(f"{town}, {stop.lstrip()}")
    elif term.casefold() == "hauptbahnhof":
        queries.append("Hbf")
    for query in queries:
        result = request(endpoint, type_sf="any", name_sf=query, anyObjFilter_sf=2,
                         anyMaxSizeHitList=30)
        if any(stop_identifier(location) for location in result.get("locations") or []):
            return result
    return request(endpoint, type_sf="stop", name_sf=term)


def stop_identifier(location):
    if location.get("type") != "stop" or not location.get("name"):
        return None
    properties = location.get("properties") or {}
    code = properties.get("stopId") or (location.get("id") or "").split(":$", 1)[0]
    return str(code) if code else None


def stop_words(value):
    aliases = {"hbf": "hauptbahnhof", "hauptbf": "hauptbahnhof", "bf": "bahnhof"}
    folded = normalize("NFKD", value.casefold())
    letters = "".join(char for char in folded if not combining(char))
    return {aliases.get(word, word) for word in re.findall(r"[^\W_]+", letters)}


def stop_names(location):
    names = [stop_words(location["name"])]
    short_name = location.get("disassembledName")
    if short_name:
        names.append(stop_words(short_name))
        town = (location.get("properties") or {}).get("mainLocality")
        if town:
            names.append(stop_words(f"{town} {short_name}"))
    return names


def stop_matches(result, term=None):
    matches = []
    for location in result.get("locations") or []:
        code = stop_identifier(location)
        if code:
            matches.append((code, location))

    if term:
        words = stop_words(term)

        def rank(match):
            code, location = match
            names = stop_names(location)
            extra = min((max(0, len(name) - len(words)) for name in names
                         if all(any(candidate.startswith(word) for candidate in name) for word in words)),
                        default=float("inf"))
            local = len(code) == 7 and code.startswith("70")
            return (words not in names, extra == float("inf"), not local, extra,
                    -int(location.get("matchQuality") or 0))

        matches.sort(key=rank)

    unique = {}
    for code, location in matches:
        unique.setdefault(code, location)
    return list(unique.items())


def resolve_stop(code, search, label):
    term = code if code is not None else search
    matches = stop_matches(search_stops(term), search)
    if code is not None:
        matches = [(stop_code, location) for stop_code, location in matches
                   if code in (stop_code, location.get("id"))]
    if not matches:
        raise ValueError(f"No KVV stop found for {term!r}")

    local_code, location = matches[0]
    if code is None and len(matches) > 1:
        words = stop_words(term)
        if words not in stop_names(location) or words in stop_names(matches[1][1]):
            print(f"{len(matches)} stops matched {term!r}. Using the best match. "
                  "Use the search command to list the stop codes.", file=sys.stderr)

    print(f"{label}: {terminal_text(location['name'])} ({local_code})", file=sys.stderr)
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


def system_errors(result):
    return [message["text"] for message in result.get("systemMessages") or []
            if message.get("type") == "error" and message.get("text")]


def summarize_departure(event, zone):
    return {**time_details(event, "departure", zone), **service_details(event),
            **stop_details(event.get("location") or {})}


def summarize_response(command, result, search_term=None):
    if command == "search":
        summary = {"stops": [
            {"name": stop["name"], "code": code}
            for code, stop in stop_matches(result, search_term)
        ]}
    else:
        zone = kvv_zone()
        if command == "departures":
            summary = {"departures": [summarize_departure(event, zone)
                                      for event in result.get("stopEvents") or []]}
        else:
            summary = {"connections": [
                {"transfers": trip.get("interchanges"),
                 "legs": [summarize_leg(leg, zone) for leg in trip.get("legs") or []]}
                for trip in result.get("journeys") or []
            ]}
    errors = system_errors(result)
    if errors:
        summary["errors"] = errors
    return summary


def terminal_text(value):
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def route_style(transport, service):
    if service == "Walk":
        return "Walk", "73777e"
    number = terminal_text(str(transport.get("number") or service))
    operator = (transport.get("operator") or {}).get("code")
    product = (transport.get("product") or {}).get("name")
    color = None
    if operator in ("AVG", "VBK"):
        if product == "Straßenbahn":
            color = TRAM_COLORS.get(number.upper().removesuffix("E"))
        else:
            color = STADTBAHN_COLORS.get(number.upper())
    if color is None:
        key = f"{operator}:{product}:{number}".encode("utf-8")
        color = OTHER_LINE_COLORS[crc32(key) % len(OTHER_LINE_COLORS)]
    return number.encode("ascii", errors="replace").decode("ascii") or "Ride", color


def relative_luminance(rgb):
    channels = [component / 255 for component in rgb]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
              for value in channels]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def line_colors(text, color, colored):
    if not colored:
        return text
    red, green, blue = rgb = bytes.fromhex(color)
    luminance = relative_luminance(rgb)
    foreground = 255 if 1.05 / (luminance + 0.05) > (luminance + 0.05) / 0.05 else 0
    return f"\x1b[38;2;{foreground};{foreground};{foreground};48;2;{red};{green};{blue}m{text}\x1b[0m"


def format_departure_board(result, stop_code, columns, colored):
    errors = [terminal_text(error) for error in system_errors(result)]
    events = result.get("stopEvents") or []
    if not events:
        return "\n".join(["No departures found.", *errors])

    zone = kvv_zone()
    rows = []
    for event in events:
        row = summarize_departure(event, zone)
        timestamp = row.get("departure", "")
        clock = timestamp[11:16] or "--:--"
        scheduled = row.get("scheduled_departure")
        if scheduled:
            delay = datetime.fromisoformat(timestamp) - datetime.fromisoformat(scheduled)
            clock += f" {round(delay.total_seconds() / 60):+d}m"

        label, color = route_style(event.get("transportation") or {}, row.get("service") or "Ride")
        destination = terminal_text(row.get("towards") or "") or "Unknown destination"
        if row.get("cancelled"):
            destination = f"CANCELLED  {destination}"
        if row.get("platform"):
            platform = terminal_text(str(row["platform"]))
            destination += f"  [{platform}]"
            if row.get("scheduled_platform"):
                original_platform = terminal_text(str(row["scheduled_platform"]))
                destination += f" (was {original_platform})"
        location = (event.get("location") or {}).get("properties") or {}
        actual_code = str(location.get("stopId") or "")
        if actual_code and actual_code != stop_code and row.get("stop"):
            destination += f"  from {terminal_text(row['stop'])}"
        rows.append((timestamp[:10], clock, label, color, destination, row.get("notices", [])))

    time_width = max(len(row[1]) for row in rows)
    label_width = max(len(row[2]) for row in rows)
    indent = " " * (time_width + label_width + 7)
    stacked = columns - len(indent) < 16
    output = []
    last_day = None
    for day, clock, label, color, destination, notices in rows:
        if day and day != last_day:
            if output:
                output.append("")
            output.append(day)
            last_day = day
        badge = line_colors(f"[ {label.center(label_width)} ]", color, colored)
        prefix = f"{clock.ljust(time_width)} {badge}  "
        if stacked:
            output.append(prefix.rstrip())
            output.extend(wrap(destination, width=max(4, columns), initial_indent="  ", subsequent_indent="  "))
        else:
            first, *rest = wrap(destination, width=columns - len(indent))
            output.append(prefix + first)
            output.extend(indent + line for line in rest)
        for notice in notices:
            output.extend(wrap(terminal_text(notice), width=max(4, columns),
                               initial_indent="  ! ", subsequent_indent="    "))
    return "\n".join([*output, *errors])


def timeline_bar(label, color, width, colored):
    fill = " " if colored else "="
    inner = width - 2
    if inner >= len(label):
        if inner >= len(label) + 2:
            label = f" {label} "
        bar = "[" + label.center(inner, fill) + "]"
    elif width >= len(label):
        bar = label.center(width, fill)
    else:
        bar = "|" * width
    return line_colors(bar, color, colored)


def draw_timeline(segments, start, end, width, colored):
    output = []
    cursor = 0
    for departure, arrival, label, color in segments:
        left = max(cursor, round((departure - start) * width / (end - start)))
        right = round((arrival - start) * width / (end - start))
        if right > left:
            output.append(("." if output else " ") * (left - cursor))
            output.append(timeline_bar(label, color, right - left, colored))
            cursor = right
    return "".join(output)


def timeline_stop(stop, field):
    when = stop.get(field, "")[11:16] or "--:--"
    scheduled = stop.get(f"scheduled_{field}")
    if scheduled:
        when += f" (sched. {scheduled[11:16]})"
    name = terminal_text(stop.get("stop") or "?")
    if stop.get("platform"):
        name += f" [{terminal_text(str(stop['platform']))}]"
    return f"{when} {name}"


def format_timeline(result, columns, colored):
    zone = kvv_zone()
    rows = []
    for trip in result.get("journeys") or []:
        details = []
        segments = []
        for raw_leg in trip.get("legs") or []:
            leg = summarize_leg(raw_leg, zone)
            origin, destination = leg["from"], leg["to"]
            service = terminal_text(leg.get("service") or "Ride")
            label, color = route_style(raw_leg.get("transportation") or {}, service)
            if origin.get("departure") and destination.get("arrival"):
                departure = datetime.fromisoformat(origin["departure"]).timestamp()
                arrival = datetime.fromisoformat(destination["arrival"]).timestamp()
                if arrival >= departure:
                    segments.append((departure, arrival, label, color))
            if leg.get("cancelled"):
                service += " (CANCELLED)"
            if leg.get("towards"):
                service += f" towards {terminal_text(leg['towards'])}"
            detail = f"{timeline_stop(origin, 'departure')}  -- {service} -->  {timeline_stop(destination, 'arrival')}"
            if leg.get("notices"):
                detail += "  ! " + " / ".join(terminal_text(notice) for notice in leg["notices"])
            details.append(detail)
        if details:
            rows.append((segments, details, trip.get("interchanges")))

    errors = [terminal_text(error) for error in system_errors(result)]
    if not rows:
        return "\n".join(["No connections found.", *errors])

    points = [stamp for segments, _, _ in rows for segment in segments for stamp in segment[:2]]
    start, end = (min(points), max(points)) if points else (0, 0)
    first, last = (datetime.fromtimestamp(stamp, zone) for stamp in (start, end))
    clock = "%d.%m. %H:%M" if first.date() != last.date() else "%H:%M"
    captions = []
    for segments, _, transfers in rows:
        if segments:
            dep = datetime.fromtimestamp(segments[0][0], zone)
            arr = datetime.fromtimestamp(segments[-1][1], zone)
            minutes = round((segments[-1][1] - segments[0][0]) / 60)
            caption = f"{dep:{clock}} -> {arr:{clock}}  {minutes}m"
        else:
            caption = "Times unavailable"
        if transfers is not None:
            caption += f"  {transfers}x"
        captions.append(caption)

    margin = max(map(len, captions)) + 2
    width = columns - margin
    output = []
    show_chart = width >= max(18, 2 * len(first.strftime(clock)) + 3) and end > start
    if show_chart:
        left, right = first.strftime(clock), last.strftime(clock)
        ruler = left + " " * (width - len(left) - len(right)) + right
        ticks = "|" + "-" * (width - 2) + "|"
        if width >= 3 * len(left) + 6:
            middle = datetime.fromtimestamp((start + end) / 2, zone).strftime(clock)
            center = width // 2
            offset = center - len(middle) // 2
            ruler = ruler[:offset] + middle + ruler[offset + len(middle):]
            ticks = ticks[:center] + "+" + ticks[center + 1:]
        output.extend((" " * margin + ruler, " " * margin + ticks))

    for caption, (segments, details, _) in zip(captions, rows):
        chart = draw_timeline(segments, start, end, width, colored) if show_chart else ""
        if chart:
            output.append(caption.ljust(margin) + chart)
        else:
            output.extend(wrap(caption, width=max(4, columns)))
        for detail in details:
            output.extend(wrap(detail, width=max(4, columns), initial_indent="  ", subsequent_indent="    "))
        output.append("")
    return "\n".join([*output, *errors]).rstrip()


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
    zone = kvv_zone()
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
    output.add_argument("--json", "--summary", dest="output", action="store_const", const="json",
                        default=argparse.SUPPRESS, help="print a compact JSON summary")
    output.add_argument("--raw", "--no-summary", dest="output", action="store_const", const="raw",
                        default=argparse.SUPPRESS, help="print the full KVV JSON response")


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Run 'git submodule update --init' to enable terminal-width formatting.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser("search", help="list stops matching a name")
    search.add_argument("term", help="stop name or part of it")

    departures = commands.add_parser("departures", help="show a departure board for a stop")
    stop = departures.add_mutually_exclusive_group(required=True)
    stop.add_argument("--stop-code", "--code", help="local KVV code or global stop ID")
    stop.add_argument("--search", help="search for the stop by name")
    departures.add_argument("--limit", type=positive_int, default=5,
                            help="number of departures to request (default: 5)")
    add_time_options(departures)

    connections = commands.add_parser("connections", help="show a horizontal trip timetable",
                                      description="Plan a trip and compare connections on a shared timeline.")
    origin = connections.add_mutually_exclusive_group(required=True)
    origin.add_argument("--from-code", help="origin stop code")
    origin.add_argument("--from-search", help="search for the origin by name")
    destination = connections.add_mutually_exclusive_group(required=True)
    destination.add_argument("--to-code", help="destination stop code")
    destination.add_argument("--to-search", help="search for the destination by name")
    add_time_options(connections)
    connections.add_argument("--arrive-by", action="store_true",
                             help="use the specified time as the arrival time")
    for command in (departures, connections):
        command.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                             help="timetable color (default: auto in a terminal)")
    for command in (parser, search, departures, connections):
        add_output_options(command)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    mode = getattr(args, "output", "json" if args.command == "search" else "timetable")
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
        if mode == "timetable":
            colored = args.color == "always" or (
                args.color == "auto" and sys.stdout.isatty()
                and os.environ.get("TERM") != "dumb" and not os.environ.get("NO_COLOR")
            )
            columns = get_terminal_size().columns
            if args.command == "departures":
                output = format_departure_board(result, stop_code, columns, colored)
            else:
                output = format_timeline(result, columns, colored)
        elif mode == "json":
            output = format_summary(summarize_response(args.command, result, getattr(args, "term", None)))
        else:
            output = json.dumps(result, indent=2, ensure_ascii=False)
    except ZoneInfoNotFoundError:
        parser.exit(1, "kvv: Europe/Berlin time zone unavailable. Run 'python -m pip install tzdata'.\n")
    except (OSError, OverflowError, ValueError) as error:
        parser.exit(1, f"kvv: {error}\n")

    print(output)


if __name__ == "__main__":
    main()
