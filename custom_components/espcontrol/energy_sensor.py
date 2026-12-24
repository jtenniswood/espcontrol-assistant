"""Share one Energy snapshot and one set of listeners across all panels."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import MATCH_ALL
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
from homeassistant.util import dt as dt_util

from .const import CONF_DEVICE_ID, DOMAIN
from .device import mac_from_entry, parse_mac
from .energy import live_entities, live_frame, recorder_report, sources_by_type

_LOGGER = logging.getLogger(__name__)
_SHARED = f"{DOMAIN}_energy"


def _carbon_id(hass):
    """Never choose arbitrarily between multiple electricity regions."""
    candidates = [
        entry.entity_id for entry in er.async_get(hass).entities.values()
        if entry.platform == "co2signal" and entry.translation_key == "fossil_fuel_percentage"
        and not entry.disabled and not entry.hidden
    ]
    return candidates[0] if len(candidates) == 1 else None


class EnergyFeed:
    def __init__(self, hass):
        self.hass = hass
        self.panels = set()
        self.groups = sources_by_type(None, {})
        self.report = {}
        self.stop_rates = None
        self.lock = asyncio.Lock()
        self.stop_time = async_track_time_change(hass, self.refresh, minute=[0, 5, 15, 30, 45], second=0)
        self.last_query = None

    @callback
    def remove(self, panel):
        self.panels.discard(panel)
        if not self.panels:
            self.stop_time()
            if self.stop_rates:
                self.stop_rates()
            self.hass.data.pop(_SHARED, None)

    @callback
    def publish(self, event=None):
        attributes = {}
        if any(self.groups.values()):
            attributes = dict(self.report, energy_live=live_frame(self.groups, self.hass.states.get))
        for panel in self.panels:
            panel.update_snapshot(attributes)

    async def refresh(self, now=None):
        async with self.lock:
            if not self.panels:
                return
            now = now or dt_util.now()
            try:
                preferences = None
                if "energy" in self.hass.config.components:
                    from homeassistant.components.energy import async_get_manager

                    preferences = (await async_get_manager(self.hass)).data
                if not self.panels:
                    return
                groups = sources_by_type(preferences, self.hass.data.get("energy", {}).get("cost_sensors", {}))
                if groups != self.groups:
                    if self.stop_rates:
                        self.stop_rates()
                    self.groups = groups
                    self.report = {}
                    self.last_query = None
                    ids = live_entities(groups)
                    self.stop_rates = async_track_state_change_event(
                        self.hass, ids, self.publish
                    ) if ids else None
                if self.last_query and self.last_query[0] != now.date():
                    self.report = {}
                self.publish()
                if not any(groups.values()) or "recorder" not in self.hass.config.components:
                    return
                # Recorder closes hourly buckets shortly after the hour. Recheck
                # preferences more frequently without re-reading the same week.
                query = (now.date(), now.hour, now.minute >= 5, now.fold, _carbon_id(self.hass),
                         self.hass.config.currency)
                if query == self.last_query:
                    return
                from homeassistant.components.recorder import get_instance

                self.report = await get_instance(self.hass).async_add_executor_job(
                    recorder_report, self.hass, groups, now.date(), query[-2], query[-1]
                )
                self.last_query = query
                self.publish()
            except Exception:  # External Energy/Recorder setup must never block a panel.
                self.report = {}
                self.last_query = None
                _LOGGER.warning("Cannot read Energy dashboard statistics", exc_info=True)
                for panel in self.panels:
                    panel.update_snapshot({})


class EnergyDashboard(SensorEntity):
    """Versioned frames, excluded from recorder to avoid recording every watt."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "energy_dashboard"
    _attr_native_value = None
    _attr_icon = "mdi:home-lightning-bolt"
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, entry):
        key = entry.data[CONF_DEVICE_ID]
        self._attr_unique_id = f"{key}_energy_dashboard"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, key)}, name=entry.title)
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        feed = self.hass.data.get(_SHARED)
        if feed is None:
            feed = self.hass.data[_SHARED] = EnergyFeed(self.hass)
        feed.panels.add(self)
        self.async_on_remove(lambda: feed.remove(self))
        if len(feed.panels) == 1:
            self.hass.async_create_task(feed.refresh())
        else:
            feed.publish()

    @callback
    def update_snapshot(self, attributes):
        if attributes != self._attr_extra_state_attributes:
            self._attr_native_value = "ready" if attributes else None
            self._attr_extra_state_attributes = attributes
            self.async_write_ha_state()


@callback
def dashboard_snapshot(hass, device_id):
    """Only return the requested panel's public numeric summary, never raw preferences."""
    mac = parse_mac(device_id)
    if not mac:
        return None
    registry = er.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if mac != mac_from_entry(entry):
            continue
        key = entry.data[CONF_DEVICE_ID]
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{key}_energy_dashboard")
        if not entity_id or (item := registry.async_get(entity_id)) is None or item.hidden or item.disabled:
            return None
        if (state := hass.states.get(entity_id)) is None or state.state != "ready":
            return None
        return {"entity_id": entity_id, **{k: state.attributes.get(k, "") for k in (
            "energy_live", "energy_today", "energy_cost",
        )}}
    return None
