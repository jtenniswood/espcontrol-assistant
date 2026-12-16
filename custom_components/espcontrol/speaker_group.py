"""Discover grouping-capable players and publish the panel discovery sensor."""

from __future__ import annotations

from collections.abc import Callable
import json

from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.components.media_player.const import ATTR_MEDIA_VOLUME_LEVEL, MediaPlayerEntityFeature
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

SPEAKER_GROUP = "speaker_group"
CONF_MUSIC_SYSTEM = "music_system"
CONF_PLAYERS = "players"
OFFLINE_STATES = {STATE_UNKNOWN, STATE_UNAVAILABLE}


@callback
def async_discover_music_systems(
    hass: HomeAssistant, retained_players: list[str]
) -> dict[str, tuple[str, dict[str, str]]]:
    """Find enabled grouping players, keeping each integration instance separate."""
    systems: dict[str, tuple[str, dict[str, str]]] = {}
    for player in er.async_get(hass).entities.values():
        if player.domain != MEDIA_PLAYER_DOMAIN or player.disabled:
            continue
        state = hass.states.get(player.entity_id)
        if state is None or state.state in OFFLINE_STATES:
            if player.id not in retained_players and not (
                state and _supports_grouping(state)
            ):
                continue
        elif not _supports_grouping(state):
            continue

        entry = (
            hass.config_entries.async_get_entry(player.config_entry_id)
            if player.config_entry_id
            else None
        )
        if entry and entry.disabled_by:
            continue
        label = entry.title if entry else player.platform.replace("_", " ").title()
        key = entry.entry_id if entry else player.platform
        if key not in systems:
            systems[key] = (label, {})
        systems[key][1][player.id] = (
            f"{_player_name(player, state)} ({player.entity_id})"
        )
    return {key: item for key, item in systems.items() if len(item[1]) >= 2}


def _supports_grouping(state: State) -> bool:
    features = state.attributes.get(ATTR_SUPPORTED_FEATURES)
    return isinstance(features, int) and bool(features & MediaPlayerEntityFeature.GROUPING)


def _player_name(player: er.RegistryEntry, state: State | None) -> str:
    return (
        player.name
        or (state.name if state and "friendly_name" in state.attributes else None)
        or player.original_name
        or player.entity_id
    )


class SpeakerDiscoverySensor(SensorEntity):
    """Publish the same v2 discovery attribute as the legacy YAML template."""

    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"data"})

    def __init__(self, subentry: ConfigSubentry) -> None:
        self._attr_name = subentry.title
        self._attr_unique_id = f"speaker_group_{subentry.subentry_id}"
        self._player_ids: list[str] = subentry.data[CONF_PLAYERS]
        self._watched_ids: set[str] = set()
        self._unsubscribe: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._async_unsubscribe_players)
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_player_registry_updated
            )
        )
        self._async_watch_players()
        self._async_refresh()

    @callback
    def _async_players(self) -> list[er.RegistryEntry]:
        entries = er.async_get(self.hass).entities
        return [
            player for player_id in self._player_ids
            if (player := entries.get_entry(player_id)) is not None
        ]

    @callback
    def _async_player_registry_updated(self, event: Event) -> None:
        if (
            event.data.get("entity_id") in self._watched_ids
            or event.data.get("old_entity_id") in self._watched_ids
        ):
            self._async_watch_players()
            self._async_player_updated()

    @callback
    def _async_unsubscribe_players(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    @callback
    def _async_watch_players(self) -> None:
        watched_ids = {player.entity_id for player in self._async_players()}
        if watched_ids == self._watched_ids:
            return
        self._async_unsubscribe_players()
        self._watched_ids = watched_ids
        if watched_ids:
            self._unsubscribe = async_track_state_change_event(
                self.hass, watched_ids, self._async_player_updated
            )

    @callback
    def _async_player_updated(self, _event: Event | None = None) -> None:
        if self._async_refresh():
            self.async_write_ha_state()

    @callback
    def _async_refresh(self) -> bool:
        rows = []
        for player in self._async_players():
            if player.disabled:
                continue
            state = self.hass.states.get(player.entity_id)
            available = state is not None and state.state not in OFFLINE_STATES
            volume = state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL) if available else None
            if type(volume) not in (int, float) or not 0 <= volume <= 1:
                volume = None
            rows.append([player.entity_id, _player_name(player, state), volume, available])

        attributes = {"data": "v2|" + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))}
        if attributes == self.extra_state_attributes:
            return False
        self._attr_extra_state_attributes = attributes
        self._attr_native_value = len(rows)
        return True
