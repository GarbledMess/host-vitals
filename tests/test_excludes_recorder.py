"""After the restart: the recorder skips the original and the reminder is gone."""

import pytest
from homeassistant.components.recorder import is_entity_recorded
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.host_vitals import excludes
from custom_components.host_vitals.const import DOMAIN


@pytest.fixture
def recorder_config():
    # What the merged packages file gives the recorder at startup.
    return {"exclude": {"entities": ["sensor.plug_voltage"]}}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={"disks": [], "scan_interval": 60},
        subentries_data=[
            ConfigSubentryData(
                subentry_type="aggregate",
                title="Plug voltage",
                unique_id="sensor.plug_voltage",
                data={
                    "source": "sensor.plug_voltage", "stats": ["avg"], "window": 5,
                    "name": "Plug voltage", "unit": "V", "device_class": None,
                    "precision": 1, "exclude_source": True,
                },
            )
        ],
    )


async def test_applied_after_restart(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages" / excludes.FILE_NAME).write_text(
        excludes.render(["sensor.plug_voltage"])
    )
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not is_entity_recorded(hass, "sensor.plug_voltage")
    assert is_entity_recorded(hass, "sensor.plug_voltage_average")
    assert ir.async_get(hass).async_get_issue(DOMAIN, "recorder_restart") is None


async def test_reminder_until_restart(hass: HomeAssistant, tmp_path) -> None:
    """File written, but this recorder started without it."""
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "packages").mkdir()
    entry = _entry()
    entry.add_to_hass(hass)
    # Simulate: the recorder was started with no excludes.
    from homeassistant.helpers.recorder import get_instance

    get_instance(hass).entity_filter = None
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "recorder_restart")
    assert issue is not None
    assert issue.translation_placeholders["entities"] == "sensor.plug_voltage"
