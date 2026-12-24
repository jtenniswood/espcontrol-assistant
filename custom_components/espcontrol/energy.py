"""Read-only mapping of HA Energy sources to bounded panel attributes."""

from __future__ import annotations

from datetime import timedelta
from math import isfinite

from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter, VolumeConverter


def number(value):
    """Exclude unavailable, infinite and non-numeric readings."""
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if isfinite(result) else None


def total(values):
    """Missing contributors invalidate the aggregate. Absent directions cost zero."""
    result = 0.0
    for value in values:
        if value is None:
            return None
        result += value
    return result


def frame(*values):
    """Version 1 CSV, well below the 255-byte attribute budget, including the week."""
    def encode(value):
        if isinstance(value, str):
            return value if len(value) == 3 and value.isascii() and value.isalpha() else ""
        if value is None or not isfinite(value) or abs(value) >= 1e8:
            return ""
        return f"{value:.3f}".rstrip("0").rstrip(".")

    return "1," + ",".join(map(encode, values))


def sources_by_type(preferences, cost_sensors):
    """Use configured connections, never appliance totals or entity-name guesses."""
    groups = {key: [] for key in ("home", "grid", "solar", "battery", "water", "gas")}
    for source in (preferences or {}).get("energy_sources", ()):
        kind = source.get("type")
        if kind not in groups:
            continue
        item = dict(source)
        if kind == "grid":
            for flow, price in (("from", "stat_cost"), ("to", "stat_compensation")):
                if not item.get(price):
                    item[price] = cost_sensors.get(item.get("stat_energy_" + flow))
        groups[kind].append(item)
    return groups


def rate_terms(source):
    """Prefer the signed net meter computed by Energy when configured."""
    if source.get("stat_rate"):
        return [(source["stat_rate"], 1)]
    config = source.get("power_config") or {}
    return [(config[key], sign) for key, sign in (
        ("stat_rate", 1), ("stat_rate_inverted", -1), ("stat_rate_from", 1),
        ("stat_rate_to", -1), ("stat_rate_from_grid", -1), ("stat_rate_from_solar", -1),
        ("stat_rate_to_home", 1), ("stat_rate_to_grid", 1),
    ) if config.get(key)]


def live_entities(groups):
    ids = set()
    for kind in ("home", "solar", "battery", "grid"):
        for source in groups[kind]:
            ids.update(key for key, _ in rate_terms(source))
            ids.update(source.get(key) for key in ("stat_soc", "entity_capacity"))
    return {key for key in ids if key and key.startswith("sensor.")}


def live_frame(groups, get_state):
    """Watts. Positive grid is import. Positive battery is discharge."""
    def read(key, converter=None, unit="%"):
        state = get_state(key) if key else None
        if not state or (value := number(state.state)) is None:
            return None
        src = state.attributes.get("unit_of_measurement")
        if converter and src in converter.VALID_UNITS:
            return converter.convert(value, src, unit)
        return value if src == unit else None

    def rate(source):
        terms = rate_terms(source)
        if not terms:
            return None
        return total(None if (v := read(key, PowerConverter, "W")) is None else sign*v
                     for key, sign in terms)

    def level():
        weighted = capacity = 0
        for source in groups["battery"]:
            soc = read(source.get("stat_soc"))
            if soc is None or not 0 <= soc <= 100:
                return None
            if len(groups["battery"]) == 1:
                return soc
            weight = (read(source["entity_capacity"], EnergyConverter, "kWh")
                      if source.get("entity_capacity") else number(source.get("capacity")))
            if not weight or weight <= 0:
                return None
            weighted += weight * soc
            capacity += weight
        return weighted / capacity if capacity else None

    solar, home, grid, battery = (
        total(rate(source) for source in groups[kind])
        for kind in ("solar", "home", "grid", "battery")
    )
    mask = 2 | int(bool(groups["solar"])) | (bool(groups["grid"]) << 2) | (bool(groups["battery"]) << 3)
    if not groups["home"]:
        home = total((solar, grid, battery)) if mask != 2 else None
    return frame(solar if groups["solar"] else None, home, grid if groups["grid"] else None,
                 battery if groups["battery"] else None, level(), mask)


def statistic_ids(groups):
    return {value for sources in groups.values() for source in sources
            for key, value in source.items() if value and (
                key.startswith("stat_energy_") or key in ("stat_cost", "stat_compensation")
            )}


def prepare_statistics(groups, rows, units, today, carbon_id, currency):
    """Bucket by local date including DST. Sum changes, never counter states."""
    days = [{} for _ in range(7)]
    hourly = {}
    for key, periods in rows.items():
        if key == carbon_id:
            continue
        for row in periods:
            stamp = row["start"]
            day = 6 - (today - dt_util.as_local(dt_util.utc_from_timestamp(stamp)).date()).days
            value = number(row.get("change"))
            if not 0 <= day <= 6 or value is None:
                continue
            days[day][key] = days[day].get(key, 0) + value
            if day == 6:
                hourly.setdefault(stamp, {})[key] = value

    def amount(data, key, converter=EnergyConverter, unit="kWh"):
        if not key or key not in data:
            return None
        src = units.get(key)
        if converter is None:
            return data[key] if src == currency else None
        if src not in converter.VALID_UNITS:
            return None
        return converter.convert(data[key], src, unit)

    def electricity(data):
        def flow(kind, direction):
            if kind == "grid" and any(not (item.get("stat_energy_from") or item.get("stat_energy_to"))
                                      for item in groups[kind]):
                return None
            return total(amount(data, item["stat_energy_" + direction]) for item in groups[kind]
                         if item.get("stat_energy_" + direction))

        def storage(item, direction):
            if item.get("stat_energy_" + direction):
                return amount(data, item["stat_energy_" + direction])
            # Detailed directions use the battery's own perspective.
            keys = ("from_grid", "from_solar") if direction == "to" else ("to_grid", "to_home")
            return total(amount(data, item["stat_energy_" + key]) for key in keys
                         if item.get("stat_energy_" + key))

        solar = flow("solar", "from")
        bought, sold = flow("grid", "from"), flow("grid", "to")
        charged, used = (total(storage(item, direction) for item in groups["battery"])
                         for direction in ("to", "from"))
        home = flow("home", "to")
        if not groups["home"]:
            home = None
            if (groups["solar"] or groups["grid"] or groups["battery"]) and None not in (
                solar, bought, sold, charged, used
            ):
                home = solar + bought + used - sold - charged
        return (home if home is not None and home >= 0 else None, solar if groups["solar"] else None,
                bought if groups["grid"] else None, sold if groups["grid"] else None,
                charged if groups["battery"] else None, used if groups["battery"] else None)

    def utility(kind, unit):
        if not groups[kind]:
            return None
        return total(amount(days[6], item.get("stat_energy_from"), VolumeConverter, unit)
                     for item in groups[kind])

    def money(data, export):
        def price(item):
            key = item.get("stat_energy_to" if export else "stat_energy_from")
            if not key:
                return 0 if item.get("stat_energy_from") or item.get("stat_energy_to") else None
            cost = item.get("stat_compensation" if export else "stat_cost")
            if cost and (value := amount(data, cost, None)) is not None:
                return value
            fixed = number(item.get("number_energy_price_export" if export else "number_energy_price"))
            energy = amount(data, key)
            return energy * fixed if fixed is not None and energy is not None else None
        return total(map(price, groups["grid"])) if groups["grid"] else None

    week = [electricity(data) for data in days]
    home, solar, bought, sold, charged, used = week[-1]
    self_sufficient = None
    if home and bought is not None and any(item.get("stat_energy_from") for item in groups["grid"]):
        self_sufficient = max(0, min(100, 100 * (1 - bought / home)))
    # Low-carbon grid imports, weighted by the matching hourly Electricity Maps
    # fossil percentage. Missing carbon coverage is not clean energy.
    low = None
    if carbon_id and bought is not None:
        fossil = {r["start"]: number(r.get("mean")) for r in rows.get(carbon_id, ())}
        imports = {item["stat_energy_from"] for item in groups["grid"] if item.get("stat_energy_from")}
        contributions = []
        for stamp, data in hourly.items():
            energy = total(amount(data, key) for key in imports.intersection(data))
            if energy:
                pct = fossil.get(stamp)
                contributions.append(energy * (1 - pct / 100) if pct is not None and 0 <= pct <= 100 else None)
        if imports:
            low = total(contributions)
    buy, credit = money(days[6], False), money(days[6], True)
    prev_buy, prev_credit = money(days[5], False), money(days[5], True)
    yesterday = prev_buy - prev_credit if None not in (prev_buy, prev_credit) else None
    savings = None
    if len(groups["grid"]) == 1 and solar is not None and sold is not None:
        fixed = number(groups["grid"][0].get("number_energy_price"))
        if fixed is not None and (charged is not None or not groups["battery"]):
            # Conservative estimate. Stored generation has not yet displaced a purchase.
            savings = max(0, solar - sold - (charged or 0)) * fixed
    return {
        "energy_today": frame(*week[-1], self_sufficient, low, utility("water", "L"), utility("gas", "m³")),
        "energy_week": frame(*(value for pair in week for value in pair[:2])),
        "energy_cost": frame(currency, buy, credit, savings, yesterday),
    }


def recorder_report(hass, groups, today, carbon_id, currency):
    """One batch for every panel. Read native units for external statistics too."""
    from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period

    ids = statistic_ids(groups)
    if carbon_id:
        ids.add(carbon_id)
    if not ids:
        return {}
    metadata = get_metadata(hass, statistic_ids=ids)
    units = {key: item[1]["unit_of_measurement"] for key, item in metadata.items()}
    start = dt_util.as_utc(dt_util.start_of_local_day(today - timedelta(days=6)))
    requested = {"energy": "kWh", "volume": "L"}
    for key, (_, meta) in metadata.items():
        # Recorder falls back to the source unit for legacy metadata with no
        # unit_class. Account for that conversion once, including Wh and m³.
        for converter in (EnergyConverter, VolumeConverter):
            if meta["unit_of_measurement"] in converter.VALID_UNITS:
                units[key] = requested[converter.UNIT_CLASS]
                break
    rows = statistics_during_period(hass, start, None, ids, "hour", requested, {"change", "mean"})
    return prepare_statistics(groups, rows, units, today, carbon_id, currency)
