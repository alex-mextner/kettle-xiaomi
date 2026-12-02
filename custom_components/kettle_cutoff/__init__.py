"""Adaptive kettle cutoff for Home Assistant: wires entities to custom_components/kettle_cutoff/runtime.py.

What it is: a YAML-configured integration (`kettle_cutoff:` in a package file, see README.md) that stops a kettle on a
smart plug at about the target temperature. The decisions live in core.py (pure), the orchestration in runtime.py;
this file only translates Home Assistant events and services into those calls.
Reached at runtime through Home Assistant's own integration loader (domain `kettle_cutoff`).
Invariants: no notifications; the plug is always switched back on after a pulse; state of the learning survives
restarts (Store); sensors are plain states (sensor.kettle_cutoff_*) so a dashboard can show them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any

import voluptuous as vol
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from . import core
from .runtime import PlugRestoreError, Runtime, to_float

_LOGGER = logging.getLogger(__name__)

DOMAIN = "kettle_cutoff"
STORAGE_VERSION = 1
RESTORE_ATTEMPTS = 5
RESTORE_PAUSE_S = 3.0
RESTORE_CONFIRM_S = 4.0

CONF_PLUG = "plug"
CONF_POWER = "power"
CONF_TEMPERATURE = "temperature"
CONF_TARGET = "target"
CONF_TARGET_ENTITY = "target_entity"
CONF_STATUS = "status"
CONF_ENABLED_ENTITY = "enabled_entity"
CONF_PULSE_SECONDS = "pulse_seconds"

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_PLUG): cv.entity_id,
                vol.Required(CONF_POWER): cv.entity_id,
                vol.Required(CONF_TEMPERATURE): cv.entity_id,
                vol.Optional(CONF_TARGET, default=75): vol.All(vol.Coerce(float), vol.Range(min=30, max=99)),
                vol.Optional(CONF_STATUS): cv.entity_id,
                vol.Optional(CONF_TARGET_ENTITY): cv.entity_id,
                vol.Optional(CONF_ENABLED_ENTITY): cv.entity_id,
                vol.Optional(CONF_PULSE_SECONDS, default=2): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=60)),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

SENSORS = {
    "state": ("State", None),
    "lead": ("Lead (learned coasting time)", "s"),
    "rate": ("Heating rate", "°C/s"),
    "estimate": ("Estimated water temperature", "°C"),
    "last_peak": ("Last peak", "°C"),
    "last_error": ("Last peak minus target", "°C"),
    "accepted_cycles": ("Cycles learned from", None),
}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    conf = config.get(DOMAIN)
    if conf is None:
        return True
    plug, power, temp = conf[CONF_PLUG], conf[CONF_POWER], conf[CONF_TEMPERATURE]
    status_entity = conf.get(CONF_STATUS)
    target_entity = conf.get(CONF_TARGET_ENTITY)
    enabled_entity = conf.get(CONF_ENABLED_ENTITY)
    pulse_s = conf[CONF_PULSE_SECONDS]

    store: Store = Store(hass, STORAGE_VERSION, DOMAIN)
    saved = await store.async_load() or {}
    params = core.Params(target=conf[CONF_TARGET])
    controller = core.Controller(params, saved)
    our_contexts: deque[str] = deque(maxlen=50)

    def num(entity_id: str | None) -> Any:
        st = hass.states.get(entity_id) if entity_id else None
        return None if st is None or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) else st.state

    async def plug_is_on(timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if hass.states.is_state(plug, STATE_ON):
                return True
            await asyncio.sleep(0.5)
        return hass.states.is_state(plug, STATE_ON)

    async def do_pulse() -> None:
        ctx = Context()
        our_contexts.append(ctx.id)
        off_error: Exception | None = None
        try:
            await hass.services.async_call("switch", "turn_off", {"entity_id": plug}, blocking=True, context=ctx)
        except Exception as err:
            off_error = err
            _LOGGER.warning("switching the plug off reported an error", exc_info=True)
        await asyncio.sleep(pulse_s)
        for attempt in range(RESTORE_ATTEMPTS):
            ctx2 = Context()
            our_contexts.append(ctx2.id)
            try:
                await hass.services.async_call(
                    "switch", "turn_on", {"entity_id": plug}, blocking=True, context=ctx2
                )
                if await plug_is_on(RESTORE_CONFIRM_S):
                    break
                _LOGGER.warning("the plug is not on after turn_on (attempt %d)", attempt + 1)
            except Exception:
                _LOGGER.warning("switching the plug back on failed (attempt %d)", attempt + 1, exc_info=True)
            await asyncio.sleep(RESTORE_PAUSE_S)
        else:
            if off_error is not None:
                raise off_error  # the cut itself failed: report that first (the caller also keeps restoring)
            raise PlugRestoreError(plug)
        if off_error is not None:
            raise off_error

    async def do_restore() -> None:
        """Bring the plug back on after a failed pulse (called by the runtime until it works)."""
        if hass.states.is_state(plug, STATE_ON):
            return
        ctx = Context()
        our_contexts.append(ctx.id)
        await hass.services.async_call("switch", "turn_on", {"entity_id": plug}, blocking=True, context=ctx)
        if not await plug_is_on(RESTORE_CONFIRM_S):
            raise PlugRestoreError(plug)

    async def do_poll() -> None:
        # blocking: the next poll starts only after this one finished (each one may open a BLE connection)
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": temp}, blocking=True
        )

    def publish(snap: dict[str, Any]) -> None:
        for key, (name, unit) in SENSORS.items():
            attrs: dict[str, Any] = {"friendly_name": f"Kettle cutoff {name}"}
            if unit:
                attrs["unit_of_measurement"] = unit
            if key == "state" and snap.get("last_record"):
                attrs["last_cycle"] = snap["last_record"]
            value = snap.get(key)
            hass.states.async_set(f"sensor.kettle_cutoff_{key}", "unknown" if value is None else value, attrs)

    def schedule(delay: float, cb) -> Any:
        handle = hass.loop.call_later(delay, cb)
        return handle.cancel

    def save(state: dict[str, Any]) -> None:
        store.async_delay_save(lambda: state, 1.0)

    runtime = Runtime(
        controller,
        clock=time.time,
        schedule=schedule,
        spawn=lambda coro: hass.async_create_task(coro),
        pulse=do_pulse,
        poll=do_poll,
        restore=do_restore,
        expect_status=status_entity is not None,
        publish=publish,
        save=save,
        enabled=lambda: enabled_entity is None or hass.states.is_state(enabled_entity, STATE_ON),
    )

    @callback
    def temperature_event(event: Event) -> None:
        new = event.data.get("new_state")
        if new is not None:
            runtime.on_temperature(new.state)

    @callback
    def power_event(event: Event) -> None:
        new = event.data.get("new_state")
        if new is not None:
            runtime.on_power(new.state)

    @callback
    def plug_event(event: Event) -> None:
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if old is None or old.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return  # coming back from unavailable is not a switch by hand
        ours = event.context is not None and event.context.id in our_contexts
        runtime.on_plug(new.state == STATE_ON, ours)

    @callback
    def enabled_event(event: Event) -> None:
        runtime.on_enabled_changed()

    @callback
    def status_event(event: Event) -> None:
        new = event.data.get("new_state")
        if new is not None:
            runtime.on_status(new.state)

    @callback
    def target_event(event: Event) -> None:
        new = event.data.get("new_state")
        if new is not None:
            runtime.on_target(new.state)

    async def reset_service(call: ServiceCall) -> None:
        runtime.reset_learning()

    hass.services.async_register(DOMAIN, "reset_learning", reset_service)

    @callback
    def start(_event: Event | None = None) -> None:
        # State changes AND same-value reports: a frozen sensor shows up as silence, a live one as reports.
        async_track_state_change_event(hass, [temp], temperature_event)
        async_track_state_report_event(hass, [temp], temperature_event)
        async_track_state_change_event(hass, [power], power_event)
        async_track_state_change_event(hass, [plug], plug_event)
        if status_entity:
            async_track_state_change_event(hass, [status_entity], status_event)
            async_track_state_report_event(hass, [status_entity], status_event)
        if enabled_entity:
            async_track_state_change_event(hass, [enabled_entity], enabled_event)
        if target_entity:
            async_track_state_change_event(hass, [target_entity], target_event)
            runtime.on_target(num(target_entity))
        temp_state = hass.states.get(temp)
        age = 0.0 if temp_state is None else max(time.time() - temp_state.last_changed.timestamp(), 0.0)
        runtime.start(to_float(num(power)), to_float(num(temp)), age)
        _LOGGER.info("kettle_cutoff started: lead=%.1f s, %d learned cycles", controller.lead, controller.n_accepted)

    if hass.is_running:
        start()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start)
    return True
