"""The rules shared with tcat-api and re-tcat: python -m pytest tests/test_contract.py (or python tests/test_contract.py).

tests/contract is a copy of https://github.com/Eylexander/tcat-api/tree/main/contract; CI also runs the current one.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components" / "tcat"))
from tcat import (  # noqa: E402
    ApiError, Gtfs, answer, departures, parse_alerts, parse_trip_updates, parse_vehicles,
)

CONTRACT = Path(__file__).parent / "contract"
CASES = json.loads((CONTRACT / "cases.json").read_text("utf-8"))
G = Gtfs((CONTRACT / "gtfs.zip").read_bytes())


def ask(path: str, query: dict, feeds: dict, now: str) -> tuple[int, dict]:
    try:
        return 200, answer(G, feeds, path, query, int(datetime.fromisoformat(now).timestamp()))
    except ApiError as err:
        return err.status, {"error": str(err)}


def test_departures():
    for c in CASES["departures"]:
        live = parse_trip_updates((CONTRACT / c["tripUpdates"]).read_bytes()) if c["tripUpdates"] else None
        query = {k: str(c[k]) for k in ("line", "direction", "limit", "hours") if k in c}
        status, body = ask(f"/stops/{c['stop']}/departures", query, {"tripUpdates": live}, c["now"])
        assert status == 200, (c["name"], body)
        got = [{**{k: d[k] for k in c["expected"][0]}, "line": d["line"]["id"]} if c["expected"] else d
               for d in body["departures"]]
        assert got == c["expected"], c["name"]


def test_sensors_follow_the_same_rules():
    """The sensors have their own window (no limit in time, nothing before now), but the same delays."""
    for c in CASES["departures"]:
        if c["stop"] != "S:B" or not c["tripUpdates"]:
            continue
        live = parse_trip_updates((CONTRACT / c["tripUpdates"]).read_bytes())
        now = datetime.fromisoformat(c["now"])
        got = departures(G, G.runs("R1", "BETA|0"), live, now, count=1)
        first = next(e for e in c["expected"] if e["direction"] == "0")
        assert (got[0].time, got[0].delay) == (datetime.fromisoformat(first["time"]), first["delay"]), c["name"]


def test_responses():
    r = CASES["responses"]
    feeds = {name: parse((CONTRACT / r[name]).read_bytes()) for name, parse in
             (("tripUpdates", parse_trip_updates), ("vehicles", parse_vehicles), ("alerts", parse_alerts))}
    for q in r["requests"]:
        path, _, query = q["path"].partition("?")
        params = dict(p.split("=", 1) for p in query.replace("%20", " ").split("&") if p)
        status, body = ask(path, params, feeds, r["now"])
        assert status == q["status"], (q["path"], body)
        if "body" in q:
            assert body == q["body"], q["path"]


def test_bad_feeds_are_refused():
    good = (CONTRACT / "live" / "own-time.pb").read_bytes()
    for bad in (b"", b"<html>maintenance</html>", good[:-3]):
        try:
            parse_trip_updates(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f()
    print("ok")
