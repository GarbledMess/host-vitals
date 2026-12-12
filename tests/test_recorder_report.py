"""Recorder-backed tests (need the recorder set up before hass)."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.host_vitals import reports
from custom_components.host_vitals.const import DOMAIN


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


async def test_recorder_report(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    for i in range(30):
        hass.states.async_set("sensor.chatty", str(i), {"n": i})
    for i in range(3):
        hass.states.async_set("sensor.quiet", str(i))
    await async_wait_recording_done(hass)

    result = await hass.services.async_call(
        DOMAIN, "recorder_report", {"hours": 1, "limit": 5}, blocking=True, return_response=True
    )
    top = result["top"]
    assert top[0]["entity_id"] == "sensor.chatty"
    assert top[0]["rows"] == 30
    assert top[0]["attribute_changes"] == 30
    assert top[0]["est_bytes"] > 30 * 100
    assert top[1]["entity_id"] == "sensor.quiet"
    assert result["rows_in_window"] >= 33
    assert result["integrations"][0]["integration"].startswith("sensor")

    # The per-entity rates stay in memory for the aggregate screens; they
    # aren't part of the action's response.
    assert "rates" not in result
    from custom_components.host_vitals.services import LAST_RECORDER_REPORT

    assert hass.data[LAST_RECORDER_REPORT]["rates"]["sensor.quiet"] == 72

    md = reports.recorder_markdown(result)
    assert "`sensor.chatty`" in md and "| Entity |" in md


async def test_report_in_configure(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"disks": [], "scan_interval": 60})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for i in range(30):
        hass.states.async_set(
            "sensor.chatty", str(i), {"state_class": "measurement", "unit_of_measurement": "V"}
        )
    await async_wait_recording_done(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    # No Supervisor in tests, so no storage report.
    assert result["menu_options"] == ["recorder_report", "settings"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "recorder_report"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"hours": 1})
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "report"
    assert "`sensor.chatty`" in result["description_placeholders"]["report"]
    # No notification any more.
    assert not hass.states.async_entity_ids("persistent_notification")
    assert "close" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "close"}
    )
    assert result["type"] is FlowResultType.ABORT

    # The report's numbers feed the aggregate setup's suggestions.
    # 30 rows in 1 h = 720/day: under the 1,000/day bar, so no candidate.
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"), context={"source": "user"}
    )
    assert "no noisy entities" in flow["description_placeholders"]["candidates"]

    # The confirm screen compares the report's figure with the aggregate.
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"source": "sensor.chatty"}
    )
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"], {"stats": ["avg"], "window": "5", "exclude_source": True},
    )
    assert r["step_id"] == "confirm_exclude"
    savings = r["description_placeholders"]["savings"]
    assert "The last recorder report (1 h) counted about **720 rows a day**" in savings
    assert "saves about **432 rows a day (60 %)**" in savings
    assert await hass.config_entries.async_unload(entry.entry_id)
