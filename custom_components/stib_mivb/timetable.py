"""Offline timetable (GTFS) for STIB/MIVB stops.

The real-time API only knows the vehicles currently en route: at night, early
in the morning or during an outage a line sensor has no value at all.  This
module reads the static GTFS feed (the same ZIP the integration already
downloads for line colours) and keeps, for the configured stops and lines
only, the scheduled departures with their service calendars, so the sensors
can expose the next scheduled departure, e.g. tomorrow's first vehicle.

Pure Python on purpose (no Home Assistant imports): parsing runs in an
executor and can be tested on its own.  The index is plain JSON-serialisable
data so it can be cached with homeassistant.helpers.storage.Store.
"""
from __future__ import annotations

import csv
import io
import zipfile
from datetime import date, datetime, time, timedelta, tzinfo

INDEX_VERSION = 1


def _csv_rows(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))


def _seconds(hms: str) -> int:
    """GTFS time "HH:MM:SS" (HH may exceed 23) to seconds after service-day midnight."""
    h, m, s = hms.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def build_index(zip_bytes: bytes, stop_ids: set[str], line_ids: set[str]) -> dict:
    """
    Build a compact timetable index for the given stops and lines.

    Returns:
      {
        "version": INDEX_VERSION,
        "feed_version": str, "feed_end_date": "YYYYMMDD",
        "services": { service_id: {"days": [mon..sun 0/1], "start": "YYYYMMDD",
                                   "end": "YYYYMMDD", "add": [dates], "remove": [dates]} },
        "departures": { "<stop_id>|<line_id>": [[seconds, service_id, headsign], ...] },
      }
    Departures where boarding is impossible (pickup_type 1, or the trip's last
    stop) are left out.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = set(zf.namelist())

        feed_version, feed_end = "", ""
        if "feed_info.txt" in names:
            for row in _csv_rows(zf, "feed_info.txt"):
                feed_version = row.get("feed_version", "")
                feed_end = row.get("feed_end_date", "")
                break

        route_line = {
            row["route_id"]: row.get("route_short_name", "").strip()
            for row in _csv_rows(zf, "routes.txt")
        }

        # trip_id -> (line_id, service_id, headsign), only for wanted lines
        trips: dict[str, tuple[str, str, str]] = {}
        for row in _csv_rows(zf, "trips.txt"):
            line = route_line.get(row["route_id"], "")
            if line in line_ids:
                trips[row["trip_id"]] = (line, row["service_id"], row.get("trip_headsign", "").strip())

        # stop_times.txt is ~100 MB: split lines by hand instead of csv.DictReader
        # (its fields are ids, times and numbers, never quoted).
        candidates: list[tuple[str, str, int, int]] = []  # trip, stop, seconds, sequence
        last_seq: dict[str, int] = {}
        with zf.open("stop_times.txt") as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8-sig")
            header = text.readline().strip().split(",")
            i_trip = header.index("trip_id")
            i_dep = header.index("departure_time")
            i_stop = header.index("stop_id")
            i_seq = header.index("stop_sequence")
            i_pick = header.index("pickup_type") if "pickup_type" in header else None
            for line in text:
                f = line.rstrip("\r\n").split(",")
                trip_id = f[i_trip]
                if trip_id not in trips:
                    continue
                seq = int(f[i_seq])
                if seq > last_seq.get(trip_id, -1):
                    last_seq[trip_id] = seq
                if f[i_stop] not in stop_ids:
                    continue
                if i_pick is not None and f[i_pick].strip() == "1":
                    continue
                candidates.append((trip_id, f[i_stop], _seconds(f[i_dep]), seq))

        departures: dict[str, list[list]] = {}
        used_services: set[str] = set()
        for trip_id, stop_id, secs, seq in candidates:
            if seq >= last_seq.get(trip_id, seq + 1):
                continue  # terminus: the vehicle arrives but does not leave
            line, service_id, headsign = trips[trip_id]
            departures.setdefault(f"{stop_id}|{line}", []).append([secs, service_id, headsign])
            used_services.add(service_id)
        for deps in departures.values():
            deps.sort()

        services: dict[str, dict] = {}
        if "calendar.txt" in names:
            days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
            for row in _csv_rows(zf, "calendar.txt"):
                if row["service_id"] in used_services:
                    services[row["service_id"]] = {
                        "days": [int(row[d]) for d in days],
                        "start": row["start_date"],
                        "end": row["end_date"],
                        "add": [],
                        "remove": [],
                    }
        if "calendar_dates.txt" in names:
            for row in _csv_rows(zf, "calendar_dates.txt"):
                sid = row["service_id"]
                if sid not in used_services:
                    continue
                svc = services.setdefault(
                    sid, {"days": [0] * 7, "start": "", "end": "", "add": [], "remove": []}
                )
                (svc["add"] if row["exception_type"].strip() == "1" else svc["remove"]).append(row["date"])

    return {
        "version": INDEX_VERSION,
        "feed_version": feed_version,
        "feed_end_date": feed_end,
        "services": services,
        "departures": departures,
    }


def service_runs(service: dict | None, day: date) -> bool:
    """True when the service operates on that day (calendar + exceptions)."""
    if not service:
        return False
    ymd = day.strftime("%Y%m%d")
    if ymd in service["remove"]:
        return False
    if ymd in service["add"]:
        return True
    return (
        bool(service["start"])
        and service["start"] <= ymd <= service["end"]
        and bool(service["days"][day.weekday()])
    )


def day_departures(
    index: dict | None, stop_ids: list[str], line_id: str, day: date, tz: tzinfo
) -> list[datetime]:
    """
    All departures of a line from the given stops on one service day, sorted.

    A service day's trips after midnight ("24:30") belong to that day, so the
    last departure of Monday can be at 00:25 on Tuesday.
    """
    if not index:
        return []
    services = index.get("services", {})
    midnight = datetime.combine(day, time(0), tzinfo=tz)
    found = {
        midnight + timedelta(seconds=secs)
        for stop_id in stop_ids
        for secs, service_id, _headsign in index.get("departures", {}).get(f"{stop_id}|{line_id}", [])
        if service_runs(services.get(service_id), day)
    }
    return sorted(found)


def upcoming_departures(
    index: dict | None,
    stop_ids: list[str],
    line_id: str,
    now: datetime,
    tz: tzinfo,
    count: int = 3,
    horizon_days: int = 2,
) -> list[tuple[datetime, date]]:
    """
    Next scheduled departures after `now`, each with its service day.

    Looks from yesterday's service day (GTFS times past 24:00 belong to it) up to
    `horizon_days` ahead, so at night it returns tomorrow's first vehicles.
    """
    if not index:
        return []
    local_now = now.astimezone(tz)
    found: dict[datetime, date] = {}
    for offset in range(-1, horizon_days + 1):
        day = local_now.date() + timedelta(days=offset)
        for when in day_departures(index, stop_ids, line_id, day, tz):
            if when > local_now:
                found.setdefault(when, day)
        # A day's late trips ("24:30") can run after the next day's first ones,
        # so only stop once a full later day has been looked at as well.
        if len(found) >= count and offset >= 1:
            break
    return sorted(found.items())[:count]


def next_departures(
    index: dict | None,
    stop_ids: list[str],
    line_id: str,
    now: datetime,
    tz: tzinfo,
    count: int = 3,
    horizon_days: int = 2,
) -> list[datetime]:
    """Next scheduled departures of a line from any of the given stops, after `now`."""
    return [when for when, _day in upcoming_departures(index, stop_ids, line_id, now, tz, count, horizon_days)]


def match_departure(
    index: dict | None,
    stop_ids: list[str],
    line_id: str,
    expected: datetime,
    tz: tzinfo,
    max_late: timedelta = timedelta(minutes=20),
    max_early: timedelta = timedelta(minutes=2),
) -> tuple[datetime, date] | None:
    """
    The scheduled departure a real-time vehicle expected at `expected` most
    likely is, with its service day.  None when nothing matches.

    Vehicles run late far more often than early, so this is the latest departure
    scheduled at most `max_early` after the expected time (and at most `max_late`
    before it), not simply the closest one: with a bus every 15 min, a
    second-to-last bus 10 min late must not be taken for the last one.
    """
    local = expected.astimezone(tz)
    best: tuple[datetime, date] | None = None
    for offset in (-1, 0):
        day = local.date() + timedelta(days=offset)
        for when in day_departures(index, stop_ids, line_id, day, tz):
            if local - max_late <= when <= local + max_early and (best is None or when > best[0]):
                best = (when, day)
    return best
