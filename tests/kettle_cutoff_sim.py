"""Plant + sensor simulator for kettle_cutoff tests (stdlib only, seeded).

The plant is a kettle heated at a constant rate; after the plug is cut the water still gains `lead_true`
seconds worth of heating (element heat soaking into the water). The sensor lags the water, rounds to
integers, reports every 6-8 s, throws upward spikes, freezes (catch-up jumps) and drops out.
"""

from __future__ import annotations

import math
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "kettle_cutoff"))

import core


@dataclass
class Scenario:
    mass_kg: float = 1.0
    start_temp: float = 22.0
    lead_true: float = 18.0  # seconds of full-power heating still gained after the cut
    coast_tau: float = 12.0
    plug_latency: float = 1.4
    power_w: float = 1650.0
    heat_delay: float = 3.0  # element warm-up before the water rises
    sensor_lag: float = 8.0
    spike_p: float = 0.05
    freeze_p: float = 0.15
    dropout_p: float = 0.33
    stale_cycle: bool = False  # no reports at all during heating
    stale_value: float | None = None  # last known reading when stale_cycle
    rate_override: float | None = None
    first_reading_delay: float | None = None  # on-demand polling: no reading before this long after the start

    def rate(self) -> float:
        if self.rate_override:
            return self.rate_override
        return 0.93 * self.power_w / (self.mass_kg * 4186.0)


class Plant:
    def __init__(self, sc: Scenario, t0: float):
        self.sc = sc
        self.t0 = t0
        self.t_off: float | None = None
        self.T_off = 0.0

    def true_temp(self, t: float) -> float:
        sc = self.sc
        r = sc.rate()
        if self.t_off is None or t < self.t_off:
            return min(100.0, sc.start_temp + r * max(0.0, t - self.t0 - sc.heat_delay))
        base = min(100.0, sc.start_temp + r * max(0.0, self.t_off - self.t0 - sc.heat_delay))
        gain = r * sc.lead_true * (1 - math.exp(-(t - self.t_off) / sc.coast_tau))
        cool = 0.03 * max(0.0, t - self.t_off - 60)
        return min(100.0, base + gain) - cool

    def cut(self, t: float) -> None:
        if self.t_off is None:
            self.t_off = t + self.sc.plug_latency


@dataclass
class Result:
    peak_true: float
    cut_t: float | None
    trigger: str
    record: dict | None
    reports: list = field(default_factory=list)
    flags: tuple = ()


def run_cycle(ctrl: core.Controller, sc: Scenario, rng: random.Random, t0: float = 1000.0) -> Result:
    """Drive one full cycle through `ctrl`; returns what the water really did."""
    plant = Plant(sc, t0)
    # sensor schedule
    reports: list[tuple[float, float]] = []
    t = t0 - 20 if sc.first_reading_delay is None else t0 + sc.first_reading_delay - 7
    drop_from = drop_to = -1.0
    if rng.random() < sc.dropout_p:
        drop_from = t0 + rng.uniform(10, 80)
        drop_to = drop_from + rng.uniform(20, 80)
    freeze_from = freeze_to = -1.0
    if rng.random() < sc.freeze_p:
        freeze_from = t0 + rng.uniform(10, 80)
        freeze_to = freeze_from + rng.uniform(20, 40)
    t_end = t0 + 400
    sensor_events: list[tuple[float, float]] = []
    while t < t_end:
        t += rng.uniform(6, 8)
        sensor_events.append((t, 0.0))  # value filled lazily (depends on plant cut time)
    # event loop
    cyc_started = False
    cut_t = None
    trig = ""
    power_events = [t0 + rng.uniform(0.5, 6)]  # first power sample after the real start
    ptime = power_events[0]
    si = 0
    now = t0 - 20
    power_after_cut_sent = False
    poll_after_cut = None
    guard = 0
    while now < t_end and guard < 20000:
        guard += 1
        cands = []
        if si < len(sensor_events):
            cands.append(("sensor", sensor_events[si][0]))
        if not cyc_started:
            cands.append(("power", ptime))
        elif plant.t_off is not None and not power_after_cut_sent:
            cands.append(("power0", plant.t_off + rng.uniform(0.5, 6)))
        if ctrl.next_wakeup() is not None:
            cands.append(("wake", ctrl.next_wakeup()))
        if poll_after_cut is not None:
            cands.append(("poll", poll_after_cut))
        if not cands:
            break
        kind, when = min(cands, key=lambda x: x[1])
        now = max(now, when)
        if now >= t_end:
            break
        actions = []
        if kind == "sensor":
            si += 1
            actions = _sensor_report(ctrl, sc, plant, rng, now, drop_from, drop_to, freeze_from, freeze_to,
                                     cyc_started, reports)
            if actions is None:
                actions = []
        elif kind == "poll":
            poll_after_cut = now + 2.0 if now < (cut_t or now) + 200 else None
            actions = _sensor_report(ctrl, sc, plant, rng, now, drop_from, drop_to, freeze_from, freeze_to,
                                     cyc_started, reports, forced=True)
            actions = actions or []
        elif kind == "power":
            cyc_started = True
            actions = ctrl.on_power(now, sc.power_w)
        elif kind == "power0":
            power_after_cut_sent = True
            actions = ctrl.on_power(now, 0.0)
        elif kind == "wake":
            actions = ctrl.on_tick(now)
        for a in actions:
            if a[0] == "cut":
                plant.cut(now)
                cut_t, trig = now, a[1]
                poll_after_cut = now + 2.0
        if ctrl.phase == core.IDLE and cyc_started and ctrl.closed and ctrl.closed[-1].get("t0") is not None \
                and cut_t is not None:
            break
    # settle: run a few more ticks if still measuring
    t_fin = now
    while ctrl.phase == core.MEASURING and t_fin < now + 400:
        t_fin += 5
        _sensor_report(ctrl, sc, plant, rng, t_fin, -1, -1, -1, -1, True, reports, forced=True)
        ctrl.on_tick(t_fin)
    peak = max(plant.true_temp(x / 2) for x in range(int(t0 * 2), int((t0 + 400) * 2)))
    rec = ctrl.closed[-1] if ctrl.closed else None
    flags = (('drop',) if drop_from > 0 else ()) + (('freeze',) if freeze_from > 0 else ())
    return Result(peak, cut_t, trig, rec, reports, flags)


def _sensor_report(ctrl, sc, plant, rng, now, drop_from, drop_to, freeze_from, freeze_to, started, reports,
                   forced=False):
    if sc.stale_cycle and plant.t_off is None:
        return None
    if drop_from <= now <= drop_to and not forced:
        return None
    if drop_from <= now <= drop_to and forced and plant.t_off is None:
        return None
    if freeze_from <= now <= freeze_to:
        val = round(plant.true_temp(freeze_from - sc.sensor_lag))
    else:
        val = round(plant.true_temp(now - sc.sensor_lag))
    if rng.random() < sc.spike_p and plant.t_off is None:
        val += round(rng.uniform(15, 30))
    val = min(val, 100)
    reports.append((now, val))
    return ctrl.on_reading(now, float(val))
