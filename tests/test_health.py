"""Tests for the health checks (pure Python)."""

import importlib.util
import pathlib
import sys

_spec = importlib.util.spec_from_file_location(
    "dw_health",
    pathlib.Path(__file__).parents[1] / "custom_components/host_vitals/health.py",
)
health = importlib.util.module_from_spec(_spec)
sys.modules["dw_health"] = health
_spec.loader.exec_module(health)

H = 3600.0


def run(mon, system, disks=None, n=1, trends=False):
    out = {}
    for _ in range(n):
        out = mon.evaluate(system, disks or {}, trends)
    return out


def test_single_spike_is_smoothed():
    mon = health.HealthMonitor(interval=60)
    run(mon, {"loop_lag": 5}, n=10)  # past warm-up
    assert run(mon, {"loop_lag": 400}) == {}  # one bad minute: median still 5 ms
    assert run(mon, {"loop_lag": 400}) == {}  # two of five
    found = run(mon, {"loop_lag": 400})  # most of the window is bad
    assert found["loop_lag"].level == health.WARNING


def test_levels_and_hysteresis():
    mon = health.HealthMonitor(interval=300)  # alpha 1: no smoothing
    assert run(mon, {"memory_used": 96})["memory_used"].level == health.PROBLEM
    assert run(mon, {"memory_used": 90})["memory_used"].level == health.PROBLEM  # > 95*0.9
    assert run(mon, {"memory_used": 84})["memory_used"].level == health.WARNING  # warning still held
    assert run(mon, {"memory_used": 76}) == {}  # below 85*0.9
    assert run(mon, {"memory_used": 84}) == {}  # needs 85 to raise again


def test_swap_fill_alone_never_alerts():
    # Idle pages parked in swap with RAM free: no finding, now or forecast.
    mon = health.HealthMonitor(interval=300)
    assert run(mon, {"swap_used": 95, "memory_used": 40}, n=3) == {}
    for i in range(145):
        mon.add_sample("swap_used", i * 300.0, 20 + i * 0.5)  # steady climb
    assert run(mon, {"swap_used": 92}, trends=True) == {}


def test_disk_clears_just_below_threshold():
    mon = health.HealthMonitor(interval=300)
    assert run(mon, {"disk_used": 96})["disk_used"].level == health.PROBLEM
    assert run(mon, {"disk_used": 94.5})["disk_used"].level == health.PROBLEM
    assert run(mon, {"disk_used": 93})["disk_used"].level == health.WARNING
    assert run(mon, {"disk_used": 83.5}) == {}


def test_disk_latency_clears_when_disk_goes_idle():
    mon = health.HealthMonitor(interval=300)  # window of one poll
    f = run(mon, {}, {"mmcblk1": {"write_latency": 1500, "busy": 50}})
    assert f["mmcblk1_write_latency"].level == health.PROBLEM
    assert "Disk mmcblk1 write latency" in f["mmcblk1_write_latency"].summary
    # No writes completed for the whole window: nothing is slow any more.
    f = run(mon, {}, {"mmcblk1": {"write_latency": None, "busy": 1}})
    assert "mmcblk1_write_latency" not in f


def test_sparse_readings_can_clear_but_not_raise():
    mon = health.HealthMonitor(interval=60)  # window of five polls
    idle = {"sda": {"read_latency": None, "busy": 1}}
    for _ in range(5):
        run(mon, {}, {"sda": {"read_latency": 900, "busy": 1}})
    assert run(mon, {}, idle)["sda_read_latency"].level == health.PROBLEM
    # One fast read among idle polls: the old slow ones age out and it clears,
    # rather than being held until reads happen to be frequent again.
    run(mon, {}, idle, n=2)
    run(mon, {}, {"sda": {"read_latency": 5, "busy": 1}})
    assert run(mon, {}, idle) == {}
    # One slow read among idle polls isn't enough to raise it again.
    run(mon, {}, {"sda": {"read_latency": 900, "busy": 1}})
    assert run(mon, {}, idle, n=3) == {}


def test_paused_checks_keep_state():
    mon = health.HealthMonitor(interval=300)
    assert "sda_busy" in run(mon, {}, {"sda": {"busy": 99}})
    assert "sda_busy" in run(mon, {}, {"sda": {}})  # paused: left out entirely
    assert run(mon, {"loop_lag": 900})["loop_lag"].level == health.PROBLEM
    assert "loop_lag" in run(mon, {})  # paused
    assert run(mon, {"loop_lag": 5}) == {}


def test_disk_filling_forecast():
    mon = health.HealthMonitor(interval=60)
    t0 = 1_000_000.0
    # 1 % per day for 12 hours, now at 85.5 %: 95 % in ~9.5 days
    for i in range(145):
        t = t0 + i * 300
        mon.add_sample("disk_used", t, 85.0 + (t - t0) / health.DAY)
    f = run(mon, {"disk_used": 85.5 - 1}, trends=True)  # now-value below the now threshold
    trend = f["trend_disk_used"]
    assert trend.level == health.WARNING and trend.kind == "trend"
    assert "days" in trend.summary


def test_flat_or_noisy_history_is_ignored():
    mon = health.HealthMonitor(interval=60)
    t0 = 0.0
    for i in range(200):
        mon.add_sample("memory_used", t0 + i * 300, 60 + (5 if i % 2 else -5))
    assert "trend_memory_used" not in run(mon, {"memory_used": 60}, trends=True)


def test_needs_enough_history():
    mon = health.HealthMonitor(interval=60)
    for i in range(20):  # only ~1.5 h
        mon.add_sample("memory_used", i * 300.0, 50 + i)
    assert run(mon, {"memory_used": 70}, trends=True) == {}


def test_growth_rate_rule_and_seeding():
    mon = health.HealthMonitor(interval=60)
    # Seed 2 days of hourly HA memory growing 10 MiB/h (240/day)
    mon.seed("ha_memory", [(i * H, 500 + 10 * i) for i in range(48)])
    mon.add_sample("ha_memory", 48 * H, 980)
    f = run(mon, {"ha_memory": 980}, trends=True)
    assert f["trend_ha_memory"].level == health.WARNING
    assert "240 MiB a day" in f["trend_ha_memory"].summary
    # Between slow ticks the trend finding is carried, not recomputed.
    assert "trend_ha_memory" in run(mon, {"ha_memory": 980}, trends=False)


def test_overall():
    f = {
        "a": health.Finding("a", health.WARNING, "now", "", "", ""),
        "b": health.Finding("b", health.PROBLEM, "trend", "", "", ""),
    }
    assert health.HealthMonitor.overall(f) == health.PROBLEM
    assert health.HealthMonitor.overall({}) == health.OK


def test_fit():
    slope, intercept, r2, span = health.fit([(0, 1), (10, 2), (20, 3)])
    assert abs(slope - 0.1) < 1e-9 and abs(intercept - 1) < 1e-9 and r2 > 0.999 and span == 20


def test_first_sample_cannot_raise_alone():
    mon = health.HealthMonitor(interval=60)  # warm-up = 5 samples
    assert run(mon, {"loop_lag": 3000}) == {}  # e.g. start-up lag in the first poll
    assert run(mon, {"loop_lag": 3}, n=3) == {}
    # Window full: the one huge value is outvoted by four normal ones.
    assert run(mon, {"loop_lag": 3}) == {}
    assert run(mon, {"loop_lag": 3000}, n=2) == {}


def test_growth_finding_clears_once_growth_stops():
    mon = health.HealthMonitor(interval=60)
    # Two days growing 200 MiB/day, then 8 hours flat.
    pts = [(i * H, 500 + 200 * i / 24) for i in range(48)]
    pts += [(48 * H + i * 1800, pts[-1][1]) for i in range(1, 17)]
    for t, v in pts:
        mon.add_sample("db_size", t, v)
    # The whole-history fit still says ~100+ MiB/day; the last 6 hours say 0.
    assert health.fit(pts)[0] * health.DAY > 100
    assert "trend_db_size" not in run(mon, {"db_size": pts[-1][1]}, trends=True)
