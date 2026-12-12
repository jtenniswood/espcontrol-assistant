"""Small, time-aligned sensor histories for linked ESPHome panels."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from math import isfinite
import time

from aiohttp import ClientError
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import Event, HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from .panel_actions import resolve_native_panel

REQUEST = "esphome.espcontrol_sensor_history"
MAX_BYTES = 4 * 1024 * 1024


def number(value: object) -> float | None:
    """Use only finite values representable on a panel."""
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if isfinite(n) and abs(n) <= 3.4e38 else None


def series(rows: list, end: int, hours: int, live: str) -> str:
    """Sample transitions at interval boundaries, newest first, excluding now."""
    size = 60 if hours == 1 else 72
    period = hours * 3600 // size
    samples = [""] * size
    # An old initial state is sometimes all History returns during an outage.
    # Never extend it into the present when it disagrees with the live state.
    boundary = end
    index = 0
    for row in reversed(rows):
        if not isinstance(row, dict) or not isinstance(row.get("last_changed"), str):
            return ""
        stamp = dt_util.parse_datetime(row["last_changed"])
        if stamp is None or stamp.tzinfo is None:
            return ""
        changed = stamp.timestamp()
        if changed > boundary:
            return ""
        reading = number(row.get("state"))
        if boundary == end and reading != number(live) and changed < end - period:
            index = min(size, int((end - changed) // period))
        while index < size and end - (index + 1) * period >= changed:
            if reading is not None:
                samples[index] = format(reading, ".8g")
            index += 1
        boundary = changed
        if index == size:
            break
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
            async with asyncio.timeout(20), slots:
                action = destination(native)
                if not action or hass.states.get(sensor) is None:
                    return
                end = int(time.time())
                rows = await read_history(hass, sensor, hours, end)
                state = hass.states.get(sensor)
                if not rows or state is None:
                    return
                samples = await hass.async_add_executor_job(series, rows, end, hours, state.state)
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
