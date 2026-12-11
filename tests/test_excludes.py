"""The packages file that stops the recorder recording aggregated originals."""

from pathlib import Path

import pytest
from homeassistant import config as conf_util
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.host_vitals import excludes
from custom_components.host_vitals.const import DOMAIN


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={"disks": [], "scan_interval": 60})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(
        "sensor.plug_voltage", "230.4",
        {"unit_of_measurement": "V", "state_class": "measurement", "friendly_name": "Plug voltage"},
    )
    return entry


async def _add(hass, entry, exclude: bool, approve: bool | None):
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"), context={"source": "user"}
    )
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"source": "sensor.plug_voltage"}
    )
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"], {"stats": ["avg"], "window": "5", "exclude_source": exclude},
    )
    if approve is not None:
        assert r["type"] is FlowResultType.FORM and r["step_id"] == "confirm_exclude"
        assert "packages/host_vitals_recorder.yaml" in r["description_placeholders"]["path"]
        r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"approve": approve})
    elif r["type"] is FlowResultType.FORM:
        assert r["step_id"] == "summary"
        r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_write_after_approval(hass: HomeAssistant, config_dir: Path) -> None:
    (config_dir / "packages").mkdir()
    (config_dir / "configuration.yaml").write_text("# untouched\n")
    entry = await _setup(hass)
    path = config_dir / "packages" / "host_vitals_recorder.yaml"

    # Ticked but not approved on the confirm screen: no file.
    await _add(hass, entry, exclude=True, approve=False)
    assert not path.exists()
    sub = next(iter(entry.subentries.values()))
    assert sub.data["exclude_source"] is False

    # Approve via Reconfigure.
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"),
        context={"source": "reconfigure", "subentry_id": sub.subentry_id},
    )
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"stats": ["avg"], "window": "5", "exclude_source": True}
    )
    assert r["step_id"] == "confirm_exclude"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"approve": True})
    assert r["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()

    text = path.read_text()
    assert text.startswith(excludes.HEADER)
    assert "      - sensor.plug_voltage\n" in text
    assert (config_dir / "configuration.yaml").read_text() == "# untouched\n"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "recorder_restart")
    assert issue is not None and issue.translation_key == "recorder_restart"

    # Removing the aggregate removes the entry from the file (and the file).
    hass.config_entries.async_remove_subentry(entry, sub.subentry_id)
    await hass.async_block_till_done()
    assert not path.exists()


async def test_never_overwrites_foreign_file(hass: HomeAssistant, config_dir: Path) -> None:
    (config_dir / "packages").mkdir()
    path = config_dir / "packages" / "host_vitals_recorder.yaml"
    path.write_text("recorder:\n  purge_keep_days: 3\n")
    entry = await _setup(hass)
    await _add(hass, entry, exclude=True, approve=True)
    assert path.read_text() == "recorder:\n  purge_keep_days: 3\n"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "recorder_restart")
    assert issue.translation_key == "recorder_excludes_error"


async def test_no_packages_folder(hass: HomeAssistant, config_dir: Path) -> None:
    entry = await _setup(hass)
    await _add(hass, entry, exclude=True, approve=True)
    assert not (config_dir / "packages").exists()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "recorder_restart")
    assert issue.translation_key == "recorder_excludes_error"


async def test_file_merges_with_existing_recorder_block(hass: HomeAssistant, config_dir: Path) -> None:
    """What Home Assistant itself makes of the file at the next start."""
    (config_dir / "packages").mkdir()
    (config_dir / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_named packages\n"
        "recorder:\n  purge_keep_days: 14\n  exclude:\n    domains:\n      - automation\n"
        "    entities:\n      - sensor.mine\n"
    )
    (config_dir / "packages" / excludes.FILE_NAME).write_text(
        excludes.render(["sensor.plug_voltage", "sensor.router_cpu"])
    )
    conf = await conf_util.async_hass_config_yaml(hass)
    assert conf["recorder"]["purge_keep_days"] == 14
    assert conf["recorder"]["exclude"]["domains"] == ["automation"]
    assert conf["recorder"]["exclude"]["entities"] == [
        "sensor.mine", "sensor.plug_voltage", "sensor.router_cpu"
    ]


async def test_exclude_is_on_by_default(hass: HomeAssistant, config_dir: Path) -> None:
    """The point is fewer writes, so excluding the original is the default."""
    (config_dir / "packages").mkdir()
    entry = await _setup(hass)
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "aggregate"), context={"source": "user"}
    )
    # Submit the form as shown, without touching the tickbox...
    r = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], {"source": "sensor.plug_voltage"}
    )
    r = await hass.config_entries.subentries.async_configure(
        r["flow_id"], {"stats": ["avg"], "window": "5"}
    )
    # ...the confirm screen still comes first, with "yes" pre-ticked.
    assert r["step_id"] == "confirm_exclude"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert next(iter(entry.subentries.values())).data["exclude_source"] is True
    assert "sensor.plug_voltage" in (config_dir / "packages" / excludes.FILE_NAME).read_text()
