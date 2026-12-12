"""Small, time-aligned sensor histories for linked ESPHome panels."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
import json
from math import ceil, isfinite
import time

from aiohttp import ClientError
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import Event, HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from .panel_actions import resolve_native_panel

REQUEST = "esphome.espcontrol_sensor_history"
MAX_BYTES = 4 * 1024 * 1024
MAX_SENSORS = 128
DAY_MINUTES = 24 * 60


def number(value: object) -> float | None:
    """Use only finite values representable on a panel."""
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if isfinite(n) and abs(n) <= 3.4e38 else None


class RecentReadings:
    """Share one minute of resolution per sensor across panels and chart windows."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.samples: dict[str, deque[tuple[int, float | None]]] = {}
        self.expires: dict[tuple[str, str], int] = {}
        self._cancel = None

    @callback
    def watch(self, native: str, sensor: str, hours: int, end: int) -> None:
        """Keep sampling through a disconnect for up to the requested window."""
        if sensor not in self.samples:
            if len(self.samples) >= MAX_SENSORS:
                return
            self.samples[sensor] = deque(maxlen=DAY_MINUTES + 1)
        key = (native, sensor)
        self.expires[key] = max(self.expires.get(key, 0), end + hours * 3600)
        if self._cancel is None:
            self._cancel = async_track_utc_time_change(self.hass, self.capture, second=0)

    @callback
    def capture(self, now: datetime) -> None:
        """Read only the current HA state. A missed tick remains missing."""
        stamp = int(now.timestamp())
        linked = {
            entry.runtime_data.sources.device_id
            for entry in self.hass.config_entries.async_loaded_entries("espcontrol")
        }
        self.expires = {
            key: until for key, until in self.expires.items()
            if until > stamp and key[0] in linked
        }
        active = {sensor for _, sensor in self.expires}
        for sensor in self.samples.keys() - active:
            del self.samples[sensor]
        for sensor, points in self.samples.items():
            state = self.hass.states.get(sensor)
            points.append((stamp // 60, number(state.state) if state else None))
        if not active and self._cancel is not None:
            self._cancel()
            self._cancel = None


def _historical(
    rows: list, end: int, size: int, period: int, live: str, live_changed: float | None,
) -> list[str] | None:
    """Read transitions backwards, ignoring malformed or unsorted responses."""
    samples = [""] * size
    boundary = end
    index = 0
    for offset, row in enumerate(reversed(rows)):
        if not isinstance(row, dict) or not isinstance(row.get("last_changed"), str):
            return None
        stamp = dt_util.parse_datetime(row["last_changed"])
        if stamp is None or stamp.tzinfo is None:
            return None
        changed = stamp.timestamp()
        if changed > boundary:
            return None
        reading = number(row.get("state"))
        if not offset and changed < end - period and (
            reading != number(live) or (live_changed is not None and live_changed > changed)
        ):
            # A repeated value can match today's live reading by coincidence.
            # History may stamp a carried state at the window start.
            if changed <= end - size * period:
                return samples
            index = min(size, ceil((end - changed) / period) - 1)
        while index < size and end - (index + 1) * period >= changed:
            if reading is not None:
                samples[index] = format(reading, ".8g")
            index += 1
        boundary = changed
        if index == size:
            break
    return samples


def series(
    rows: list, end: int, hours: int, live: str,
    recent: dict[int, float | None] | None = None, live_changed: float | None = None,
) -> str:
    """Sample transitions at interval boundaries, newest first, excluding now."""
    size = 60 if hours == 1 else 72
    period = hours * 3600 // size
    samples = _historical(rows, end, size, period, live, live_changed) or [""] * size
    current = number(live)
    for i in range(size):
        target = end - (i + 1) * period
        minute = target // 60
        if live_changed is not None and live_changed <= target:
            # HA knows how long the current state has been unchanged.
            value = current
        elif recent and minute in recent:
            value = recent[minute]
        else:
            continue
        samples[i] = "" if value is None else format(value, ".8g")
    return ",".join(samples) if any(samples) else ""


async def read_history(hass: HomeAssistant, sensor: str, hours: int, end: int) -> list:
    """Use Home Assistant's History HTTP view, with a short-lived read-only URL."""
    api = hass.config.api
    if api is None or "history" not in hass.config.components:
        return []
    base = (get_url(hass, require_ssl=True, allow_external=False, allow_cloud=False)
            if api.use_ssl else f"http://127.0.0.1:{api.port}")
    start = dt_util.utc_from_timestamp(end - hours * 3600).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop = dt_util.utc_from_timestamp(end).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = (f"/api/history/period/{start}?filter_entity_id={sensor}&end_time={stop}"
            "&minimal_response=1&no_attributes=1&significant_changes_only=0")
    signed = async_sign_path(hass, path, timedelta(seconds=15), use_content_user=True)
    async with async_get_clientsession(hass).get(base + signed, allow_redirects=False) as resp:
        if resp.status != 200:
            return []
        payload = bytearray()
        async for block in resp.content.iter_chunked(65536):
            if len(payload) + len(block) > MAX_BYTES:
                return []
            payload.extend(block)
    data = await hass.async_add_executor_job(json.loads, payload)
    if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], list)
            or not data[0] or not isinstance(data[0][0], dict)
            or data[0][0].get("entity_id") != sensor):
        return []
    return data[0]


@callback
def async_register_history(hass: HomeAssistant) -> None:
    """Route replies only to an installed companion's matching native device."""
    recent = RecentReadings(hass)
    slots = asyncio.Semaphore(2)
    pending: set[tuple[str, str, int]] = set()

    def destination(native: str) -> str | None:
        for entry in hass.config_entries.async_loaded_entries("espcontrol"):
            if entry.runtime_data.sources.device_id != native:
                continue
            devices = dr.async_get(hass).async_get_devices(
                identifiers={("espcontrol", entry.data["device_id"])}
            )
            if len(devices) != 1:
                return None
            linked, prefix = resolve_native_panel(hass, devices[0].id)
            action = f"{prefix}_sensor_history"
            if linked == native and hass.services.has_service("esphome", action):
                return action
        return None

    async def receive(event: Event) -> None:
        native = event.data.get("device_id")
        sensor = event.data.get("sensor_id")
        window = event.data.get("hours")
        if (event.context.user_id is not None or not isinstance(native, str)
                or not isinstance(sensor, str) or not sensor.startswith("sensor.")
                or not valid_entity_id(sensor) or window not in ("1", "6", "24")
                or len(pending) >= 16):
            return
        hours = int(window)
        key = (native, sensor, hours)
        if key in pending:
            return
        pending.add(key)
        try:
            async with asyncio.timeout(20):
                action = destination(native)
                state = hass.states.get(sensor)
                if not action or state is None:
                    return
                end = int(time.time())
                recent.watch(native, sensor, hours, end)
                try:
                    async with asyncio.timeout(5), slots:
                        rows = await read_history(hass, sensor, hours, end)
                except (TimeoutError, ClientError, HomeAssistantError, NoURLAvailableError, ValueError):
                    rows = []
                samples = await hass.async_add_executor_job(
                    series, rows, end, hours, state.state,
                    dict(recent.samples.get(sensor, ())), state.last_changed.timestamp(),
                )
                if not samples or destination(native) != action:
                    return
                await hass.services.async_call(
                    "esphome", action,
                    {"sensor_id": sensor, "hours": hours, "sample_time": str(end), "samples": samples},
                    blocking=True, return_response=True,
                )
        except (TimeoutError, ClientError, HomeAssistantError, NoURLAvailableError, ValueError):
            # Keep local samples. Never include signed URLs in diagnostics.
            return
        finally:
            pending.discard(key)

    hass.bus.async_listen(REQUEST, receive)
