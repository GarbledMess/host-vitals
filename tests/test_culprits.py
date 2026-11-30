"""Tests for explaining findings."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.host_vitals import proc
from custom_components.host_vitals.culprits import CulpritTracker
from custom_components.host_vitals.health import Finding


def _finding(category):
    return Finding("x", "problem", "now", "X", "", "", category=category)


def _recorded(hass, entity_id):
    return not entity_id.startswith("sensor.excluded")


async def test_addon_and_io_explanations(hass: HomeAssistant) -> None:
    hass.config.components.add("hassio")
    hass.config.components.add("recorder")
    patcher = patch("homeassistant.components.recorder.is_entity_recorded", _recorded)
    patcher.start()
    t = CulpritTracker(hass, 5, lambda: {"sensor.mine"})
    for i in range(4):
        hass.states.async_set("sensor.mine", str(i))
        hass.states.async_set("sensor.weather_forecast", str(i))
    t.rotate()

    client = MagicMock()
    client.addons.list = AsyncMock(return_value=[
        SimpleNamespace(slug="a", name="AdGuard Home", state="started"),
        SimpleNamespace(slug="b", name="ESPHome", state="started"),
        SimpleNamespace(slug="c", name="Node-RED", state="stopped"),
    ])
    stats = {"a": SimpleNamespace(cpu_percent=3.0, memory_usage=120 * 2**20),
             "b": SimpleNamespace(cpu_percent=40.0, memory_usage=250 * 2**20)}
    client.addons.addon_stats = AsyncMock(side_effect=lambda slug: stats[slug])
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        t.maybe_refresh_addons({"x": _finding("cpu")})
        await hass.async_block_till_done(wait_background_tasks=True)
    assert t.version == 1

    m = proc.Metrics(system={"ha_cpu": 12.0, "ha_memory": 600, "ha_disk_read": 10, "ha_disk_write": 290})
    m.disks["mmcblk1"] = proc.DiskRates(0, 400, 0, 0, None, None, 90, 0)  # 400 KiB/s total
    cpu = t.explain(_finding("cpu"), m)
    assert "Home Assistant itself is using 12 % of the CPU." in cpu
    assert cpu.index("ESPHome 40 %") < cpu.index("AdGuard Home 3 %")
    assert "Node-RED" not in cpu
    mem = t.explain(_finding("memory"), m)
    assert "ESPHome 250 MiB" in mem
    io = t.explain(_finding("io"), m)
    assert "300 KiB/s of the 400 KiB/s" in io and "mostly Home Assistant itself" in io
    # 4 changes a minute is nothing: entities aren't blamed.
    assert "recorder is quiet (4 recorded state changes a minute)" in io
    assert "sensor.weather_forecast" not in io and "sensor.mine" not in io
    assert t.short(_finding("io"), m) == "mostly HA"
    assert t.short(_finding("lag"), m) == ""
    assert t.short(_finding("cpu"), m) == "top add-on: ESPHome"

    # Healthy: no Supervisor calls at all.
    client.addons.list.reset_mock()
    t._addons_at = None
    t.maybe_refresh_addons({})
    await hass.async_block_till_done(wait_background_tasks=True)
    client.addons.list.assert_not_called()
    t.async_stop()
    patcher.stop()


async def test_busy_recorder_names_only_recorded_heavy_entities(hass: HomeAssistant) -> None:
    hass.config.components.add("recorder")
    t = CulpritTracker(hass, 5, set, interval=60)
    for i in range(300):
        hass.states.async_set("sensor.excluded_power", str(i))  # not recorded
    for i in range(80):
        hass.states.async_set("sensor.power", str(i))
    for n in range(40):  # lots of quiet ones
        for i in range(2):
            hass.states.async_set(f"sensor.small_{n}", str(i))
    t.rotate()
    m = proc.Metrics(system={"ha_disk_read": 0, "ha_disk_write": 300})
    m.disks["sda"] = proc.DiskRates(0, 400, 0, 0, None, None, 90, 0)
    with patch("homeassistant.components.recorder.is_entity_recorded", _recorded):
        io = t.explain(_finding("io"), m)
        assert "160 recorded state changes a minute" in io
        assert "sensor.power (80 a minute)" in io
        assert "excluded" not in io and "small" not in io
        assert t.short(_finding("lag"), m) == "top: sensor.power"
        # Most disk traffic is outside HA: don't point at entities at all.
        m.system["ha_disk_write"] = 50
        assert "recorded state changes" not in t.explain(_finding("io"), m)
    t.async_stop()
