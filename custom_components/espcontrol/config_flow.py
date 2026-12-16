"""Discover displays and maintain their network addresses."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import (
    CONF_BACKUP_PASSWORD,
    CONF_BACKUP_USERNAME,
    CONF_DAILY_BACKUPS,
    CONF_DEVICE_ID,
    CONF_MAC,
    CONF_MODEL,
    CONF_PROTOCOL,
    CONF_WEB_PORT,
    DEFAULT_PORT,
    DOMAIN,
    PROTOCOL_VERSION,
)
from .device import normalize_device_id, parse_mac
from .migrations import CONFIG_MINOR_VERSION, CONFIG_VERSION
from .speaker_group import (
    CONF_MUSIC_SYSTEM,
    CONF_PLAYERS,
    SPEAKER_GROUP,
    async_discover_music_systems,
)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


class EspControlConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle user and Zeroconf setup."""

    VERSION = CONFIG_VERSION
    MINOR_VERSION = CONFIG_MINOR_VERSION

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @callback
    def _entry_for_identity(self, device_id: str) -> config_entries.ConfigEntry | None:
        """Include disabled legacy entries whose migration has not run yet."""
        return next(
            (
                entry
                for entry in self._async_current_entries()
                if normalize_device_id(entry.unique_id or entry.data[CONF_DEVICE_ID])
                == device_id
            ),
            None,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return EspControlOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        return {SPEAKER_GROUP: SpeakerGroupFlow}

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> FlowResult:
        properties = {
            _text(key): _text(value) for key, value in discovery_info.properties.items()
        }
        if properties.get(CONF_PROTOCOL, "") != str(PROTOCOL_VERSION):
            return self.async_abort(reason="unsupported_protocol")
        mac = properties.get(CONF_MAC)
        if mac:
            mac = parse_mac(mac)
            if mac is None:
                return self.async_abort(reason="invalid_device")
        device_id = mac or properties.get(CONF_DEVICE_ID)
        if not device_id:
            return self.async_abort(reason="missing_device_id")
        device_id = normalize_device_id(device_id)
        if not device_id:
            return self.async_abort(reason="missing_device_id")
        try:
            web_port = cv.port(properties.get(CONF_WEB_PORT, "80"))
        except (ValueError, vol.Invalid):
            return self.async_abort(reason="invalid_device")
        await self.async_set_unique_id(device_id)
        if existing := self._entry_for_identity(device_id):
            self.hass.config_entries.async_update_entry(
                existing,
                data={
                    **existing.data,
                    CONF_HOST: discovery_info.host,
                    CONF_WEB_PORT: web_port,
                },
            )
            return self.async_abort(reason="already_configured")
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: discovery_info.host, CONF_WEB_PORT: web_port}
        )
        self._data = {
            CONF_DEVICE_ID: device_id,
            CONF_HOST: discovery_info.host,
            CONF_PORT: discovery_info.port or DEFAULT_PORT,
            CONF_WEB_PORT: web_port,
            CONF_MODEL: properties.get(CONF_MODEL),
            CONF_PROTOCOL: PROTOCOL_VERSION,
            CONF_MAC: mac,
        }
        self.context["title_placeholders"] = {
            "name": properties.get(
                "name", discovery_info.hostname.removesuffix(".local.")
            )
        }
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=self.context["title_placeholders"]["name"], data=self._data
            )
        return self.async_show_form(step_id="confirm")

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            user_input = {
                **user_input,
                CONF_DEVICE_ID: normalize_device_id(user_input[CONF_DEVICE_ID]),
            }
            await self.async_set_unique_id(user_input[CONF_DEVICE_ID])
            if self._entry_for_identity(user_input[CONF_DEVICE_ID]):
                return self.async_abort(reason="already_configured")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=user_input[CONF_DEVICE_ID],
                data={**user_input, CONF_PROTOCOL: PROTOCOL_VERSION, CONF_WEB_PORT: 80},
            )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE_ID): vol.All(
                        str, vol.Strip, vol.Length(min=1)
                    ),
                    vol.Required(CONF_HOST): vol.All(str, vol.Strip, vol.Length(min=1)),
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
                }
            ),
        )


class EspControlOptionsFlow(config_entries.OptionsFlow):
    """Allow a user to change the display address after DHCP changes."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        options = self.config_entry.options
        errors = {}
        if user_input is not None:
            updated = dict(user_input)
            username = updated.get(CONF_BACKUP_USERNAME, "")
            if not username:
                updated.pop(CONF_BACKUP_PASSWORD, None)
            elif not updated.get(CONF_BACKUP_PASSWORD):
                if username == options.get(CONF_BACKUP_USERNAME) and options.get(CONF_BACKUP_PASSWORD):
                    updated[CONF_BACKUP_PASSWORD] = options[CONF_BACKUP_PASSWORD]
                else:
                    errors[CONF_BACKUP_PASSWORD] = "missing_password"
            if not errors:
                # Saving backup settings must not pin a discovered DHCP address.
                for key, default in ((CONF_HOST, None), (CONF_PORT, DEFAULT_PORT), (CONF_WEB_PORT, 80)):
                    if key not in options and updated.get(key) == self.config_entry.data.get(key, default):
                        updated.pop(key, None)
                return self.async_create_entry(title="", data=updated)
        suggested = {**self.config_entry.data, **options, **(user_input or {})}
        suggested.pop(CONF_BACKUP_PASSWORD, None)
        return self.async_show_form(
            step_id="init",
            errors=errors,
            description_placeholders={"folder": f"espcontrol_backups/{self.config_entry.entry_id}"},
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_HOST): vol.All(str, vol.Strip, vol.Length(min=1)),
                        vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
                        vol.Optional(CONF_WEB_PORT, default=80): cv.port,
                        vol.Optional(CONF_DAILY_BACKUPS, default=False): bool,
                        vol.Optional(CONF_BACKUP_USERNAME): str,
                        vol.Optional(CONF_BACKUP_PASSWORD): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                    }
                ),
                suggested,
            ),
        )


class SpeakerGroupFlow(config_entries.ConfigSubentryFlow):
    """Configure a discovery sensor from an existing Home Assistant music system."""

    _system: str

    def _current_data(self) -> Mapping[str, Any]:
        if self.source == config_entries.SOURCE_RECONFIGURE:
            return self._get_reconfigure_subentry().data
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        current = self._current_data()
        systems = async_discover_music_systems(self.hass, current.get(CONF_PLAYERS, []))
        if not systems:
            return self.async_abort(reason="no_music_systems")
        if user_input and user_input[CONF_MUSIC_SYSTEM] in systems:
            self._system = user_input[CONF_MUSIC_SYSTEM]
            return await self.async_step_speakers()
        options = [
            SelectOptionDict(value=key, label=label)
            for key, (label, _) in sorted(systems.items(), key=lambda item: item[1][0].casefold())
        ]
        suggested = current.get(CONF_MUSIC_SYSTEM)
        if suggested not in systems:
            suggested = next(iter(systems)) if len(systems) == 1 else None
        return self.async_show_form(
            step_id=self.source,
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({
                    vol.Required(CONF_MUSIC_SYSTEM): SelectSelector(
                        SelectSelectorConfig(options=options)
                    ),
                }),
                {CONF_MUSIC_SYSTEM: suggested} if suggested else {},
            ),
            errors={CONF_MUSIC_SYSTEM: "system_changed"} if user_input else {},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        return await self.async_step_user(user_input)

    async def async_step_speakers(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.SubentryFlowResult:
        current = self._current_data()
        systems = async_discover_music_systems(self.hass, current.get(CONF_PLAYERS, []))
        if self._system not in systems:
            return await self.async_step_user({CONF_MUSIC_SYSTEM: self._system})

        system_name, players = systems[self._system]
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input[CONF_PLAYERS]))
            if set(selected) - players.keys():
                errors[CONF_PLAYERS] = "players_changed"
            elif len(selected) < 2:
                errors[CONF_PLAYERS] = "too_few_players"
            else:
                data = {CONF_MUSIC_SYSTEM: self._system, CONF_PLAYERS: selected}
                if self.source == config_entries.SOURCE_RECONFIGURE:
                    return self.async_update_and_abort(
                        self._get_entry(), self._get_reconfigure_subentry(),
                        title=user_input[CONF_NAME], data=data,
                    )
                return self.async_create_entry(title=user_input[CONF_NAME], data=data)

        ordered = sorted(players, key=lambda player_id: players[player_id].casefold())
        suggested = {
            CONF_NAME: self._get_reconfigure_subentry().title
            if self.source == config_entries.SOURCE_RECONFIGURE else "Speaker Group",
            CONF_PLAYERS: (
                [player_id for player_id in current[CONF_PLAYERS] if player_id in players]
                if current.get(CONF_MUSIC_SYSTEM) == self._system else ordered
            ),
            **(user_input or {}),
        }
        suggested[CONF_PLAYERS] = [
            player_id for player_id in suggested[CONF_PLAYERS] if player_id in players
        ]
        return self.async_show_form(
            step_id="speakers",
            description_placeholders={"system": system_name},
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({
                    vol.Required(CONF_NAME): vol.All(str, vol.Strip, vol.Length(min=1)),
                    vol.Required(CONF_PLAYERS): SelectSelector(
                        SelectSelectorConfig(
                            multiple=True,
                            options=[
                                SelectOptionDict(value=player_id, label=players[player_id])
                                for player_id in ordered
                            ],
                        )
                    ),
                }),
                suggested,
            ),
            errors=errors,
        )
