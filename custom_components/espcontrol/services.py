"""Native ESPHome catalog action; transport validation stays at this boundary."""

from __future__ import annotations

from collections.abc import Callable

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .catalog import build_entity_catalog
from .catalog_contract import (
    CATALOG_PROTOCOL_VERSION, PANEL_AREAS_FIELD, PANEL_ROOM_FIELD, REQUEST_LIMITS, TRANSPORTS,
)
from .const import DOMAIN, SERVICE_SEARCH_ENTITIES
from .device import find_esphome_device, parse_mac
from .energy_sensor import dashboard_snapshot

NATIVE = TRANSPORTS["native"]


def _capabilities(value: object) -> list[str]:
    """ESPHome can send a comma-separated string; HA callers can send a list."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return cv.ensure_list(value)


SEARCH_SCHEMA = vol.Schema(
    {
        **{
            vol.Optional(key, default="entity" if key == "field" else ""): vol.All(
                str, vol.Length(max=REQUEST_LIMITS[key])
            )
            for key in ("query", "field", "area", "device_id")
        },
        vol.Optional("include_hidden", default=False): cv.boolean,
        vol.Optional("include_disabled", default=False): cv.boolean,
        vol.Optional("capabilities", default=[]): vol.All(
            _capabilities, [vol.All(str, vol.Length(max=REQUEST_LIMITS["capability"]))]
        ),
        vol.Optional("limit", default=NATIVE["default_limit"]): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=NATIVE["max_limit"])
        ),
        vol.Optional("cursor", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=NATIVE["max_cursor"])
        ),
    }
)


def _panel_area(hass: HomeAssistant, device_id: str) -> str | None:
    """Read the live area assignment for the panel's stable MAC identity."""
    if (mac := parse_mac(device_id)) is None:
        return None
    native = find_esphome_device(hass, mac)
    area_id = native.area_id if native else None
    if area_id is None:
        companions = dr.async_get(hass).async_get_devices(identifiers={(DOMAIN, mac)})
        if len(companions) == 1:
            area_id = companions[0].area_id
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return area.name if area and len(area.name.encode()) <= REQUEST_LIMITS["area"] else None


@callback
def async_register_catalog_action(
    hass: HomeAssistant, observe_query: Callable[[str], None] | None = None,
) -> None:
    """Expose the versioned catalog through the existing ESPHome connection."""

    async def search_entities(call: ServiceCall) -> dict:
        values = dict(call.data)
        if values["field"] == "energy_dashboard":
            return {
                NATIVE["version_key"]: CATALOG_PROTOCOL_VERSION,
                "entities": [],
                "next_cursor": None,
                "energy": dashboard_snapshot(hass, values["device_id"]),
            }
        if values["field"] == PANEL_ROOM_FIELD:
            return {
                NATIVE["version_key"]: CATALOG_PROTOCOL_VERSION,
                "entities": [],
                "next_cursor": None,
                "panel_area": _panel_area(hass, values["device_id"]),
            }
        if values["field"] == PANEL_AREAS_FIELD:
            areas = sorted(
                (
                    area.name for area in ar.async_get(hass).async_list_areas()
                    if len(area.name.encode()) <= REQUEST_LIMITS["area"]
                ),
                key=lambda name: (name.casefold(), name),
            )
            start = values["cursor"]
            end = start + values["limit"]
            return {
                NATIVE["version_key"]: CATALOG_PROTOCOL_VERSION,
                "entities": [],
                "next_cursor": end if end < len(areas) and end <= NATIVE["max_cursor"] else None,
                "areas": areas[start:end],
            }
        values["area"] = values["area"] or None
        values["device_id"] = values["device_id"] or None
        entities, cursor = build_entity_catalog(hass, **values)
        if observe_query is not None:
            observe_query(values["query"])
        return {
            NATIVE["version_key"]: CATALOG_PROTOCOL_VERSION,
            "entities": entities,
            "next_cursor": cursor,
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEARCH_ENTITIES,
        search_entities,
        schema=SEARCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
