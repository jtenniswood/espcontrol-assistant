"""Small, time-aligned sensor histories for linked ESPHome panels."""

from __future__ import annotations

from array import array
import asyncio
from datetime import datetime, timedelta
import json
from math import inf, isfinite, nan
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
        # All sensors share the same clock. Store one double per minute,
        # with NaN for observed outages and infinity for missed timer ticks.
        self.samples: dict[str, array] = {}
        self._last_minute: int | None = None
        self.expires: dict[tuple[str, str], int] = {}
        self._cancel = None

    @callback
    def watch(self, native: str, sensor: str, hours: int, end: int) -> None:
        """Keep sampling through a disconnect for up to the requested window."""
        if sensor not in self.samples:
            if len(self.samples) >= MAX_SENSORS:
                return
            self.samples[sensor] = array("d")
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
        minute = stamp // 60
        elapsed = minute - self._last_minute if self._last_minute is not None else 1
        self._last_minute = minute
        for sensor, points in self.samples.items():
            if elapsed <= 0:
                # Replace a duplicate tick and discard readings after a clock rollback.
                del points[elapsed - 1:]
            elif elapsed > DAY_MINUTES:
                points.clear()
            elif elapsed > 1 and points:
                points.extend(array("d", [inf]) * (elapsed - 1))
            state = self.hass.states.get(sensor)
            value = number(state.state) if state else None
            points.append(nan if value is None else value)
            if len(points) > DAY_MINUTES + 1:
                del points[:len(points) - DAY_MINUTES - 1]
        if not active and self._cancel is not None:
            self._cancel()
            self._cancel = None

    def snapshot(self, sensor: str, end: int, hours: int) -> dict[int, float | None]:
        """Copy only the 60 or 72 chart minutes, preserving gaps for History."""
        points = self.samples.get(sensor)
        if not points or self._last_minute is None:
            return {}
        size, period = _window(hours)
        recent = {}
        for i in range(1, size + 1):
            minute = (end - i * period) // 60
            age = self._last_minute - minute
            if 0 <= age < len(points) and (value := points[-1 - age]) != inf:
                recent[minute] = value if isfinite(value) else None
        return recent


def _window(hours: int) -> tuple[int, int]:
    """Return the panel's sample count and interval in seconds."""
    size = 60 if hours == 1 else 72
    return size, hours * 3600 // size


def _historical(rows: list, end: int, size: int, period: int) -> list[str] | None:
    """Take the last real change in each interval ending at a chart point."""
    samples = [""] * size
    previous = None
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("last_changed"), str):
            return None
        stamp = dt_util.parse_datetime(row["last_changed"])
        if stamp is None or stamp.tzinfo is None:
            return None
        changed = stamp.timestamp()
        if changed > end or (previous is not None and changed < previous):
            return None
        previous = changed
        # Age zero belongs to the live endpoint. A transition can populate
        # only one older point, even if History resumes after a long outage.
        age = int((end - changed) // period)
        if 1 <= age <= size:
            reading = number(row.get("state"))
            samples[age - 1] = "" if reading is None else format(reading, ".8g")
    return samples


def series(
    rows: list, end: int, hours: int, live: str,
    recent: dict[int, float | None] | None = None, live_changed: float | None = None,
) -> str:
    """Sample transitions at interval boundaries, newest first, excluding now."""
    size, period = _window(hours)
    samples = _historical(rows, end, size, period) or [""] * size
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
    # Include the interval leading up to the oldest point. A carried initial
    # state would otherwise look like an observation at the window edge.
    size, period = _window(hours)
    start = dt_util.utc_from_timestamp(end - (size + 1) * period).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop = dt_util.utc_from_timestamp(end).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = (f"/api/history/period/{start}?filter_entity_id={sensor}&end_time={stop}"
            "&skip_initial_state=1&minimal_response=1&no_attributes=1&significant_changes_only=0")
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

    async def chart(sensor: str, hours: int, end: int, live: str, changed: float) -> str:
        """Release the decoded rows and the work slot before contacting ESPHome."""
        observed = recent.snapshot(sensor, end, hours)
        size, period = _window(hours)
        if any(
            changed > (target := end - i * period) and target // 60 not in observed
            for i in range(1, size + 1)
        ):
            try:
                async with asyncio.timeout(5) as deadline, slots:
                    rows = await read_history(hass, sensor, hours, end)
                    # Keep the slot through sampling, with the existing outer timeout.
                    deadline.reschedule(None)
                    return await hass.async_add_executor_job(
                        series, rows, end, hours, live, observed, changed,
                    )
            except (TimeoutError, ClientError, HomeAssistantError, NoURLAvailableError, ValueError):
                pass
        return series([], end, hours, live, observed, changed)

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
                samples = await chart(sensor, hours, end, state.state, state.last_changed.timestamp())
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
