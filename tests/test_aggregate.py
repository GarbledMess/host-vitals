"""Aggregate sensors: window maths, the subentry flow, and the entities."""

from datetime import datetime, timedelta, timezone

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.host_vitals.aggregate import Window, decimals, parse
from custom_components.host_vitals.const import DOMAIN

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_parse_and_decimals() -> None:
    assert parse("230.4") == 230.4
    assert parse("unavailable") is None
    assert parse("on") is None
    assert parse("nan") is None
    assert decimals("230.40") == 2
    assert decimals("12") == 0


def test_window_time_weighted() -> None:
    w = Window(start=T0, value=10.0, since=T0)
    w.update(at(60), 20.0)  # 10 for 60 s
    w.update(at(240), 40.0)  # 20 for 180 s, then 40 for 60 s
    stats = w.close(at(300))
    assert stats["avg"] == pytest.approx((10 * 60 + 20 * 180 + 40 * 60) / 300)
    assert stats["min"] == 10.0  # the carried-in 10 was the reading for 60 s
    assert stats["max"] == 40.0
    nxt = w.next(at(300))
    assert nxt.close(at(600)) == {"avg": 40.0, "min": 40.0, "max": 40.0}


def test_window_unavailable_gap() -> None:
    w = Window(start=T0)
    w.update(at(0), 10.0)
    w.update(at(100), None)  # unavailable for 100 s: not counted
    w.update(at(200), 30.0)
    stats = w.close(at(300))
    assert stats["avg"] == pytest.approx(20.0)
    assert (stats["min"], stats["max"]) == (10.0, 30.0)


def test_window_nothing() -> None:
    w = Window(start=T0)
    w.update(at(10), None)
    assert w.close(at(300)) == {"avg": None, "min": None, "max": None}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _entry(subentries=()) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={"disks": [], "scan_interval": 60},
        subentries_data=list(subentries),
    )


async def test_subentry_flow(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(
        "sensor.plug_voltage",
        "230.4",
        {"unit_of_measurement": "V", "device_class": "voltage", "state_class": "measurement", "friendly_name": "Plug voltage"},
    )
    hass.states.async_set("sensor.plug_energy", "12.5", {"state_class": "total_increasing"})
    hass.states.async_set("sensor.mode", "eco")

    async def start():
        return await hass.config_entries.subentries.async_init(
            (entry.entry_id, "aggregate"), context={"source": "user"}
        )

    result = await start()
    assert result["type"] is FlowResultType.FORM
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"source": "sensor.plug_energy"}
    )
    assert r["errors"] == {"source": "source_counter"}
    hass.states.async_set("sensor.new_thing", "unavailable")
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"source": "sensor.new_thing"}
    )
    assert r["errors"] == {"source": "source_unknown"}
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"source": "sensor.plug_voltage"}
    )
    # A number: the numeric values screen.
    assert r["step_id"] == "numeric"
    flow_id = r["flow_id"]
    r = await hass.config_entries.subentries.async_configure(
        flow_id, {"stats": [], "window": "5", "exclude_source": False}
    )
    assert r["errors"] == {"stats": "no_stats"}
    r = await hass.config_entries.subentries.async_configure(
        flow_id, {"stats": ["max", "avg"], "window": "5", "exclude_source": False}
    )
    # A summary of the rows a day comes before saving.
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "summary"
    assert "at most **576 rows a day**" in r["description_placeholders"]["savings"]
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Plug voltage: average, max per 5 min"
    await hass.async_block_till_done()
    sub = next(iter(entry.subentries.values()))
    assert sub.data["stats"] == ["avg", "max"]
    assert sub.data["kind"] == "number"
    assert sub.data["unit"] == "V" and sub.data["precision"] == 1
    # Adding it reloads the entry, so the sensors exist right away.
    assert hass.states.get("sensor.plug_voltage_average") is not None
    assert hass.states.get("sensor.plug_voltage_max") is not None
    assert hass.states.get("sensor.plug_voltage_min") is None

    # A second aggregate of the same source is refused.
    result = await start()
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"source": "sensor.plug_voltage"}
    )
    assert r["errors"] == {"source": "already_aggregated"}

    # Reconfigure: add min, change the window.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"stats": ["min", "avg", "max"], "window": "15", "exclude_source": False}
    )
    assert r["step_id"] == "summary"
    savings = r["description_placeholders"]["savings"]
    assert "Now the aggregate writes at most **576 rows a day**" in savings
    assert "at most **288 rows a day**" in savings
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.subentries[sub.subentry_id].data["window"] == 15
    assert hass.states.get("sensor.plug_voltage_min") is not None
    assert hass.states.get("sensor.plug_voltage_average") is not None

    # Dropping a value removes its sensor.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    r = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"stats": ["avg"], "window": "15", "exclude_source": False}
    )
    await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.plug_voltage_min") is None
    assert er.async_get(hass).async_get("sensor.plug_voltage_min") is None
    assert hass.states.get("sensor.plug_voltage_average") is not None


async def test_aggregate_entities(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-12-01 10:00:30+00:00")
    hass.states.async_set(
        "sensor.plug_voltage", "230.0",
        {"unit_of_measurement": "V", "device_class": "voltage", "state_class": "measurement"},
    )
    entry = _entry(
        [
            ConfigSubentryData(
                subentry_type="aggregate",
                title="Plug voltage",
                unique_id="sensor.plug_voltage",
                data={
                    "source": "sensor.plug_voltage", "stats": ["avg", "min", "max"], "window": 1,
                    "name": "Plug voltage", "unit": "V", "device_class": "voltage", "precision": 1,
                },
            )
        ]
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    avg_id, min_id, max_id = (f"sensor.plug_voltage_{s}" for s in ("average", "min", "max"))
    assert hass.states.get(avg_id).state == "unknown"
    attrs = hass.states.get(avg_id).attributes
    assert attrs["unit_of_measurement"] == "V"
    assert attrs["device_class"] == "voltage"
    assert attrs["state_class"] == "measurement"

    writes = []
    hass.bus.async_listen("state_changed", lambda e: writes.append(e.data["entity_id"]))

    # Many source updates inside the window...
    for i, v in enumerate(("231.0", "229.0", "233.0", "230.0")):
        freezer.move_to(f"2026-12-01 10:00:{40 + i * 5}+00:00")
        hass.states.async_set("sensor.plug_voltage", v, {"unit_of_measurement": "V"})
    await hass.async_block_till_done()
    assert avg_id not in writes  # ...write nothing

    freezer.move_to("2026-12-01 10:01:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert writes.count(avg_id) == 1 and writes.count(min_id) == 1 and writes.count(max_id) == 1
    # 230 for 10 s, 231 for 5, 229 for 5, 233 for 5, 230 for 5 -> 6915 / 30
    assert float(hass.states.get(avg_id).state) == pytest.approx(230.5)
    assert hass.states.get(min_id).state == "229.0"
    assert hass.states.get(max_id).state == "233.0"

    # Source unavailable for a whole window: aggregates go unavailable.
    hass.states.async_set("sensor.plug_voltage", "unavailable")
    await hass.async_block_till_done()
    freezer.move_to("2026-12-01 10:02:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(avg_id).state == "unavailable"

    hass.states.async_set("sensor.plug_voltage", "231.0")
    await hass.async_block_till_done()
    freezer.move_to("2026-12-01 10:03:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(avg_id).state == "231.0"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_aggregates_join_source_device(hass: HomeAssistant) -> None:
    """The aggregates show on the source's device; the source is left alone."""
    from homeassistant.helpers import device_registry as dr

    other = MockConfigEntry(domain="unifi")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("unifi", "router")}, name="Router"
    )
    registry = er.async_get(hass)
    src = registry.async_get_or_create(
        "sensor", "unifi", "router_cpu_temp", suggested_object_id="router_cpu_temperature",
        config_entry=other, device_id=device.id,
    )
    hass.states.async_set(
        src.entity_id, "52.5", {"unit_of_measurement": "°C", "state_class": "measurement"}
    )
    entry = _entry(
        [
            ConfigSubentryData(
                subentry_type="aggregate",
                title="Router CPU temperature: average, max per 5 min",
                unique_id=src.entity_id,
                data={"source": src.entity_id, "stats": ["avg", "max"], "window": 5,
                      "name": "Router CPU temperature", "exclude_source": True},
            )
        ]
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for eid in ("sensor.router_cpu_temperature_average", "sensor.router_cpu_temperature_max"):
        reg = registry.async_get(eid)
        assert reg is not None and reg.device_id == device.id
        assert reg.disabled_by is None
    # The source keeps its device and stays enabled.
    src = registry.async_get(src.entity_id)
    assert src.disabled_by is None and src.device_id == device.id
    # Our config entry isn't added to someone else's device.
    assert entry.entry_id not in dr.async_get(hass).async_get(device.id).config_entries
