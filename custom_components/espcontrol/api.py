"""HTTP API used by the POC configurator and pairing flow."""

from __future__ import annotations

import base64
import json
from http import HTTPStatus
from urllib.parse import urlsplit

from aiohttp import web
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .catalog import build_entity_catalog
from .catalog_contract import CATALOG_PROTOCOL_VERSION, TRANSPORTS
from .const import (
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_WEB_PORT,
    DEFAULT_CATALOG_LIMIT,
    DOMAIN,
    PAIRING_TOKEN_HEADER,
)
from .device import webserver_url
from .pairing import PairingStore


class EspControlPairingView(HomeAssistantView):
    """Issue a temporary catalogue credential to a Home Assistant admin."""

    url = "/api/espcontrol/{device_id}/pair"
    name = "api:espcontrol:pair"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, pairing: PairingStore) -> None:
        self._hass = hass
        self._pairing = pairing

    def _entry(self, device_id: str):
        return next(
            (
                candidate
                for candidate in self._hass.config_entries.async_entries(DOMAIN)
                if candidate.data.get(CONF_DEVICE_ID) == device_id
                and candidate.state is ConfigEntryState.LOADED
            ),
            None,
        )

    def _pairing_uri(self, request: web.Request, entry, grant) -> str | None:
        device_host = (
            entry.options.get(CONF_HOST, entry.data.get(CONF_HOST)) if entry else None
        )
        if not device_host:
            return None
        device_port = entry.options.get(
            CONF_WEB_PORT, entry.data.get(CONF_WEB_PORT, 80)
        )
        if ":" in device_host and not device_host.startswith("["):
            device_host = f"[{device_host}]"
        base_url = f"{request.scheme}://{request.host}"
        pairing_payload = (
            base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "baseUrl": base_url,
                        "deviceId": entry.data[CONF_DEVICE_ID],
                        "token": grant.token,
                    },
                    separators=(",", ":"),
                ).encode()
            )
            .decode()
            .rstrip("=")
        )
        return (
            f"http://{device_host}:{device_port}/#espcontrol-pairing={pairing_payload}"
        )

    async def get(self, request: web.Request, device_id: str) -> web.Response:
        """Issue a grant and redirect the administrator to the display."""

        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        entry = self._entry(device_id)
        if entry is None:
            return web.json_response(
                {"error": "unknown_device"}, status=HTTPStatus.NOT_FOUND
            )
        grant = self._pairing.issue(device_id)
        pairing_uri = self._pairing_uri(request, entry, grant)
        if pairing_uri is None:
            return web.json_response(
                {"error": "device_host_unavailable"}, status=HTTPStatus.CONFLICT
            )
        raise web.HTTPFound(pairing_uri)

    async def post(self, request: web.Request, device_id: str) -> web.Response:
        """Issue a short-lived token; the long-lived HA token never leaves HA."""

        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        entry = self._entry(device_id)
        if entry is None:
            return web.json_response(
                {"error": "unknown_device"}, status=HTTPStatus.NOT_FOUND
            )
        grant = self._pairing.issue(device_id)
        pairing_uri = self._pairing_uri(request, entry, grant)
        return self.json(
            {
                "device_id": device_id,
                "token": grant.token,
                "expires_at": grant.expires_at,
                "header": PAIRING_TOKEN_HEADER,
                "catalog_path": f"/api/espcontrol/{device_id}/entities",
                "pairing_uri": pairing_uri,
            }
        )


class EspControlEntityView(HomeAssistantView):
    """Serve safe, filtered entity metadata to one paired display."""

    url = "/api/espcontrol/{device_id}/entities"
    name = "api:espcontrol:entities"
    requires_auth = False
    # Use Home Assistant's built-in CORS preflight handling. Defining an
    # explicit OPTIONS method conflicts with the handler registered by HA.
    cors_allowed = True

    def __init__(self, hass: HomeAssistant, pairing: PairingStore) -> None:
        self._hass = hass
        self._pairing = pairing

    def _allowed_origin(self, device_id: str, origin: str | None) -> str | None:
        if not origin:
            return None
        try:
            parsed = urlsplit(origin)
            port = parsed.port or 80
        except ValueError:
            return None
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            return None
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            if (
                entry.data.get("device_id") == device_id
                and entry.state is ConfigEntryState.LOADED
                and webserver_url(
                    entry.options.get(CONF_HOST, entry.data[CONF_HOST]),
                    entry.options.get(CONF_WEB_PORT, entry.data.get(CONF_WEB_PORT, 80)),
                )
                == webserver_url(parsed.hostname, port)
            ):
                return origin
        return None

    async def get(self, request: web.Request, device_id: str) -> web.Response:
        """Return one catalogue page after validating the temporary grant."""

        authorization = request.headers.get(PAIRING_TOKEN_HEADER, "")
        token = authorization.removeprefix("Bearer ").strip()
        if not token:
            # Keep already-flashed POC firmware usable while it is updated to
            # the standard Authorization header used for CORS requests.
            token = request.headers.get("X-EspControl-Pairing-Token", "")
        if not self._pairing.validate(device_id, token):
            return web.json_response(
                {"error": "invalid_pairing"}, status=HTTPStatus.UNAUTHORIZED
            )
        origin = self._allowed_origin(device_id, request.headers.get("Origin"))
        if request.headers.get("Origin") and origin is None:
            return web.json_response(
                {"error": "invalid_origin"}, status=HTTPStatus.FORBIDDEN
            )
        if not any(
            entry.data.get(CONF_DEVICE_ID) == device_id
            and entry.state is ConfigEntryState.LOADED
            for entry in self._hass.config_entries.async_entries(DOMAIN)
        ):
            return web.json_response(
                {"error": "unknown_device"}, status=HTTPStatus.NOT_FOUND
            )
        try:
            limit = int(request.query.get("limit", DEFAULT_CATALOG_LIMIT))
            cursor = int(request.query.get("cursor", "0"))
        except ValueError:
            return web.json_response(
                {"error": "invalid_pagination"}, status=HTTPStatus.BAD_REQUEST
            )
        entities, next_cursor = build_entity_catalog(
            self._hass,
            query=request.query.get("q", "").strip(),
            field=request.query.get("field", "entity"),
            area=request.query.get("area") or None,
            device_id=request.query.get("device_id") or None,
            capabilities=tuple(
                value.strip()
                for value in request.query.get("capabilities", "").split(",")
                if value.strip()
            ),
            include_hidden=request.query.get("include_hidden") == "1",
            include_disabled=request.query.get("include_disabled") == "1",
            limit=limit,
            cursor=cursor,
        )
        response = self.json(
            {
                TRANSPORTS["legacy_http"]["version_key"]: CATALOG_PROTOCOL_VERSION,
                "device_id": device_id,
                "entities": entities,
                "next_cursor": next_cursor,
            }
        )
        # HA's aiohttp_cors handler owns response headers and preflight. Setting
        # Access-Control-Allow-Origin here makes that handler assert and drops
        # the connection. The request origin was already checked above.
        return response


@callback
def register_views(hass: HomeAssistant, pairing: PairingStore) -> None:
    """Register views once during component setup."""

    hass.http.register_view(EspControlPairingView(hass, pairing))
    hass.http.register_view(EspControlEntityView(hass, pairing))
