"""The Zombism Risk Index: does last night look like you're coming down with something?

Every night the ring measures resting heart rate, breathing rate, skin temperature, blood
oxygen and (since its 2026-12 firmware) HRV. An illness moves several of them at once:
resting heart rate and breathing up, skin temperature up with a fever, oxygen and HRV down.
One odd number on its own means little (a late dinner, a drink, a hot room).

Each measure is compared with your own normal: the last 30 nights you were well, however far
back they go, so an illness can't make itself look normal or use up what it's judged against.
How far out it is, in standard deviations, scores 0 (within 1 SD) to 1 (4 SD or more), and
the index is the weighted average of the scores, 0-100.

An outbreak starts on a night when two or more measures are well out (2 SD) and the index
reaches 40: a late night or a big dinner moves resting heart rate alone, and a single
measure isn't enough. It lasts until two nights in a row are back to normal. During it the page
follows recovery and says how much training fits: rest while there's a fever, easy only
while heart rate or breathing are still up, then building back.

Training guidance from your own numbers, not medical advice.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

BASE_DAYS = 30       # well nights a normal is worked out from
MIN_BASE = 10        # and how many of them need a reading
SCORE_FROM = 1.0     # SDs out where a measure starts to score...
SCORE_FULL = 4.0     # ...and where it scores fully
OFF_Z = 2.0          # a measure this far out counts as "off"
CLEAR_Z = 1.5        # and back within this, as normal again
INFECTED_ZRI = 40
CLEAN_NIGHTS = 2     # normal nights in a row that end an outbreak
MAX_OUTBREAK = 42    # past six weeks, whatever's left is the new normal
REHAB_DAYS = 7       # days after an outbreak of easing back in
QUARANTINE_ZRI = 75  # rest, fever or not


@dataclass(frozen=True)
class Metric:
    key: str
    name: str
    unit: str
    sign: int          # +1: higher is the sick direction; -1: lower is
    min_sd: float      # the normal range is never narrower than this
    weight: float
    digits: int


METRICS = [
    Metric("rhr", "Resting heart rate", "bpm", +1, 2.0, 30, 0),
    Metric("resp", "Breathing rate", "breaths/min", +1, 0.25, 25, 1),
    Metric("skin", "Skin temperature", "°F", +1, 0.35, 25, 1),
    Metric("spo2", "Blood oxygen", "%", -1, 0.6, 10, 1),
    Metric("hrv", "HRV", "ms", -1, 3.0, 10, 0),
]
WEIGHTS = {m.key: m.weight for m in METRICS}

LEVELS = [(0, "Human"), (20, "Twitchy"), (40, "Bitten"), (60, "Turning"), (80, "Full zombie")]

STAGES = {
    "quarantine": ("Quarantine", "Rest. No training: walk around the house if you like, drink plenty, sleep as much as you can. "
                                 "A fever is a hard no for workouts."),
    "shambling": ("Shambling", "Easy only, and only if you feel up to it: zone 1–2, 20–40 minutes, walking or an easy spin. "
                               "No intervals, threshold work or long days while heart rate or breathing are still up."),
    "reanimating": ("Reanimating", "Your numbers are back in range but haven't stayed there two nights yet. "
                                   "Easy sessions of normal length are fine; hold off on anything hard."),
    "mostly_human": ("Mostly human", "Outbreak over. Ease back in this week: about three-quarters of your usual load, "
                                     "one harder session if it feels normal. Threshold tests can wait a week."),
    "human": ("Human", "No sign of zombism. Train as planned."),
}


def level(zri: float | None) -> str | None:
    if zri is None:
        return None
    return [name for floor, name in LEVELS if zri >= floor][-1]


@dataclass
class Night:
    day: date
    values: dict[str, float]                    # the night's readings
    base: dict[str, float] = field(default_factory=dict)
    sd: dict[str, float] = field(default_factory=dict)
    z: dict[str, float] = field(default_factory=dict)     # out from normal, + = sick direction
    zri: float | None = None
    off: list[str] = field(default_factory=list)
    outbreak: int | None = None                 # index into the outbreaks, if part of one


@dataclass
class Outbreak:
    start: date
    end: date | None = None          # the second normal night; None while it goes on
    nights: list[date] = field(default_factory=list)
    peak_zri: float = 0
    peak: dict[str, float] = field(default_factory=dict)      # most-sick reading of each measure
    peak_z: dict[str, float] = field(default_factory=dict)
    base: dict[str, float] = field(default_factory=dict)      # your normal when it started
    timed_out: bool = False


def score(z: float) -> float:
    return max(0.0, min(1.0, (z - SCORE_FROM) / (SCORE_FULL - SCORE_FROM)))


def nights(series: dict[str, dict[date, float]], end: date) -> tuple[list[Night], list[Outbreak]]:
    """Every night from the first reading to end, scored, and the outbreaks found in them."""
    first = min((d for s in series.values() for d in s), default=None)
    if first is None:
        return [], []
    out: list[Night] = []
    outbreaks: list[Outbreak] = []
    well: list[date] = []       # nights outside an outbreak, which your normal comes from
    current: Outbreak | None = None
    clean = 0
    d = first
    while d <= end:
        n = Night(d, {k: s[d] for k, s in series.items() if d in s})
        for m in METRICS:
            past = [series[m.key][p] for p in well[-BASE_DAYS:] if p in series.get(m.key, {})]
            if len(past) < MIN_BASE:
                continue
            base = sum(past) / len(past)
            sd = max(m.min_sd, math.sqrt(sum((x - base) ** 2 for x in past) / (len(past) - 1)))
            n.base[m.key], n.sd[m.key] = base, sd
            if m.key in n.values:
                n.z[m.key] = m.sign * (n.values[m.key] - base) / sd
        weight = sum(WEIGHTS[k] for k in n.z)
        # Resting heart rate, or two of the others, before the night gets a number.
        if weight >= 30:
            n.zri = round(100 * sum(WEIGHTS[k] * score(z) for k, z in n.z.items()) / weight)
        n.off = [k for k, z in n.z.items() if z >= OFF_Z]

        if n.zri is not None:
            infected = len(n.off) >= 2 and n.zri >= INFECTED_ZRI
            if current is None and infected:
                current = Outbreak(d, base={k: n.base[k] for k in n.z})
                outbreaks.append(current)
                clean = 0
            if current is not None:
                current.nights.append(d)
                n.outbreak = len(outbreaks) - 1
                if n.zri > current.peak_zri:
                    current.peak_zri = n.zri
                for k, z in n.z.items():
                    if z > current.peak_z.get(k, -99):
                        current.peak_z[k], current.peak[k] = z, n.values[k]
                normal = n.zri < 20 and all(z < CLEAR_Z for z in n.z.values())
                clean = clean + 1 if normal else 0
                if clean >= CLEAN_NIGHTS or (d - current.start).days + 1 >= MAX_OUTBREAK:
                    current.end, current.timed_out = d, clean < CLEAN_NIGHTS
                    if current.timed_out:
                        well += current.nights
                    current = None
        if current is None and n.outbreak is None:
            well.append(d)
        out.append(n)
        d += timedelta(days=1)
    return out, outbreaks


def recovery(o: Outbreak, n: Night) -> int | None:
    """How far back to normal the measures that went out have come, 0-100."""
    parts = [(WEIGHTS[k], max(0.0, min(1.0, (peak - max(n.z[k], 0)) / peak)))
             for k, peak in o.peak_z.items() if peak >= CLEAR_Z and k in n.z]
    if not parts:
        return None
    return round(100 * sum(w * p for w, p in parts) / sum(w for w, _ in parts))


def stage(n: Night, outbreaks: list[Outbreak], today: date) -> str:
    if n.outbreak is not None and outbreaks[n.outbreak].end is None:
        if n.z.get("skin", 0) >= OFF_Z or (n.zri or 0) >= QUARANTINE_ZRI:
            return "quarantine"
        if any(n.z.get(k, 0) >= CLEAR_Z for k in ("rhr", "resp")):
            return "shambling"
        return "reanimating"
    if outbreaks and outbreaks[-1].end and (today - outbreaks[-1].end).days < REHAB_DAYS:
        return "mostly_human"
    return "human"


def cautions(ns: list[Night], outbreaks: list[Outbreak]) -> list[str]:
    """Things worth more than a rest day. Checked on the latest nights of the current outbreak."""
    out = []
    o2 = [n.values.get("spo2") for n in ns[-2:]]
    if len(o2) == 2 and all(v is not None and v < 92 for v in o2):
        out.append("Blood oxygen under 92% two nights running. The ring's reading is an estimate, "
                   "but if you're short of breath or it keeps falling, see a doctor.")
    if outbreaks and outbreaks[-1].end is None:
        hot = 0
        for n in reversed(ns):
            if n.outbreak != len(outbreaks) - 1:
                break
            if n.z.get("skin", 0) >= OFF_Z:
                hot += 1
            elif "skin" in n.z:
                break
        if hot >= 3:
            out.append(f"Skin temperature has been up {hot} nights running. A fever lasting more than "
                       "3 days is worth a call to the doctor.")
    return out


def _r(v: float | None, digits: int = 1):
    return None if v is None else round(v, digits)


def report(series: dict[str, dict[date, float]], today: date, days: int = 120) -> dict:
    """Everything the Zombism page shows, for the last `days` days."""
    ns, outbreaks = nights(series, today)
    if not ns:
        return {"days": [], "zri": [], "metrics": [], "outbreaks": [], "today": None, "levels": LEVELS, "stages": STAGES}
    shown = ns[-days:]
    metrics = []
    for m in METRICS:
        metrics.append({
            "key": m.key, "name": m.name, "unit": m.unit, "sign": m.sign, "digits": m.digits,
            "values": [_r(n.values.get(m.key), m.digits + 1) for n in shown],
            "lo": [_r(n.base[m.key] - CLEAR_Z * n.sd[m.key], 2) if m.key in n.base else None for n in shown],
            "hi": [_r(n.base[m.key] + CLEAR_Z * n.sd[m.key], 2) if m.key in n.base else None for n in shown],
            "nights": sum(m.key in n.values for n in ns[-BASE_DAYS:]),
        })
    # The latest night with a number; today's ring data may not have arrived yet.
    last = next((n for n in reversed(ns) if n.zri is not None), ns[-1])
    st = stage(last, outbreaks, today)
    cur = outbreaks[last.outbreak] if last.outbreak is not None else None
    readings = []
    for m in METRICS:
        v, base, z = last.values.get(m.key), last.base.get(m.key), last.z.get(m.key)
        state = "learning" if base is None else "missing" if z is None else \
            "off" if z >= OFF_Z else "high" if z >= CLEAR_Z else "normal"
        readings.append({"key": m.key, "value": _r(v, m.digits + 1), "base": _r(base, 2),
                         "range": [_r(base - CLEAR_Z * last.sd[m.key], 2), _r(base + CLEAR_Z * last.sd[m.key], 2)] if base is not None else None,
                         "z": _r(z, 2), "state": state})
    return {
        "days": [n.day.isoformat() for n in shown],
        "zri": [n.zri for n in shown],
        "sick": [n.outbreak is not None for n in shown],
        "metrics": metrics,
        "levels": LEVELS,
        "stages": STAGES,
        "today": {
            "day": last.day.isoformat(), "zri": last.zri, "level": level(last.zri), "stage": st,
            "stage_name": STAGES[st][0], "advice": STAGES[st][1], "readings": readings,
            "outbreak_day": (last.day - cur.start).days + 1 if cur else None,
            "recovery": recovery(cur, last) if cur and cur.end is None else None,
            "cautions": cautions(ns, outbreaks),
        },
        "outbreaks": [{
            "start": o.start.isoformat(), "end": o.end.isoformat() if o.end else None,
            "nights": len(o.nights), "days": ((o.end or last.day) - o.start).days + 1,
            "peak_zri": o.peak_zri, "timed_out": o.timed_out,
            "peak": {k: _r(v, 1) for k, v in o.peak.items() if o.peak_z.get(k, 0) >= CLEAR_Z},
            "base": {k: _r(v, 1) for k, v in o.base.items()},
        } for o in reversed(outbreaks)],
    }


def series_from(conn) -> dict[str, dict[date, float]]:
    """The nightly readings, from Health Connect. HRV is the exports' whole-day figure, so its normal
    and its nights are on one scale (store.hrv_readings); it's missing after the last export."""
    from . import healthconnect, store
    v = healthconnect.night_vitals(conn)
    return {
        "rhr": healthconnect.resting_hr(conn),
        "resp": v.get("resp", {}),
        "skin": {d: c * 1.8 for d, c in v.get("skin_temp", {}).items()},   # a difference: °C to °F is just ×1.8
        "spo2": v.get("spo2", {}),
        "hrv": store.hrv_readings(conn),
    }


def outbreak_days(series: dict[str, dict[date, float]], end: date) -> set[date]:
    """Every day up to end with an outbreak going on, ring data or not. The second normal night ends one."""
    _, outbreaks = nights(series, end)
    spans = [(o.start, o.end or end + timedelta(days=1)) for o in outbreaks]
    return {a + timedelta(days=i) for a, b in spans for i in range((b - a).days)}


def sick_days(conn, end: date) -> set[date]:
    """Every night that was part of an outbreak, to keep out of the readiness baselines."""
    _, outbreaks = nights(series_from(conn), end)
    return {d for o in outbreaks for d in o.nights}
