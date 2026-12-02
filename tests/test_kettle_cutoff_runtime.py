"""Offline tests for the runtime glue: virtual clock, no Home Assistant, no real timers."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "kettle_cutoff"))

import core
import runtime


class World:
    """Virtual clock + timer wheel + recorded side effects."""

    def __init__(self):
        self.now = 1000.0
        self.timers = []  # (when, seq, cb)
        self.seq = 0
        self.calls = []
        self.published = []
        self.saved = []
        self.enabled = True
        self.tasks = []

    def clock(self):
        return self.now

    def schedule(self, delay, cb):
        self.seq += 1
        item = [self.now + delay, self.seq, cb, True]
        self.timers.append(item)

        def cancel():
            item[3] = False

        return cancel

    def spawn(self, coro):
        self.tasks.append(coro)

    async def pulse(self):
        self.calls.append(("pulse", self.now))

    async def poll(self):
        self.calls.append(("poll", self.now))

    def run_until(self, t):
        while True:
            live = [x for x in self.timers if x[3] and x[0] <= t]
            if not live:
                break
            item = min(live, key=lambda x: (x[0], x[1]))
            item[3] = False
            self.now = max(self.now, item[0])
            item[2]()
            self.flush()
        self.now = t
        self.flush()

    def flush(self):
        tasks, self.tasks = self.tasks, []
        for coro in tasks:
            asyncio.run(coro)


def make(world, **kw):
    ctrl = core.Controller()
    rt = runtime.Runtime(
        ctrl,
        clock=world.clock,
        schedule=world.schedule,
        spawn=world.spawn,
        pulse=world.pulse,
        poll=world.poll,
        publish=world.published.append,
        save=world.saved.append,
        enabled=lambda: world.enabled,
        **kw,
    )
    return ctrl, rt


class RuntimeTests(unittest.TestCase):
    def test_blind_start_cuts_by_timer_without_any_reading(self):
        w = World()
        _, rt = make(w)
        rt.on_temperature("69")  # frozen sensor value from long ago
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 30)
        pulses = [c for c in w.calls if c[0] == "pulse"]
        self.assertEqual(len(pulses), 1, "model-only cut right at the start (69 + coasting is at the target)")

    def test_disabled_suspends_cutting_and_resumes_when_enabled(self):
        w = World()
        ctrl, rt = make(w)
        w.enabled = False
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 30)
        self.assertFalse([c for c in w.calls if c[0] == "pulse"])
        self.assertEqual(ctrl.phase, core.HEATING, "no cut was made, so the cycle is still heating")
        w.enabled = True
        rt.on_enabled_changed()
        w.run_until(w.now + 5)
        self.assertEqual(len([c for c in w.calls if c[0] == "pulse"]), 1, "re-enabling resumes the running heating")

    def test_polling_runs_only_while_active(self):
        w = World()
        ctrl, rt = make(w)
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        w.run_until(w.now + 10)
        polls = [c for c in w.calls if c[0] == "poll"]
        self.assertGreaterEqual(len(polls), 8, "about one poll per second while heating")
        ctrl.phase = core.IDLE
        ctrl.cyc = None
        rt._after()
        n = len([c for c in w.calls if c[0] == "poll"])
        w.run_until(w.now + 30)
        self.assertEqual(len([c for c in w.calls if c[0] == "poll"]), n, "polling stops when idle")

    def test_garbage_values_are_ignored(self):
        w = World()
        ctrl, rt = make(w)
        for v in ("unavailable", "unknown", "", None, "nan", "inf"):
            rt.on_temperature(v)
            rt.on_power(v)
        self.assertEqual(ctrl.phase, core.IDLE)
        self.assertIsNone(ctrl.last_value)

    def test_pulse_exception_does_not_break_the_runtime(self):
        w = World()

        async def bad():
            raise RuntimeError("plug unreachable")

        ctrl, rt = make(w)
        rt._pulse = bad
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 30)
        self.assertFalse(rt._pulsing)
        self.assertEqual(ctrl.cyc.reject, "pulse_failed", "a cycle whose pulse failed is never learned from")
        self.assertGreaterEqual(len([c for c in w.calls if c[0] == "poll"]), 1)

    def test_state_is_saved_when_a_cycle_closes(self):
        w = World()
        _, rt = make(w)
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        w.run_until(w.now + 5)
        rt.on_plug(False, ours=False)  # someone pulled the plug: the cycle is closed, not learned
        self.assertTrue(w.saved)
        self.assertEqual(w.saved[-1]["n_accepted"], 0)

    def test_plug_events_around_our_pulse_do_not_poison_learning(self):
        w = World()
        ctrl, rt = make(w)
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 26)  # the model-only cut comes after the 25 s grace period and the pulse ran
        self.assertEqual(ctrl.phase, core.MEASURING)
        rt.on_plug(False, ours=False)  # device reports the off state without our context
        rt.on_plug(True, ours=False)
        self.assertEqual(ctrl.cyc.reject, "")

    def test_measure_extension_does_not_spin_the_timer(self):
        w = World()
        ctrl, rt = make(w)
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        ctrl.phase = core.MEASURING
        ctrl.cyc.t_cut = w.now
        ctrl.cyc.reports = [(w.now + 10, 60.0), (w.now + 60, 70.0), (w.now + 110, 74.0), (w.now + 119, 75.0)]
        rt._after()
        ticks = []
        real_tick = ctrl.on_tick
        ctrl.on_tick = lambda t: (ticks.append(t), real_tick(t))[1]
        w.run_until(w.now + 121)  # at the end the reading is still the maximum: extension
        self.assertLess(len(ticks), 6, "no busy loop while waiting for the extension")
        w.run_until(w.now + 200)
        self.assertEqual(ctrl.phase, core.IDLE)

    def test_start_respects_a_disabled_cutoff(self):
        w = World()
        ctrl, rt = make(w)
        w.enabled = False
        rt.start(power_w=1650.0, temperature=69.0)
        w.run_until(w.now + 10)
        self.assertFalse([c for c in w.calls if c[0] == "pulse"])
        self.assertEqual(ctrl.phase, core.HEATING)

    def test_failed_restore_does_not_mark_the_cycle_failed(self):
        w = World()

        async def restore_fails():
            raise runtime.PlugRestoreError("switch.x")

        ctrl, rt = make(w)
        rt._pulse = restore_fails
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 30)
        self.assertEqual(ctrl.cyc.reject, "", "the water was stopped, so the peak is still informative")

    def test_cut_while_the_previous_pulse_is_restoring_is_delayed_not_lost(self):
        w = World()
        ctrl, rt = make(w)
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        rt._pulsing = True  # an earlier pulse is still bringing the plug back
        w.run_until(w.now + 30)
        rt._pulsing = False
        self.assertEqual(ctrl.cyc.reject, "pulse_delayed")
        self.assertTrue(rt._pulse_queued, "the delayed pulse is not dropped")

    def test_failed_restore_is_retried_until_the_plug_is_on(self):
        w = World()
        attempts = []

        async def restore_fails():
            raise runtime.PlugRestoreError("switch.x")

        async def restore():
            attempts.append(w.now)
            if len(attempts) < 3:
                raise RuntimeError("still down")

        ctrl, rt = make(w, restore=restore)
        rt._pulse = restore_fails
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 200)
        self.assertEqual(len(attempts), 3, "retried every 30 s until it worked, then stopped")
        self.assertEqual(ctrl.phase, core.IDLE)

    def test_manual_off_stops_restore_retries_but_an_old_manual_off_does_not_block_a_new_chain(self):
        w = World()
        attempts = []

        async def restore_fails():
            raise runtime.PlugRestoreError("switch.x")

        async def restore():
            attempts.append(w.now)
            raise RuntimeError("still down")

        _, rt = make(w, restore=restore)
        rt.on_plug(False, ours=False)  # an old, unrelated manual off: nothing pending, nothing to cancel
        rt._pulse = restore_fails
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 60)
        self.assertGreaterEqual(len(attempts), 1, "the old manual off did not block the retry chain")
        n = len(attempts)
        w.now += 20  # past the grace window of our own attempts
        rt.on_plug(False, ours=False)  # now the user really switches it off
        w.run_until(w.now + 200)
        self.assertEqual(len(attempts), n, "retries stopped")

    def test_a_hanging_pulse_still_gets_the_plug_restored(self):
        w = World()
        restored = []

        async def hangs():
            await asyncio.sleep(10_000)

        async def restore():
            restored.append(w.now)

        _, rt = make(w, restore=restore)
        rt.PULSE_TIMEOUT_S = 0.05
        rt._pulse = hangs
        rt.on_temperature("69")
        w.now += 3000
        rt.on_power("1650")
        w.run_until(w.now + 30)
        self.assertTrue(restored, "after the timeout the plug is restored")

    def test_with_a_status_entity_the_first_seconds_wait_for_the_status(self):
        w = World()
        ctrl, rt = make(w, expect_status=True)
        rt.on_temperature("80")
        w.now += 100
        rt.on_power("1650")
        self.assertEqual(ctrl.phase, core.HEATING, "no cut before the status had a chance to arrive")
        rt.on_status("heat_to_set")
        w.run_until(w.now + 20)
        self.assertFalse([c for c in w.calls if c[0] == "pulse"], "the kettle's own mode is left alone")

    def test_waiting_for_the_status_does_not_make_the_cycle_unlearnable(self):
        w = World()
        ctrl, rt = make(w, expect_status=True)
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        rt.on_status("heating")
        self.assertEqual(ctrl.cyc.reject, "")

    def test_polls_never_overlap(self):
        w = World()
        started = []
        _, rt = make(w)

        async def slow_poll():
            started.append(w.now)

        rt._poll = slow_poll
        rt._polling = True  # a poll is still running
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        w.run_until(w.now + 5)
        self.assertEqual(started, [], "no new poll while one is in flight")

    def test_power_back_from_unavailable_mid_heat_is_not_learned(self):
        w = World()
        ctrl, rt = make(w)
        rt.on_temperature("30")
        rt.on_power("unavailable")
        w.now += 20
        rt.on_power("1650")
        self.assertTrue(ctrl.cyc.restarted)

    def test_no_polling_while_the_cutoff_is_disabled(self):
        w = World()
        _, rt = make(w)
        w.enabled = False
        rt.on_temperature("30")
        w.now += 100
        rt.on_power("1650")
        w.run_until(w.now + 10)
        self.assertEqual([c for c in w.calls if c[0] == "poll"], [])

    def test_queued_pulse_runs_after_the_first_one(self):
        w = World()
        ctrl, rt = make(w)
        order = []

        async def pulse():
            order.append("start")
            if len(order) == 1:
                rt._handle([("cut", "again")])  # a second cut arrives while the first pulse is in flight
            order.append("end")

        rt._pulse = pulse
        ctrl.phase = core.MEASURING
        ctrl.cyc = core.Cycle(t0=0.0, T0=30.0, T0_source="fresh")
        ctrl.cyc.t_cut = 1.0
        w.spawn(rt._do_pulse())
        w.flush()
        w.flush()
        self.assertEqual(order, ["start", "end", "start", "end"])

    def test_snapshot_has_the_dashboard_fields(self):
        w = World()
        _, rt = make(w)
        snap = rt.snapshot()
        for key in ("state", "lead", "rate", "estimate", "accepted_cycles", "last_peak", "last_error"):
            self.assertIn(key, snap)


if __name__ == "__main__":
    unittest.main()
