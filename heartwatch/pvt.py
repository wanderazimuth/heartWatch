"""The 3-minute alertness test: a brief psychomotor vigilance test (PVT-B), taken on the phone.

A counter appears at random and you tap the screen as soon as you see it. The rules and
scoring follow the published PVT-B (Basner, Mollicone & Dinges 2011, Acta Astronautica
69:949-959), so the numbers mean what they mean in the sleep-loss research:

- 3 minutes; a new stimulus 1 to 4 seconds after the last tap, the 1 s that the
  reaction time is shown included;
- a tap 100 ms or more after the stimulus is a response. A tap with no stimulus, or
  sooner than 100 ms, is a false start (error of commission), and the wait starts over;
- no tap within 30 s counts as a lapse with a 30 s reaction time;
- response speed is the mean of 1/RT, RT in seconds (Basner & Dinges 2011, Sleep
  34:581-591, found it the most sensitive PVT measure of sleep loss); also the slowest
  10% of 1/RT;
- a lapse is a reaction time of 355 ms or more, PVT-B's threshold (the 10-minute PVT
  uses 500 ms);
- performance score is 100% minus lapses and false starts as a share of responses
  and false starts.

The page does the timing and sends every trial; the scoring is done here, so the raw
trials kept in the database can be scored again. Phones add their own touchscreen delay,
so scores are compared to your own earlier tests on the same phone, never to the papers'
numbers. Shown, not scored: nothing here changes training capacity.
"""
from __future__ import annotations

import json
import math
import sqlite3
import statistics
import time
from dataclasses import dataclass

DURATION_MS = 180_000
ISI_MS = (1000, 4000)  # the 1 s feedback included
FALSE_START_MS = 100
TIMEOUT_MS = 30_000
LAPSE_MS = 355
MIN_RESPONSES = 20  # fewer and the test was cut short, not taken
PRACTICE = 1  # the first test is learning the screen; PVT itself shows little learning after that
BASELINE_TESTS = 10  # the last this many tests before a test are its baseline
BASELINE_DAYS = 90
MIN_BASELINE = 5
MAX_TRIALS = 400
MAX_FALSE_STARTS = 400


@dataclass
class Score:
    responses: int  # stimuli answered or timed out, false starts not counted
    speed: float  # mean 1/RT, per second
    slowest_speed: float  # mean 1/RT of the slowest 10%
    median_rt: float  # ms
    lapses: int
    false_starts: int
    performance: float  # percent


def score(trials: list[dict], false_starts: list[float]) -> Score:
    """Scores one test from its trials ({"rt": ms or None for a timeout}) and the taps
    made while waiting (ms into the wait, only their number matters)."""
    rts, early = [], len(false_starts)
    for t in trials:
        rt = t.get("rt")
        if rt is None or rt >= TIMEOUT_MS:
            rts.append(float(TIMEOUT_MS))
        elif rt < FALSE_START_MS:
            early += 1
        else:
            rts.append(float(rt))
    if len(rts) < MIN_RESPONSES:
        raise ValueError(f"only {len(rts)} responses: the test needs at least {MIN_RESPONSES}")
    speeds = sorted(1000 / rt for rt in rts)
    slow = speeds[:max(1, math.ceil(len(speeds) / 10))]
    lapses = sum(rt >= LAPSE_MS for rt in rts)
    return Score(responses=len(rts), speed=statistics.fmean(speeds), slowest_speed=statistics.fmean(slow),
                 median_rt=statistics.median(rts), lapses=lapses, false_starts=early,
                 performance=100 * (1 - (lapses + early) / (len(rts) + early)))


def _ms(v, name: str, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= hi or v != v:
        raise ValueError(f"{name} must be a number of milliseconds from 0 to {hi:g}")
    return round(float(v), 1)


def validate(body: dict) -> dict:
    """A test as the page sends it, checked, or ValueError saying what's wrong."""
    unknown = set(body) - {"started", "trials", "false_starts", "device"}
    if unknown:
        raise ValueError(f"unknown field: {sorted(unknown)[0]}")
    started = body.get("started")
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        raise ValueError("started must be the start time in unix milliseconds")
    if not 1.5e12 < started < (time.time() + 3600) * 1000:
        raise ValueError("started is not a believable time")
    trials, early = body.get("trials"), body.get("false_starts", [])
    if not isinstance(trials, list) or not 0 < len(trials) <= MAX_TRIALS:
        raise ValueError(f"trials must be a list of 1 to {MAX_TRIALS}")
    if not isinstance(early, list) or len(early) > MAX_FALSE_STARTS:
        raise ValueError(f"false_starts must be a list of at most {MAX_FALSE_STARTS}")
    clean = []
    for t in trials:
        if not isinstance(t, dict) or set(t) - {"isi", "rt"}:
            raise ValueError("each trial is {isi, rt}")
        clean.append({"isi": _ms(t.get("isi"), "isi", 60_000),
                      "rt": None if t.get("rt") is None else _ms(t["rt"], "rt", TIMEOUT_MS)})
    device = body.get("device")
    if device is not None and (not isinstance(device, str) or len(device) > 200):
        raise ValueError("device must be text of at most 200 characters")
    return {"started": int(started), "trials": clean,
            "false_starts": [_ms(x, "false start", 60_000) for x in early], "device": device}


def save(conn: sqlite3.Connection, body: dict) -> dict:
    t = validate(body)
    s = score(t["trials"], t["false_starts"])
    with conn:
        cur = conn.execute(
            "INSERT INTO pvt_tests (start, device, trials, false_starts, responses, speed, slowest_speed, median_rt,"
            " lapses, false_start_count, performance, received) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (t["started"] // 1000, t["device"], json.dumps(t["trials"]), json.dumps(t["false_starts"]),
             s.responses, s.speed, s.slowest_speed, s.median_rt, s.lapses, s.false_starts, s.performance,
             int(time.time())))
    return next(x for x in tests_json(conn) if x["id"] == cur.lastrowid)


def delete(conn: sqlite3.Connection, test_id: int) -> bool:
    with conn:
        return conn.execute("DELETE FROM pvt_tests WHERE id = ?", (test_id,)).rowcount > 0


def rescore(conn: sqlite3.Connection) -> int:
    """Scores every kept test again from its raw trials, after a change to the scoring."""
    rows = conn.execute("SELECT id, trials, false_starts FROM pvt_tests").fetchall()
    with conn:
        for r in rows:
            s = score(json.loads(r["trials"]), json.loads(r["false_starts"]))
            conn.execute("UPDATE pvt_tests SET responses = ?, speed = ?, slowest_speed = ?, median_rt = ?, lapses = ?,"
                         " false_start_count = ?, performance = ? WHERE id = ?",
                         (s.responses, s.speed, s.slowest_speed, s.median_rt, s.lapses, s.false_starts,
                          s.performance, r["id"]))
    return len(rows)


def tests_json(conn: sqlite3.Connection) -> list[dict]:
    """Every test, oldest first, each with the baseline it is compared to: the mean and spread
    of response speed and lapses over the BASELINE_TESTS tests before it in the last
    BASELINE_DAYS days, practice left out. None until MIN_BASELINE such tests."""
    rows = conn.execute("SELECT id, start, device, responses, speed, slowest_speed, median_rt, lapses,"
                        " false_start_count, performance FROM pvt_tests ORDER BY start, id").fetchall()
    out = []
    for i, r in enumerate(rows):
        prior = [p for p in out if not p["practice"] and r["start"] - p["start"] <= BASELINE_DAYS * 86400][-BASELINE_TESTS:]
        base = None
        if len(prior) >= MIN_BASELINE:
            sp, la = [p["speed"] for p in prior], [p["lapses"] for p in prior]
            base = {"tests": len(prior), "speed": round(statistics.fmean(sp), 3), "speed_sd": round(statistics.stdev(sp), 3),
                    "lapses": round(statistics.fmean(la), 1), "lapses_sd": round(statistics.stdev(la), 1)}
        out.append({"id": r["id"], "start": r["start"], "device": r["device"], "practice": i < PRACTICE,
                    "responses": r["responses"], "speed": round(r["speed"], 3), "slowest_speed": round(r["slowest_speed"], 3),
                    "median_rt": round(r["median_rt"]), "lapses": r["lapses"], "false_starts": r["false_start_count"],
                    "performance": round(r["performance"], 1), "baseline": base, "verdict": verdict(r["speed"], base)})
    return out


def verdict(speed: float, base: dict | None) -> str | None:
    """Slower, usual or faster than your baseline: a change of a full standard deviation either way.
    The spread is floored at 2% of the mean, so a run of near-identical tests doesn't make noise look big."""
    if not base:
        return None
    sd = max(base["speed_sd"], 0.02 * base["speed"])
    z = (speed - base["speed"]) / sd
    return "slower" if z <= -1 else "faster" if z >= 1 else "usual"


def summary(conn: sqlite3.Connection) -> dict:
    """What the page needs: every test, and the rules it runs the test by."""
    return {"tests": tests_json(conn), "rules": {
            "duration_ms": DURATION_MS, "isi_ms": list(ISI_MS), "false_start_ms": FALSE_START_MS,
            "timeout_ms": TIMEOUT_MS, "lapse_ms": LAPSE_MS, "min_responses": MIN_RESPONSES,
            "min_baseline": MIN_BASELINE, "practice": PRACTICE}}
