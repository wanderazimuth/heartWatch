"""Importing workouts into the database and reading them back."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import math
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterator

from . import climb, fit, gpx, healthconnect, pacetest, ringconn, takeout, thresholdtest
from .config import Config
from .load import Day, Load, series, workout_load, zone

log = logging.getLogger("heartwatch")


@dataclass
class Imported:
    name: str
    status: str  # "added", "duplicate" or "failed: <why>"
    recording: fit.Recording | None = None


WORKOUT_FILES = (".fit", ".gpx")


def fit_files(paths: list[Path]) -> Iterator[tuple[str, bytes]]:
    """(name, contents) of every .fit and .gpx file in the given files, folders and zips."""
    for path in paths:
        if path.is_dir():
            yield from fit_files(sorted(path.rglob("*")))
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                for name in sorted(zf.namelist()):
                    if name.lower().endswith(WORKOUT_FILES):
                        yield Path(name).name, zf.read(name)
        elif path.suffix.lower() in WORKOUT_FILES:
            yield path.name, path.read_bytes()


def import_file(conn: sqlite3.Connection, cfg: Config, name: str, data: bytes) -> Imported:
    if name.lower().endswith(".gpx"):
        return import_gpx(conn, cfg, name, data)
    return import_fit(conn, cfg, name, data)


def import_fit(conn: sqlite3.Connection, cfg: Config, name: str, data: bytes) -> Imported:
    ref = hashlib.sha256(data).hexdigest()
    if conn.execute("SELECT 1 FROM workouts WHERE source_ref = ?", (ref,)).fetchone():
        return Imported(name, "duplicate")
    try:
        rec = fit.read(io.BytesIO(data))
    except Exception as e:
        return Imported(name, f"failed: {e}")
    dest = Path(cfg.archive_dir) / f"{rec.start:%Y}" / name
    if dest.exists() and dest.read_bytes() != data:
        dest = dest.with_name(f"{dest.stem}-{ref[:8]}{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    rel = dest.relative_to(cfg.archive_dir).as_posix()
    start, end = int(rec.start.timestamp()), int(rec.end.timestamp())
    with conn:
        cur = conn.execute(
            "INSERT INTO workouts (start, end, sport, source, source_ref, archive_path, detail, peak_hr, imported, drive_at)"
            " VALUES (?, ?, ?, 'fit', ?, ?, ?, ?, ?, ?)",
            (start, end, rec.sport, ref, rel, rec.fit_sport, max(b for _, b in rec.hr), int(time.time()), _drive_at(rec)))
        rebuild(conn, cfg, overlapping(conn, start, end))
    if rec.sport == "run":
        for kind, mod in (("pace", pacetest), ("threshold", thresholdtest)):
            try:
                mod.save(conn, cur.lastrowid, mod.find(io.BytesIO(data)))
            except Exception as e:  # a test that can't be measured mustn't lose the workout
                log.warning("%s test in %s: %s", kind, name, e)
    try:
        climb.save(conn, cur.lastrowid, climb.find(io.BytesIO(data), _drive_at(rec)))
    except Exception as e:
        log.warning("climbs in %s: %s", name, e)
    return Imported(name, "added", rec)


# A Takeout session mostly covered by .FIT files is the same workout again.
COVERED = 0.8


def import_takeout(conn: sqlite3.Connection, cfg: Config, session: takeout.Session) -> Imported:
    start, end = int(session.start), int(session.end)
    name = f"{datetime.fromtimestamp(start):%Y-%m-%d %H:%M} {session.label or 'unlabelled'}"
    ref = "takeout:" + hashlib.sha256(json.dumps(session.samples).encode()).hexdigest()
    if conn.execute("SELECT 1 FROM workouts WHERE source_ref = ?", (ref,)).fetchone():
        return Imported(name, "duplicate")
    covered = conn.execute(
        "SELECT COALESCE(SUM(MIN(end, ?) - MAX(start, ?)), 0) FROM workouts WHERE source = 'fit' AND start < ? AND end > ?",
        (end, start, end, start)).fetchone()[0]
    if covered >= COVERED * (end - start):
        return Imported(name, "duplicate")
    hr = fit.clean([(t - start, bpm) for t, bpm in session.samples])
    if len(hr) < 2:
        return Imported(name, "failed: too short to use")
    dest = Path(cfg.archive_dir) / "takeout" / f"{datetime.fromtimestamp(start):%Y}" / f"{start}.json.gz"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dest, "wt") as f:
        json.dump({"sport": session.sport, "label": session.label, "samples": session.samples}, f)
    with conn:
        conn.execute(
            "INSERT INTO workouts (start, end, sport, source, source_ref, archive_path, detail, peak_hr, imported)"
            " VALUES (?, ?, ?, 'takeout', ?, ?, ?, ?, ?)",
            (start, end, session.sport, ref, dest.relative_to(cfg.archive_dir).as_posix(), session.label,
             max(b for _, b in hr), int(time.time())))
        rebuild(conn, cfg, overlapping(conn, start, end))
    return Imported(name, "added")


def import_gpx(conn: sqlite3.Connection, cfg: Config, name: str, data: bytes) -> Imported:
    """A GPX workout (Runkeeper's export). Tracks without heart rate are skipped: there's nothing to score."""
    ref = "gpx:" + hashlib.sha256(data).hexdigest()
    if conn.execute("SELECT 1 FROM workouts WHERE source_ref = ?", (ref,)).fetchone():
        return Imported(name, "duplicate")
    try:
        rec = gpx.read(name, data)
    except ValueError as e:
        return Imported(name, "no heart rate" if "heart-rate" in str(e) else f"failed: {e}")
    except Exception as e:
        return Imported(name, f"failed: {e}")
    start, end = int(rec.start.timestamp()), int(rec.end.timestamp())
    if end - start < takeout.MIN_SESSION:
        return Imported(name, "failed: too short to use")
    covered = conn.execute(
        "SELECT COALESCE(SUM(MIN(end, ?) - MAX(start, ?)), 0) FROM workouts WHERE start < ? AND end > ?",
        (end, start, end, start)).fetchone()[0]
    if covered >= COVERED * (end - start):
        return Imported(name, "duplicate")
    dest = Path(cfg.archive_dir) / "gpx" / f"{rec.start.astimezone():%Y}" / name
    if dest.exists() and dest.read_bytes() != data:
        dest = dest.with_name(f"{dest.stem}-{ref[4:12]}{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    with conn:
        conn.execute(
            "INSERT INTO workouts (start, end, sport, source, source_ref, archive_path, detail, peak_hr, imported)"
            " VALUES (?, ?, ?, 'gpx', ?, ?, ?, ?, ?)",
            (start, end, rec.sport, ref, dest.relative_to(cfg.archive_dir).as_posix(), rec.fit_sport,
             max(b for _, b in rec.hr), int(time.time())))
        rebuild(conn, cfg, overlapping(conn, start, end))
    return Imported(name, "added", rec)


def import_ringconn(conn: sqlite3.Connection, cfg: Config, name: str, data: bytes) -> list[ringconn.Vitals]:
    """Store a RingConn export's days (newer exports win) and archive the file. Raises ValueError."""
    days = ringconn.read(name, data)
    if not days:
        raise ValueError("no days with ring data in this file")
    name = Path(name).name
    dest = Path(cfg.archive_dir) / "ringconn" / name
    if dest.exists() and dest.read_bytes() != data:
        dest = dest.with_name(f"{dest.stem}-{hashlib.sha256(data).hexdigest()[:8]}{dest.suffix}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    now = int(time.time())
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO vitals (day, avg_hr, min_hr, max_hr, spo2, hrv, hrv_min, hrv_max, imported)"
            " VALUES (:day, :avg_hr, :min_hr, :max_hr, :spo2, :hrv, :hrv_min, :hrv_max, :imported)",
            [{"day": v.day.isoformat(), **v.values(), "imported": now} for v in days])
    return days


def vitals(conn: sqlite3.Connection) -> dict[date, sqlite3.Row]:
    return {date.fromisoformat(r["day"]): r for r in conn.execute("SELECT * FROM vitals ORDER BY day")}


# Matching the phone's HRV to the exports': how many days must have both, and how far off the factor
# may be. An HRV warning can be as little as 7% below normal, so it has to be well inside that.
MIN_SHARED_DAYS = 10
MAX_SCALE_ERROR = 0.035
T_95 = 2.262  # Student's t for 10 days; a little strict with more


def _exported_hrv(conn: sqlite3.Connection) -> dict[date, float]:
    return {d: r["hrv"] for d, r in vitals(conn).items() if r["hrv"] is not None}


def _scale(phone: dict[date, float], exported: dict[date, float]) -> float | None:
    logs = [math.log(phone[d] / v) for d, v in exported.items() if d in phone and v > 0]
    n = len(logs)
    if n < MIN_SHARED_DAYS:
        return None
    mean = sum(logs) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in logs) / (n - 1))
    return math.exp(mean) if T_95 * sd / math.sqrt(n) < MAX_SCALE_ERROR else None


def hrv_scale(conn: sqlite3.Connection) -> float | None:
    """What the phone's whole-day HRV reads for every 1 ms in a RingConn export, from the days that
    have both. None while they're too few, or too far apart, to trust: HRV then sits out of readiness."""
    return _scale(healthconnect.day_hrv(conn), _exported_hrv(conn))


def hrv_readings(conn: sqlite3.Connection) -> dict[date, float]:
    """HRV by day, the one the whole app uses: the ring's average over the whole day.

    A day a RingConn export covers has the export's figure. The others come from the readings the
    phone sends, put on the same scale, once hrv_scale can be trusted. Nights asleep only
    (healthconnect.night_vitals) read lower and are never mixed in: a week of one against a normal
    range of the other would look like a drop."""
    exported, phone = _exported_hrv(conn), healthconnect.day_hrv(conn)
    scale = _scale(phone, exported)
    if scale is None:
        return exported
    return dict(sorted(({d: v / scale for d, v in phone.items()} | exported).items()))


def _drive_at(rec: fit.Recording) -> int | None:
    return None if rec.drive is None else int(rec.start.timestamp() + rec.drive)


def samples(cfg: Config, row: sqlite3.Row) -> list[tuple[float, int]]:
    """A workout's cleaned heart rate as (unix seconds, bpm), read back from the archive.

    A car ride at the end is left out, unless it was marked to count after all."""
    # archive_path is relative to archive_dir, so the archive can move between machines.
    path = Path(cfg.archive_dir) / row["archive_path"]
    if row["source"] == "takeout":
        with gzip.open(path, "rt") as f:
            raw = json.load(f)["samples"]
        t0 = raw[0][0]
        return [(t0 + t, bpm) for t, bpm in fit.clean([(t - t0, bpm) for t, bpm in raw])]
    if row["source"] == "gpx":
        rec = gpx.read(path.name, path.read_bytes())
        t0 = rec.start.timestamp()
        return [(t0 + t, bpm) for t, bpm in rec.hr]
    rec = fit.read(path)
    t0 = rec.start.timestamp()
    cut = row["drive_at"] if row["drive_at"] and not row["keep_drive"] else float("inf")
    return [(t0 + t, bpm) for t, bpm in rec.hr if t0 + t < cut]


# The TICKR X records on its own whenever it's worn, so most app recordings
# sit inside a longer strap recording of the same heartbeats, and Takeout has
# the app's heart rate a second time. Each second is counted once, by the best
# recording of it: a .FIT file over Takeout or GPX, a typed workout (run, strength, hike)
# over an untyped one, then the shorter over the longer.
def _priority(row: sqlite3.Row) -> tuple:
    sport = row["sport_override"] or row["sport"]
    return (row["source"] != "fit", sport == "other", row["end"] - row["start"], row["id"])


def overlapping(conn: sqlite3.Connection, start: int, end: int) -> list[int]:
    """Ids of every workout linked to [start, end] through a chain of overlaps."""
    ids: set[int] = set()
    lo, hi = start, end
    while True:
        rows = conn.execute("SELECT id, start, end FROM workouts WHERE start < ? AND end > ?", (hi, lo)).fetchall()
        if {r["id"] for r in rows} <= ids:
            return sorted(ids)
        ids |= {r["id"] for r in rows}
        lo, hi = min([lo] + [r["start"] for r in rows]), max([hi] + [r["end"] for r in rows])


def rebuild(conn: sqlite3.Connection, cfg: Config, ids: list[int]) -> None:
    """Recompute the histograms of these workouts from their archived files."""
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    rows = sorted(conn.execute(f"SELECT * FROM workouts WHERE id IN ({marks})", ids).fetchall(), key=_priority)
    claimed: list[tuple[int, int]] = []
    with conn:
        for row in rows:
            own = [(t, bpm) for t, bpm in samples(cfg, row) if not any(s <= t <= e for s, e in claimed)]
            conn.execute("DELETE FROM hr_hist WHERE workout_id = ?", (row["id"],))
            conn.executemany("INSERT INTO hr_hist (workout_id, bpm, seconds) VALUES (?, ?, ?)",
                             [(row["id"], bpm, s) for bpm, s in fit.histogram(own).items()])
            claimed.append((row["start"], row["end"]))


def keep_drive(conn: sqlite3.Connection, cfg: Config, workout_id: int, keep: bool) -> bool:
    """Count a workout's car ride after all, or leave it out again. False if there's none to change."""
    row = conn.execute("SELECT start, end, drive_at, archive_path FROM workouts WHERE id = ? AND drive_at IS NOT NULL",
                       (workout_id,)).fetchone()
    if row is None:
        return False
    with conn:
        conn.execute("UPDATE workouts SET keep_drive = ? WHERE id = ?", (int(keep), workout_id))
    rebuild(conn, cfg, overlapping(conn, row["start"], row["end"]))
    try:
        climb.save(conn, workout_id, climb.find(Path(cfg.archive_dir) / row["archive_path"],
                                                None if keep else row["drive_at"]))
    except Exception as e:
        log.warning("climbs in workout %s: %s", workout_id, e)
    return True


def mark_drive(conn: sqlite3.Connection, cfg: Config, at: int, clear: bool = False) -> sqlite3.Row | None:
    """Mark by hand that a car ride began at unix time at, in the .FIT workout recording then
    (the one running latest past it, if two overlap). Recordings without GPS, like the strap's
    own, can't have one found. clear=True takes a hand-marked drive off that workout instead.
    Returns the workout, or None if no .FIT workout covers that time."""
    row = conn.execute("SELECT * FROM workouts WHERE source = 'fit' AND start < ? AND end > ?"
                       " ORDER BY end DESC LIMIT 1", (at, at)).fetchone()
    if row is None:
        return None
    if clear:
        # A drive found in the file wasn't marked by hand; leave it.
        drive_at, by_hand = (None, 0) if row["drive_by_hand"] else (row["drive_at"], 0)
    else:
        drive_at, by_hand = at, 1
    with conn:
        conn.execute("UPDATE workouts SET drive_at = ?, drive_by_hand = ?, keep_drive = 0 WHERE id = ?",
                     (drive_at, by_hand, row["id"]))
    rebuild(conn, cfg, overlapping(conn, row["start"], row["end"]))
    try:
        climb.save(conn, row["id"], climb.find(Path(cfg.archive_dir) / row["archive_path"], drive_at))
    except Exception as e:
        log.warning("climbs in workout %s: %s", row["id"], e)
    return conn.execute("SELECT * FROM workouts WHERE id = ?", (row["id"],)).fetchone()


def scan_drives(conn: sqlite3.Connection, cfg: Config) -> int:
    """Look for car rides at the end of every archived .FIT workout again. Returns how many have one.

    Drives marked by hand (mark_drive) are kept as they are."""
    changed: list[sqlite3.Row] = []
    found = conn.execute("SELECT COUNT(*) FROM workouts WHERE source = 'fit' AND drive_by_hand"
                         " AND drive_at IS NOT NULL").fetchone()[0]
    for row in conn.execute("SELECT id, start, end, archive_path, drive_at FROM workouts"
                            " WHERE source = 'fit' AND NOT drive_by_hand").fetchall():
        try:
            drive_at = _drive_at(fit.read(Path(cfg.archive_dir) / row["archive_path"]))
        except Exception as e:
            log.warning("looking for a drive in %s: %s", row["archive_path"], e)
            continue
        found += drive_at is not None
        if drive_at != row["drive_at"]:
            with conn:
                conn.execute("UPDATE workouts SET drive_at = ? WHERE id = ?", (drive_at, row["id"]))
            changed.append(row)
    for row in changed:
        rebuild(conn, cfg, overlapping(conn, row["start"], row["end"]))
    return found


def rebuild_all(conn: sqlite3.Connection, cfg: Config) -> int:
    done: set[int] = set()
    for row in conn.execute("SELECT id, start, end FROM workouts ORDER BY start").fetchall():
        if row["id"] not in done:
            group = overlapping(conn, row["start"], row["end"])
            rebuild(conn, cfg, group)
            done |= set(group)
    return len(done)


@dataclass
class Workout:
    id: int
    start: datetime  # local time
    end: datetime
    sport: str
    peak_hr: int
    hist: dict[int, float]  # only the seconds this workout owns; see rebuild()
    source: str = "fit"  # "fit", "takeout" or "gpx"

    @property
    def minutes(self) -> float:
        return sum(self.hist.values()) / 60

    def active_minutes(self, cfg: Config) -> float:
        """Minutes in zone 1 or above, so a strap left on at rest isn't a workout."""
        return sum(s for b, s in self.hist.items() if zone(b, cfg) >= 1) / 60

    def workout_minutes(self, cfg: Config) -> float:
        """All of a recording you started as a run, strength or hike, however easy it was. Only the
        active minutes of one the strap made by itself, or of a Takeout session, whose type is a
        guess from whatever Google Fit activity it overlaps."""
        chosen = self.sport != "other" and self.source != "takeout"
        return self.minutes if chosen else self.active_minutes(cfg)

    @property
    def avg_hr(self) -> float:
        total = sum(self.hist.values())
        return sum(b * s for b, s in self.hist.items()) / total if total else 0.0

    @property
    def max_hr(self) -> int:
        return max(self.hist, default=0)


MIN_ACTIVE_MINUTES = 5  # of workout_minutes()


def is_workout(w: Workout, cfg: Config) -> bool:
    """Leftovers of a strap recording (warm-up, strap on at rest) aren't workouts of their own."""
    return w.workout_minutes(cfg) >= MIN_ACTIVE_MINUTES


def workouts(conn: sqlite3.Connection) -> list[Workout]:
    hists: dict[int, dict[int, float]] = {}
    for row in conn.execute("SELECT workout_id, bpm, seconds FROM hr_hist"):
        hists.setdefault(row["workout_id"], {})[row["bpm"]] = row["seconds"]
    return [
        Workout(row["id"], datetime.fromtimestamp(row["start"]), datetime.fromtimestamp(row["end"]),
                row["sport_override"] or row["sport"], row["peak_hr"] or 0, hists.get(row["id"], {}), row["source"])
        for row in conn.execute("SELECT * FROM workouts ORDER BY start")
    ]


def daily_loads(ws: list[Workout], cfg: Config) -> dict[date, Load]:
    out: dict[date, Load] = {}
    for w in ws:
        out.setdefault(w.start.date(), Load())
        out[w.start.date()] += workout_load(w.hist, cfg)
    return out


def training_days(ws: list[Workout], cfg: Config, start: date, end: date) -> list[Day]:
    """load.series() of these workouts, labor counted as labor."""
    return series(daily_loads(ws, cfg), cfg, start, end, daily_loads([w for w in ws if w.sport == "labor"], cfg))
