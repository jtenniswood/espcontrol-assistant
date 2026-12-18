"""Check the round trip from one EspControl panel back to this HA instance."""

import asyncio
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
import json
from secrets import token_hex

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .catalog_contract import CATALOG_PROTOCOL_VERSION
from .const import CONF_BACKUP_PASSWORD, CONF_BACKUP_USERNAME, CONF_DEVICE_ID, DOMAIN
from .device import webserver_url

TEST_ENTITY_SEARCH = "test_entity_search"
POLL_DELAY = 0.25
TEST_TIMEOUT = 18
MAX_REPLY_SIZE = 24_000
RESULT_MESSAGES = {
    "verified": "The selected panel reached this Home Assistant instance and received its search response.",
    "web_auth_required": "Enter the panel's web credentials in EspControl Assistant settings, then test again.",
    "unsupported_firmware": "This address did not provide the panel's entity search endpoint. Check its address and firmware.",
    "panel_busy": "The panel's search queue is busy. Wait for the other searches to finish and test again.",
    "incompatible_protocol": "Update the panel firmware and EspControl Assistant to compatible versions.",
    "different_instance": "The panel returned a search response, but this Home Assistant instance did not receive the request. Check which instance the panel is connected to.",
    "unreachable": "Check that the saved panel address is reachable from Home Assistant.",
    "timed_out": "The search timed out. Check the panel's ESPHome connection and whether it may perform Home Assistant actions.",
    "search_failed": "The panel could not complete the search. Check the ESPHome connection and action permissions.",
    "invalid_response": "The panel did not return a valid entity search response.",
}


async def _async_probe(hass, entry, query: str, received: asyncio.Event) -> str:
    runtime = entry.runtime_data
    url = f"{webserver_url(runtime.host, runtime.web_port)}/api/v1/ha/entities/search"
    username = entry.options.get(CONF_BACKUP_USERNAME)
    password = entry.options.get(CONF_BACKUP_PASSWORD)
    middleware = (DigestAuthMiddleware(username, password),) if username and password else ()
    session = async_get_clientsession(hass)
    request_id = None
    try:
        async with asyncio.timeout(TEST_TIMEOUT):
            while True:
                params = {"query": query, "limit": "1"} if request_id is None else {
                    "request_id": str(request_id),
                }
                async with session.get(
                    url, params=params, allow_redirects=False, middlewares=middleware,
                    timeout=ClientTimeout(total=4),
                ) as response:
                    if response.status == HTTPStatus.UNAUTHORIZED:
                        return "web_auth_required"
                    if response.status == HTTPStatus.NOT_FOUND and request_id is None:
                        return "unsupported_firmware"
                    if response.status == HTTPStatus.TOO_MANY_REQUESTS:
                        return "panel_busy"
                    if response.status == HTTPStatus.GATEWAY_TIMEOUT:
                        return "timed_out"
                    # Some firmware returns an error HTTP status for pending JSON.
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        if len(body) + len(chunk) > MAX_REPLY_SIZE:
                            return "invalid_response"
                        body.extend(chunk)
                    try:
                        payload = json.loads(body)
                    except (ValueError, RecursionError):
                        return "invalid_response" if response.status == HTTPStatus.OK else "search_failed"
                    if not isinstance(payload, dict):
                        return "invalid_response"
                    if payload.get("status") == "pending":
                        returned_id = payload.get("request_id")
                        if (type(returned_id) is not int or not 0 < returned_id <= 0xFFFFFFFF or
                                (request_id is not None and returned_id != request_id)):
                            return "invalid_response"
                        request_id = returned_id
                    elif response.status != HTTPStatus.OK:
                        return "search_failed"
                    elif request_id is None:
                        return "invalid_response"
                    elif payload.get("protocol_version") != CATALOG_PROTOCOL_VERSION:
                        return "incompatible_protocol"
                    elif payload.get("entities") != [] or "next_cursor" not in payload or payload["next_cursor"] is not None:
                        return "invalid_response"
                    else:
                        return "verified" if received.is_set() else "different_instance"
                await asyncio.sleep(POLL_DELAY)
    except TimeoutError:
        return "timed_out"
    except ClientError:
        return "unreachable"


@callback
def async_register_catalog_check(hass: HomeAssistant) -> Callable[[str], None]:
    """Register an admin action and return the observer for the native catalog action."""
    expected: dict[str, asyncio.Event] = {}
    active_entries: set[str] = set()

    @callback
    def observed(query: str) -> None:
        if (receipt := expected.get(query)) is not None:
            receipt.set()

    async def check(call: ServiceCall) -> dict:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        entries = [
            entry for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if device is not None and entry.entry_id == device.config_entry_id
            and (DOMAIN, entry.data[CONF_DEVICE_ID]) in device.identifiers
        ]
        if len(entries) != 1:
            raise HomeAssistantError("Choose a configured EspControl panel")
        entry = entries[0]
        if entry.entry_id in active_entries:
            raise HomeAssistantError("A search test is already running on this panel")
        active_entries.add(entry.entry_id)
        query = f"espcontrol-search-check-{token_hex(16)}"
        expected[query] = receipt = asyncio.Event()
        runtime = entry.runtime_data
        try:
            status = await _async_probe(hass, entry, query, receipt)
            checked_at: datetime = dt_util.utcnow()
            runtime.catalog_check_status = status
            runtime.catalog_checked_at = checked_at
            return {
                "status": status,
                "checked_at": checked_at.isoformat(),
                "message": RESULT_MESSAGES[status],
                "esphome_device_linked": runtime.sources.device_id is not None,
            }
        finally:
            expected.pop(query, None)
            active_entries.discard(entry.entry_id)

    async_register_admin_service(
        hass, DOMAIN, TEST_ENTITY_SEARCH, check,
        schema=vol.Schema({vol.Required("device_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    return observed
