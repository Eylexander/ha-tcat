"""The integration inside Home Assistant: pip install pytest-homeassistant-custom-component && python -m pytest tests"""
from datetime import datetime
from types import SimpleNamespace

import pytest
from feed import gtfs_zip, trip_updates

from custom_components.tcat.tcat import ALERTS_URL, GTFS_URL, TRIP_UPDATES_URL, TZ, VEHICLES_URL
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def test_favourite(hass, aioclient_mock, freezer):
    freezer.move_to(datetime(2026, 10, 16, 7, 55, tzinfo=TZ))
    aioclient_mock.get(GTFS_URL, content=gtfs_zip())
    aioclient_mock.get(TRIP_UPDATES_URL, content=trip_updates(("T1", False, [(2, False, None, 120)])))

    r = await hass.config_entries.flow.async_init("tcat", context={"source": config_entries.SOURCE_USER})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "user"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"route": "R1"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "stop"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"stop": "BETA|0", "walk": 0})
    assert r["type"] is FlowResultType.CREATE_ENTRY and r["title"] == "1 · BETA → ÉGLISE"
    await hass.async_block_till_done()
    entry = r["result"]

    reg = er.async_get(hass)
    next_bus = hass.states.get(reg.async_get_entity_id("sensor", "tcat", f"{entry.entry_id}_next"))
    minutes = reg.async_get_entity_id("sensor", "tcat", f"{entry.entry_id}_minutes")
    assert datetime.fromisoformat(next_bus.state) == datetime(2026, 10, 16, 8, 12, tzinfo=TZ)
    assert next_bus.attributes["realtime"] and next_bus.attributes["delay"] == 2
    assert next_bus.attributes["line"] == "1" and next_bus.attributes["line_color"] == "#F29400"
    assert hass.states.get(minutes).state == "17"
    assert aioclient_mock.call_count == 2  # one timetable download shared by the flow and the entry

    # Walking 20 min: the 08:12 bus is out of reach.
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"walk": 20})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get(minutes).state == "45"

    # Same favourite twice is refused.
    r = await hass.config_entries.flow.async_init("tcat", context={"source": config_entries.SOURCE_USER})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"route": "R1"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"stop": "BETA|0", "walk": 0})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "already_configured"


@pytest.fixture
def clock(monkeypatch):
    """Sets the time for the JSON routes only: freezing it all would invalidate the test user's token."""
    def at(when):
        monkeypatch.setattr("custom_components.tcat.views.dt_util", SimpleNamespace(utcnow=lambda: when))
    return at


async def test_json_routes(hass, aioclient_mock, clock, hass_client, hass_client_no_auth):
    clock(datetime(2026, 10, 16, 7, 55, 10, tzinfo=TZ))
    aioclient_mock.get(GTFS_URL, content=gtfs_zip())
    aioclient_mock.get(TRIP_UPDATES_URL, content=trip_updates(("T1", False, [(2, False, None, 120)])))
    aioclient_mock.get(VEHICLES_URL, status=500)
    aioclient_mock.get(ALERTS_URL, content=trip_updates())
    assert await async_setup_component(hass, "tcat", {})

    anonymous = await hass_client_no_auth()
    assert (await anonymous.get("/api/tcat/v1/lines")).status == 401

    client = await hass_client()
    r = await client.get("/api/tcat/v1/stops/B1/departures?limit=1")
    assert r.status == 200
    body = await r.json()
    assert body["departures"][0]["time"] == "2026-10-16T08:12:00+02:00" and body["departures"][0]["delay"] == 120
    assert body["realtime"] == {"updatedAt": "2026-10-16T07:55:00+02:00", "age": 10, "stale": False}
    r = await client.get("/api/tcat/v1/stops?q=eglise")
    assert [s["id"] for s in (await r.json())["stops"]] == ["E1"]
    assert (await client.get("/api/tcat/v1/alerts")).status == 200
    assert (await client.get("/api/tcat/v1/vehicles")).status == 503  # that feed never answered
    r = await client.get("/api/tcat/v1/health")
    health = await r.json()
    assert r.status == 200 and health["status"] == "degraded" and health["version"]
    assert (await client.get("/api/tcat/v1/lines/x%2Fy")).status == 404
    assert (await client.get("/api/tcat/v1/")).status == 404
    assert (await client.get("/api/tcat/v1/stops?limit=0")).status == 400
    assert aioclient_mock.call_count == 4  # each feed fetched once


async def test_live_feed_outage(hass, aioclient_mock, clock, hass_client):
    """The last copy is kept, then ignored after 5 minutes."""
    clock(datetime(2026, 10, 16, 7, 55, tzinfo=TZ))
    aioclient_mock.get(GTFS_URL, content=gtfs_zip())
    aioclient_mock.get(TRIP_UPDATES_URL, content=trip_updates(("T1", False, [(2, False, None, 120)])))
    assert await async_setup_component(hass, "tcat", {})
    client = await hass_client()
    feed = hass.data["tcat"].feeds["tripUpdates"]

    async def first():
        feed.due = 0
        body = await (await client.get("/api/tcat/v1/stops/B1/departures?limit=1")).json()
        return body["departures"][0]["delay"], body["realtime"]["stale"]

    assert await first() == (120, False)
    aioclient_mock.clear_requests()
    aioclient_mock.get(TRIP_UPDATES_URL, status=500)
    clock(datetime(2026, 10, 16, 7, 59, tzinfo=TZ))
    assert await first() == (120, True)
    clock(datetime(2026, 10, 16, 8, 1, tzinfo=TZ))
    assert await first() == (None, True)
