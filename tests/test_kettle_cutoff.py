"""Offline tests for the adaptive kettle cutoff core (stdlib unittest, no Home Assistant needed).

    python3 -m unittest discover -s tests -v
"""

import random
import statistics
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import kettle_cutoff_sim as sim

core = sim.core


def series(n, seed, make, ctrl=None):
    rng = random.Random(seed)
    ctrl = ctrl or core.Controller()
    out = []
    for i in range(n):
        sc = make(rng, i)
        out.append(sim.run_cycle(ctrl, sc, rng, t0=1000.0 + 2000.0 * i))
    return ctrl, out


def routine(rng, i):
    """A user who usually boils about the same amount, and sometimes much more or less."""
    sc = typical(rng, i)
    sc.mass_kg = rng.uniform(0.5, 1.7) if rng.random() < 0.15 else min(1.3, max(0.7, rng.gauss(1.0, 0.12)))
    return sc


def typical(rng, i, lead_true=18.0):
    return sim.Scenario(
        mass_kg=rng.uniform(0.5, 1.7),
        start_temp=rng.uniform(15, 30),
        lead_true=lead_true * rng.uniform(0.85, 1.15),
        sensor_lag=rng.uniform(4, 10),
        plug_latency=rng.uniform(1.0, 2.0),
        power_w=rng.uniform(1600, 1700),
    )


class Helpers(unittest.TestCase):
    def test_despike_removes_isolated_spikes(self):
        out = core.despike([35.0, 54.0, 36.0, 62.0, 45.0, 48.0])
        self.assertEqual(out[1], 36.0)
        self.assertEqual(out[3], 45.0)
        self.assertEqual(out[0], 35.0)
        self.assertEqual(out[-1], 48.0)

    def test_theil_sen_ignores_outlier(self):
        pts = [(0, 30), (6, 33), (12, 35), (18, 80), (24, 41), (30, 43)]
        self.assertAlmostEqual(core.theil_sen(pts), 0.4, delta=0.1)

    def test_quantile75(self):
        self.assertEqual(core._quantile75([5.0]), 5.0)
        self.assertAlmostEqual(core._quantile75([1, 2, 3, 4]), 3.25)


class Replays(unittest.TestCase):
    """The recorded cycles: assert the cut comes no later than what the old logic did."""

    def feed(self, ctrl, events):
        actions_at = []
        for t, kind, v in events:
            if kind == "P":
                a = ctrl.on_power(t, v)
            else:
                a = ctrl.on_reading(t, v)
            for x in a:
                if x[0] == "cut":
                    actions_at.append((t, x[1]))
            w = ctrl.next_wakeup()
            if w is not None and w <= t + 1e-9:
                for x in ctrl.on_tick(w):
                    if x[0] == "cut":
                        actions_at.append((w, x[1]))
        return actions_at

    def test_22_oct_jumpy_cold_start(self):
        # 09:10:20 power rises; readings from the recorder; the old logic cut at 09:12:06 on a reading of 79.
        t = lambda m, s: m * 60 + s
        ev = [(t(0, 20), "P", 1674.0), (t(0, 47), "R", 29), (t(0, 52), "R", 32), (t(0, 58), "R", 35),
              (t(1, 4), "R", 32), (t(1, 10), "R", 33), (t(1, 15), "R", 34), (t(1, 21), "R", 35),
              (t(1, 26), "R", 54), (t(1, 32), "R", 36), (t(1, 38), "R", 62), (t(1, 44), "R", 45),
              (t(1, 50), "R", 48), (t(1, 56), "R", 52), (t(2, 1), "R", 55), (t(2, 6), "R", 79)]
        c = core.Controller()
        c.on_reading(5.0, 29.0)  # the idle reading just before the start
        cuts = self.feed(c, ev)
        self.assertTrue(cuts, "the logic must cut during the heating")
        self.assertLessEqual(cuts[0][0], t(2, 6), "no later than the old logic, which cut on the 79 reading")
        self.assertGreater(cuts[0][0], t(1, 0), "but not absurdly early for a cold start")

    def test_23_oct_frozen_sensor_cuts_without_readings(self):
        # sensor frozen at 69 since 08:53, power rises at 09:40:45; no fresh reading at all.
        c = core.Controller()
        c.on_reading(0.0, 69.0)
        self.assertEqual(c.on_power(2800.0, 1653.9), [], "the remembered 69 is not trusted at once")
        self.assertEqual(c.on_tick(2800.0 + 10), [])
        wake = c.next_wakeup()
        self.assertIsNotNone(wake)
        acts = c.on_tick(wake)
        self.assertEqual(acts, [("cut", "model")], "no reading came within the grace period: model-only cut")
        self.assertLess(wake - 2800.0, 30.0)

    def test_cold_refill_after_a_hot_boil_is_not_cut_at_once(self):
        # The sensor is polled on demand: at the start it still shows the end of the previous boil (75 C).
        c = core.Controller()
        c.on_reading(0.0, 75.0)
        self.assertEqual(c.on_power(100.0, 1650.0), [])
        self.assertEqual(c.on_tick(110.0), [])
        self.assertEqual(c.on_reading(112.0, 21.0), [], "first fresh reading: the water is cold")
        self.assertEqual(c.on_reading(119.0, 24.0), [])
        self.assertIn(c.cyc.T0_source, ("fresh", "reanchored"))
        self.assertLess(c.cyc.T0, 30.0, "the remembered 75 is replaced by the (cast back) fresh readings")
        for k in range(2, 8):
            self.assertEqual(c.on_reading(112.0 + 7 * k, 21.0 + 2.8 * k), [])
        self.assertEqual(c.phase, core.HEATING)

    def test_20_oct_smooth_cold_start(self):
        base = 0
        ev = [(base, "P", 1650.0), (base + 3, "R", 37), (base + 13, "R", 41), (base + 29, "R", 48),
              (base + 45, "R", 54), (base + 60, "R", 59), (base + 76, "R", 66), (base + 92, "R", 72),
              (base + 108, "R", 78)]
        c = core.Controller()
        c.on_reading(-5.0, 37.0)
        cuts = self.feed(c, ev)
        self.assertTrue(cuts)
        self.assertLess(cuts[0][0], 100, "cut before the reading reaches 78 (the kettle itself stopped at 82)")


class Behaviour(unittest.TestCase):
    def test_early_bias_after_warm_up(self):
        peaks = []
        for seed in range(1, 6):
            _, res = series(30, seed, routine)
            peaks += [r.peak_true for r in res[8:]]
        n = len(peaks)
        over1 = sum(x > 76 for x in peaks) / n
        over3 = sum(x > 78 for x in peaks) / n
        low = sum(x < 60 for x in peaks) / n
        self.assertLessEqual(over1, 0.08, f"peak > target+1: {over1:.3f}")
        self.assertLessEqual(over3, 0.03, f"peak > target+3: {over3:.3f}")
        self.assertLessEqual(low, 0.15, f"peak < 60: {low:.3f}")
        self.assertTrue(70.0 <= statistics.median(peaks) <= 75.0, f"median {statistics.median(peaks):.1f}")

    def test_convergence_from_low_prior(self):
        ctrl = core.Controller(state={"lead": 5.0})
        ctrl2, res = series(20, 2, typical, ctrl)
        self.assertGreater(ctrl2.lead, 10.0, "lead grows after overshoots")
        self.assertLessEqual(max(r.peak_true for r in res[8:]), 80.0)

    def test_convergence_from_high_prior_no_runaway(self):
        ctrl = core.Controller(state={"lead": 45.0})
        ctrl2, _ = series(30, 3, typical, ctrl)
        self.assertLess(ctrl2.lead, 45.0, "lead drifts down slowly when the cuts are too early")

    def test_reject_reheat_does_not_learn(self):
        ctrl = core.Controller()
        before = ctrl.lead
        ctrl.on_reading(0.0, 30.0)
        ctrl.on_power(10.0, 1650.0)
        ctrl.phase = core.MEASURING
        ctrl.cyc.t_cut = 40.0
        ctrl.on_power(60.0, 1650.0)  # re-boil during measuring
        self.assertEqual(ctrl.lead, before)
        self.assertTrue(ctrl.closed and ctrl.closed[-1]["reject"] == "reheat")

    def test_late_power_sample_right_after_the_cut_is_not_a_reheat(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 69.0)
        ctrl.on_power(10.0, 1650.0)  # a fresh reading of 69 right at the start: cut at once
        self.assertEqual(ctrl.phase, core.MEASURING)
        t_cut = ctrl.cyc.t_cut
        self.assertEqual(ctrl.on_power(t_cut + 1.5, 1648.0), [], "the plug has not reported off yet")
        self.assertEqual(ctrl.phase, core.MEASURING)
        ctrl.on_power(t_cut + 3.0, 0.0)
        ctrl.on_power(t_cut + 10.0, 1650.0)  # now it really is a reheat
        self.assertEqual(ctrl.closed[-1]["reject"], "reheat")

    def test_on_demand_polling_after_a_hot_boil(self):
        """The sensor is only polled on demand: at the start the remembered value is the end of the last boil."""
        peaks = []
        for seed in range(1, 5):
            rng = random.Random(seed)
            ctrl = core.Controller()
            for i in range(25):
                sc = routine(rng, i)
                sc.first_reading_delay = rng.uniform(6, 16)
                ctrl.on_reading(1000.0 + 2000.0 * i - 600.0, 75.0)  # the previous boil ended here
                r = sim.run_cycle(ctrl, sc, rng, t0=1000.0 + 2000.0 * i)
                if i >= 6:
                    peaks.append(r.peak_true)
        n = len(peaks)
        self.assertLessEqual(sum(x > 78 for x in peaks) / n, 0.04)
        self.assertLessEqual(sum(x < 60 for x in peaks) / n, 0.15, "a remembered 75 must not stop a cold refill")

    def test_kettle_own_mode_is_left_alone(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 80.0)
        ctrl.on_status(1.0, "heat_to_set")
        self.assertEqual(ctrl.on_power(10.0, 1650.0), [], "heat-to-set above the target is the kettle's own business")
        self.assertEqual(ctrl.phase, core.HEATING)
        ctrl.on_tick(30.0)
        self.assertEqual(ctrl.phase, core.HEATING)
        self.assertEqual(ctrl.cyc.reject, "kettle_mode")

    def test_reheat_right_after_a_cut_does_not_trust_the_hot_readings(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 69.0)
        ctrl.on_power(10.0, 1650.0)  # cut at once on a fresh 69
        t_cut = ctrl.cyc.t_cut
        ctrl.on_reading(t_cut + 2, 74.0)
        ctrl.on_power(t_cut + 3, 0.0)
        ctrl.on_power(t_cut + 30, 1650.0)  # refilled with cold water and pressed again
        self.assertEqual(ctrl.phase, core.HEATING, "no instant cut on the hot readings from before")
        ctrl.on_reading(t_cut + 36, 22.0)
        ctrl.on_reading(t_cut + 42, 25.0)
        self.assertEqual(ctrl.phase, core.HEATING)

    def test_silence_after_one_early_reading_still_cuts_by_the_model(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 55.0)
        ctrl.on_power(5.0, 1650.0)
        ctrl.on_reading(10.0, 55.0)
        woke = []
        while ctrl.phase == core.HEATING and len(woke) < 20:
            w = ctrl.next_wakeup()
            self.assertIsNotNone(w, "something must wake the controller: the model is usable after the grace")
            woke.append(w)
            ctrl.on_tick(w)
        self.assertEqual(ctrl.phase, core.MEASURING)
        self.assertLess(woke[-1] - 5.0, 80.0)

    def test_a_failed_cut_is_retried(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 69.0)
        ctrl.on_power(10.0, 1650.0)
        self.assertEqual(ctrl.phase, core.MEASURING)
        ctrl.cut_failed(11.0)
        self.assertEqual(ctrl.phase, core.HEATING)
        self.assertEqual(ctrl.on_tick(ctrl.next_wakeup()), [("cut", "readings")], "decides again after a few seconds")

    def test_a_cycle_that_ran_to_the_boil_is_never_learned(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 30.0)
        ctrl.on_power(10.0, 1650.0)
        c = ctrl.cyc
        ctrl.phase = core.MEASURING
        c.t_cut = 100.0
        c.fresh_points = 8
        c.rate_cut = 0.4
        c.T_hat_cut = 65.0
        c.trigger = "fit"
        c.reports = [(100.0 + 10 * i, 66.0 + min(i * 6, 30)) for i in range(1, 14)]
        for t in (230.0, 300.0):
            ctrl.on_tick(t)
        self.assertEqual(ctrl.closed[-1]["reject"], "boiled")
        self.assertEqual(ctrl.lead, 22.0)

    def test_state_roundtrip(self):
        ctrl, _ = series(5, 4, typical)
        st = ctrl.state()
        again = core.Controller(state=st)
        self.assertEqual(again.lead, round(ctrl.lead, 3))
        self.assertEqual(again.n_accepted, ctrl.n_accepted)

    def test_stale_cycle_has_no_big_overshoot(self):
        rng = random.Random(5)
        ctrl = core.Controller()
        worst = 0.0
        for i in range(40):
            sc = typical(rng, i)
            sc.mass_kg = rng.uniform(0.8, 1.3)  # blind: the usual fill is all the model can know
            sc.stale_cycle = True
            sc.stale_value = sc.start_temp
            ctrl.last_value = sc.start_temp
            ctrl.changes.clear()
            r = sim.run_cycle(ctrl, sc, rng, t0=1000.0 + 2000.0 * i)
            worst = max(worst, r.peak_true)
        self.assertLessEqual(worst, 82.0, "a blind cycle with a usual fill stays near the target")

    def test_poison_cycle_moves_lead_little(self):
        ctrl, _ = series(15, 6, typical)
        before = ctrl.lead
        self.assertGreaterEqual(len(ctrl.lstar_hist), 3)

        class Fake:  # a closed cycle whose peak was absurdly high (a sensor glitch that passed the checks)
            peak = 95.0
            T_hat_cut = 65.0
            rate_cut = 0.4
            rate_top = 0.4

        ctrl.n_accepted = 5
        ctrl._learn(Fake())
        self.assertLessEqual(ctrl.lead - before, 10.0 + 1e-9, "one cycle moves L by at most the step limit")
        again = ctrl.lead
        for _ in range(7):  # honest cycles follow: the quantile forgets the outlier within the history length
            Fake.peak, Fake.T_hat_cut = 74.0, 64.0
            ctrl._learn(Fake())
        self.assertLess(ctrl.lead, again, "the poison fades")

    def test_still_rising_peak_window_is_rejected(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 30.0)
        ctrl.on_power(10.0, 1650.0)
        c = ctrl.cyc
        ctrl.phase = core.MEASURING
        c.t_cut = 100.0
        c.fresh_points = 8
        c.rate_cut = 0.4
        c.T_hat_cut = 65.0
        c.trigger = "fit"
        c.reports = [(100.0 + 10 * i, 66.0 + i) for i in range(1, 13)]  # climbing until the very end
        ctrl.on_tick(100.0 + 130)
        ctrl.on_tick(100.0 + 200)
        self.assertEqual(ctrl.closed[-1]["reject"], "bad_peak_window")
        self.assertEqual(ctrl.n_accepted, 0)

    def test_settled_peak_window_is_accepted(self):
        ctrl = core.Controller()
        ctrl.on_reading(0.0, 30.0)
        ctrl.on_power(10.0, 1650.0)
        c = ctrl.cyc
        ctrl.phase = core.MEASURING
        c.t_cut = 100.0
        c.fresh_points = 8
        c.rate_cut = 0.4
        c.T_hat_cut = 65.0
        c.trigger = "fit"
        vals = [66, 69, 72, 74, 75, 76, 76, 76, 75, 75, 75, 75]
        c.reports = [(100.0 + 10 * (i + 1), float(v)) for i, v in enumerate(vals)]
        ctrl.on_tick(100.0 + 130)
        ctrl.on_tick(100.0 + 200)
        self.assertTrue(ctrl.closed[-1]["accepted"], ctrl.closed[-1])
        self.assertEqual(ctrl.closed[-1]["peak"], 76.0)


if __name__ == "__main__":
    unittest.main()
