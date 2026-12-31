"""Next TCAT (Troyes) buses from the network's open data: GTFS timetable + GTFS-RT live updates.

No Home Assistant imports, so it also runs on its own:
    python tcat.py                      lines
    python tcat.py 3                    stops of line 3 (and their keys)
    python tcat.py 3 "BARBEREY|0" [5]   next buses at that stop, optionally skipping those you can't reach in 5 min
"""
from __future__ import annotations

import csv
import io
import math
import re
import struct
import unicodedata
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from sys import intern
from typing import Any, NamedTuple
from urllib.parse import unquote
from zoneinfo import ZoneInfo

# Dataset: https://transport.data.gouv.fr/datasets/donnees-tcat-troyes-champagne-metropole-1 (ODbL)
GTFS_URL = "https://transport.data.gouv.fr/resources/79847/download"  # always redirects to the current file
VEHICLES_URL = "https://www.data.gouv.fr/api/1/datasets/r/98230d13-cccb-4c27-b0bc-d1b9341ca77b"
TRIP_UPDATES_URL = "https://www.data.gouv.fr/api/1/datasets/r/8dc66569-b744-4d22-95df-f8496e8eddb6"
ALERTS_URL = "https://www.data.gouv.fr/api/1/datasets/r/cab95ea5-0366-466f-a016-fda666083113"

# The rules below are shared with tcat-api and re-tcat, and checked by tests/contract/cases.json:
# https://github.com/Eylexander/tcat-api/blob/main/contract/README.md
TZ = ZoneInfo("Europe/Paris")
HIDDEN_AGENCY = "MASQUE"  # TCAT's internal routes (relief buses, workshop...)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
RT_MATCH = 3 * 3600  # the feed has no start_date: a live update only applies to the nearest run of a trip
LIVE_MAX_AGE = 5 * 60  # older predictions are dropped, and departures fall back to the timetable
STALE_AFTER = 90  # TCAT renews its live feeds every 30 s
JUST_LEFT = 30  # the JSON routes list a bus for that long after its time
VEHICLE_STATUS = ("incoming", "stopped", "inTransit")


@dataclass
class Departure:
    time: datetime
    terminus: str
    realtime: bool
    delay: int | None  # seconds late (negative: early), None without live data


class Call(NamedTuple):
    """A trip calling at a stop."""
    seq: int
    stop_id: str
    secs: int  # GTFS time, can exceed 24 h
    boards: bool  # False at the last stop and where pickup_type is 1


@dataclass(slots=True)
class Run:
    """One trip serving the chosen stop."""
    trip_id: str
    service_id: str
    call: Call
    terminus: str
    calls: list[Call]  # the whole trip, to carry a delay forward


class Feed(NamedTuple):
    """A decoded live feed, and when TCAT produced it (epoch seconds)."""
    time: int
    data: Any


class Gtfs:
    def __init__(self, data: bytes):
        self.zip = zipfile.ZipFile(io.BytesIO(data))
        self.routes = {r["route_id"]: r for r in self._rows("routes.txt") if r.get("agency_id") != HIDDEN_AGENCY}
        self.stop_rows = {s["stop_id"]: s for s in self._rows("stops.txt")}
        self.stops = {k: s["stop_name"] for k, s in self.stop_rows.items()}
        self.trips = {t["trip_id"]: t for t in self._rows("trips.txt") if t["route_id"] in self.routes}
        self.calendar = self._rows("calendar.txt")
        self.exceptions = defaultdict(list)
        for d in self._rows("calendar_dates.txt"):
            self.exceptions[d["date"]].append(d)
        used = {t["route_id"] for t in self.trips.values()}
        self.routes = {k: r for k, r in sorted(self.routes.items(), key=lambda kr: _line_order(kr[1])) if k in used}
        days = [c[k] for c in self.calendar for k in ("start_date", "end_date")]
        days += [d for d, es in self.exceptions.items() if any(e["exception_type"] == "1" for e in es)]
        if not self.trips or not days:
            raise ValueError("the timetable is empty")  # the previous one is kept
        self.valid_from, self.valid_to = min(days), max(days)
        self._timetables: dict[str, dict[str, list[Call]]] = {}
        self._station_trips: dict[str, set[str]] | None = None

    def _rows(self, name: str) -> list[dict[str, str]]:
        if name not in self.zip.namelist():
            return []
        raw = self.zip.read(name)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")  # TCAT's export used to be
        return list(csv.DictReader(io.StringIO(text), restval=""))

    def lines(self) -> dict[str, str]:
        """route_id -> "3 · ST JULIEN>BARBEREY", in line order."""
        return {k: f'{r["route_short_name"]} · {r["route_long_name"]}'.strip(" ·") for k, r in self.routes.items()}

    def _read_stop_times(self, trips: set[str]) -> dict[str, list[Call]]:
        out = defaultdict(list)
        for r in self._rows("stop_times.txt"):
            hms = r["departure_time"] or r["arrival_time"]
            if r["trip_id"] in trips and r["stop_id"] in self.stops and hms:
                out[intern(r["trip_id"])].append(Call(int(r["stop_sequence"]), intern(r["stop_id"]), secs(hms),
                                                      r.get("pickup_type") != "1"))
        for calls in out.values():
            calls.sort()
            calls[-1] = calls[-1]._replace(boards=False)
        return dict(out)

    def timetable(self, route_id: str) -> dict[str, list[Call]]:
        """trip_id -> its calls, for one line. Reads stop_times.txt, so run it off the event loop."""
        if route_id not in self._timetables:
            self._timetables[route_id] = self._read_stop_times(
                {k for k, t in self.trips.items() if t["route_id"] == route_id})
        return self._timetables[route_id]

    def station_trips(self) -> dict[str, set[str]]:
        """station -> the trips calling there, for every line. The JSON routes need it, the sensors don't:
        it is only built, and its memory only used, once somebody asks. Run it off the event loop."""
        if self._station_trips is None:
            index = defaultdict(set)
            timetables = {k: {} for k in self.routes}
            for trip_id, calls in self._read_stop_times(set(self.trips)).items():
                timetables[self.trips[trip_id]["route_id"]][trip_id] = calls
                for c in calls:
                    index[self.station_of(c.stop_id)].add(trip_id)
            self._timetables = timetables
            self._station_trips = dict(index)
        return self._station_trips

    def station_of(self, stop_id: str) -> str:
        """Both sides of a street share a parent_station; a stop without one stands alone."""
        parent = self.stop_rows[stop_id].get("parent_station")
        return parent if parent in self.stop_rows else stop_id

    def calls(self, trip_id: str) -> list[Call]:
        return self.timetable(self.trips[trip_id]["route_id"]).get(trip_id, [])

    def direction(self, trip_id: str, calls: list[Call]) -> str:
        return self.trips[trip_id].get("direction_id") or self.stops[calls[-1].stop_id]

    def stops_of(self, route_id: str) -> dict[str, str]:
        """"STOP|direction" -> "STOP → TERMINUS", for every stop you can board on that line."""
        termini = defaultdict(Counter)
        for trip_id, calls in self.timetable(route_id).items():
            d, end = self.direction(trip_id, calls), self.stops[calls[-1].stop_id]
            for c in calls:
                if c.boards:
                    termini[f"{self.stops[c.stop_id]}|{d}"][end] += 1
        return {k: f'{k.split("|")[0]} → {" / ".join(t for t, _ in c.most_common())}'
                for k, c in sorted(termini.items())}

    def _run(self, trip_id: str, call: Call, calls: list[Call]) -> Run:
        return Run(trip_id, self.trips[trip_id]["service_id"], call, self.stops[calls[-1].stop_id], calls)

    def runs(self, route_id: str, stop_key: str) -> list[Run]:
        name, direction = stop_key.split("|", 1)
        return [self._run(trip_id, c, calls) for trip_id, calls in self.timetable(route_id).items()
                if self.direction(trip_id, calls) == direction
                for c in calls if c.boards and self.stops[c.stop_id] == name]

    def station_runs(self, station: str) -> list[Run]:
        out = []
        for trip_id in self.station_trips().get(station, ()):
            calls = self.calls(trip_id)
            out += [self._run(trip_id, c, calls) for c in calls if c.boards and self.station_of(c.stop_id) == station]
        return out

    def services(self, day: date) -> set[str]:
        ymd = day.strftime("%Y%m%d")
        on = {c["service_id"] for c in self.calendar
              if c["start_date"] <= ymd <= c["end_date"] and c[DAYS[day.weekday()]] == "1"}
        for e in self.exceptions.get(ymd, ()):
            (on.add if e["exception_type"] == "1" else on.discard)(e["service_id"])
        return on


def _line_order(r: dict[str, str]):
    """Numbers, then letters (D1-D7 Sundays, N...), then the on-demand lines."""
    n = r["route_short_name"]
    return ("demande" in r.get("route_desc", ""), not n.isdigit(), int(n) if n.isdigit() else 0, n)


def secs(hms: str) -> int:
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def service_start(day: date) -> int:
    """Epoch seconds of a service day's start, GTFS's "noon minus 12 h"."""
    return int(datetime.combine(day, time(12), TZ).timestamp()) - 12 * 3600


def upcoming(gtfs: Gtfs, runs: list[Run], live: Feed | None, now: float) -> Iterator[tuple[Run, int, int | None]]:
    """(run, scheduled epoch seconds, delay) of the runs from 3 h ago to tomorrow that will stop, in no order."""
    for offset in (-1, 0, 1):  # yesterday's late trips (after 24:00), today, tomorrow morning
        day = datetime.fromtimestamp(now, TZ).date() + timedelta(days=offset)
        services = gtfs.services(day)
        start = service_start(day)
        for r in runs:
            planned = start + r.call.secs
            if r.service_id not in services or planned < now - RT_MATCH:
                continue
            delay = delay_of(r, live_update(r.trip_id, live, planned, now), start)
            if delay is not False:  # cancelled, stop skipped, or already passed
                yield r, planned, delay


def departures(gtfs: Gtfs, runs: list[Run], live: Feed | None, now: datetime, walk: int = 0,
               count: int = 5) -> list[Departure]:
    """The next `count` buses leaving at least `walk` minutes from now. `live` comes from parse_trip_updates."""
    earliest = now + timedelta(minutes=walk)
    out = [Departure(datetime.fromtimestamp(planned + (delay or 0), TZ), r.terminus, delay is not None, delay)
           for r, planned, delay in upcoming(gtfs, runs, live, now.timestamp())]
    return sorted((d for d in out if d.time >= earliest), key=lambda d: d.time)[:count]


def live_update(trip_id: str, live: Feed | None, planned: int, now: float) -> dict | None:
    """The update of a trip, if it is recent and about this run rather than yesterday's or tomorrow's."""
    if live is None or now - live.time > LIVE_MAX_AGE or abs(planned - now) >= RT_MATCH:
        return None
    return live.data.get(trip_id)


def delay_of(run: Run, update: dict | None, start: int) -> int | None | bool:
    """Seconds late at the run's stop, None if the update says nothing about it, False if the bus won't stop there."""
    if update is None:
        return None
    if update["canceled"]:
        return False
    times = {c.seq: start + c.secs for c in run.calls}
    here, before, first = run.call.seq, None, None
    for seq, skipped, t, delay in update["stops"]:
        if seq not in times:
            continue  # TCAT lists detour stops with stop_sequence 0: they are not on the timetable
        first = seq if first is None else min(first, seq)
        if seq > here:
            continue
        if seq == here and skipped:
            return False
        late = delay if t is None or t in update["placeholders"] else t - times[seq]
        if late is None:
            continue
        if seq == here:
            return late
        before = late
    if before is not None:
        return before  # GTFS-RT: a delay carries on to the next stops
    if first is not None and first > here:
        return False  # the update only lists stops after ours: the bus has gone
    return update["delay"]


# --- GTFS-RT: a tiny protobuf wire-format reader (avoids pinning protobuf inside HA) ---

class Msg:
    """A protobuf message as field number -> values. Field numbers are from gtfs-realtime.proto."""

    def __init__(self, b: bytes) -> None:
        self.f = defaultdict(list)
        i = 0
        while i < len(b):
            key, i = _varint(b, i)
            wire = key & 7
            if wire == 0:
                v, i = _varint(b, i)
                v -= (1 << 64) if v >= 1 << 63 else 0  # negatives are 10-byte varints
            else:
                if wire == 2:
                    n, i = _varint(b, i)
                elif wire in (1, 5):
                    n = 8 if wire == 1 else 4
                else:
                    raise ValueError(f"unsupported protobuf wire type {wire}")
                if i + n > len(b):
                    raise ValueError("truncated protobuf message")
                v, i = b[i:i + n], i + n
            self.f[key >> 3].append(v)

    def get(self, n: int, default=None):
        return self.f[n][0] if n in self.f else default

    def str(self, n: int) -> str:
        return self.get(n, b"").decode("utf-8", "replace")

    def float(self, n: int) -> float | None:
        return struct.unpack("<f", self.f[n][0])[0] if n in self.f else None

    def msg(self, n: int) -> Msg:
        return Msg(self.get(n, b""))

    def all(self, n: int) -> list[Msg]:
        return [Msg(v) for v in self.f.get(n, ())]


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        if i >= len(b) or s > 63:
            raise ValueError("truncated protobuf message")
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return r, i


def _read(data: bytes) -> tuple[int, list[Msg]]:
    """A feed's timestamp and its entities, without the deleted ones."""
    m = Msg(data)
    at = m.msg(1).get(3)
    if not at:
        raise ValueError("not a GTFS-RT feed")
    return at, [e for e in m.all(2) if not e.get(2)]


def parse_trip_updates(data: bytes) -> Feed:
    """trip_id -> {"canceled": bool, "delay": the whole trip's or None, "placeholders": times to ignore,
    "stops": [(stop_sequence, skipped, time or None, delay or None)]}."""
    at, entities = _read(data)
    out = {}
    for e in entities:
        if 3 not in e.f:
            continue
        tu = e.msg(3)
        trip, stops = tu.msg(1), []
        for s in tu.all(2):
            event = s.msg(3)  # the departure, else the arrival, never a mix of the two
            if 1 not in event.f and 2 not in event.f:
                event = s.msg(2)
            stops.append((s.get(1, 0), s.get(5) == 1, event.get(2), event.get(1)))
        # Before a trip starts, TCAT gives many of its stops the feed's timestamp: a time shared by several stops of
        # an update is a placeholder, not a prediction (the next bus would be minutes early).
        times = Counter(s[2] for s in stops if s[2] is not None)
        out[trip.str(1)] = {"canceled": trip.get(4) == 3, "delay": tu.get(5), "stops": stops,
                            "placeholders": {t for t, n in times.items() if n > 1}}
    return Feed(at, out)


def parse_vehicles(data: bytes) -> Feed:
    at, entities = _read(data)
    out = []
    for e in entities:
        v = e.msg(4)
        if 2 not in v.f:
            continue
        trip, p, bus = v.msg(1), v.msg(2), v.msg(8)
        out.append({"id": bus.str(1) or e.str(1), "label": bus.str(2), "trip": trip.str(1), "route": trip.str(5),
                    "lat": p.float(1), "lon": p.float(2), "bearing": p.float(3), "speed": p.float(5),
                    "status": v.get(4, 2), "time": v.get(5) or at, "stop_id": v.str(7)})
    return Feed(at, out)


def parse_alerts(data: bytes) -> Feed:
    def text(m: Msg) -> str:  # the French one, else the first
        texts = m.all(1)
        return next((t.str(1) for t in texts if t.str(2).startswith("fr")), texts[0].str(1) if texts else "")

    at, entities = _read(data)
    out = []
    for e in entities:
        if 5 not in e.f:
            continue
        a = e.msg(5)
        about = a.all(5)
        out.append({"id": e.str(1), "title": text(a.msg(10)), "description": text(a.msg(11)), "url": text(a.msg(8)),
                    "routes": list(dict.fromkeys(x.str(2) for x in about if 2 in x.f)),
                    "stops": list(dict.fromkeys(x.str(5) for x in about if 5 in x.f)),
                    "periods": [(p.get(1, 0), p.get(2, 0)) for p in a.all(1)]})
    return Feed(at, out)


# --- The JSON routes of tcat-api: https://github.com/Eylexander/tcat-api/blob/main/openapi.json ---

class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# The live feeds each route reads.
ROUTE_FEEDS = {"stops": ("tripUpdates",), "trips": ("tripUpdates",), "vehicles": ("vehicles",), "alerts": ("alerts",),
               "health": ("vehicles", "tripUpdates", "alerts")}


def answer(gtfs: Gtfs, feeds: dict[str, Feed | None], path: str, query: dict[str, str], now: int,
           version: str = "", checked_at: int | None = None) -> dict:
    """The body for a path like "/stops/1:HOCHE/departures", still URL-encoded. Raises ApiError.
    Slow the first time (Gtfs.station_trips), so run it off the event loop."""
    route, item, sub = ([*path.removeprefix("/").split("/"), None, None])[:3]
    known = path.count("/") <= 3 and (
        (route in ("lines", "stops", "vehicles", "alerts", "health") and item is None)
        or (route in ("lines", "trips") and item and sub is None)
        or (route == "stops" and item and sub == "departures"))
    if not known:
        raise ApiError(404, "no such route")
    item = unquote(item or "")
    timetable = {"validFrom": _date(gtfs.valid_from), "validTo": _date(gtfs.valid_to),
                 "expired": f"{datetime.fromtimestamp(now, TZ):%Y%m%d}" > gtfs.valid_to}

    if route == "health":
        live = {name: _freshness(feeds.get(name), now) for name in ROUTE_FEEDS["health"]}
        ok = not timetable["expired"] and not any(f["stale"] for f in live.values())
        return {"status": "ok" if ok else "degraded", "version": version,
                "timetable": {**timetable, "checkedAt": _iso(checked_at) if checked_at else None}, "realtime": live}
    if route == "lines" and not item:
        return {"lines": [_line(r) for r in gtfs.routes.values()], "timetable": timetable}
    if route == "lines":
        if item not in gtfs.routes:
            raise ApiError(404, f"unknown line: {item}")
        return {"line": _line(gtfs.routes[item]), "directions": _directions(gtfs, item), "timetable": timetable}
    if route == "stops" and not item:
        return {"stops": _find_stops(gtfs, query), "timetable": timetable}

    line = query.get("line", "")
    if route in ("stops", "vehicles") and line and line not in gtfs.routes:
        raise ApiError(400, f"unknown line: {line}")
    feed = feeds.get(ROUTE_FEEDS[route][0])
    realtime = _freshness(feed, now)
    if route == "stops":
        if item not in gtfs.station_trips():
            raise ApiError(404, f"unknown stop: {item}")
        return {"stop": _place(gtfs, item), "departures": _departures(gtfs, item, feed, query, now),
                "realtime": realtime, "timetable": timetable}
    if route == "trips":
        return {"trip": _trip(gtfs, item, feed, now), "realtime": realtime, "timetable": timetable}
    if feed is None:
        raise ApiError(503, f"the live {route} are unavailable")
    if route == "vehicles":
        return {"vehicles": [_vehicle(gtfs, v) for v in feed.data if v["route"] in gtfs.routes and v["lat"] and v["lon"]
                             and line in ("", v["route"])], "realtime": realtime}
    return {"alerts": [_alert(gtfs, a) for a in feed.data
                       if not a["periods"] or any(s <= now and (not e or now <= e) for s, e in a["periods"])],
            "realtime": realtime}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


def _date(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"


def _freshness(feed: Feed | None, now: int) -> dict:
    if feed is None:
        return {"updatedAt": None, "age": None, "stale": True}
    age = max(0, now - feed.time)
    return {"updatedAt": _iso(feed.time), "age": age, "stale": age > STALE_AFTER}


def _line(r: dict[str, str]) -> dict:
    return {"id": r["route_id"], "name": r["route_short_name"], "longName": r["route_long_name"],
            "color": f'#{r.get("route_color") or "1F6FB2"}', "textColor": f'#{r.get("route_text_color") or "FFFFFF"}',
            "onDemand": "demande" in r.get("route_desc", "")}


def _place(gtfs: Gtfs, station: str) -> dict:
    s = gtfs.stop_rows[station]
    return {"id": station, "name": s["stop_name"], "lat": float(s["stop_lat"]), "lon": float(s["stop_lon"])}


def _number(query: dict[str, str], name: str, low: float, high: float, default=None, whole: bool = False):
    raw = query.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", raw) or not low <= float(raw) <= high:
        raise ApiError(400, f"{name} must be a number between {low} and {high}")
    if whole and float(raw) % 1:
        raise ApiError(400, f"{name} must be a whole number")
    return int(float(raw)) if whole else float(raw)


def fold(s: str) -> str:
    """Lowercase without accents, for searching stop names."""
    plain = "".join(c for c in unicodedata.normalize("NFD", s.lower()) if not unicodedata.category(c).startswith("M"))
    return plain.replace("œ", "oe")


def _find_stops(gtfs: Gtfs, query: dict[str, str]) -> list[dict]:
    q = fold(query.get("q", "").strip())
    lat, lon = _number(query, "lat", -90, 90), _number(query, "lon", -180, 180)
    if (lat is None) != (lon is None):
        raise ApiError(400, "lat and lon go together")
    radius, limit = _number(query, "radius", 1, 20_000, 500), _number(query, "limit", 1, 2000, 20, whole=True)

    found = []
    for station in gtfs.station_trips():
        s = _place(gtfs, station)
        if q not in fold(s["name"]):
            continue
        if lat is not None:
            x = math.radians(s["lon"] - lon) * math.cos(math.radians(lat))
            s["distance"] = math.floor(math.hypot(x, math.radians(s["lat"] - lat)) * 6_371_000 + 0.5)
            if s["distance"] > radius:
                continue
        found.append(s)
    if lat is not None:
        found.sort(key=lambda s: (s["distance"], s["id"]))
    else:  # names starting with the search come first
        found.sort(key=lambda s: (not fold(s["name"]).startswith(q), fold(s["name"]), s["id"]))
    for s in found[:limit]:
        leaving = {gtfs.trips[r.trip_id]["route_id"] for r in gtfs.station_runs(s["id"])}
        s["lines"] = [k for k in gtfs.routes if k in leaving]
    return found[:limit]


def _directions(gtfs: Gtfs, route_id: str) -> list[dict]:
    longest = {}
    for trip_id, calls in gtfs.timetable(route_id).items():
        d = gtfs.direction(trip_id, calls)
        if len(calls) > len(longest.get(d, ())):
            longest[d] = calls
    return [{"direction": d, "terminus": gtfs.stops[calls[-1].stop_id],
             "stops": [{**_place(gtfs, gtfs.station_of(c.stop_id)), "platform": c.stop_id} for c in calls]}
            for d, calls in sorted(longest.items())]


def _departures(gtfs: Gtfs, station: str, live: Feed | None, query: dict[str, str], now: int) -> list[dict]:
    limit = _number(query, "limit", 1, 100, 20, whole=True)
    until = now + _number(query, "hours", 0.1, 24, 4) * 3600
    line, direction = query.get("line"), query.get("direction")
    runs = [r for r in gtfs.station_runs(station)
            if (not line or gtfs.trips[r.trip_id]["route_id"] == line)
            and (not direction or gtfs.direction(r.trip_id, r.calls) == direction)]
    found = [(planned + (delay or 0), planned, r.trip_id, r, delay) for r, planned, delay in upcoming(gtfs, runs, live, now)]
    found = sorted((f for f in found if now - JUST_LEFT <= f[0] <= until), key=lambda f: f[:3])
    return [{"trip": r.trip_id, "line": _line(gtfs.routes[gtfs.trips[r.trip_id]["route_id"]]),
             "direction": gtfs.direction(r.trip_id, r.calls), "terminus": r.terminus, "platform": r.call.stop_id,
             "sequence": r.call.seq, "scheduled": _iso(planned), "time": _iso(at), "delay": delay,
             "realtime": delay is not None}
            for at, planned, _, r, delay in found[:limit]]


def _trip(gtfs: Gtfs, trip_id: str, live: Feed | None, now: int) -> dict:
    calls = gtfs.calls(trip_id) if trip_id in gtfs.trips else []
    today = datetime.fromtimestamp(now, TZ).date()
    last = datetime.strptime(gtfs.valid_to, "%Y%m%d").date()
    days = [d for i in range(-1, (last - today).days + 1) if calls
            and gtfs.trips[trip_id]["service_id"] in gtfs.services(d := today + timedelta(days=i))]
    if not days:
        raise ApiError(404, f"unknown trip, or it no longer runs: {trip_id}")
    middle = (calls[0].secs + calls[-1].secs) / 2
    day = min(days, key=lambda d: abs(service_start(d) + middle - now))  # the run nearest to now
    start = service_start(day)

    stops = []
    for c in calls:
        planned = start + c.secs
        update = live_update(trip_id, live, planned, now)
        found = delay_of(Run(trip_id, "", c, "", calls), update, start)
        delay = None if found is False else found
        if update and update["canceled"]:
            status = "canceled"
        elif update and any(seq == c.seq and skipped for seq, skipped, _, _ in update["stops"]):
            status = "skipped"
        else:
            status = "passed" if found is False or planned + (delay or 0) < now else "scheduled"
        stops.append({"stop": _place(gtfs, gtfs.station_of(c.stop_id)), "platform": c.stop_id, "sequence": c.seq,
                      "scheduled": _iso(planned), "time": _iso(planned + (delay or 0)), "delay": delay,
                      "realtime": delay is not None, "status": status})
    return {"id": trip_id, "line": _line(gtfs.routes[gtfs.trips[trip_id]["route_id"]]),
            "direction": gtfs.direction(trip_id, calls), "terminus": gtfs.stops[calls[-1].stop_id],
            "date": day.isoformat(), "canceled": any(s["status"] == "canceled" for s in stops), "stops": stops}


def _vehicle(gtfs: Gtfs, v: dict) -> dict:
    calls = gtfs.calls(v["trip"]) if v["trip"] in gtfs.trips else []
    station = gtfs.station_of(v["stop_id"]) if v["stop_id"] in gtfs.stops else None
    return {"id": v["id"], "label": v["label"], "line": _line(gtfs.routes[v["route"]]), "trip": v["trip"] or None,
            "direction": gtfs.direction(v["trip"], calls) if calls else None,
            "terminus": gtfs.stops[calls[-1].stop_id] if calls else None,
            "lat": round(v["lat"], 5), "lon": round(v["lon"], 5), "bearing": v["bearing"],
            "speed": None if v["speed"] is None else round(v["speed"], 1),
            "status": VEHICLE_STATUS[v["status"]] if v["status"] in range(3) else "inTransit",
            "stop": _place(gtfs, station) if station in gtfs.station_trips() else None, "updatedAt": _iso(v["time"])}


def _alert(gtfs: Gtfs, a: dict) -> dict:
    stations = dict.fromkeys(gtfs.station_of(s) for s in a["stops"] if s in gtfs.stops)
    return {"id": a["id"], "title": a["title"], "description": a["description"], "url": a["url"],
            "lines": [r for r in a["routes"] if r in gtfs.routes],
            "stops": [s for s in stations if s in gtfs.station_trips()],
            "periods": [{"start": _iso(s) if s else None, "end": _iso(e) if e else None} for s, e in a["periods"]]}


if __name__ == "__main__":
    import sys
    import urllib.request

    get = lambda url: urllib.request.urlopen(url, timeout=60).read()
    g = Gtfs(get(GTFS_URL))
    if len(sys.argv) == 1:
        for k, v in g.lines().items():
            print(f"{k:>6}  {v}")
        sys.exit()
    route = next((k for k, r in g.routes.items() if sys.argv[1] in (k, r["route_short_name"])), None)
    if route is None:
        sys.exit(f"unknown line {sys.argv[1]}")
    if len(sys.argv) == 2:
        for k, v in g.stops_of(route).items():
            print(f"{k:<40}  {v}")
        sys.exit()
    runs = g.runs(route, sys.argv[2])
    if not runs:
        sys.exit(f"unknown stop {sys.argv[2]}: pick a key from `python tcat.py {sys.argv[1]}`")
    live = parse_trip_updates(get(TRIP_UPDATES_URL))
    walk = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    for d in departures(g, runs, live, datetime.now(UTC), walk):
        late = "" if d.delay is None else f"  live, {round(d.delay / 60):+d} min" if abs(d.delay) >= 60 else "  live"
        print(f"{d.time:%a %H:%M}  → {d.terminus}{late}")
