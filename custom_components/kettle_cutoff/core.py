"""Adaptive kettle cutoff: pure decision logic, no Home Assistant imports.

What it is: a state machine that watches plug power and the kettle's (jumpy, laggy, sometimes frozen) water
temperature, and decides WHEN to pulse the plug off so the water coasts to about the target (75 C).
How it is reached: custom_components/kettle_cutoff/__init__.py feeds it events and executes the actions
it returns; tests/test_kettle_cutoff.py drives it with recorded and simulated event streams (time is an
argument everywhere, there is no clock inside).

Model (see README.md next to this package):
  cut when  T_hat(t) + r * L >= target - aim_margin
  T_hat = max(model, readings): model = T0 + r*(t - t0) with t0 the power-rise edge, readings = the newest
  de-spiked reading extrapolated at most `extrap_max_s`. L (seconds of full-power heating that the water
  still gains after the cut) is the only learned quantity; it is corrected after every cycle from the
  measured peak, strongly after an overshoot and weakly after an undershoot, and bounded.
Invariants:
  * every ambiguity resolves to cutting EARLIER (higher rate, higher start temperature, trusting a high reading);
  * a cycle is only learned from when its peak measurement is trustworthy (see `_reject_reason`);
  * nothing here sends notifications or raises alarms: it is convenience, not safety.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field
from typing import Any

IDLE = "idle"
HEATING = "heating"
MEASURING = "measuring"


@dataclass
class Params:
    target: float = 75.0
    aim_margin: float = 2.0  # aim for target - aim_margin
    lead0: float = 22.0  # L before any learning, seconds (history: 10 s and ~20 s)
    lead_min: float = 6.0
    lead_max: float = 45.0
    rate_prior: float = 0.40  # C/s, ~1 L
    rate_min: float = 0.12
    rate_max: float = 0.85
    power_on_w: float = 1000.0
    power_off_w: float = 50.0
    t0_lead_in_s: float = 3.0  # the first power sample trails the real start of heating
    stale_s: float = 20.0  # an unchanged reading older than this is frozen (after the start phase)
    start_phase_s: float = 60.0  # no staleness verdict while the kettle is still warming up
    extrap_max_s: float = 20.0
    spike_cap: float = 12.0  # a newest reading this far above the confirmed ones is not extrapolated
    guard_margin: float = 5.0  # raw reading >= target - guard_margin cuts at once (after guard_after_s)
    guard_after_s: float = 30.0
    recent_value_s: float = 300.0
    guard_model_slack: float = 12.0
    t0_window_s: float = 20.0
    reanchor_gap: float = 10.0
    reanchor_gap_recent: float = 25.0
    model_grace_s: float = 25.0  # a start temperature remembered from earlier is not trusted before a poll had time
    rate_window_s: float = 60.0
    measure_s: float = 120.0
    measure_extend_s: float = 60.0
    plateau_s: float = 25.0
    cut_settle_s: float = 15.0  # power samples this soon after a cut may still show the heating plug
    persist_s: float = 8.0  # a value that stayed this long is a measurement, not a glitch
    min_peak_readings: int = 4
    rate_match: float = 0.35
    good_fit_points: int = 6
    good_fit_span_s: float = 28.0
    learn_min_points: int = 6
    max_report_gap_s: float = 40.0
    step_up: float = 10.0
    step_down_max: float = 3.0
    up_gain: float = 1.0
    down_gain: float = 0.25
    unknown_start_temp: float = 30.0
    hist_len: int = 8
    cut_retry_s: float = 5.0
    boil_peak: float = 95.0
    reheat_window_s: float = 240.0  # a start this soon after a cut is a re-press, the sensor still shows the old water
    own_modes: tuple[str, ...] = ("heat_to_set", "boil_keepwarm", "cooling")
    status_wait_s: float = 12.0  # after a start, wait this long for a status before cutting (own-mode check)
    mode_hold_s: float = 30.0  # a status older than this no longer says what the kettle is doing


def _median(xs: list[float]) -> float:
    return statistics.median(xs)


def _quantile75(xs: list[float]) -> float:
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = 0.75 * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def despike(values: list[float]) -> list[float]:
    """Median-of-3 over change events; the first and the newest point stay raw."""
    out = list(values)
    for i in range(1, len(values) - 1):
        out[i] = _median(values[i - 1 : i + 2])
    return out


def theil_sen(points: list[tuple[float, float]], min_dt: float = 6.0) -> float | None:
    slopes = [
        (points[j][1] - points[i][1]) / (points[j][0] - points[i][0])
        for i in range(len(points))
        for j in range(i + 1, len(points))
        if points[j][0] - points[i][0] >= min_dt
    ]
    return _median(slopes) if slopes else None


@dataclass
class Cycle:
    t0: float
    T0: float
    T0_source: str  # fresh | recent | stale | unknown | reanchored
    restarted: bool = False
    t_cut: float | None = None
    trigger: str = ""
    T_hat_cut: float = 0.0
    rate_cut: float = 0.0
    lead_used: float = 0.0
    fresh_points: int = 0
    stale_cut: bool = False
    line: tuple[float, float] | None = None  # (a, r) of the robust fit T = a + r*t
    line_points: int = 0
    rate_top: float = 0.0
    power_low_seen: bool = False
    from_reheat: bool = False  # started while the previous cycle was still measured: earlier readings are hot
    line_t: float = 0.0
    peak: float | None = None
    reports: list[tuple[float, float]] = field(default_factory=list)
    reject: str = ""


class Controller:
    def __init__(self, params: Params | None = None, state: dict[str, Any] | None = None):
        self.p = params or Params()
        st = state or {}
        self.lead: float = float(st.get("lead", self.p.lead0))
        self.rate_hist: list[float] = list(st.get("rate_hist", []))
        self.lstar_hist: list[float] = list(st.get("lstar_hist", []))
        self.n_accepted: int = int(st.get("n_accepted", 0))
        self.cycles: list[dict[str, Any]] = list(st.get("cycles", []))
        self.last_value: float | None = st.get("last_value")
        self.last_value_t: float | None = None
        self.phase = IDLE
        self.changes: list[tuple[float, float]] = []  # (t, value) at every change of the reading
        self.last_report_t: float | None = None
        self.cyc: Cycle | None = None
        self.cut_at: float | None = None
        self.recheck_at: float | None = None
        self.measure_deadline: float | None = None
        self.armed = True  # False: decisions are suspended (switched off by the user); the cycle goes on
        self.prev_cut_t: float | None = None
        self.wait_until = 0.0  # waiting for the first status of this heating (set by the runtime)
        self.hold_until = 0.0  # the kettle itself runs a mode of its own (heat to set temperature, keep warm)
        self.power = 0.0
        self.rate_est: float | None = None
        self.t_hat_now: float | None = None
        self.closed: deque[dict[str, Any]] = deque(maxlen=50)

    # ---------------------------------------------------------------- persistence

    def state(self) -> dict[str, Any]:
        return {
            "lead": round(self.lead, 3),
            "rate_hist": self.rate_hist[-10:],
            "lstar_hist": self.lstar_hist[-self.p.hist_len :],
            "n_accepted": self.n_accepted,
            "cycles": self.cycles[-50:],
            "last_value": self.last_value,
        }

    def cut_failed(self, now: float) -> None:
        """The plug did not switch off: the water is still heating, so decide again shortly instead of waiting."""
        if self.phase == MEASURING and self.cyc is not None:
            self.cyc.reject = self.cyc.reject or "pulse_failed"
            self.cyc.t_cut = None
            self.phase = HEATING
            self.measure_deadline = None
            self.hold_until = now + self.p.cut_retry_s
            self.cut_at = None
            self.recheck_at = now + self.p.cut_retry_s

    def mark_reject(self, reason: str) -> None:
        """The running cycle must not be learned from (for example the pulse never reached the plug)."""
        if self.cyc is not None and not self.cyc.reject:
            self.cyc.reject = reason

    def reset_learning(self) -> None:
        self.lead = self.p.lead0
        self.rate_hist.clear()
        self.lstar_hist.clear()
        self.n_accepted = 0

    # ---------------------------------------------------------------- estimation

    @property
    def rate_fallback(self) -> float:
        return _quantile75(self.rate_hist[-10:]) if self.rate_hist else self.p.rate_prior

    def _cycle_changes(self) -> list[tuple[float, float]]:
        assert self.cyc is not None
        c = self.cyc
        # Readings from before a start that follows right after a cut describe the previous (hot) water.
        floor = c.t0 if c.from_reheat else c.t0 - self.p.t0_window_s
        return [(t, v) for t, v in self.changes if t >= floor]

    def _update_line(self, now: float) -> None:
        """Refit the robust line through the confirmed readings; only while the sensor is alive.

        Confirmed = all change events but the newest (a neighbour must agree before a point is trusted), after a
        median-of-3 de-spike. Slope by Theil-Sen, intercept by the median residual: both ignore single outliers.
        Heating power is constant, so a stale sensor does not stop the water rising: the last line keeps being
        extrapolated (dead reckoning) until fresh readings replace it.
        """
        c = self.cyc
        assert c is not None
        ch = self._cycle_changes()
        if not ch:
            return
        in_start = now - c.t0 <= self.p.start_phase_s
        if not in_start and now - ch[-1][0] > self.p.stale_s:
            return
        pts = [(t, v) for t, v in ch[:-1] if now - t <= self.p.rate_window_s]
        if len(pts) < self.p.good_fit_points or pts[-1][0] - pts[0][0] < self.p.good_fit_span_s:
            return
        vals = despike([v for _, v in pts])
        slope = theil_sen(list(zip([t for t, _ in pts], vals)))
        if slope is None:
            return
        r = min(max(slope, self.p.rate_min), self.p.rate_max)
        a = _median([v - r * t for (t, _), v in zip(pts, vals)])
        c.line = (a, r)
        c.rate_top = max(c.rate_top, r)
        c.line_points = len(pts)
        c.line_t = now

    def _lines(self, now: float) -> list[dict[str, Any]]:
        """Candidate linear estimates T(t) = a + r*t, each with the time until which it is valid.

        model:    T0 + r_m*(t - t0) from the power-rise edge. r_m is the usual heating rate of this kettle (p75 of
                  past cycles; "unsure means faster") raised by anything faster seen in this cycle. Used only while
                  the readings are not alive (none, or frozen): with a live sensor a rate guessed from other fills
                  would cut a heavier fill far too early. The lagging start-up readings (22 Oct: ~25 C low for
                  80 s, then a jump) are covered by the raw guard, which the model corroborates.
        fit:      robust line through the confirmed readings; dead-reckoned when the sensor goes quiet.
        readings: the newest reading, extrapolated a few seconds, unless it looks like a spike.
        The estimate is the highest of them: every disagreement resolves to an earlier cut.
        """
        c = self.cyc
        assert c is not None
        self._maybe_set_t0(now)
        self._update_line(now)
        out: list[dict[str, Any]] = []
        r_line = c.line[1] if c.line else None
        ch = self._cycle_changes()
        in_start = now - c.t0 <= self.p.start_phase_s
        readings_alive = bool(ch) and (in_start or now - ch[-1][0] <= self.p.stale_s)
        r_m = max(self.rate_fallback, self.p.rate_min, c.rate_top)
        self._maybe_reanchor(now, r_m, ch)
        blocked = self._model_blocked(now)
        if not readings_alive and not blocked:
            out.append(self._model_line(r_m))
        if c.line:
            a, r = c.line
            if not readings_alive:
                # Dead reckoning from where the line stood when the sensor went quiet. The slow start of the
                # readings makes early fits too low, so assume the fastest rate seen (or the usual one): early.
                r_dr = max(1.1 * r, c.rate_top, self.rate_fallback)
                a = a + r * c.line_t - r_dr * c.line_t
                r = r_dr
            out.append({"name": "fit", "a": a, "r": r, "until": float("inf"), "model_only": not readings_alive})
        if readings_alive:
            tn, vn = ch[-1]
            if c.line:
                ref = c.line[0] + c.line[1] * tn
            elif len(ch) > 1:
                ref = max(despike([v for _, v in ch])[:-1])
            else:
                ref = None
            if ref is None or vn - ref <= self.p.spike_cap:
                rr = r_line if r_line is not None else r_m
                out.append({"name": "readings", "a": vn - rr * tn, "r": rr, "until": tn + self.p.extrap_max_s,
                            "model_only": False})
        self.rate_est = r_line
        valid = [ln for ln in out if now <= ln["until"] + 1e-9]
        if not valid and not blocked:  # every reading looked like a spike and the model was switched off: use it
            valid = [self._model_line(r_m)]
        return valid

    def _model_line(self, rate: float) -> dict[str, Any]:
        c = self.cyc
        assert c is not None
        return {"name": "model", "a": c.T0 - rate * c.t0, "r": rate, "until": float("inf"), "model_only": True}

    def _model_blocked(self, now: float) -> bool:
        """Right after the start the temperature is only what we remembered (the sensor is polled on demand, so the
        remembered value is usually the end of the previous boil). Cutting on it would stop a cold refill at once;
        wait for the first fresh reading, up to `model_grace_s`, before trusting the remembered value."""
        c = self.cyc
        assert c is not None
        return c.T0_source not in ("fresh", "reanchored") and now - c.t0 < self.p.model_grace_s

    def _estimate(self, now: float) -> dict[str, Any]:
        lines = self._lines(now)
        if not lines:
            self.t_hat_now = None
            return {"lines": [], "best": None, "t_hat": None}
        best = max(lines, key=lambda ln: ln["a"] + ln["r"] * now)
        self.t_hat_now = best["a"] + best["r"] * now
        return {"lines": lines, "best": best, "t_hat": self.t_hat_now}

    def _maybe_set_t0(self, now: float) -> None:
        """Start temperature from the readings around the start, brought back to the moment heating began.

        A reading taken `d` seconds after the start already includes about `rate * d` of heating, so it is cast
        back (otherwise the model would count that heating twice). A single reading after the start is not enough:
        it may be a spike, and with on-demand polling it is often the first one we get.
        """
        c = self.cyc
        assert c is not None
        if c.T0_source == "fresh" or now > c.t0 + self.p.t0_window_s:
            return
        near = [(t, v) for t, v in self.changes if abs(t - c.t0) <= self.p.t0_window_s and (t > c.t0 or not c.from_reheat)]
        if not near or (len(near) < 2 and near[0][0] > c.t0):
            return
        r_m = max(self.rate_fallback, self.p.rate_min, c.rate_top)
        vals = despike([v - r_m * max(t - c.t0, 0.0) for t, v in near])
        c.T0 = min(vals) if len(vals) < 3 else _median(vals)
        c.T0_source = "fresh"

    def _maybe_reanchor(self, now: float, rate: float, ch: list[tuple[float, float]]) -> None:
        """A start temperature taken from an earlier reading yields to a fresh reading that contradicts it.

        Covers the last value of a hot kettle that was refilled with cold water. Applies only to the model line,
        i.e. before enough readings exist for a fitted line. A reading from just before the start ("recent") needs
        a bigger contradiction, because the start-up readings of this sensor lag the water by up to ~20 C.
        """
        c = self.cyc
        assert c is not None
        if c.T0_source not in ("stale", "unknown", "recent") or not ch:
            return
        tn, vn = ch[-1]
        if tn <= c.t0 + self.p.t0_window_s or now - tn > self.p.stale_s:
            return
        gap = self.p.reanchor_gap if c.T0_source != "recent" else self.p.reanchor_gap_recent
        if vn < c.T0 + rate * (tn - c.t0) - gap:
            c.T0 = vn - rate * (tn - c.t0)
            c.T0_source = "reanchored"

    # ---------------------------------------------------------------- events

    def on_reading(self, t: float, value: float) -> list[tuple]:
        self.last_report_t = t
        if self.changes and self.changes[-1][1] == value:
            changed = False
        else:
            changed = True
            self.changes.append((t, value))
            del self.changes[:-200]
            self.last_value = value
            self.last_value_t = t
        if self.phase == MEASURING and self.cyc is not None:
            self.cyc.reports.append((t, value))
            return self._maybe_finish_measure(t)
        elif self.phase == HEATING and self.cyc is not None and changed:
            self.cyc.reports.append((t, value))
        return self._decide(t, raw=value, changed=changed)

    def on_power(self, t: float, watts: float, restarted: bool = False) -> list[tuple]:
        self.power = watts
        if self.phase == IDLE and watts >= self.p.power_on_w:
            self._start_cycle(t, restarted)
            return self._decide(t)
        if self.phase == HEATING and watts < self.p.power_off_w:
            return self._close(t, "kettle_stopped")
        if self.phase == MEASURING and self.cyc is not None and watts < self.p.power_off_w:
            self.cyc.power_low_seen = True
            return []
        if self.phase == MEASURING and watts >= self.p.power_on_w and self.cyc is not None:
            # Right after the cut the plug may not have reported "off" yet (a late sample is not a reheat).
            c = self.cyc
            if not c.power_low_seen and c.t_cut is not None and t - c.t_cut < self.p.cut_settle_s:
                return []
            self.cyc.reject = self.cyc.reject or "reheat"
            actions = self._close(t, None)
            self._start_cycle(t, False)
            if self.cyc is not None:
                self.cyc.from_reheat = True
                self.cyc.T0_source = "recent"
            return actions + self._decide(t)
        return []

    def on_plug(self, t: float, is_on: bool, ours: bool) -> list[tuple]:
        if ours or self.phase == IDLE:
            return []
        if self.phase == HEATING and not is_on:
            return self._close(t, "manual_plug")
        if self.phase == MEASURING and self.cyc is not None:
            self.cyc.reject = self.cyc.reject or "manual_plug"
        return []

    def on_status(self, t: float, status: str) -> list[tuple]:
        """The kettle's own mode: while it heats to a set temperature or keeps warm, we stay out of the way."""
        self.wait_until = 0.0  # a status has arrived
        if status in self.p.own_modes:
            self.hold_until = t + self.p.mode_hold_s
        elif status in ("heating", "standby"):
            self.hold_until = 0.0
        return self._decide(t) if self.phase == HEATING else []

    def on_target(self, t: float, target: float) -> list[tuple]:
        self.p.target = target
        return self._decide(t) if self.phase == HEATING else []

    def on_tick(self, t: float) -> list[tuple]:
        if self.phase == MEASURING:
            return self._maybe_finish_measure(t)
        if self.phase == HEATING:
            return self._decide(t)
        return []

    def next_wakeup(self) -> float | None:
        if self.phase == HEATING:
            times = [x for x in (self.cut_at, self.recheck_at) if x is not None]
            return min(times) if times else None
        if self.phase == MEASURING and self.cyc and self.cyc.t_cut is not None:
            return self.measure_deadline or self.cyc.t_cut + self.p.measure_s
        return None

    # ---------------------------------------------------------------- cycle

    def _start_cycle(self, t: float, restarted: bool) -> None:
        t0 = t - self.p.t0_lead_in_s
        if self.last_value is not None:
            T0, src = self.last_value, "stale"
            if self.last_value_t is not None and t0 - self.last_value_t < self.p.recent_value_s:
                src = "recent"  # a reading from just before the start: as good as a fresh one
        else:
            T0, src = self.p.unknown_start_temp, "unknown"
        self.cyc = Cycle(t0=t0, T0=T0, T0_source=src, restarted=restarted)
        if self.prev_cut_t is not None and t - self.prev_cut_t < self.p.reheat_window_s:
            self.cyc.from_reheat = True
            self.cyc.T0_source = "recent"  # the remembered value is the previous, hot water
        self.phase = HEATING
        self.cut_at = None

    def _decide(self, now: float, raw: float | None = None, changed: bool = False) -> list[tuple]:
        if self.phase != HEATING or self.cyc is None:
            return []
        if not self.armed or now < self.hold_until or now < self.wait_until:
            self.cut_at = None
            waiting = max(self.hold_until, self.wait_until)
            self.recheck_at = min(now + 5.0, waiting + 0.01) if now < waiting else None
            if now < self.hold_until and self.cyc is not None:
                self.cyc.reject = self.cyc.reject or "kettle_mode"
            return []
        c = self.cyc
        p = self.p
        est = self._estimate(now)
        aim = p.target - p.aim_margin
        if raw is not None and changed and now - c.t0 >= p.guard_after_s and self._guard_confirmed(raw, now):
            guard_line = dict(est["best"] or self._model_line(max(self.rate_fallback, p.rate_min, c.rate_top)))
            # The reading that forced the cut is the best knowledge of the temperature now.
            guard_line["a"] = max(guard_line["a"] + guard_line["r"] * now, raw) - guard_line["r"] * now
            return self._cut(now, "raw_guard", est, guard_line)
        if not est["lines"]:  # waiting for the first fresh reading
            self.cut_at = None
            at = c.t0 + p.model_grace_s + 0.01
            self.recheck_at = at if at > now else None
            return []
        best = est["best"]
        if best["a"] + best["r"] * (now + self.lead) >= aim - 1e-3:
            return self._cut(now, best["name"], est, best)
        for ln in est["lines"]:
            if ln["a"] + ln["r"] * (now + self.lead) >= aim - 1e-3:
                return self._cut(now, ln["name"], est, ln)
        self.cut_at = self._solve_cut_time(est, aim)
        # Freshness and line validity are functions of time: wake up when one of them changes.
        times = []
        ch = self._cycle_changes()
        if ch:
            times.append(max(ch[-1][0] + p.stale_s, c.t0 + p.start_phase_s) + 0.01)
        for ln in est["lines"]:
            if ln["until"] != float("inf"):
                times.append(ln["until"] + 0.01)
        if self._model_blocked(now):
            times.append(c.t0 + p.model_grace_s + 0.01)
        later = [x for x in times if x > now]
        self.recheck_at = min(later) if later else None
        return []

    def _guard_confirmed(self, raw: float, now: float) -> bool:
        """A reading near the target cuts at once if it is believable: the previous reading was high too, or the
        start-temperature model (usual heating rate) says the water could really be that warm by now. A lone
        spike while the model says "still cold" does not count; a catch-up jump after a stalled sensor does.
        """
        c = self.cyc
        assert c is not None
        limit = self.p.target - self.p.guard_margin
        if raw < limit:
            return False
        if len(self.changes) >= 2 and self.changes[-2][1] >= limit - 5:
            return True
        r_m = max(self.rate_fallback, self.p.rate_min, c.rate_top)
        return c.T0 + r_m * (now - c.t0) >= raw - self.p.guard_model_slack

    def _solve_cut_time(self, est: dict[str, Any], aim: float) -> float | None:
        times = []
        for ln in est["lines"]:
            t = (aim - ln["a"]) / ln["r"] - self.lead
            if t <= ln["until"]:
                times.append(t)
        return min(times) if times else None

    def _cut(self, now: float, trigger: str, est: dict[str, Any], ln: dict[str, Any]) -> list[tuple]:
        c = self.cyc
        assert c is not None
        c.t_cut = now
        self.prev_cut_t = now
        c.trigger = trigger
        c.T_hat_cut = ln["a"] + ln["r"] * now
        c.rate_cut = ln["r"]
        c.lead_used = self.lead
        c.fresh_points = c.line_points if c.line and not ln["model_only"] else 0
        c.stale_cut = bool(ln["model_only"]) and now - c.t0 > self.p.start_phase_s
        self.phase = MEASURING
        self.cut_at = None
        self.measure_deadline = None
        return [("cut", trigger)]

    def _maybe_finish_measure(self, now: float) -> list[tuple]:
        c = self.cyc
        assert c is not None and c.t_cut is not None
        end = c.t_cut + self.p.measure_s
        if now < end:
            return []
        post = self._post_cut_values(end)
        if post and max(post) == post[-1] and now < end + self.p.measure_extend_s:
            self.measure_deadline = end + self.p.measure_extend_s  # still rising at the end: wait a bit more
            return []
        return self._close(now, None)

    def _post_cut_values(self, upto: float) -> list[float]:
        """Readings after the cut as change events; a lone glitch is smoothed away, a value that held is kept."""
        c = self.cyc
        assert c is not None and c.t_cut is not None
        pts = [(t, v) for t, v in c.reports if c.t_cut < t <= upto + self.p.measure_extend_s]
        ev: list[tuple[float, float]] = []
        for t, v in pts:
            if not ev or ev[-1][1] != v:
                ev.append((t, v))
        smooth = despike([v for _, v in ev])
        end = pts[-1][0] if pts else 0.0
        out = []
        for i, (t, v) in enumerate(ev):
            nxt = ev[i + 1][0] if i + 1 < len(ev) else end
            out.append(v if nxt - t >= self.p.persist_s else smooth[i])
        return out

    def _reject_reason(self) -> str:
        c = self.cyc
        assert c is not None
        if c.reject:
            return c.reject
        if c.restarted:
            return "restarted"
        if c.peak is None:
            return "no_peak"
        if c.fresh_points < self.p.learn_min_points:
            return "few_fresh_readings"
        if not (self.p.rate_min <= c.rate_cut <= self.p.rate_max):
            return "rate_out_of_range"
        if c.peak >= self.p.boil_peak:
            return "boiled"  # it ran to the boil (the cut did not take effect): no information about the coasting
        if c.stale_cut:
            return "stale_model_cut"
        if c.rate_top > 0 and abs(c.rate_cut - c.rate_top) > self.p.rate_match * c.rate_top:
            return "rate_mismatch"  # the cut used a rate this cycle's readings contradict: peak says little about L
        return ""

    def _close(self, now: float, reason: str | None) -> list[tuple]:
        c = self.cyc
        actions: list[tuple] = []
        if c is None:
            self.phase = IDLE
            return actions
        if reason and not c.reject:
            c.reject = reason
        if c.t_cut is not None:
            post = self._post_cut_values(c.t_cut + self.p.measure_s)
            if post:
                c.peak = max(post)
                ok = self._peak_window_ok(post)
                if not ok and not c.reject:
                    c.reject = "bad_peak_window"
        reject = self._reject_reason()
        if c.t_cut is not None and c.peak is not None and c.trigger == "raw_guard" and not reject:
            overshoot = c.peak > self.p.target
            if not overshoot:
                reject = "guard_cut_no_overshoot"
        lead_after = self.lead
        if not reject and c.peak is not None:
            lead_after = self._learn(c)
        if c.rate_top > 0 and not c.restarted and c.reject not in ("manual_plug", "reheat"):
            self.rate_hist.append(min(max(c.rate_top, self.p.rate_min), self.p.rate_max))
            self.rate_hist = self.rate_hist[-10:]
        rec = {
            "t0": c.t0,
            "T0": round(c.T0, 1),
            "T0_source": c.T0_source,
            "t_cut": c.t_cut,
            "trigger": c.trigger,
            "T_hat_cut": round(c.T_hat_cut, 1),
            "rate_cut": round(c.rate_cut, 3),
            "lead_used": round(c.lead_used, 2),
            "peak": c.peak,
            "error": None if c.peak is None else round(c.peak - self.p.target, 1),
            "accepted": not reject,
            "reject": reject,
            "lead_after": round(lead_after, 2),
            "readings": [(round(t - c.t0, 1), v) for t, v in c.reports][:200],
        }
        self.cycles.append(rec)
        del self.cycles[:-50]
        self.closed.append(rec)
        actions.append(("cycle_closed", rec))
        self.phase = IDLE
        self.cyc = None
        self.cut_at = None
        return actions

    def _peak_window_ok(self, post: list[float]) -> bool:
        c = self.cyc
        assert c is not None and c.t_cut is not None
        times = [t for t, _ in c.reports if t > c.t_cut]
        if len(post) < self.p.min_peak_readings or not times:
            return False
        if times[-1] < c.t_cut + 45:
            return False
        # Every report counts, not only changes: the adapter polls while measuring, so a long silence
        # means the link was lost and the peak may have been missed.
        gaps = [b - a for a, b in zip([c.t_cut] + times, times)]
        if max(gaps) > self.p.max_report_gap_s:
            return False
        # Still rising at the end of the window (or a frozen sensor): the true peak was not seen.
        recent = [v for t, v in c.reports if t > times[-1] - self.p.plateau_s and t > c.t_cut]
        earlier = [v for t, v in c.reports if c.t_cut < t <= times[-1] - self.p.plateau_s]
        return not (recent and (not earlier or max(recent) >= max(earlier) + 1))

    def _learn(self, c: Cycle) -> float:
        p = self.p
        assert c.peak is not None
        lstar = max((c.peak - c.T_hat_cut) / max(c.rate_cut, p.rate_min), 0.0)
        self.lstar_hist.append(lstar)
        self.lstar_hist = self.lstar_hist[-p.hist_len :]
        old = self.lead
        if self.n_accepted < 3:
            gain = p.up_gain if lstar > old else p.down_gain
            new = old + gain * (lstar - old)
            new = min(max(new, old - p.step_down_max), old + p.step_up)
        else:
            target = _quantile75(self.lstar_hist)
            new = min(max(target, old - p.step_down_max), old + p.step_up)
        self.lead = min(max(new, p.lead_min), p.lead_max)
        self.n_accepted += 1
        return self.lead
