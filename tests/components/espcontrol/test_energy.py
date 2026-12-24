"""Panel Energy contract, missing data, measurement signs and lifetime."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from test_mirror import MAC
from test_mirror import panel as panel  # noqa: PLC0414

from custom_components.espcontrol.energy import (
    frame, live_frame, prepare_statistics, sources_by_type, statistic_ids,
)
from custom_components.espcontrol.energy_sensor import _SHARED


def groups(*items):
    return sources_by_type({"energy_sources": items}, {})


def test_live_meter_directions_and_missing_components(hass):
    sources = groups(
        {"type": "solar", "stat_rate": "sensor.pv"},
        {"type": "grid", "power_config": {"stat_rate_from": "sensor.buy", "stat_rate_to": "sensor.sell"}},
        {"type": "battery", "power_config": {"stat_rate_inverted": "sensor.bank"}, "stat_soc": "sensor.soc"},
    )
    for entity, unit, value in (
        ("pv", "kW", 3.28), ("buy", "W", 0), ("sell", "W", 1160),
        ("bank", "W", 500), ("soc", "%", 72),
    ):
        hass.states.async_set("sensor." + entity, str(value), {"unit_of_measurement": unit})
    assert live_frame(sources, hass.states.get) == "1,3280,1620,-1160,-500,72,15"
    hass.states.async_set("sensor.buy", "unavailable")
    assert live_frame(sources, hass.states.get) == "1,3280,,,-500,72,15"
    hass.states.async_set("sensor.pv", "3.28", {"unit_of_measurement": "kWh"})
    assert live_frame(sources, hass.states.get) == "1,,,,-500,72,15"
    banks = groups(
        {"type": "battery", "stat_soc": "sensor.soc", "capacity": 2},
        {"type": "battery", "stat_soc": "sensor.other", "capacity": 6},
    )
    hass.states.async_set("sensor.other", "40", {"unit_of_measurement": "%"})
    assert live_frame(banks, hass.states.get) == "1,,,,,48,10"


def test_hourly_statistics_use_changes_and_local_days():
    today = dt_util.now().date()
    midnight = dt_util.start_of_local_day(today)
    sources = groups(
        {"type": "solar", "stat_energy_from": "solar"},
        {"type": "grid", "stat_energy_from": "buy", "stat_energy_to": "sell",
         "number_energy_price": 0.3, "stat_compensation": "credit"},
        {"type": "battery", "stat_energy_from_solar": "charge", "stat_energy_to_home": "discharge"},
        {"type": "water", "stat_energy_from": "water"},
        {"type": "gas", "stat_energy_from": "gas"},
    )
    def row(change, hours=0):
        return {"start": (midnight + timedelta(hours=hours)).timestamp(), "change": change, "sum": 999999}

    rows = {
        "solar": [row(15000)], "buy": [row(3, -1), row(1), row(3, 1)],
        "sell": [row(1, -1), row(2)], "credit": [row(0.1, -1), row(0.2)],
        "charge": [row(2)], "discharge": [row(1)], "water": [row(0.277)], "gas": [row(1820)],
        "carbon": [dict(row(None), mean=20), dict(row(None, 1), mean=80)],
    }
    units = dict.fromkeys(statistic_ids(sources), "kWh")
    units.update(credit="GBP", water="m³", gas="L", solar="Wh")
    result = prepare_statistics(sources, rows, units, today, "carbon", "GBP")
    assert result["energy_today"] == "1,16,15,4,2,2,1,75,1.4,277,1.82"
    assert result["energy_week"] == "1," + "," * 12 + "16,15"
    assert result["energy_cost"] == "1,GBP,1.2,0.2,3.3,0.8"
    rows["carbon"].pop()
    units.update(gas="kWh", credit="USD")
    result = prepare_statistics(sources, rows, units, today, "carbon", "GBP")
    assert result["energy_today"].endswith(",75,,277,")
    assert result["energy_cost"] == "1,GBP,1.2,,3.3,"
    assert len(frame(*([-99999999.111]*14))) <= 255


async def test_dashboard_snapshot_and_unload(hass, panel):
    preferences = {"energy_sources": [
        {"type": "grid", "stat_rate": "sensor.net", "stat_energy_from": "sensor.total"}
    ]}
    hass.config.components.add("energy")
    hass.states.async_set("sensor.net", "451", {"unit_of_measurement": "W"})
    with patch("homeassistant.components.energy.async_get_manager",
               AsyncMock(return_value=SimpleNamespace(data=preferences))):
        assert await hass.config_entries.async_setup(panel.entry_id)
        await hass.async_block_till_done()
        async def lookup(mac):
            data = {"field": "energy_dashboard", "device_id": mac}
            return (await hass.services.async_call(
                "espcontrol", "search_entities", data, blocking=True, return_response=True
            ))["energy"]

        result = await lookup(MAC)
        assert result["energy_live"] == "1,,451,451,,,6"
        assert await lookup("00:00:00:00:00:01") is None
        assert "sensor.net" not in str(result)
        hass.states.async_set("sensor.net", "0.72", {"unit_of_measurement": "kW"})
        await hass.async_block_till_done()
        assert (await lookup(MAC))["energy_live"] == "1,,720,720,,,6"
        er.async_get(hass).async_update_entity(
            result["entity_id"], hidden_by=er.RegistryEntryHider.USER
        )
        assert await lookup(MAC) is None
        assert await hass.config_entries.async_unload(panel.entry_id)
        await hass.async_block_till_done()
        assert _SHARED not in hass.data


def test_power_only_grid_never_pretends_to_be_free():
    sources = groups({"type": "grid", "stat_rate": "sensor.power"})
    report = prepare_statistics(sources, {}, {}, dt_util.now().date(), None, "EUR")
    assert report["energy_today"] == "1," + "," * 9
    assert report["energy_cost"] == "1,EUR,,,,"


def test_recorder_converts_external_units_once(hass):
    from custom_components.espcontrol.energy import recorder_report

    today = dt_util.now().date()
    sources = groups({"type": "grid", "stat_energy_from": "sensor.meter", "number_energy_price": 0.3},
                     {"type": "water", "stat_energy_from": "external:water"})
    metadata = {
        "sensor.meter": (1, {"unit_of_measurement": "Wh"}),
        "external:water": (2, {"unit_of_measurement": "m³"}),
    }
    stamp = dt_util.start_of_local_day(today).timestamp()
    data = {"sensor.meter": [{"start": stamp, "change": 1.5}],
            "external:water": [{"start": stamp, "change": 137}]}
    with (
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", return_value=data) as query,
    ):
        result = recorder_report(hass, sources, today, None, "EUR")
    query.assert_called_once()
    assert query.call_args.args[5] == {"energy": "kWh", "volume": "L"}
    assert result["energy_today"] == "1,1.5,,1.5,0,,,0,,137,"
    assert result["energy_cost"] == "1,EUR,0.45,0,,"


async def test_panels_share_reads_and_live_listeners(hass):
    from custom_components.espcontrol.energy_sensor import EnergyFeed

    preferences = {"energy_sources": [{"type": "grid", "stat_rate": "sensor.net",
                                      "stat_energy_from": "sensor.total"}]}
    hass.config.components.update({"energy", "recorder"})
    hass.states.async_set("sensor.net", "340", {"unit_of_measurement": "W"})
    feed = EnergyFeed(hass)

    class Panel:
        def update_snapshot(self, attributes):
            self.data = attributes

    a, b = Panel(), Panel()
    feed.panels.update({a, b})
    now = dt_util.now()
    job = AsyncMock(return_value={"energy_today": "1,1,,1,0,,,0,,,"})
    with patch("homeassistant.components.energy.async_get_manager",
               AsyncMock(return_value=SimpleNamespace(data=preferences))), patch(
        "homeassistant.components.recorder.get_instance", return_value=SimpleNamespace(async_add_executor_job=job)
    ):
        await feed.refresh(now)
        await feed.refresh(now)
        assert a.data == b.data
        assert a.data["energy_live"] == "1,,340,340,,,6"
        job.assert_awaited_once()
        feed.remove(a)
        hass.states.async_set("sensor.net", "360", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        assert b.data["energy_live"] == "1,,360,360,,,6"
        assert a.data["energy_live"] == "1,,340,340,,,6"
        await feed.refresh(now + timedelta(days=1))
        assert job.await_count == 2
        feed.remove(b)
