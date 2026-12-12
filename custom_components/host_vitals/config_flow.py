"""Config and options flow: pick the disk(s) to watch and the poll interval."""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import ATTR_FRIENDLY_NAME
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from . import proc
from .excludes import CONF_EXCLUDE_SOURCE, FILE_NAME, PACKAGES_DIR
from .aggregate import (
    ALL_STATS,
    CONF_DEVICE_CLASS,
    CONF_KIND,
    CONF_NAME,
    CONF_PRECISION,
    CONF_SOURCE,
    CONF_STATS,
    CONF_TARGET,
    CONF_UNIT,
    CONF_WINDOW,
    COUNTER_STATE_CLASSES,
    DEFAULT_STAT,
    DEFAULT_WINDOW,
    KIND_NUMBER,
    KIND_STATE,
    STAT_TIME_IN,
    STATS_FOR,
    SUBENTRY_AGGREGATE,
    WINDOWS,
    decimals,
    default_target,
    known_states,
    parse,
    source_kind,
    stat_label,
)
from .savings import candidate_line, report_figure, savings_text
from .const import (
    CONF_DISKS,
    CONF_INTERFACES,
    CONF_REPAIRS,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)


def _discover() -> tuple[list[str], str | None, list[str], str | None]:
    return proc.list_disks(), proc.find_data_disk(), proc.list_nets(), proc.default_net()


def _multi(options: list[str]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            multiple=True,
            custom_value=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _schema(
    disks: list[str],
    default_disks: list[str],
    nets: list[str],
    default_nets: list[str],
    interval: int,
    repairs: bool = True,
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_DISKS, default=default_disks): _multi(disks),
            vol.Optional(CONF_INTERFACES, default=default_nets): _multi(nets),
            vol.Required(CONF_SCAN_INTERVAL, default=interval): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL,
                    max=MAX_SCAN_INTERVAL,
                    step=5,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Required(CONF_REPAIRS, default=repairs): selector.BooleanSelector(),
        }
    )


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    return {
        CONF_DISKS: [d.strip() for d in user_input[CONF_DISKS] if d.strip()],
        CONF_INTERFACES: [n.strip() for n in user_input.get(CONF_INTERFACES, []) if n.strip()],
        CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
        CONF_REPAIRS: bool(user_input.get(CONF_REPAIRS, True)),
    }


class HostVitalsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        disks, data_disk, nets, default_net = await self.hass.async_add_executor_job(
            _discover
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean(user_input)
            if data[CONF_DISKS]:
                return self.async_create_entry(title="Host Vitals", data=data)
            errors[CONF_DISKS] = "no_disks"
        default = [data_disk] if data_disk else disks[:1]
        return self.async_show_form(
            step_id="user",
            data_schema=_schema(
                disks,
                default,
                nets,
                [default_net] if default_net else [],
                DEFAULT_SCAN_INTERVAL,
            ),
            errors=errors,
            description_placeholders={"data_disk": data_disk or "unknown"},
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return HostVitalsOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_AGGREGATE: AggregateSubentryFlow}


class HostVitalsOptionsFlow(OptionsFlow):
    """Configure: a menu with the settings and the on-demand reports.

    Reports run here and show their result in the dialog. They don't post
    notifications (alerts still go to Repairs and the Health sensor).
    """

    _task: asyncio.Task[dict[str, Any]] | None = None
    _report: str = ""
    _error: str = ""
    _hours: int = 24

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=self._menu())

    def _menu(self) -> list[str]:
        options = ["recorder_report"]
        if "hassio" in self.hass.config.components:
            options.append("storage_report")
        return [*options, "settings"]

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        disks, data_disk, nets, _ = await self.hass.async_add_executor_job(_discover)
        current = {**self.config_entry.data, **self.config_entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean(user_input)
            if data[CONF_DISKS]:
                return self.async_create_entry(data=data)
            errors[CONF_DISKS] = "no_disks"
        chosen = current.get(CONF_DISKS, [])
        chosen_nets = current.get(CONF_INTERFACES, [])
        return self.async_show_form(
            step_id="settings",
            data_schema=_schema(
                sorted(set(disks) | set(chosen)),
                chosen,
                sorted(set(nets) | set(chosen_nets)),
                chosen_nets,
                current.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                current.get(CONF_REPAIRS, True),
            ),
            errors=errors,
            description_placeholders={"data_disk": data_disk or "unknown"},
        )

    # ------------------------------------------------------------ reports

    async def async_step_recorder_report(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="recorder_report",
                data_schema=vol.Schema(
                    {
                        vol.Required("hours", default=self._hours): selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=1, max=720, unit_of_measurement="h",
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        ),
                    }
                ),
            )
        from .services import run_recorder_report  # noqa: PLC0415

        self._hours = int(user_input["hours"])
        self._task = self.hass.async_create_task(
            run_recorder_report(self.hass, self._hours, 15, notify=False)
        )
        return await self.async_step_recorder_running()

    async def async_step_recorder_running(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .reports import recorder_markdown  # noqa: PLC0415

        return self._progress("recorder_running", recorder_markdown)

    async def async_step_storage_report(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .services import run_storage_report  # noqa: PLC0415

        self._task = self.hass.async_create_task(
            run_storage_report(self.hass, 0, notify=False)
        )
        return await self.async_step_storage_running()

    async def async_step_storage_running(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .reports import storage_markdown  # noqa: PLC0415

        return self._progress("storage_running", storage_markdown)

    def _progress(self, step_id: str, render: Any) -> ConfigFlowResult:
        task = self._task
        assert task is not None
        if not task.done():
            return self.async_show_progress(
                step_id=step_id, progress_action=step_id, progress_task=task
            )
        self._task = None
        try:
            self._report = render(task.result())
        except HomeAssistantError as err:
            self._error = str(err)
            return self.async_show_progress_done(next_step_id="report_failed")
        return self.async_show_progress_done(next_step_id="report")

    async def async_step_report(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="report",
            menu_options=[*self._menu(), "close"],
            description_placeholders={"report": self._report},
        )

    async def async_step_report_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(reason="report_failed", description_placeholders={"error": self._error})

    async def async_step_close(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_abort(reason="closed")


# ---------------------------------------------------------------- aggregates


def _stats_selector(kind: str) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(STATS_FOR[kind]),
            multiple=True,
            mode=selector.SelectSelectorMode.LIST,
            translation_key="stats",
        )
    )


def _window_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[str(w) for w in WINDOWS],
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key="window",
        )
    )


def _target_selector(options: list[str]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            custom_value=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _title(name: str, stats: list[str], window: int, target: str | None = None) -> str:
    chosen = ", ".join(stat_label(s, target) for s in ALL_STATS if s in stats)
    return f"{name}: {chosen} per {window} min"


class AggregateSubentryFlow(ConfigSubentryFlow):
    """Add or change one aggregate.

    Add: pick the source, then the values that fit it (average/min/max for
    a number; most common/last/changes/time in state for anything else),
    the window, and whether to stop recording the original.
    """

    _pending: dict[str, Any]

    def _report(self) -> dict[str, Any] | None:
        from .services import LAST_RECORDER_REPORT  # noqa: PLC0415

        return self.hass.data.get(LAST_RECORDER_REPORT)

    def _candidates(self) -> tuple[list[str], str]:
        from .reports import aggregate_candidates  # noqa: PLC0415

        report = self._report()
        if not report:
            return [], "Run the recorder report first to see which entities write the most."
        found = aggregate_candidates(self.hass, report["top"])
        if not found:
            return [], "The last recorder report found no noisy entities without an aggregate."
        lines = "\n".join(
            candidate_line(
                c["entity_id"], c["rows_per_day"],
                [DEFAULT_STAT[c.get("kind", KIND_NUMBER)]], DEFAULT_WINDOW,
            )
            for c in found
        )
        return [c["entity_id"] for c in found], f"Noisy entities from the last recorder report:\n{lines}"

    def _data(self) -> dict[str, Any]:
        """The aggregate's settings: pending on top of the saved ones."""
        if self.source == "reconfigure":
            return {**self._get_reconfigure_subentry().data, **self._pending}
        return self._pending

    def _savings(self, exclude: bool | None = None) -> str:
        """The rows-a-day comparison for the pending settings.

        ``exclude`` overrides the pending tickbox: the confirm screen shows
        the saving as it will be once the file is approved.
        """
        current = None
        if self.source == "reconfigure":
            data = self._get_reconfigure_subentry().data
            current = (list(data[CONF_STATS]), int(data[CONF_WINDOW]))
        source = self._data()[CONF_SOURCE]
        return savings_text(
            source,
            self._pending[CONF_STATS],
            self._pending[CONF_WINDOW],
            bool(self._pending.get(CONF_EXCLUDE_SOURCE)) if exclude is None else exclude,
            report_figure(self._report(), source),
            current,
        )

    def _check_source(self, entity_id: str) -> str | None:
        state = self.hass.states.get(entity_id)
        if state is None:
            return "source_missing"
        if any(
            sub.data.get(CONF_SOURCE) == entity_id
            for sub in self._get_entry().subentries.values()
            if sub.subentry_type == SUBENTRY_AGGREGATE
        ):
            return "already_aggregated"
        kind = source_kind(state)
        if kind is None:
            return "source_unknown"
        if kind == KIND_NUMBER and state.attributes.get("state_class") in COUNTER_STATE_CLASSES:
            return "source_counter"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 1: the source."""
        errors: dict[str, str] = {}
        candidates, hint = self._candidates()
        if user_input is not None:
            source = user_input[CONF_SOURCE]
            if error := self._check_source(source):
                errors[CONF_SOURCE] = error
            else:
                state = self.hass.states.get(source)
                assert state is not None
                kind = source_kind(state)
                self._pending = {
                    CONF_SOURCE: source,
                    CONF_KIND: kind,
                    CONF_NAME: state.attributes.get(ATTR_FRIENDLY_NAME) or source,
                    CONF_EXCLUDE_SOURCE: False,
                }
                if kind == KIND_NUMBER:
                    self._pending |= {
                        CONF_UNIT: state.attributes.get("unit_of_measurement"),
                        CONF_DEVICE_CLASS: state.attributes.get("device_class"),
                        CONF_PRECISION: min(decimals(state.state), 6)
                        if parse(state.state) is not None
                        else 0,
                    }
                    return await self.async_step_numeric()
                return await self.async_step_states()
        suggested = (user_input or {}).get(CONF_SOURCE) or (candidates[0] if candidates else None)
        source_key = (
            vol.Required(CONF_SOURCE, default=suggested)
            if suggested
            else vol.Required(CONF_SOURCE)
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({source_key: selector.EntitySelector()}),
            errors=errors,
            description_placeholders={"candidates": hint},
        )

    # The value screens: one for numbers, one for states. Add and Change
    # aggregate share them; Change starts from the saved settings.

    def _values_schema(self, kind: str, defaults: dict[str, Any]) -> vol.Schema:
        fields: dict[Any, Any] = {
            vol.Required(
                CONF_STATS, default=list(defaults.get(CONF_STATS, [DEFAULT_STAT[kind]]))
            ): _stats_selector(kind),
        }
        if kind == KIND_STATE:
            state = self.hass.states.get(self._data()[CONF_SOURCE])
            options = known_states(state) if state is not None else []
            target = defaults.get(CONF_TARGET) or (default_target(state) if state else None)
            if target and target not in options:
                options.append(target)
            key = (
                vol.Optional(CONF_TARGET, default=target) if target else vol.Optional(CONF_TARGET)
            )
            fields[key] = _target_selector(options)
        fields[vol.Required(CONF_WINDOW, default=str(defaults.get(CONF_WINDOW, DEFAULT_WINDOW)))] = (
            _window_selector()
        )
        fields[vol.Required(CONF_EXCLUDE_SOURCE, default=defaults.get(CONF_EXCLUDE_SOURCE, True))] = (
            selector.BooleanSelector()
        )
        return vol.Schema(fields)

    def _read_values(self, kind: str, user_input: dict[str, Any]) -> dict[str, str]:
        """Copy the screen's values into ``_pending``; return any errors."""
        stats = [s for s in STATS_FOR[kind] if s in user_input.get(CONF_STATS, [])]
        if not stats:
            return {CONF_STATS: "no_stats"}
        values: dict[str, Any] = {
            CONF_STATS: stats,
            CONF_WINDOW: int(user_input[CONF_WINDOW]),
            CONF_EXCLUDE_SOURCE: bool(user_input.get(CONF_EXCLUDE_SOURCE)),
        }
        if kind == KIND_STATE:
            target = str(user_input.get(CONF_TARGET) or "").strip()
            if STAT_TIME_IN in stats and not target:
                return {CONF_TARGET: "no_target"}
            values[CONF_TARGET] = target or None
        self._pending |= values
        return {}

    async def _values_step(
        self, step_id: str, kind: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        if not hasattr(self, "_pending"):  # Change aggregate starts here
            self._pending = {}
        errors: dict[str, str] = {}
        saved: dict[str, Any] = {}
        if self.source == "reconfigure":
            saved = dict(self._get_reconfigure_subentry().data)
            saved[CONF_EXCLUDE_SOURCE] = bool(saved.get(CONF_EXCLUDE_SOURCE))
        if user_input is not None:
            errors = self._read_values(kind, user_input)
            if not errors:
                if self._pending[CONF_EXCLUDE_SOURCE] and not saved.get(CONF_EXCLUDE_SOURCE):
                    return await self.async_step_confirm_exclude()
                return await self.async_step_summary()
        data = self._data()
        placeholders = {"source": data[CONF_SOURCE], "savings": ""}
        if saved:
            placeholders["savings"] = savings_text(
                saved[CONF_SOURCE],
                list(saved[CONF_STATS]),
                int(saved[CONF_WINDOW]),
                saved[CONF_EXCLUDE_SOURCE],
                report_figure(self._report(), saved[CONF_SOURCE]),
            )
        if kind == KIND_STATE and (state := self.hass.states.get(data[CONF_SOURCE])):
            placeholders["state"] = state.state
        else:
            placeholders["state"] = "unknown"
        return self.async_show_form(
            step_id=step_id,
            data_schema=self._values_schema(kind, {**saved, **(user_input or {})}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_numeric(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2 for a number: average, min, max."""
        return await self._values_step("numeric", KIND_NUMBER, user_input)

    async def async_step_states(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2 for anything else: most common, last, changes, time in state."""
        return await self._values_step("states", KIND_STATE, user_input)

    def _finish(self) -> SubentryFlowResult:
        if self.source == "reconfigure":
            subentry = self._get_reconfigure_subentry()
            data = self._data()
            # The entry's update listener reloads it, which rebuilds the
            # sensors and rewrites the packages file if needed.
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=_title(
                    data[CONF_NAME], data[CONF_STATS], data[CONF_WINDOW], data.get(CONF_TARGET)
                ),
                data_updates=self._pending,
            )
        data = self._pending
        return self.async_create_entry(
            title=_title(data[CONF_NAME], data[CONF_STATS], data[CONF_WINDOW], data.get(CONF_TARGET)),
            data=data,
            unique_id=data[CONF_SOURCE],
        )

    async def async_step_confirm_exclude(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Explicit approval before Host Vitals writes the packages file.

        Also shows the rows-a-day comparison, as the summary step does.
        """
        if user_input is not None:
            self._pending[CONF_EXCLUDE_SOURCE] = bool(user_input.get("approve"))
            return self._finish()
        source = self._data()[CONF_SOURCE]
        return self.async_show_form(
            step_id="confirm_exclude",
            data_schema=vol.Schema(
                {vol.Required("approve", default=True): selector.BooleanSelector()}
            ),
            description_placeholders={
                "source": source,
                "path": f"{PACKAGES_DIR}/{FILE_NAME}",
                "savings": self._savings(exclude=True),
            },
        )

    async def async_step_summary(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """What the aggregate will write compared with its source, before saving."""
        if user_input is not None:
            return self._finish()
        return self.async_show_form(
            step_id="summary",
            data_schema=vol.Schema({}),
            description_placeholders={"savings": self._savings()},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change aggregate: the value screen for the source's kind."""
        kind = self._get_reconfigure_subentry().data.get(CONF_KIND, KIND_NUMBER)
        if kind == KIND_STATE:
            return await self.async_step_reconfigure_states(user_input)
        return await self._values_step("reconfigure", KIND_NUMBER, user_input)

    async def async_step_reconfigure_states(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change aggregate for a non-numeric source."""
        return await self._values_step("reconfigure_states", KIND_STATE, user_input)
