"""Training load from heart rate, and the averages built on it.

All of HeartWatch's numbers come from here, so tuning means changing Config,
never this file.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta

from .config import Config

# Heart-rate reserve fractions where zones 1-5 start.
ZONE_STARTS = (0.5, 0.6, 0.7, 0.8, 0.9)
# With a lactate threshold heart rate (cfg.lthr, from a threshold test): where zones 2-5 start, in
# percent of it (Friel's running zones). Zone 1 still starts at half the reserve, so time spent
# standing around stays out of the zones either way.
LTHR_ZONE_STARTS = (85, 90, 95, 100)
THRESHOLD_ZONE = 3  # zones 3-4 are threshold load
ANAEROBIC_ZONE = 5  # zone 5, above threshold, is anaerobic

OVERTRAINING_BELOW = -25
# Once overtraining risk is on, it stays on until capacity is back above this, so a capacity
# hovering around -25 doesn't flick the state on and off.
OVERTRAINING_CLEARS = -20


def reserve(bpm: float, cfg: Config) -> float:
    """Where a heart rate sits between resting (0) and max (1)."""
    return min(1.0, max(0.0, (bpm - cfg.resting_hr) / (cfg.max_hr - cfg.resting_hr)))


def zone(bpm: float, cfg: Config) -> int:
    """0 below zone 1, else 1-5."""
    r = reserve(bpm, cfg)
    if not cfg.lthr:
        return sum(r >= s for s in ZONE_STARTS)
    # Whole percentages, so a bpm right on an edge can't land either side by rounding.
    return 0 if r < ZONE_STARTS[0] else 1 + sum(bpm * 100 >= p * cfg.lthr for p in LTHR_ZONE_STARTS)


def zone_bounds(cfg: Config) -> list[tuple[int, int]]:
    """bpm range of each zone, for display."""
    hrr = cfg.max_hr - cfg.resting_hr
    if cfg.lthr:
        edges = [round(cfg.resting_hr + ZONE_STARTS[0] * hrr)] + [-(-p * cfg.lthr // 100) for p in LTHR_ZONE_STARTS]
    else:
        edges = [round(cfg.resting_hr + s * hrr) for s in ZONE_STARTS]
    return list(zip(edges, edges[1:] + [cfg.max_hr]))


@dataclass
class Load:
    aerobic: float = 0.0
    threshold: float = 0.0
    anaerobic: float = 0.0

    @property
    def total(self) -> float:
        return self.aerobic + self.threshold + self.anaerobic

    def __iadd__(self, other: Load) -> Load:
        self.aerobic += other.aerobic
        self.threshold += other.threshold
        self.anaerobic += other.anaerobic
        return self


def load_top(cfg: Config) -> int:
    """The heart rate load is scored up to: threshold (LTHR) when there is one, else max.

    Like Wahoo, which scores against threshold heart rate. It also keeps one high
    max reading from shrinking every workout's load."""
    return cfg.lthr or cfg.max_hr


def load_reserve(bpm: float, cfg: Config) -> float:
    """Where a heart rate sits between resting (0) and load_top (1)."""
    return min(1.0, max(0.0, (bpm - cfg.resting_hr) / (load_top(cfg) - cfg.resting_hr)))


def workout_load(hist: dict[int, float], cfg: Config) -> Load:
    """Banister TRIMP from seconds-per-bpm, split by kind of effort.

    Both TRIMP and the split use the reserve up to load_top: zones start at
    ZONE_STARTS of it, zones 1-2 aerobic, 3-4 threshold, 5 anaerobic. The zones
    shown on the charts (zone()) are separate and can come from LTHR."""
    out = Load()
    for bpm, seconds in hist.items():
        r = load_reserve(bpm, cfg)
        trimp = seconds / 60 * r * 0.64 * math.exp(1.92 * r)
        z = sum(r >= s for s in ZONE_STARTS)
        if z >= ANAEROBIC_ZONE:
            out.anaerobic += trimp
        elif z >= THRESHOLD_ZONE:
            out.threshold += trimp
        else:
            out.aerobic += trimp
    return out


@dataclass
class Day:
    day: date
    load: Load  # that day's workouts
    long_term: Load  # per-dimension long-term load
    short_term: float  # fatigue
    fitness: float
    capacity: float
    change: float  # 7-day average fitness vs the same 4 weeks earlier, as a fraction
    state: str

    @property
    def ltl(self) -> float:
        return self.long_term.total


def state_of(capacity: float, change: float, previous: str | None = None) -> str:
    if capacity < OVERTRAINING_BELOW or (previous == "Overtraining risk" and capacity < OVERTRAINING_CLEARS):
        return "Overtraining risk"
    # Detraining is not training enough, so it needs you rested: never while carrying fatigue.
    if change < -0.08 and capacity >= 0:
        return "Detraining"
    if capacity > 8:
        return "Recovering"
    if capacity < -3 and change > 0.02:
        return "Building"
    return "Maintaining"


def zero_lag(xs: list[float], days: float) -> list[float]:
    """An exponential average run forward and again backward, then the two averaged: smooth,
    but with no lag either way. The last few days have no later days to smooth with, so
    they still move a little as new days come in."""
    fwd, back = [], [0.0] * len(xs)
    for x in xs:
        fwd.append(x if not fwd else fwd[-1] + (x - fwd[-1]) / days)
    for i in range(len(xs) - 1, -1, -1):
        back[i] = xs[i] if i == len(xs) - 1 else back[i + 1] + (xs[i] - back[i + 1]) / days
    return [(f + b) / 2 for f, b in zip(fwd, back)]


def series(daily: dict[date, Load], cfg: Config, start: date, end: date,
           labor: dict[date, Load] | None = None) -> list[Day]:
    """One Day per date from start to end, with every average starting from zero at start.

    labor: the part of daily that was physical work, like digging or roofing. All of it tires you,
    but only its aerobic part builds fitness: lifting and bracing push heart rate up without the
    training a run at that heart rate gives.

    Fitness score is long-term load and training capacity is long-term minus short-term load,
    each smoothed with zero_lag over fitness_days and capacity_days."""
    la = lt = ln = stl = 0.0
    rows = []
    d = start
    while d <= end:
        load, work = daily.get(d, Load()), (labor or {}).get(d, Load())
        la += (load.aerobic - la) / cfg.aerobic_days
        lt += (load.threshold - work.threshold - lt) / cfg.threshold_days
        ln += (load.anaerobic - work.anaerobic - ln) / cfg.anaerobic_days
        stl += (load.aerobic + cfg.threshold_fatigue * load.threshold
                + cfg.anaerobic_fatigue * load.anaerobic - stl) / cfg.fatigue_days
        rows.append((d, load, Load(la, lt, ln), stl))
        d += timedelta(days=1)
    ltl = [lt.total for _, _, lt, _ in rows]
    fitness = zero_lag(ltl, cfg.fitness_days)
    capacity = zero_lag([l - stl for l, (_, _, _, stl) in zip(ltl, rows)], cfg.capacity_days)
    days: list[Day] = []
    state = None
    week = lambda i: sum(fitness[max(0, i - 6):i + 1]) / (i + 1 - max(0, i - 6))
    for i, (d, load, long_term, stl) in enumerate(rows):
        # A week's average against the same week 4 weeks back, so one big day then or now can't flip it.
        prev = week(i - 28) if i >= 28 else 0.0
        change = (week(i) - prev) / prev if prev > 0 else 0.0
        state = state_of(capacity[i], change, state)
        days.append(Day(d, load, long_term, stl, fitness[i], capacity[i], change, state))
    return days


# Your normal: the average and spread of the 30 days before the current week. (The week itself is
# left out, so a bad week can't drag "normal" down with it, and so are nights you were sick: the
# window reaches further back to make up for them.)
BASE_WEEK = 7
BASE_DAYS = 30
MIN_WEEK = 4       # days with a reading needed in the last 7
MIN_BASELINE = 21  # and in the 30 before that, before the week is judged against them


@dataclass
class Baseline:
    day: date
    value: float | None      # that day's reading
    week: float | None       # 7-day average
    base: float | None       # average of the 30 days before the week
    sd: float | None
    baseline_days: int       # days with a reading in those 30

    @property
    def counts(self) -> bool:
        """Enough nights, this week and in the baseline, to judge the week."""
        return self.week is not None and bool(self.sd) and self.baseline_days >= MIN_BASELINE


def baseline_series(readings: dict[date, float], start: date, end: date,
                    exclude: set[date] | frozenset = frozenset()) -> list[Baseline]:
    """exclude: days kept out of the baseline (sick nights). They still count in the week."""
    out = []
    # Readings by day, from the start of the first day's baseline: slices, not a lookup per day.
    # The baseline can reach back up to twice its length to skip excluded days.
    back = BASE_WEEK + 2 * BASE_DAYS - 1
    first = start - timedelta(days=back)
    vals = [readings.get(first + timedelta(days=i)) for i in range((end - start).days + 1 + back)]
    d = start
    while d <= end:
        j = (d - start).days + back
        week = [v for v in vals[j - BASE_WEEK + 1:j + 1] if v is not None]
        month, seen, i = [], 0, j - BASE_WEEK
        while seen < BASE_DAYS and i >= j - back:
            if first + timedelta(days=i) not in exclude:
                seen += 1
                if vals[i] is not None:
                    month.append(vals[i])
            i -= 1
        w = sum(week) / len(week) if len(week) >= MIN_WEEK else None
        base = sd = None
        if len(month) >= 2:
            base = sum(month) / len(month)
            sd = math.sqrt(sum((x - base) ** 2 for x in month) / (len(month) - 1))
        out.append(Baseline(d, readings.get(d), w, base, sd, len(month)))
        d += timedelta(days=1)
    return out


# Readiness: a status, not a score. Up to three things each give one warning: the week's resting
# heart rate above your normal, its HRV below it, and saying you feel worse than normal today
# (checkin.py). "Above" and "below" are half a standard deviation, the rule the HRV-guided training
# trials used (Nuuttila 2022). No published formula for a combined readiness score has been
# validated, so nothing is weighed or added up, good signs don't cancel a bad one, and training
# capacity stays training load alone.
NORMAL_SD = 0.5
# HRV sits out until the ring's whole-day figure (the old normal, from RingConn exports) and its
# readings asleep (Health Connect) can be put on one scale: PLAN.md, phase 7, step 1.
HRV_COUNTS = False
STATUS = {"ready": "Ready", "easier": "Take it easier", "low": "Low", "sick": "Sick", "unknown": "Not enough nights"}
WARNINGS = {"rhr": "resting heart rate up", "hrv": "HRV down", "feel": "you feel worse than normal"}


@dataclass
class Readiness:
    status: str           # ready / easier / low / sick / unknown (nothing to go on)
    warnings: list[str]   # which of rhr, hrv, feel
    counted: list[str]    # and which there was enough of to judge


def readiness(rhr: Baseline, hrv: Baseline | None, feel: str | None, sick: bool = False) -> Readiness:
    """Today's status. feel: worse / normal / better, or None if you didn't say.
    sick: an outbreak on the Zombie page, or you said so; it wins over everything."""
    counted, warnings = [], []
    for key, b, bad in (("rhr", rhr, 1), ("hrv", hrv, -1)):
        if b is not None and b.counts:
            counted.append(key)
            if bad * (b.week - b.base) > NORMAL_SD * b.sd:
                warnings.append(key)
    if feel is not None:
        counted.append("feel")
        if feel == "worse":
            warnings.append("feel")
    status = "sick" if sick else "unknown" if not counted else ("ready", "easier", "low", "low")[len(warnings)]
    return Readiness(status, warnings, counted)
