"""Aggregates of non-numeric sources: text, enum, on/off and other domains."""

from datetime import datetime, timedelta, timezone

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.host_vitals.aggregate import (
    KIND_NUMBER,
    KIND_STATE,
    StateWindow,
    default_target,
    known_states,
    source_kind,
    stat_label,
)
from custom_components.host_vitals.const import DOMAIN
from custom_components.host_vitals.reports import aggregate_candidates

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_source_kind() -> None:
    assert source_kind(State("sensor.v", "230.4")) == KIND_NUMBER
    assert source_kind(State("input_number.x", "3")) == KIND_NUMBER
    assert source_kind(State("sensor.mode", "eco")) == KIND_STATE
    # An enum sensor whose options look like numbers is still a state.
    assert source_kind(State("sensor.gear", "1", {"device_class": "enum"})) == KIND_STATE
    assert source_kind(State("binary_sensor.motion", "on")) == KIND_STATE
    assert source_kind(State("fan.office", "off")) == KIND_STATE
    assert source_kind(State("climate.hall", "heat")) == KIND_STATE
    # Not a number in a non-sensor domain: still a state.
    assert source_kind(State("person.me", "unknown")) == KIND_STATE
    # A sensor that's unavailable: a unit or state class says number,
    # otherwise it can't be told yet.
    assert source_kind(State("sensor.t", "unavailable", {"unit_of_measurement": "°C"})) == KIND_NUMBER
    assert source_kind(State("sensor.t", "unavailable")) is None


def test_known_states_and_default_target() -> None:
    motion = State("binary_sensor.motion", "off")
    assert known_states(motion) == ["on", "off"]
    assert default_target(motion) == "on"
    enum = State("sensor.washer", "rinse", {"options": ["idle", "wash", "rinse", "spin"]})
    assert known_states(enum) == ["idle", "wash", "rinse", "spin"]
    assert default_target(enum) == "rinse"  # no "on": the current state
    climate = State("climate.hall", "heat", {"hvac_modes": ["off", "heat"]})
    assert known_states(climate) == ["off", "heat"]
    text = State("sensor.status", "Charging")
    assert known_states(text) == ["Charging"]
    assert default_target(State("cover.garage", "closed")) == "open"


def test_stat_label() -> None:
    assert stat_label("time_in", "on") == "time on"
    assert stat_label("time_in", "heat") == "time in heat"
    assert stat_label("mode") == "most common"


def test_state_window_time_weighted_mode() -> None:
    w = StateWindow(start=T0, target="on", value="off")
    w.update(at(10), "on")  # off 10 s
    w.update(at(11), "off")  # on 1 s (a blip)
    w.update(at(200), "on")  # off 189 s, then on 100 s
    stats = w.close(at(300))
    assert stats["mode"] == "off"  # most changes don't matter, time does
    assert stats["last"] == "on"
    assert stats["changes"] == 3
    assert stats["time_in"] == pytest.approx(101 / 300 * 100)
    nxt = w.next(at(300))
    assert nxt.close(at(600)) == {"mode": "on", "last": "on", "changes": 0, "time_in": 100.0}


def test_state_window_unavailable() -> None:
    w = StateWindow(start=T0, target="on", value="on")
    w.update(at(100), None)  # unavailable for 100 s: not counted
    w.update(at(200), "on")  # on -> unavailable -> on is no change
    stats = w.close(at(300))
    assert stats == {"mode": "on", "last": "on", "changes": 0, "time_in": 100.0}

    w = StateWindow(start=T0, target="on", value="on")
    w.update(at(100), None)
    w.update(at(200), "off")  # on -> unavailable -> off is one change
    w.update(at(250), None)  # unavailable at the end: last real state
    stats = w.close(at(300))
    assert stats["changes"] == 1
    assert stats["last"] == "off"
    assert stats["mode"] == "on"
    assert stats["time_in"] == pytest.approx(100 / 150 * 100)

    # Never a real state: nothing.
    w = StateWindow(start=T0, target="on")
    w.update(at(10), None)
    assert w.close(at(300)) == {"mode": None, "last": None, "changes": None, "time_in": None}


def test_state_window_no_target() -> None:
    w = StateWindow(start=T0, value="eco")
    assert w.close(at(60))["time_in"] is None


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _entry(subentries=()) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={"disks": [], "scan_interval": 60},
        subentries_data=list(subentries),
    )


async def test_flow_binary_sensor(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.hall_motion", "off", {"friendly_name": "Hall motion"})

    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"), context={"source": "user"}
    )
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"source": "binary_sensor.hall_motion"}
    )
    # Not a number: the state values screen, most common ticked, "on" to time.
    assert r["step_id"] == "states"
    schema = {str(k): k for k in r["data_schema"].schema}
    assert schema["stats"].default() == ["mode"]
    assert schema["target"].default() == "on"
    stats_options = r["data_schema"].schema[schema["stats"]].config["options"]
    assert stats_options == ["mode", "last", "changes", "time_in"]

    # Time in state needs a state.
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"], {"stats": ["time_in"], "target": "", "window": "5", "exclude_source": False}
    )
    assert r["errors"] == {"target": "no_target"}
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"],
        {"stats": ["changes", "time_in"], "target": "on", "window": "15", "exclude_source": False},
    )
    assert r["step_id"] == "summary"
    assert "at most **192 rows a day** (changes and time in state, one of each per 15 min)" in (
        r["description_placeholders"]["savings"]
    )
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Hall motion: changes, time on per 15 min"
    await hass.async_block_till_done()
    sub = next(iter(entry.subentries.values()))
    assert sub.data["kind"] == "state" and sub.data["target"] == "on"
    assert "unit" not in sub.data

    time_on = hass.states.get("sensor.hall_motion_time_on")
    assert time_on is not None
    assert time_on.attributes["unit_of_measurement"] == "%"
    assert time_on.attributes["state_class"] == "measurement"
    assert hass.states.get("sensor.hall_motion_changes").attributes["state_class"] == "measurement"

    # Change aggregate: the state screen again, from the saved settings.
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    assert flow["step_id"] == "reconfigure_states"
    schema = {str(k): k for k in flow["data_schema"].schema}
    assert schema["stats"].default() == ["changes", "time_in"]
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"],
        {"stats": ["mode", "time_in"], "target": "off", "window": "15", "exclude_source": False},
    )
    assert r["step_id"] == "summary"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    sub = entry.subentries[sub.subentry_id]
    assert sub.title == "Hall motion: most common, time off per 15 min"
    assert hass.states.get("sensor.hall_motion_most_common") is not None
    # Same entity ID, new name.
    time_off = hass.states.get("sensor.hall_motion_time_on")
    assert time_off.attributes["friendly_name"] == "Hall motion time off"
    assert er.async_get(hass).async_get("sensor.hall_motion_changes") is None


async def test_flow_enum_sensor_and_text(hass: HomeAssistant) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(
        "sensor.washer", "wash",
        {"device_class": "enum", "options": ["idle", "wash", "spin"], "friendly_name": "Washer"},
    )
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"), context={"source": "user"}
    )
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"source": "sensor.washer"}
    )
    assert r["step_id"] == "states"
    schema = {str(k): k for k in r["data_schema"].schema}
    assert r["data_schema"].schema[schema["target"]].config["options"] == ["idle", "wash", "spin"]
    # Most common only: the state to time isn't needed.
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"], {"stats": ["mode", "last"], "window": "5", "exclude_source": True}
    )
    assert r["step_id"] == "confirm_exclude"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"approve": False})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    mode = hass.states.get("sensor.washer_most_common")
    assert mode is not None
    # A text state: no unit, no state class, so no long-term statistics.
    assert "state_class" not in mode.attributes
    assert "unit_of_measurement" not in mode.attributes
    assert hass.states.get("sensor.washer_last") is not None


async def test_state_aggregate_entities(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-12-01 10:00:05+00:00")
    hass.states.async_set("fan.office", "off", {"percentage": 0})
    entry = _entry(
        [
            ConfigSubentryData(
                subentry_type="aggregate",
                title="Office fan",
                unique_id="fan.office",
                data={
                    "source": "fan.office", "kind": "state", "target": "on", "window": 1,
                    "stats": ["mode", "last", "changes", "time_in"], "name": "Office fan",
                },
            )
        ]
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ids = {s: f"sensor.office_fan_{s}" for s in ("most_common", "last", "changes", "time_on")}
    assert all(hass.states.get(i).state == "unknown" for i in ids.values())

    writes = []
    hass.bus.async_listen("state_changed", lambda e: writes.append(e.data["entity_id"]))

    # The fan turns on for 40 s, with attribute-only updates in between.
    freezer.move_to("2026-12-01 10:00:10+00:00")
    hass.states.async_set("fan.office", "on", {"percentage": 33})
    freezer.move_to("2026-12-01 10:00:20+00:00")
    hass.states.async_set("fan.office", "on", {"percentage": 66})
    freezer.move_to("2026-12-01 10:00:50+00:00")
    hass.states.async_set("fan.office", "off", {"percentage": 0})
    await hass.async_block_till_done()
    assert not set(ids.values()) & set(writes), writes

    freezer.move_to("2026-12-01 10:01:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert all(writes.count(i) == 1 for i in ids.values())
    # Counted from set-up at :05: off 5 s, on 40 s, off 10 s.
    assert hass.states.get(ids["most_common"]).state == "on"
    assert hass.states.get(ids["last"]).state == "off"
    assert hass.states.get(ids["changes"]).state == "2"
    assert float(hass.states.get(ids["time_on"]).state) == pytest.approx(72.7)

    # A quiet window. Last is still "off", so it writes nothing (and the
    # recorder adds no row); most common moves to "off".
    writes.clear()
    freezer.move_to("2026-12-01 10:02:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert ids["last"] not in writes
    assert hass.states.get(ids["most_common"]).state == "off"
    assert hass.states.get(ids["changes"]).state == "0"
    assert hass.states.get(ids["time_on"]).state == "0.0"

    # Unavailable for a whole window: the aggregates go unavailable.
    hass.states.async_set("fan.office", "unavailable")
    await hass.async_block_till_done()
    freezer.move_to("2026-12-01 10:03:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    freezer.move_to("2026-12-01 10:04:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ids["most_common"]).state == "unavailable"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_candidates_include_states(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.v", "230", {"state_class": "measurement"})
    hass.states.async_set("sensor.energy", "5", {"state_class": "total_increasing"})
    hass.states.async_set("fan.office", "on")
    hass.states.async_set("sensor.status", "Charging")
    top = [
        {"entity_id": e, "rows_per_day": 5000}
        for e in ("sensor.v", "sensor.energy", "fan.office", "sensor.status", "sensor.gone")
    ] + [{"entity_id": "binary_sensor.quiet", "rows_per_day": 10}]
    found = aggregate_candidates(hass, top)
    assert [(c["entity_id"], c["kind"]) for c in found] == [
        ("sensor.v", "number"), ("fan.office", "state"), ("sensor.status", "state"),
    ]
