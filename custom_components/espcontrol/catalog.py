"""Entity catalogue and matching helpers used by the EspControl API."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from heapq import nsmallest
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .catalog_model import EntityRecord
from .const import (
    DEFAULT_CATALOG_LIMIT,
    DOMAIN,
    ENTITY_RULES,
    MAX_CATALOG_LIMIT,
)
from .mirror import mirror_unique_id
from .runtime import EspControlRuntime
from .speaker_group import SPEAKER_GROUP

SPEAKER_DISCOVERY_QUERY = f"sensor.{SPEAKER_GROUP}"


def _capabilities(attributes: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract capability names without exposing raw entity attributes."""

    result: set[str] = set()
    supported = attributes.get("supported_features")
    if supported is not None:
        result.add("supported_features")
        result.add(f"supported_features:{supported}")
    for key in (
        "brightness",
        "color_temp",
        "effect",
        "fan_modes",
        "preset_modes",
        "swing_modes",
        "hvac_modes",
        "target_temp_step",
        "min_temp",
        "max_temp",
        "current_position",
        "current_tilt_position",
        "media_title",
        "volume_level",
        "source_list",
        "options",
        "percentage",
    ):
        if key in attributes:
            result.add(key)
    return tuple(sorted(result))


def _candidates(
    hass: HomeAssistant,
    registry: er.EntityRegistry,
    domains: frozenset[str] | None,
    device_id: str | None,
) -> Iterable[tuple[str, er.RegistryEntry | None]]:
    """Include registry-only entities and unregistered states exactly once."""
    if device_id is not None:
        # HA can expand old composite IDs. Keep the catalog's exact device match.
        for entry in er.async_entries_for_device(
            registry, device_id, include_disabled_entities=True
        ):
            if entry.device_id == device_id and (not domains or entry.domain in domains):
                yield entry.entity_id, entry
        return

    for entry in registry.entities.values():
        if not domains or entry.domain in domains:
            yield entry.entity_id, entry
    for entity_id in hass.states.async_entity_ids(domains):
        if entity_id not in registry.entities:
            yield entity_id, None


def _entity_name(
    entity_id: str, entry: er.RegistryEntry | None, state: State | None
) -> str:
    if entry and (name := entry.name or entry.original_name):
        return str(name)
    return str(state.attributes.get("friendly_name") or entity_id) if state else entity_id


def _location(
    entity_id: str,
    entry: er.RegistryEntry | None,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
) -> tuple[str | None, str | None]:
    device = (
        device_registry.async_get(entry.device_id) if entry and entry.device_id else None
    )
    device_name = (device.name_by_user or device.name) if device else None
    # The picker uses the device name as its second line.
    if not device_name and (
        entity_id.startswith("group.") or (entry and entry.platform == "group")
    ):
        device_name = "Group"
    area_id = (entry.area_id if entry else None) or (device.area_id if device else None)
    area = area_registry.async_get_area(area_id) if area_id else None
    return device_name, area.name if area else None


def _verified_mirror_source(
    hass: HomeAssistant,
    entry: er.RegistryEntry | None,
    attributes: Mapping[str, Any],
    registry: er.EntityRegistry,
) -> str | None:
    """Check registry ownership and the companion's stable native-source binding."""
    if entry is None or entry.platform != DOMAIN or entry.config_entry_id is None:
        return None
    source_id = attributes.get("source_entity_id")
    if not isinstance(source_id, str) or (source := registry.async_get(source_id)) is None:
        return None
    config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
    runtime = getattr(config_entry, "runtime_data", None)
    if (
        config_entry is not None
        and config_entry.domain == DOMAIN
        and isinstance(runtime, EspControlRuntime)
        and runtime.sources.sources.get(source.id) == source
        and source.domain == entry.domain
        and mirror_unique_id(config_entry, source) == entry.unique_id
    ):
        return source.entity_id
    return None


def _record_for_entity(
    hass: HomeAssistant,
    entity_id: str,
    state: State | None,
    entry: er.RegistryEntry | None,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
) -> EntityRecord:
    """Materialize the allowed metadata only for the selected page."""
    attributes = state.attributes if state else {}
    device_name, area_name = _location(
        entity_id, entry, device_registry, area_registry
    )
    return EntityRecord(
        entity_id=entity_id,
        domain=entity_id.split(".", 1)[0],
        device_id=entry.device_id if entry else None,
        name=_entity_name(entity_id, entry, state),
        device_name=device_name,
        area_name=area_name,
        device_class=attributes.get("device_class"),
        icon=attributes.get("icon"),
        unit=attributes.get("unit_of_measurement"),
        available=state is not None and state.state not in {"unknown", "unavailable"},
        disabled=bool(entry and entry.disabled_by),
        hidden=bool(entry and entry.hidden_by),
        capabilities=_capabilities(attributes),
        mirror_source_entity_id=_verified_mirror_source(
            hass, entry, attributes, entity_registry
        ),
    )


def build_entity_catalog(
    hass: HomeAssistant,
    *,
    query: str = "",
    field: str = "entity",
    area: str | None = None,
    device_id: str | None = None,
    include_hidden: bool = False,
    include_disabled: bool = False,
    capabilities: Iterable[str] = (),
    limit: int = DEFAULT_CATALOG_LIMIT,
    cursor: int = 0,
) -> tuple[list[dict[str, Any]], int | None]:
    """Return a sorted, filtered page of entities and the next offset."""

    rule = ENTITY_RULES.get(field, ENTITY_RULES["entity"])
    limit = max(1, min(limit, MAX_CATALOG_LIMIT))
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    domains = None if rule.allow_any_domain else rule.domains
    required = rule.capabilities.union(capabilities)
    search = query.casefold()

    def matching_keys() -> Iterable[tuple[str, str]]:
        for entity_id, entry in _candidates(hass, entity_registry, domains, device_id):
            if entry and (
                (entry.hidden_by and not include_hidden)
                or (entry.disabled_by and not include_disabled)
            ):
                continue

            state = hass.states.get(entity_id)
            name = _entity_name(entity_id, entry, state)
            if search or area is not None:
                device_name, area_name = _location(
                    entity_id, entry, device_registry, area_registry
                )
                if area is not None and area_name != area:
                    continue
                if search == SPEAKER_DISCOVERY_QUERY:
                    # Include the legacy sensor IDs and integration helpers
                    # whose Home Assistant entity IDs have been customised.
                    if not (
                        entity_id.startswith(SPEAKER_DISCOVERY_QUERY)
                        or (
                            entry is not None
                            and entry.domain == "sensor"
                            and entry.platform == DOMAIN
                            and entry.unique_id.startswith(f"{SPEAKER_GROUP}_")
                        )
                    ):
                        continue
                elif search and search not in " ".join(
                    (entity_id, name, device_name or "", area_name or "")
                ).casefold():
                    continue
            if required and (
                state is None or not required.issubset(_capabilities(state.attributes))
            ):
                continue
            yield name.casefold(), entity_id

    # One extra result tells the picker whether another page exists. Keep the
    # original entity ID as a tie-breaker when several names fold identically.
    start = max(0, cursor)
    end = start + limit
    matches = nsmallest(end + 1, matching_keys())
    page = [
        _record_for_entity(
            hass,
            entity_id,
            hass.states.get(entity_id),
            entity_registry.async_get(entity_id),
            entity_registry,
            device_registry,
            area_registry,
        ).as_dict()
        for _, entity_id in matches[start:end]
    ]
    return page, end if len(matches) > end else None
