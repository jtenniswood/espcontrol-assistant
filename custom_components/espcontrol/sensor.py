"""Mirror native ESPHome sensors on the EspControl device."""

from __future__ import annotations

from datetime import date, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfInformation,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_DEVICE_ID, DOMAIN
from .energy_sensor import EnergyDashboard
from .mirror import EspControlMirror, async_setup_mirrors
from .speaker_group import SPEAKER_GROUP, SpeakerDiscoverySensor

_MEMORY_BLOCK_NAMES = (
    " Memory: Heap Largest Block",
    " Memory: PSRAM Largest Block",
)


def _display_metadata(state: State | None) -> tuple[str | None, str | None]:
    """Only these source attributes affect HA's unit and precision choices."""
    if state is None:
        return None, None
    return (
        state.attributes.get(ATTR_DEVICE_CLASS),
        state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
    )


def _parse_timestamp(value: str) -> datetime | None:
    """HA requires timezone-aware values for timestamps and uptime."""
    try:
        parsed = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


class EspControlSensorMirror(EspControlMirror, SensorEntity):
    """A read-only native sensor copy, including text and timestamp sensors."""

    def _uses_kilobytes(self, source_unit: str | None) -> bool:
        """Recognize native memory sensors with or without a legacy device prefix."""
        return (
            source_unit == UnitOfInformation.BYTES
            and self._source is not None
            and (name := self._source.original_name) is not None
            and f" {name}".endswith(_MEMORY_BLOCK_NAMES)
        )

    @property
    def suggested_display_precision(self) -> int | None:
        """Show percentages and byte-based measurements as whole numbers."""
        if self.source_attribute(ATTR_UNIT_OF_MEASUREMENT) in {
            PERCENTAGE,
            UnitOfInformation.BYTES,
        }:
            return 0
        return None

    @callback
    def _source_updated(self, event: Event | None = None) -> None:
        # A source can publish its unit late or change it while disabled.
        # HA handles changes to the mirror's own registry options separately.
        if event is None or (
            _display_metadata(event.data["old_state"])
            != _display_metadata(event.data["new_state"])
        ):
            self.async_registry_entry_updated()
        super()._source_updated(event)

    @property
    def native_value(self) -> str | float | date | datetime | None:
        state = self._state()
        if state is None or state.state in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            return None
        device_class = self.device_class
        if device_class in (SensorDeviceClass.TIMESTAMP, SensorDeviceClass.UPTIME):
            return _parse_timestamp(state.state)
        if device_class == SensorDeviceClass.DATE:
            return dt_util.parse_date(state.state)
        if self._uses_kilobytes(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)):
            return float(state.state) / 1000
        # HA exposes the source's display value in its display unit. Leave
        # numeric conversion to SensorEntity so text sensors keep their text.
        return state.state

    @property
    def native_unit_of_measurement(self) -> str | None:
        unit = self.source_attribute(ATTR_UNIT_OF_MEASUREMENT)
        return UnitOfInformation.KILOBYTES if self._uses_kilobytes(unit) else unit

    @property
    def device_class(self) -> SensorDeviceClass | None:
        state = self._state()
        value = state.attributes.get(ATTR_DEVICE_CLASS) if state else None
        try:
            return SensorDeviceClass(value) if value else None
        except ValueError:
            return None

    @property
    def state_class(self) -> SensorStateClass | None:
        state = self._state()
        value = state.attributes.get("state_class") if state else None
        try:
            return SensorStateClass(value) if value else None
        except ValueError:
            return None

    @property
    def last_reset(self) -> datetime | None:
        state = self._state()
        value = state.attributes.get("last_reset") if state else None
        return _parse_timestamp(value) if isinstance(value, str) else None

    @property
    def options(self) -> list[str] | None:
        state = self._state()
        return state.attributes.get("options") if state else None


class PanelLastBackup(SensorEntity):
    """Timestamp of the last successful configuration snapshot on this HA host."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_panel_backup"

    def __init__(self, entry: ConfigEntry) -> None:
        self._backup = entry.runtime_data.backup
        self._attr_unique_id = f"{entry.data[CONF_DEVICE_ID]}_last_panel_backup"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.data[CONF_DEVICE_ID])}, name=entry.title)

    @property
    def native_value(self) -> datetime | None:
        return self._backup.last_backup

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, self._backup.signal, self.async_write_ha_state,
        ))
        try:
            await self._backup.async_refresh()
        except OSError:
            # The entity starts unknown if the backup directory cannot be read.
            pass


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_setup_mirrors(
        hass, entry, "sensor", EspControlSensorMirror, async_add_entities
    )
    async_add_entities([PanelLastBackup(entry), EnergyDashboard(entry)])
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type == SPEAKER_GROUP:
            async_add_entities(
                [SpeakerDiscoverySensor(subentry)], config_subentry_id=subentry_id
            )
