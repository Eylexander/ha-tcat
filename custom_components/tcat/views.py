"""tcat-api's JSON routes, served by Home Assistant to whoever is signed in to it."""
from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

from aiohttp import web

from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from .tcat import ROUTE_FEEDS, ApiError, answer

if TYPE_CHECKING:
    from . import TcatData

BASE = "/api/tcat/v1"


class TcatView(HomeAssistantView):
    """/api/tcat/v1/... is tcat-api's /v1/..., see its openapi.json."""

    url = BASE + "/{path:.*}"
    name = "api:tcat:v1"

    def __init__(self, data: TcatData, version: str) -> None:
        self.data = data
        self.version = version

    async def get(self, request: web.Request, path: str) -> web.Response:
        path = request.rel_url.raw_path.removeprefix(BASE)  # still encoded: an id may contain a slash
        try:
            gtfs = await self.data.timetable()
        except UpdateFailed as err:
            return self.json({"error": str(err)}, HTTPStatus.SERVICE_UNAVAILABLE)
        feeds = {name: await self.data.feeds[name].get() for name in ROUTE_FEEDS.get(path.split("/")[1], ())}
        now = int(dt_util.utcnow().timestamp())
        try:
            body = await self.data.hass.async_add_executor_job(
                answer, gtfs, feeds, path, dict(request.query), now, self.version, self.data.gtfs_checked)
        except ApiError as err:
            return self.json({"error": str(err)}, err.status)
        return self.json(body)
