"""Exercise the Home Assistant speaker group subentry and panel payload."""

import json

from homeassistant.components.media_player.const import MediaPlayerEntityFeature
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from test_lifecycle import panel_entry
from tests.ha_helpers import MockConfigEntry

from custom_components.espcontrol.catalog import build_entity_catalog
from custom_components.espcontrol.speaker_group import SPEAKER_GROUP


def add_player(hass, system, name, *, grouping=True):
    player = er.async_get(hass).async_get_or_create(
        "media_player",
        system.domain,
        name,
        config_entry=system,
        original_name=name,
    )
    set_player_state(hass, player.entity_id, name, grouping=grouping)
    return player


def set_player_state(hass, entity_id, name, *, state="idle", grouping=True, volume=0.4):
    hass.states.async_set(
        entity_id,
        state,
        {
            "friendly_name": name,
            "supported_features": int(MediaPlayerEntityFeature.GROUPING) if grouping else 0,
            "volume_level": volume,
        },
    )


def music_system(hass, domain, title):
    system = MockConfigEntry(domain=domain, title=title)
    system.add_to_hass(hass)
    return system


def discovery_rows(hass, sensor_id):
    state = hass.states.get(sensor_id)
    raw = state.attributes["data"]
    assert raw.startswith("v2|")
    rows = json.loads(raw[3:])
    assert int(state.state) == len(rows)
    return rows


async def test_discovery_requires_two_players_from_one_system(hass):
    panel = panel_entry(hass)
    sonos = music_system(hass, "sonos", "Sonos")
    assistant = music_system(hass, "music_assistant", "Music Assistant")
    add_player(hass, sonos, "Kitchen")
    add_player(hass, sonos, "Bedroom", grouping=False)
    add_player(hass, assistant, "Office")
    result = await hass.config_entries.subentries.async_init(
        (panel.entry_id, SPEAKER_GROUP), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_music_systems"


async def test_speaker_group_setup_updates_reconfigure_and_removal(hass):
    panel = panel_entry(hass)
    sonos = music_system(hass, "sonos", "Sonos")
    assistant = music_system(hass, "music_assistant", "Music Assistant")
    other_assistant = music_system(hass, "music_assistant", "Other Music Assistant")
    kitchen = add_player(hass, sonos, "Kitchen, East")
    bedroom = add_player(hass, sonos, "Bedroom")
    office = add_player(hass, sonos, "Office")
    add_player(hass, sonos, "Soundbar", grouping=False)
    add_player(hass, assistant, "Bedroom MA")
    add_player(hass, assistant, "Kitchen MA")
    add_player(hass, other_assistant, "Office MA")

    assert await hass.config_entries.async_setup(panel.entry_id)
    flows = hass.config_entries.subentries
    handler = (panel.entry_id, SPEAKER_GROUP)
    result = await flows.async_init(handler, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    selectors = list(result["data_schema"].schema.values())
    assert {option["value"] for option in selectors[0].config["options"]} == {
        sonos.entry_id, assistant.entry_id,
    }

    flow_id = result["flow_id"]
    result = await flows.async_configure(flow_id, {"music_system": sonos.entry_id})
    assert result["step_id"] == "speakers"
    selectors = list(result["data_schema"].schema.values())
    assert {option["value"] for option in selectors[1].config["options"]} == {
        kitchen.id, bedroom.id, office.id,
    }
    result = await flows.async_configure(
        flow_id, {"name": "Speaker Group", "players": [kitchen.id]}
    )
    assert result["errors"] == {"players": "too_few_players"}
    result = await flows.async_configure(
        flow_id, {"name": "Speaker Group", "players": [kitchen.id, bedroom.id]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    subentry_id = next(iter(panel.subentries))
    sensor_id = "sensor.speaker_group"
    registry = er.async_get(hass)
    assert registry.async_get(sensor_id).config_subentry_id == subentry_id
    assert discovery_rows(hass, sensor_id) == [
        [kitchen.entity_id, "Kitchen, East", 0.4, True],
        [bedroom.entity_id, "Bedroom", 0.4, True],
    ]

    set_player_state(hass, bedroom.entity_id, "Bedroom", state="unavailable", grouping=False)
    set_player_state(hass, kitchen.entity_id, "Kitchen, East", volume=0.65)
    await hass.async_block_till_done()
    assert discovery_rows(hass, sensor_id) == [
        [kitchen.entity_id, "Kitchen, East", 0.65, True],
        [bedroom.entity_id, "Bedroom", None, False],
    ]

    renamed = "media_player.kitchen_east_new"
    registry.async_update_entity(kitchen.entity_id, new_entity_id=renamed)
    hass.states.async_remove(kitchen.entity_id)
    set_player_state(hass, renamed, "Kitchen, East", volume=0)
    await hass.async_block_till_done()
    assert discovery_rows(hass, sensor_id)[0] == [renamed, "Kitchen, East", 0, True]

    result = await flows.async_init(
        handler, context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id}
    )
    await flows.async_configure(result["flow_id"], {"music_system": sonos.entry_id})
    result = await flows.async_configure(
        result["flow_id"], {"name": "Speaker Group", "players": [kitchen.id, office.id]}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert [row[0] for row in discovery_rows(hass, sensor_id)] == [renamed, office.entity_id]

    renamed_sensor_id = "sensor.downstairs_sonos"
    registry.async_update_entity(sensor_id, new_entity_id=renamed_sensor_id)
    hass.states.async_set("sensor.speaker_group_2", "2")
    hass.states.async_set(
        "sensor.room_temperature", "20", {"friendly_name": "sensor.speaker_group"}
    )
    await hass.async_block_till_done()
    records, _ = build_entity_catalog(hass, field="sensor", query="sensor.speaker_group")
    assert {record["entity_id"] for record in records} == {
        renamed_sensor_id, "sensor.speaker_group_2",
    }

    assert hass.config_entries.async_remove_subentry(panel, subentry_id)
    await hass.async_block_till_done()
    assert hass.states.get(renamed_sensor_id) is None
    assert registry.async_get(renamed_sensor_id) is None
