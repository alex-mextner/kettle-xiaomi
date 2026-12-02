"""Glue between the pure controller (core.py) and the outside world; still no Home Assistant imports.

What it is: feeds raw events (temperature text, power, plug state, clock) into `core.Controller`, runs the
actions it returns (pulse the plug, poll the sensor), keeps the wake-up timer, publishes the numbers for the
dashboard and persists the learned state. Everything environmental (clock, timers, service calls, publishing,
storage) is injected, so tests/test_kettle_cutoff_runtime.py drives it with a virtual clock.
Reached from custom_components/kettle_cutoff/__init__.py, which supplies the Home Assistant implementations.
Invariant: an exception in a callback must never stop the plug from being restored after a pulse.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any

try:  # imported as part of the package inside Home Assistant, as a plain module from the tests
    from . import core
except ImportError:  # pragma: no cover
    import core  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)


class PlugRestoreError(Exception):
    """The plug was switched off (the water was stopped) but switching it back on failed."""


def to_float(text: Any) -> float | None:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


class Runtime:
    OURS_GRACE_S = 15.0
    RESTORE_RETRY_S = 30.0
    PULSE_TIMEOUT_S = 150.0
    POLL_TIMEOUT_S = 20.0
    RESTORE_RETRY_MAX = 20

    def __init__(
        self,
        controller: core.Controller,
        *,
        clock: Callable[[], float],
        schedule: Callable[[float, Callable[[], None]], Callable[[], None]],
        spawn: Callable[[Awaitable[None]], Any],
        pulse: Callable[[], Awaitable[None]],
        poll: Callable[[], Awaitable[None]],
        publish: Callable[[dict[str, Any]], None],
        save: Callable[[dict[str, Any]], None],
        enabled: Callable[[], bool] = lambda: True,
        restore: Callable[[], Awaitable[None]] | None = None,
        expect_status: bool = False,
        poll_every_s: float = 1.0,
        measure_poll_every_s: float = 2.0,
    ):
        self.c = controller
        self._clock = clock
        self._schedule = schedule
        self._spawn = spawn
        self._pulse = pulse
        self._poll = poll
        self._restore = restore or self._noop
        self._expect_status = expect_status
        self._restore_tries = 0
        self._restore_pending = False
        self._restore_cancelled = False
        self._publish = publish
        self._save = save
        self._enabled = enabled
        self._poll_every = poll_every_s
        self._measure_poll_every = measure_poll_every_s
        self._cancel_wake: Callable[[], None] | None = None
        self._cancel_poll: Callable[[], None] | None = None
        self._power_known = False
        self._pulsing = False
        self._pulse_queued = False
        self._polling = False
        self._ours_until = 0.0
        self._last_snapshot: dict[str, Any] | None = None
        self.last_record: dict[str, Any] | None = None

    # ------------------------------------------------------------------ inputs

    def start(self, power_w: float | None, temperature: float | None, temperature_age_s: float = 0.0) -> None:
        """Called once at startup with whatever the entities currently say."""
        self._sync_armed()
        now = self._clock()
        if temperature is not None:
            self.c.on_reading(now - max(temperature_age_s, 0.0), temperature)
        if power_w is not None:
            self._power_known = True
            self._handle(self.c.on_power(now, power_w, restarted=power_w >= self.c.p.power_on_w))
        self._after()

    def on_temperature(self, value: Any) -> None:
        v = to_float(value)
        if v is None:
            return
        self._sync_armed()
        self._handle(self.c.on_reading(self._clock(), v))
        self._after()

    def on_power(self, value: Any) -> None:
        v = to_float(value)
        if v is None:
            self._power_known = False
            return
        self._sync_armed()
        # Power coming back from unavailable while the kettle already draws full power: heating began earlier
        # than we can tell, so this cycle starts blind and is not learned from.
        restarted = not self._power_known and v >= self.c.p.power_on_w
        self._power_known = True
        was_idle = self.c.phase == core.IDLE
        now = self._clock()
        if was_idle and self._expect_status and v >= self.c.p.power_on_w:
            # The first poll of a heating brings the status too: do not cut before we know the kettle is not in a
            # mode of its own (heat to a set temperature, keep warm).
            self.c.wait_until = now + self.c.p.status_wait_s
        self._handle(self.c.on_power(now, v, restarted=restarted))
        self._after()

    def on_plug(self, is_on: bool, ours: bool) -> None:
        if not is_on and self._restore_pending and not (ours or self._pulsing or self._clock() < self._ours_until):
            self._restore_cancelled = True  # someone switched it off on purpose: stop restoring
        # A device that reports back on its own (local push) loses the service-call context, so every plug
        # change during and shortly after our own pulse counts as ours.
        self._sync_armed()
        now = self._clock()
        ours = ours or self._pulsing or now < self._ours_until
        self._handle(self.c.on_plug(now, is_on, ours))
        self._after()

    def on_status(self, value: Any) -> None:
        if isinstance(value, str) and value not in ("unavailable", "unknown"):
            self._sync_armed()
            self._handle(self.c.on_status(self._clock(), value))
            self._after()

    def on_target(self, value: Any) -> None:
        v = to_float(value)
        if v is not None and 30 <= v <= 99:
            self._handle(self.c.on_target(self._clock(), v))
            self._after()

    def reset_learning(self) -> None:
        self.c.reset_learning()
        self._save(self.c.state())
        self._after()

    # ------------------------------------------------------------------ internals

    def on_enabled_changed(self) -> None:
        """The user switched the cutoff on or off: a heating that is already running continues from here."""
        self._sync_armed()
        self._handle(self.c.on_tick(self._clock()))
        self._after()

    def _sync_armed(self) -> None:
        self.c.armed = bool(self._enabled())

    def _wake(self) -> None:
        self._cancel_wake = None
        self._sync_armed()
        self._handle(self.c.on_tick(self._clock()))
        self._after()

    def _handle(self, actions: list[tuple]) -> None:
        for act in actions:
            if act[0] == "cut":
                _LOGGER.info("cut (%s)", act[1])
                self._spawn(self._do_pulse())
            elif act[0] == "cycle_closed":
                self.last_record = act[1]
                _LOGGER.info(
                    "cycle closed: trigger=%s peak=%s accepted=%s reject=%s lead %s -> %s",
                    act[1]["trigger"], act[1]["peak"], act[1]["accepted"], act[1]["reject"],
                    act[1]["lead_used"], act[1]["lead_after"],
                )
                self._save(self.c.state())

    @staticmethod
    async def _noop() -> None:
        return None

    async def _do_pulse(self) -> None:
        if self._pulsing:
            # An earlier pulse is still bringing the plug back: do this one right after it, and do not learn from
            # this cycle (the water kept heating for a while).
            self._pulse_queued = True
            self.c.mark_reject("pulse_delayed")
            return
        self._pulsing = True
        try:
            async with asyncio.timeout(self.PULSE_TIMEOUT_S):
                await self._pulse()
        except TimeoutError:
            _LOGGER.error("the pulse took longer than %s s; making sure the plug is back on", self.PULSE_TIMEOUT_S)
            self.c.cut_failed(self._clock())
            self._restore_tries = 0
            self._restore_pending = True
            self._restore_cancelled = False
            self._schedule(1.0, self._retry_restore)
            self._after()
        except PlugRestoreError:
            _LOGGER.exception("the plug did not come back on after the pulse; will keep trying")
            self._restore_tries = 0
            self._restore_pending = True
            self._restore_cancelled = False
            self._schedule(self.RESTORE_RETRY_S, self._retry_restore)
        except Exception:
            _LOGGER.exception("pulse failed")
            self.c.cut_failed(self._clock())  # the water was not stopped: decide again, never learn from this cycle
            self._restore_tries = 0
            self._restore_pending = True  # and make sure the plug is on whatever state the failed pulse left
            self._restore_cancelled = False
            self._schedule(self.RESTORE_RETRY_S, self._retry_restore)
            self._after()
        finally:
            self._pulsing = False
            self._ours_until = self._clock() + self.OURS_GRACE_S
            if self._pulse_queued:
                self._pulse_queued = False
                if self.c.phase == core.MEASURING:  # the cycle that asked for it is still being measured
                    self._spawn(self._do_pulse())

    def _retry_restore(self) -> None:
        self._restore_tries += 1
        if self._restore_cancelled or self._restore_tries > self.RESTORE_RETRY_MAX:
            self._restore_pending = False
            return
        self._spawn(self._restore_once())

    async def _restore_once(self) -> None:
        self._ours_until = self._clock() + self.OURS_GRACE_S
        try:
            await self._restore()
            self._ours_until = self._clock() + self.OURS_GRACE_S
            self._restore_pending = False
        except Exception:
            _LOGGER.warning("plug restore retry failed", exc_info=True)
            self._schedule(self.RESTORE_RETRY_S, self._retry_restore)

    def _after(self) -> None:
        self._reschedule_wake()
        self._ensure_poll()
        snap = self.snapshot()
        if snap != self._last_snapshot:
            self._last_snapshot = snap
            self._publish(snap)

    def _reschedule_wake(self) -> None:
        if self._cancel_wake is not None:
            self._cancel_wake()
            self._cancel_wake = None
        when = self.c.next_wakeup()
        if when is not None:
            self._cancel_wake = self._schedule(max(0.0, when - self._clock()), self._wake)

    def _ensure_poll(self) -> None:
        active = self.c.phase == core.MEASURING or (self.c.phase == core.HEATING and self.c.armed)
        if active and self._cancel_poll is None:
            self._cancel_poll = self._schedule(0.0, self._poll_tick)
        elif not active and self._cancel_poll is not None:
            self._cancel_poll()
            self._cancel_poll = None

    def _poll_tick(self) -> None:
        self._cancel_poll = None
        if not (self.c.phase == core.MEASURING or (self.c.phase == core.HEATING and self.c.armed)):
            return
        self._spawn(self._safe_poll())
        every = self._poll_every if self.c.phase == core.HEATING else self._measure_poll_every
        self._cancel_poll = self._schedule(every, self._poll_tick)

    async def _safe_poll(self) -> None:
        # One request at a time: every poll may open a Bluetooth connection (the kettle beeps on each).
        if self._polling:
            return
        self._polling = True
        try:
            async with asyncio.timeout(self.POLL_TIMEOUT_S):
                await self._poll()
        except Exception:
            _LOGGER.debug("poll failed", exc_info=True)
        finally:
            self._polling = False

    def snapshot(self) -> dict[str, Any]:
        c = self.c
        rec = self.last_record
        return {
            "state": c.phase,
            "lead": round(c.lead, 1),
            "rate": None if c.rate_est is None else round(c.rate_est, 3),
            "estimate": None if c.phase != core.HEATING or c.t_hat_now is None else round(c.t_hat_now, 1),
            "accepted_cycles": c.n_accepted,
            "last_peak": None if rec is None else rec["peak"],
            "last_error": None if rec is None else rec["error"],
            "last_record": rec,
        }
