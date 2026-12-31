"""TCAT (Troyes) next buses: one config entry per favourite stop."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .tcat import (
    ALERTS_URL, GTFS_URL, TRIP_UPDATES_URL, VEHICLES_URL, Departure, Feed, Gtfs, departures, parse_alerts,
    parse_trip_updates, parse_vehicles,
)
from .views import TcatView

DOMAIN = "tcat"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.SENSOR]
CONF_ROUTE, CONF_STOP, CONF_WALK = "route", "stop", "walk"
_LOGGER = logging.getLogger(__name__)
type TcatConfigEntry = ConfigEntry[TcatCoordinator]


class LiveFeed:
    """One of TCAT's live feeds: a fetch every 10 s at most, shared by everybody, and the last good copy if it fails."""

    def __init__(self, data: TcatData, url: str, parse: Callable[[bytes], Feed]) -> None:
        self.data = data
        self.url = url
        self.parse = parse
        self.copy: Feed | None = None
        self.due = 0.0
        self.lock = asyncio.Lock()

    async def get(self) -> Feed | None:
        async with self.lock:
            now = self.data.hass.loop.time()
            if now >= self.due:
                try:
                    self.copy = self.parse(await self.data.get(self.url, 10))
                except Exception as err:  # departures ignore a copy that gets too old, the timetable alone is useful
                    _LOGGER.debug("TCAT live feed unavailable: %s", err)
                self.due = self.data.hass.loop.time() + 10
            return self.copy


class TcatData:
    """Timetable and live feeds, shared by every favourite and by the JSON routes."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self.gtfs: Gtfs | None = None
        self.gtfs_due = 0.0
        self.gtfs_checked: int | None = None  # epoch seconds
        self.feeds = {
            "vehicles": LiveFeed(self, VEHICLES_URL, parse_vehicles),
            "tripUpdates": LiveFeed(self, TRIP_UPDATES_URL, parse_trip_updates),
            "alerts": LiveFeed(self, ALERTS_URL, parse_alerts),
        }
        self.lock = asyncio.Lock()

    async def get(self, url: str, timeout: int) -> bytes:
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            r.raise_for_status()
            return await r.read()

    async def timetable(self) -> Gtfs:
        async with self.lock:
            now = self.hass.loop.time()
            if now >= self.gtfs_due:  # TCAT publishes a new timetable every few weeks
                try:
                    self.gtfs = await self.hass.async_add_executor_job(Gtfs, await self.get(GTFS_URL, 60))
                    self.gtfs_due = now + 6 * 3600
                    self.gtfs_checked = int(dt_util.utcnow().timestamp())
                except Exception as err:  # keep the previous timetable rather than nothing
                    self.gtfs_due = now + 600
                    if self.gtfs is None:
                        raise UpdateFailed(f"TCAT timetable unavailable: {err}") from err
                    _LOGGER.warning("TCAT timetable not refreshed: %s", err)
            return self.gtfs


def tcat_data(hass: HomeAssistant) -> TcatData:
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = TcatData(hass)
    return hass.data[DOMAIN]


class TcatCoordinator(DataUpdateCoordinator[list[Departure]]):
    def __init__(self, hass: HomeAssistant, entry: TcatConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title, update_interval=timedelta(seconds=30))
        self.shared = tcat_data(hass)
        self.gtfs: Gtfs | None = None
        self.runs = []

    async def _async_update_data(self) -> list[Departure]:
        gtfs = await self.shared.timetable()
        if gtfs is not self.gtfs:
            route, stop = self.config_entry.data[CONF_ROUTE], self.config_entry.data[CONF_STOP]
            self.runs = await self.hass.async_add_executor_job(gtfs.runs, route, stop)
            self.gtfs = gtfs
            if not self.runs:
                _LOGGER.warning("%s: no bus in the current TCAT timetable", self.config_entry.title)
        live = await self.shared.feeds["tripUpdates"].get()
        return departures(gtfs, self.runs, live, dt_util.utcnow(), int(self.config_entry.options.get(CONF_WALK, 0)))


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    integration = await async_get_integration(hass, DOMAIN)
    hass.http.register_view(TcatView(tcat_data(hass), str(integration.version)))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TcatConfigEntry) -> bool:
    coordinator = TcatCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TcatConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
