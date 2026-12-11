# Host Vitals

A tiny Home Assistant integration that records the performance of the machine Home Assistant runs on, with a focus on finding out whether a slow disk is what makes the UI sluggish. It reads a few small kernel files once a minute and records them in the background like any other sensor. No dashboard or browser needs to be open.

Built for HA OS on a Home Assistant Green, but it works on any Linux install.

## Sensors

**System performance** device

| Sensor | What it tells you |
|---|---|
| CPU usage | Share of all CPU time that was busy. |
| CPU iowait | Share of all CPU time spent idle *waiting on disk*. On a 4-core Green, 25 % means roughly one core stuck waiting. |
| Load (1 min) | Runnable plus disk-blocked tasks. Load (5 min) and (15 min) are off by default. |
| CPU temperature | SoC temperature, in half-degree steps. Only if the board exposes a thermal zone. |
| Memory used | `MemTotal − MemAvailable`, in whole percent. Memory available (MiB) is off by default. |
| Swap used / Swap activity | Swap fill, and KiB/s swapped in plus out. On HA OS swap is zram (compressed RAM), so steady activity means memory pressure rather than disk I/O. |
| Unwritten disk cache | MiB of dirty and writeback pages waiting to be flushed. On a slow card this piles up before stalls. |
| I/O pressure (some) | Share of wall-clock time at least one task was stalled on I/O. This is the best single "is the disk holding things up" number. The (full) variant is off by default. |
| Memory pressure (some) | The same, for waiting on memory reclaim. The (full) variant is off by default. |
| CPU pressure | Share of time runnable tasks waited for a CPU. |
| Home Assistant CPU | CPU used by the Home Assistant Core process, as a share of the whole machine. |
| Home Assistant memory | Resident memory of the Core process, in MiB. |
| Event loop lag | Worst delay Home Assistant's event loop showed during the interval, in ms. This is what you *feel* as UI sluggishness. A healthy loop stays in single digits. |
| Data disk used | Fill of the filesystem holding `/config`. Data disk free (GiB) is off by default. |
| Recorder database size | Size of `home-assistant_v2.db` plus its WAL, in MiB. Only present when using the default SQLite recorder. |
| Major page faults | Off by default. Page-ins from disk per second. |

**Disk ⟨name⟩** device, for each disk you pick

| Sensor | What it tells you |
|---|---|
| Read / Write throughput | KiB/s. |
| Busy | Percent of time the disk had a request in flight (like `iostat %util`). Near 100 % means saturated. |
| Read / Write latency | Average ms per completed request (like `iostat r_await` / `w_await`). microSD write latency in the hundreds of ms is the classic culprit. |
| Read / Write IOPS, Requests in flight | Off by default. |

**Network ⟨name⟩** device, for each interface you pick: Download and Upload in KiB/s.

Sensors that are off by default can be enabled from the entity's settings. Pressure sensors only appear if the kernel exposes PSI (HA OS does).

## Problem highlighting

Host Vitals flags values that are bad **now**, and values that are **heading somewhere bad**:

- a **Health** sensor (`OK`, `Warning` or `Problem`) on the *System performance* device, for dashboard badges, conditional cards and automations;
- a **Health reason** sensor whose state says what is wrong, worst first, for example `Problem: Disk mmcblk1 write latency high · Warning: Data disk rising`, or `All clear`;
- an entry under **Settings → Repairs** for each problem, with the value, the threshold, and what to check next. Turn this off under **Configure** if you only want the sensor.

Both clear by themselves when the value recovers.

**Why it's happening.** Each Repairs entry, and the Health reason sensor, says what is most likely behind the problem:

- **Disk and I/O problems:** how much of the disk's traffic is Home Assistant itself and how much comes from outside it (add-ons or the OS). When it's mostly Home Assistant, also how busy the recorder is (see below).
- **CPU and memory problems:** how much Home Assistant itself is using, and the busiest add-ons.
- **Event loop lag:** Home Assistant's CPU use and how busy the recorder is.
- **Database growth:** how busy the recorder is.

"How busy the recorder is" counts state changes over the last 5 minutes, only for entities the recorder actually records (anything in `recorder: exclude:` is left out). Below 60 recorded changes a minute it says the recorder is quiet and doesn't blame any entity. Above that it names up to three entities that each change at least 6 times a minute and make up at least a tenth of the total. These cut-offs are judgement calls, not measured limits.

Home Assistant Core can't see other processes or per-add-on disk use (the Supervisor's counters for that read 0 on current HA OS), so for I/O the add-on list is ranked by CPU as a proxy. When everything is healthy this costs one counter increment per state change. Add-on stats are asked from the Supervisor only while a relevant problem is active, at most every 5 minutes. A **Home Assistant disk writes** sensor shows Home Assistant's own share all the time.

**Now** checks use the median of the last 5 minutes of readings, so a value has to be bad for most of that window, and one long stall can't raise anything. Once raised, a check only clears below 90 % of its threshold, so it doesn't flap. Data disk used is the exception: it clears 1 point below its threshold, because it moves slowly and in steps and rarely falls far once up. In practice a finding clears about 3 polls after the value drops below that line. Disk latency only has a reading when requests complete: a disk that goes idle counts as fine, and a window with only a few readings can lower or clear a finding but not raise one. Checks that load naturally pushes up (loop lag, pressure, iowait, CPU, disk busy and latency) are paused for 10 minutes after Home Assistant starts, and while one of Host Vitals's own reports runs plus 2 minutes after. Anything already raised is held during the pause rather than cleared. The sensors themselves keep recording the real values.

| Check | Warning | Problem |
|---|--:|--:|
| Event loop lag | 100 ms | 500 ms |
| I/O pressure | 10 % | 25 % |
| Memory pressure | 5 % | 20 % |
| CPU pressure | 30 % | 60 % |
| CPU iowait | 20 % | 40 % |
| CPU usage | 85 % | 95 % |
| Memory used | 85 % | 95 % |
| Data disk used | 85 % | 95 % |
| CPU temperature | 75 °C | 85 °C |
| Disk busy (per disk) | 80 % | 95 % |
| Disk write latency (per disk) | 200 ms | 1000 ms |
| Disk read latency (per disk) | 100 ms | 500 ms |

**Coming up** checks fit a straight line through up to 3 days of readings, once every 5 minutes. They only fire when there are at least 6 hours of history and the line fits well, so noise and one-off jumps are ignored. The rate used is the lower of the whole fit and the last 6 hours, so a forecast clears within a few hours of the growth stopping rather than waiting for the old history to age out. On start-up the history is reloaded from the recorder's hourly statistics, so a restart doesn't reset it.

| Forecast | Warning | Problem |
|---|---|---|
| Data disk reaches 95 % | within 14 days | within 3 days |
| Memory reaches 95 % | within 2 days | within 6 hours |
| Home Assistant memory keeps growing | over 150 MiB a day | |
| Recorder database keeps growing | over 100 MiB a day | |

There is no check on Swap used, now or as a forecast. Linux moves idle pages into swap even when plenty of RAM is free, and leaves them there afterwards, so a full swap with RAM to spare is normal and not a problem. Swapping that actually slows things down shows up as **Memory pressure** (tasks waiting on memory), which has its own check, and the **Swap activity** sensor shows whether it is swapping right now. The Swap used sensor is still there for graphs.

Cost: about 20 µs per poll, plus under 1 ms for the trend fits every 5 minutes. The Health sensor and Repairs only change when a check starts, stops or changes level, so they add almost nothing to the recorder.

## On-demand reports

Open **Settings → Devices & services → Host Vitals → Configure** and pick a report. They're the heavy checks, so they never run on a timer, only when you run one. The result shows right there in the dialog; it isn't posted as a notification. Problems Host Vitals finds on its own still go to **Settings → Repairs** and the Health sensor as before.

The same reports are also actions, for automations: `host_vitals.recorder_report` and `host_vitals.storage_report`. They return the report as response data, and post it as a notification unless you set `notify: false`. (Up to 0.6.0 there were also *Analyze recorder* and *Analyze storage* buttons; 0.7.0 removes them.)

The **recorder report** (action options `hours` and `limit`) runs one read-only query against the recorder database and shows:
- the entities writing the most state rows, with rows per day, share of the total, how often their attributes changed, and a rough size;
- the same totals grouped by integration, and the busiest event types;
- **aggregate candidates**: entities above 1,000 rows a day that don't have an aggregate yet: numeric measurement sensors and anything with a non-numeric state (see below);
- a ready-to-paste `recorder: exclude:` snippet for entities above 1,000 rows a day.

On a large SQLite database on a slow card the query can take tens of seconds. It runs in the recorder's own thread, so the UI stays responsive.

The **storage report** (HA OS / Supervised only) asks the Supervisor and shows:
- the data disk breakdown you see under *Settings → System → Storage* (System, App data, Media, Share, Backups, Home Assistant), with the biggest folders in each;
- each add-on's data size, memory and CPU. Bytes written since start are shown only where the Supervisor reports them: it reads Docker's older cgroup v1 counters, which are always 0 on current HA OS;
- backups: how many there are, how much space they use on this device, the oldest and newest, and the largest.

The Supervisor measures the disk by walking the whole data partition. On a microSD card that can take minutes, so Host Vitals waits up to 10 minutes and shows a progress spinner in the meantime.

### What's in "System"?

*System* is whatever the Supervisor doesn't attribute: container images (including old add-on versions left behind), container logs and the systemd journal. Home Assistant Core can't see those, and Host Vitals deliberately doesn't ask for more access. To break it down, use the *Advanced SSH & Web Terminal* add-on with protection mode off:

```sh
docker system df -v | head -40      # images, containers, volumes
docker image prune -a               # remove images not used by any container
journalctl --disk-usage             # systemd journal size
du -sh /var/lib/docker/containers/*/*-json.log 2>/dev/null | sort -h | tail
ha supervisor repair                # Supervisor's own cleanup
```

Run `docker image prune -a` only if you're happy to re-download any add-on you've stopped but not uninstalled.

## Aggregates: keep the values, write less

Some entities update every few seconds (smart plug voltage and current, router CPU, a fan that rewrites its attributes, a status text that flips back and forth). Every update is a row in the recorder database. An **aggregate** follows such an entity and records only a summary of it, once per window.

**Add one:** **Settings → Devices & services → Host Vitals → Add aggregate**. If you've run the recorder report, the form lists the noisiest candidates and pre-fills the top one.
1. **Source entity**: any entity. Counters (state class `total` / `total_increasing`, such as energy meters) are refused, since their average means nothing; their long-term statistics already handle them. A sensor that is unknown/unavailable and has no unit or state class is refused until it has a state, because it can't be told whether it's a number.
2. **Values to keep**: the next screen offers the values that fit the source. Each becomes its own sensor, e.g. `sensor.plug_voltage_average`. The sensors show on the source's device page (the plug, the router), as Home Assistant's own Statistics helper does, and under the aggregate on the Host Vitals page. A source without a device gives sensors without one.

| Source | Values | Sensor state |
|---|---|---|
| A number (`sensor`, `number`, `input_number` with a numeric state) | **average** (time-weighted, default), **min**, **max** | a number with the source's unit, long-term statistics |
| Anything else: text and enum sensors, `binary_sensor`, `switch`, `light`, `fan`, `cover`, `climate`, `person`, `select` … | **most common** (default): the state held longest in the window | text (no statistics) |
| | **last**: the state at the end of the window | text (no statistics) |
| | **changes**: how many times the state changed in the window | a count, long-term statistics |
| | **time in state**: the % of the window spent in one state, e.g. `on` | %, long-term statistics |

For time in state, **State to time** lists the states the source can have (an enum sensor's or select's options, a climate entity's HVAC modes, on/off for switches and binary sensors, open/closed for covers …) and accepts any state you type. It defaults to `on` (or `home`, `open`, `playing`) when the source has it, else to its current state. The sensor is named after it, e.g. `sensor.hall_motion_time_on` or `sensor.hall_heating_time_in_heat`.

3. **Window**: 1, 5, 10, 15, 30 or 60 minutes, lined up with the clock (a 5 min window closes at :00, :05, :10 …).

**What it saves.** Before anything is saved, the next screen compares rows a day:
- The aggregate writes at most *values × (1,440 ÷ window minutes)* rows a day, e.g. 288 for one average per 5 min. It's a ceiling: Home Assistant writes no row when a value doesn't change.
- If you've run the recorder report since Home Assistant last started, it also shows what the source wrote in the report's window, scaled to a day, and the saving in rows and %. For example: *the report counted about 10,080 rows a day; the aggregate writes at most 288; the original stops being recorded, so this saves about 9,792 rows a day (97 %)*.
- If **Stop recording the original** is unticked, it says the aggregate adds rows rather than saving any, and what ticking it would save. If the settings would write more than the source did, it says so.
- Without a report it shows only the aggregate's figure. The report's figures are kept in memory, so they're gone after a restart.
- The candidate list on the Add form shows the same estimate for one average per 5 min, and **Reconfigure** shows the current figures and, after you submit, the before and after.
- Counts are rows in the recorder's `states` table. Long-term statistics are left out: each aggregate value gets its own statistics, and an excluded source stops getting new ones.

**How the values are worked out**
- Each aggregate listens to every update of the source but writes its own state only once per window, at the end. No attributes, so each write is one small row.
- The average is time-weighted: each value counts for as long as it was the current reading, which is how Home Assistant's long-term statistics compute their mean. A spike that lasts 2 seconds barely moves it; min and max catch it.
- Min and max include the value carried over from the previous window, if it was still the reading for part of this one.
- Time when the source is unavailable or not a number is left out. If it was unavailable for the whole window, the aggregates show *unavailable* for that window.
- **Most common** is time-weighted the same way: the state that was current for the longest part of the window, so a one-second blip never wins, however often it happens. A tie goes to the state that is current at the end.
- **Changes** counts state changes only; attribute-only updates don't count. Unknown/unavailable isn't a state: `on → unavailable → on` is no change, `on → unavailable → off` is one.
- **Time in state** is the share of the window the source had a real state for, so time unavailable is left out, as for the average.
- **Last** is the state at the end of the window. If the source has just gone unavailable, it's the last real state it had in that window.
- Host Vitals never enables, disables or renames the source. *Stop recording the original* only adds it to the recorder's exclude list.
- For numbers, unit and device class are copied from the source; state class is `measurement`, so the aggregates get long-term statistics. Changes and time in state are `measurement` too; most common and last are text sensors without a state class.
- After a restart each aggregate shows its last value until its first window closes. That first window only covers the time since the restart.
- **Reconfigure** changes the values, the window or the state to time, and keeps the entity IDs (changing the state to time changes that sensor's name, not its ID). Dropping a value removes its sensor. Deleting the aggregate removes its sensors.

### Stop recording the original

The aggregate alone doesn't save anything: the source still writes every update. So **Stop recording the original** is ticked by default when you add an aggregate (untick it to keep recording the source; you can change it later in Reconfigure). A second screen shows exactly what will happen and asks you to confirm before anything is written.

Home Assistant reads the recorder's exclude list from YAML once, at startup; there's no way to change it while running. So Host Vitals writes its own file, `packages/host_vitals_recorder.yaml`:

```yaml
# Written by Host Vitals.
recorder:
  exclude:
    entities:
      - sensor.plug_voltage
```

This needs packages enabled in `configuration.yaml`:

```yaml
homeassistant:
  packages: !include_dir_named packages
```

Home Assistant merges the file into your own `recorder:` block: its entities are appended to any exclude list you already have, and your other recorder settings stay as they are. (Checked in Home Assistant's `merge_packages_config` and covered by a test.) Host Vitals never edits `configuration.yaml`. It only writes into an existing `packages` folder, and it won't overwrite a file there that it didn't write. When no aggregate wants an exclusion any more, or you remove Host Vitals, the file is deleted.

**Restart Home Assistant** after a change. Until then, a Repairs entry reminds you and lists the sensors the recorder is still recording; it checks the running recorder's own filter, so it goes away only once the exclusion really applies. Before restarting you can use **Developer tools → YAML → Check configuration**.

**Trade-offs, after the restart:**
- The original keeps working live for automations and dashboards, but its history graph stops. Its old history stays until the recorder purges it (`purge_keep_days`).
- **Developer tools → Statistics** flags the original as *no longer recorded* (`entity_no_longer_recorded`). Use the fix offered there to delete its old long-term statistics, or leave it (it does no harm).
- The new aggregate sensors start with empty history; nothing is copied over.

## Efficiency

This is designed to run forever in the background and cost close to nothing.

- **One executor job per poll.** Each poll reads about ten small files from `/proc` (kernel memory, not the disk) and does a little arithmetic. On a desktop CPU that takes about 0.3 ms. On the Green's Cortex-A55 expect a few ms once a minute, which works out to well under 0.01 % of one core. The event loop is never blocked.
- **No discovery at runtime.** Which disks, interfaces, thermal zone and pressure files exist is worked out once at setup.
- **Slow things are polled slowly.** Disk space and DB size are refreshed every 5 minutes, whatever the poll interval.
- **The lag probe is a single timer** that fires every 5 s and compares when it ran with when it was due. There's no thread and no busy-waiting.
- **Low recorder churn.** Home Assistant only writes a state row when the displayed value changes. Values are rounded to the coarsest useful step (whole percent for memory and swap, whole MiB, half degrees), there are no state attributes, and the extras are off by default. Every rate is averaged over the full interval from cumulative kernel counters, so the default 60 s interval loses resolution but never misses activity. As a rough guide, the default sensors on one disk and one interface produce at most about 33,000 small rows a day, and fewer when the system is idle. Raise the interval to cut that further.
- **No dependencies.** It's pure Python standard library, and `requirements` is empty.

## Security

- No web UI of its own, no listening sockets, no outbound connections, no cloud. `iot_class: local_polling`.
- Read-only, with one exception. It opens files under `/proc` and `/sys/class/thermal`, and calls `statvfs`/`stat` on `/config` and the recorder DB. The reports make read-only `SELECT`s and read-only Supervisor API calls using the access Home Assistant Core already has. The one thing it writes is `packages/host_vitals_recorder.yaml`, and only after you confirm it for an aggregate (see above). It never deletes, prunes or changes anything else.
- It needs no add-on, no privileged access and no protection-mode changes.

## Does a custom component see the right data?

Yes. On HA OS, Home Assistant Core runs in a container on the same kernel and in the host network namespace. `/proc/stat`, `/proc/diskstats`, `/proc/meminfo`, `/proc/pressure/*` and `/proc/net/dev` are not namespaced, so they show the whole host, including the eMMC and the microSD card.

## Install

**Upgrading from Disk Wait:** this integration used to be called Disk Wait (`disk_wait`).
1. Remove *Disk Wait* under **Settings → Devices & services**, then remove it in HACS and restart.
2. Install Host Vitals as below and add it again.

Do step 1 first. The new sensors then get the same entity IDs, so history, graphs and long-term statistics carry on. Automations that call `disk_wait.recorder_report` or `disk_wait.storage_report` need changing to `host_vitals.…`.

**HACS:** HACS → ⋮ → Custom repositories → add `https://github.com/GarbledMess/host-vitals` as type *Integration*. Then install *Host Vitals* and restart Home Assistant.

**Manual:** copy `custom_components/host_vitals` into `/config/custom_components/` and restart Home Assistant.

Then go to **Settings → Devices & services → Add integration → Host Vitals**. The form pre-selects the disk that holds `/config` and the interface with the default route. On a Home Assistant Green the eMMC is usually `mmcblk0` and a microSD card `mmcblk1`. Pick both to compare. You can change any of this later with **Configure**.

**Icon:** the integration ships its own icon and logo in `custom_components/host_vitals/brand/`. Home Assistant 2026.3 and later shows them under **Settings → Devices & services** with no extra setup; a browser refresh may be needed after updating. HACS's own list still loads icons from `brands.home-assistant.io`, so it shows a placeholder there.

## Reading the numbers

Rate sensors show *unknown* for the first interval after start-up, while a baseline is taken.

A sluggish moment caused by the disk usually looks like this, all at the same time:

- Event loop lag jumps.
- I/O pressure (some) rises well above a few percent.
- Disk busy goes near 100 %.
- Write latency spikes to hundreds of ms.

If the loop lags while I/O stays quiet, compare Home Assistant CPU and CPU pressure, which point at a busy integration. Memory pressure and swap activity point at running out of RAM.

## Development

```sh
pip install pytest-homeassistant-custom-component
pytest
```
