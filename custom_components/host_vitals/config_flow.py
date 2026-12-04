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
    CONF_DEVICE_CLASS,
    CONF_NAME,
    CONF_PRECISION,
    CONF_SOURCE,
    CONF_STATS,
    CONF_UNIT,
    CONF_WINDOW,
    COUNTER_STATE_CLASSES,
    DEFAULT_WINDOW,
    STAT_AVG,
    STAT_LABELS,
    STATS,
    SUBENTRY_AGGREGATE,
    WINDOWS,
    decimals,
    parse,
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


def _stats_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(STATS),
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


def _title(name: str, stats: list[str], window: int) -> str:
    chosen = ", ".join(STAT_LABELS[s] for s in STATS if s in stats)
    return f"{name}: {chosen} per {window} min"


class AggregateSubentryFlow(ConfigSubentryFlow):
    """Add or change one aggregate: a source sensor, which stats, which window."""

    _pending: dict[str, Any]

    def _report(self) -> dict[str, Any] | None:
        from .services import LAST_RECORDER_REPORT  # noqa: PLC0415

        return self.hass.data.get(LAST_RECORDER_REPORT)

    def _candidates(self) -> tuple[list[str], str]:
        from .reports import aggregate_candidates  # noqa: PLC0415

        report = self._report()
        if not report:
            return [], "Run the recorder report first to see which sensors write the most."
        found = aggregate_candidates(self.hass, report["top"])
        if not found:
            return [], "The last recorder report found no noisy numeric sensors without an aggregate."
        lines = "\n".join(
            candidate_line(c["entity_id"], c["rows_per_day"], [STAT_AVG], DEFAULT_WINDOW)
            for c in found
        )
        return [c["entity_id"] for c in found], f"Noisy sensors from the last recorder report:\n{lines}"

    def _savings(self, exclude: bool | None = None) -> str:
        """The rows-a-day comparison for the pending settings.

        ``exclude`` overrides the pending tickbox: the confirm screen shows
        the saving as it will be once the file is approved.
        """
        current = None
        if self.source == "reconfigure":
            data = self._get_reconfigure_subentry().data
            source = data[CONF_SOURCE]
            current = (list(data[CONF_STATS]), int(data[CONF_WINDOW]))
        else:
            source = self._pending[CONF_SOURCE]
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
        if state.attributes.get("state_class") in COUNTER_STATE_CLASSES:
            return "source_counter"
        if parse(state.state) is None:
            return "source_not_numeric"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        candidates, hint = self._candidates()
        if user_input is not None:
            source = user_input[CONF_SOURCE]
            stats = [s for s in STATS if s in user_input.get(CONF_STATS, [])]
            window = int(user_input[CONF_WINDOW])
            if not stats:
                errors[CONF_STATS] = "no_stats"
            elif error := self._check_source(source):
                errors[CONF_SOURCE] = error
            elif any(
                sub.data.get(CONF_SOURCE) == source
                for sub in self._get_entry().subentries.values()
                if sub.subentry_type == SUBENTRY_AGGREGATE
            ):
                errors[CONF_SOURCE] = "already_aggregated"
            else:
                state = self.hass.states.get(source)
                assert state is not None
                name = state.attributes.get(ATTR_FRIENDLY_NAME) or source
                self._pending = {
                    CONF_SOURCE: source,
                    CONF_STATS: stats,
                    CONF_WINDOW: window,
                    CONF_NAME: name,
                    CONF_UNIT: state.attributes.get("unit_of_measurement"),
                    CONF_DEVICE_CLASS: state.attributes.get("device_class"),
                    CONF_PRECISION: min(decimals(state.state), 6),
                    CONF_EXCLUDE_SOURCE: False,
                }
                if user_input.get(CONF_EXCLUDE_SOURCE):
                    return await self.async_step_confirm_exclude()
                return await self.async_step_summary()
        defaults = user_input or {}
        suggested = defaults.get(CONF_SOURCE) or (candidates[0] if candidates else None)
        source_key = (
            vol.Required(CONF_SOURCE, default=suggested)
            if suggested
            else vol.Required(CONF_SOURCE)
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    source_key: selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor")
                    ),
                    vol.Required(
                        CONF_STATS, default=defaults.get(CONF_STATS, [STAT_AVG])
                    ): _stats_selector(),
                    vol.Required(
                        CONF_WINDOW, default=str(defaults.get(CONF_WINDOW, DEFAULT_WINDOW))
                    ): _window_selector(),
                    vol.Required(
                        CONF_EXCLUDE_SOURCE, default=defaults.get(CONF_EXCLUDE_SOURCE, True)
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={"candidates": hint},
        )

    def _finish(self) -> SubentryFlowResult:
        if self.source == "reconfigure":
            subentry = self._get_reconfigure_subentry()
            # The entry's update listener reloads it, which rebuilds the
            # sensors and rewrites the packages file if needed.
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=_title(
                    subentry.data[CONF_NAME], self._pending[CONF_STATS], self._pending[CONF_WINDOW]
                ),
                data_updates=self._pending,
            )
        data = self._pending
        return self.async_create_entry(
            title=_title(data[CONF_NAME], data[CONF_STATS], data[CONF_WINDOW]),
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
        source = self._pending.get(CONF_SOURCE) or self._get_reconfigure_subentry().data[CONF_SOURCE]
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
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            stats = [s for s in STATS if s in user_input.get(CONF_STATS, [])]
            window = int(user_input[CONF_WINDOW])
            if stats:
                was = bool(subentry.data.get(CONF_EXCLUDE_SOURCE))
                now = bool(user_input.get(CONF_EXCLUDE_SOURCE))
                self._pending = {
                    CONF_STATS: stats,
                    CONF_WINDOW: window,
                    CONF_EXCLUDE_SOURCE: now,
                }
                if now and not was:
                    return await self.async_step_confirm_exclude()
                return await self.async_step_summary()
            errors[CONF_STATS] = "no_stats"
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STATS, default=list(subentry.data[CONF_STATS])): _stats_selector(),
                    vol.Required(
                        CONF_WINDOW, default=str(subentry.data[CONF_WINDOW])
                    ): _window_selector(),
                    vol.Required(
                        CONF_EXCLUDE_SOURCE,
                        default=bool(subentry.data.get(CONF_EXCLUDE_SOURCE)),
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "source": subentry.data[CONF_SOURCE],
                "savings": savings_text(
                    subentry.data[CONF_SOURCE],
                    list(subentry.data[CONF_STATS]),
                    int(subentry.data[CONF_WINDOW]),
                    bool(subentry.data.get(CONF_EXCLUDE_SOURCE)),
                    report_figure(self._report(), subentry.data[CONF_SOURCE]),
                ),
            },
        )
