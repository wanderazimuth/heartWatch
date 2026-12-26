"""The daily check-in: one tap on the Today page for how your body feels, compared with normal.

Worse, normal or better than normal, the scale of the DALDA questionnaire, so the answers need no
baseline of their own. In a review of 56 studies (Saw, Main & Gastin 2016, Br J Sports Med
50:281-291) what athletes said about how they felt followed training load more closely than most
measurements did. Those were longer questionnaires: this one-tap version hasn't been tested, so
it's one warning among three in the readiness status (load.readiness), not a verdict.

The page asks before it shows the readiness numbers, so they can't sway the answer. "Worse" can
say why: tired, sore or sick. Sick makes the day's status Sick and keeps the night out of what
counts as normal. Nothing reminds you or counts missed days, and after SKIPS skips in a row the
question stops covering the numbers until you next answer it.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import date

FEELS = ("worse", "normal", "better")
REASONS = ("tired", "sore", "sick")
SKIPS = 7


def save(conn: sqlite3.Connection, body: dict, today: date) -> dict:
    """Keep today's answer (feel None: skipped), or ValueError saying what's wrong with it."""
    unknown = set(body) - {"day", "feel", "reason"}
    if unknown:
        raise ValueError(f"unknown field {', '.join(sorted(unknown))}")
    if "feel" not in body:
        raise ValueError("feel is missing")
    feel, reason = body["feel"], body.get("reason")
    if feel is not None and feel not in FEELS:
        raise ValueError(f"feel must be {', '.join(FEELS)} or null")
    if reason is not None and (feel != "worse" or reason not in REASONS):
        raise ValueError(f"reason must be {', '.join(REASONS)} or null, and only with worse")
    if body.get("day") != today.isoformat():
        raise ValueError("Only today can be answered; this page was from another day.")
    with conn:
        # A skip never replaces an answer (a second page left open, say).
        conn.execute("INSERT INTO checkins (day, feel, reason, answered) VALUES (?, ?, ?, ?)"
                     " ON CONFLICT (day) DO UPDATE SET feel = excluded.feel, reason = excluded.reason,"
                     " answered = excluded.answered WHERE excluded.feel IS NOT NULL",
                     (today.isoformat(), feel, reason, int(time.time())))
    return today_json(conn, today)


def today_json(conn: sqlite3.Connection, today: date) -> dict:
    """Today's answer, and whether to ask for one before showing readiness."""
    row = conn.execute("SELECT feel, reason FROM checkins WHERE day = ?", (today.isoformat(),)).fetchone()
    before = conn.execute("SELECT feel FROM checkins WHERE day < ? ORDER BY day DESC LIMIT ?", (today.isoformat(), SKIPS)).fetchall()
    stopped = len(before) == SKIPS and all(r["feel"] is None for r in before)
    return {"day": today.isoformat(), "feel": row and row["feel"], "reason": row and row["reason"],
            "answered": row is not None, "ask": row is None and not stopped}


def answers(conn: sqlite3.Connection) -> dict[date, tuple[str | None, str | None]]:
    """Each day answered or skipped: (feel, reason)."""
    return {date.fromisoformat(r["day"]): (r["feel"], r["reason"]) for r in conn.execute("SELECT day, feel, reason FROM checkins")}


def sick_days(conn: sqlite3.Connection) -> set[date]:
    """Days you said you were sick: the nights that ended those mornings."""
    return {date.fromisoformat(r["day"]) for r in conn.execute("SELECT day FROM checkins WHERE reason = 'sick'")}
