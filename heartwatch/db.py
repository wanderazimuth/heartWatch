from __future__ import annotations

import re
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS workouts (
    id INTEGER PRIMARY KEY,
    start INTEGER NOT NULL,          -- unix seconds, UTC
    end INTEGER NOT NULL,
    sport TEXT NOT NULL,             -- run / strength / hike / other, as read from the file
    sport_override TEXT,             -- set by hand when the file got it wrong, or to labor, which no file says
    source TEXT NOT NULL,            -- 'fit', later 'takeout'
    source_ref TEXT NOT NULL UNIQUE, -- sha256 of the file, so re-imports are skipped
    archive_path TEXT,
    detail TEXT,                     -- the file's own sport name
    peak_hr INTEGER,                 -- highest heart rate after removing glitches
    imported INTEGER NOT NULL,
    drive_at INTEGER,                -- a car ride at the end began here (fit.find_drive); after it isn't counted
    keep_drive INTEGER NOT NULL DEFAULT 0, -- set by hand: count it after all
    drive_by_hand INTEGER NOT NULL DEFAULT 0 -- drive_at was marked by hand (mark-drive); rebuild keeps it
);
CREATE INDEX IF NOT EXISTS workouts_start ON workouts (start);

-- Small bits of state: the Dropbox cursor, when the last poll ran.
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Seconds spent at each bpm. Load for any zone settings is computed from this.
CREATE TABLE IF NOT EXISTS hr_hist (
    workout_id INTEGER NOT NULL REFERENCES workouts (id) ON DELETE CASCADE,
    bpm INTEGER NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (workout_id, bpm)
);

-- One row per day from the ring's exports; a later export of the same day replaces it.
CREATE TABLE IF NOT EXISTS vitals (
    day TEXT PRIMARY KEY,            -- YYYY-MM-DD, local
    avg_hr REAL, min_hr REAL, max_hr REAL,
    spo2 REAL,
    hrv REAL, hrv_min REAL, hrv_max REAL,  -- ms; the ring's daily average, min and max
    imported INTEGER NOT NULL
);

-- Records the phone sends from Health Connect: resting heart rate and sleep.
CREATE TABLE IF NOT EXISTS health_records (
    id TEXT PRIMARY KEY,             -- Health Connect's record id; a resent record replaces the old one
    type TEXT NOT NULL,              -- resting_hr / sleep
    start INTEGER NOT NULL,          -- unix seconds
    end INTEGER NOT NULL,
    value REAL NOT NULL,             -- bpm, or seconds asleep
    origin TEXT NOT NULL,            -- the app that wrote it
    detail TEXT,                     -- sleep stages, as JSON
    received INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS health_records_type ON health_records (type, start);

-- Pace tests found in runs (see pacetest.py), measured once when the run is imported.
CREATE TABLE IF NOT EXISTS pace_tests (
    workout_id INTEGER PRIMARY KEY REFERENCES workouts (id) ON DELETE CASCADE,
    start INTEGER NOT NULL,          -- unix seconds, when the test lap began
    seconds REAL NOT NULL,
    distance REAL NOT NULL,          -- metres
    pace REAL NOT NULL,              -- seconds per km over the last 10 minutes
    hr REAL NOT NULL,                -- average over the last 10 minutes
    spread REAL NOT NULL,            -- minute-to-minute pace variation, a fraction
    decoupling REAL NOT NULL,        -- heart rate against pace, second half vs first
    hr_stop INTEGER,                 -- when you stopped, and a minute later
    hr_after INTEGER,
    not_test INTEGER NOT NULL DEFAULT 0  -- marked by hand on the dashboard
);

-- Threshold test candidates in runs (see thresholdtest.py): 25-40 minute laps. Whether one was
-- hard enough to be a test is decided when it's shown.
CREATE TABLE IF NOT EXISTS threshold_tests (
    workout_id INTEGER PRIMARY KEY REFERENCES workouts (id) ON DELETE CASCADE,
    start INTEGER NOT NULL,          -- unix seconds, when the test lap began
    seconds REAL NOT NULL,
    hr REAL NOT NULL,                -- average over the last 20 minutes: the LTHR
    peak INTEGER NOT NULL,           -- highest in the lap
    distance REAL,                   -- metres, whole lap; none without GPS
    pace REAL,                       -- seconds per km over the last 20 minutes
    not_test INTEGER NOT NULL DEFAULT 0  -- marked by hand on the dashboard
);

-- Climbs found in any recording with altitude (see climb.py), found again on a rescan.
CREATE TABLE IF NOT EXISTS climbs (
    id INTEGER PRIMARY KEY,
    workout_id INTEGER NOT NULL REFERENCES workouts (id) ON DELETE CASCADE,
    start INTEGER NOT NULL,          -- unix seconds
    seconds REAL NOT NULL,
    gain REAL NOT NULL,              -- metres
    hr REAL NOT NULL,                -- average
    peak INTEGER NOT NULL,
    pack_lb REAL,                    -- entered by hand; none means that day's trip's, if any
    not_climb INTEGER NOT NULL DEFAULT 0,  -- marked by hand on the dashboard
    UNIQUE (workout_id, start)
);

-- Trips you plan for, entered on the Plan tab (see events.py).
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,               -- YYYY-MM-DD, local
    end_day TEXT,                    -- last day of a trip of several days
    title TEXT NOT NULL,
    kind TEXT NOT NULL,              -- canyon / hike / snowboard / snowshoe / labor / other
    size TEXT NOT NULL,              -- easy / long / big
    climb_m INTEGER,
    pack_lb REAL,
    notes TEXT,
    recap TEXT,                      -- kept_up / ok / struggled, filled in afterwards
    recap_note TEXT,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_day ON events (day);

-- The 3-minute alertness test (see pvt.py): the raw trials, and their score.
CREATE TABLE IF NOT EXISTS pvt_tests (
    id INTEGER PRIMARY KEY,
    start INTEGER NOT NULL,          -- unix seconds
    device TEXT,                     -- the browser's description of the phone; scores only compare on one
    trials TEXT NOT NULL,            -- JSON [{isi, rt}], ms; rt null for a 30 s timeout
    false_starts TEXT NOT NULL,      -- JSON [ms into the wait] of taps with no stimulus
    responses INTEGER NOT NULL,
    speed REAL NOT NULL,             -- mean 1/RT, per second
    slowest_speed REAL NOT NULL,     -- the slowest 10%
    median_rt REAL NOT NULL,         -- ms
    lapses INTEGER NOT NULL,         -- RT >= 355 ms
    false_start_count INTEGER NOT NULL,
    performance REAL NOT NULL,       -- percent
    received INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pvt_tests_start ON pvt_tests (start);

-- Weight and body fat (see aria.py). A reading sent twice is kept once.
CREATE TABLE IF NOT EXISTS body (
    id INTEGER PRIMARY KEY,
    taken INTEGER NOT NULL,          -- unix seconds
    weight_g INTEGER,
    fat_pct REAL,
    source TEXT NOT NULL,            -- aria
    person TEXT,                     -- the scale's number for who stood on it, or 'guest'
    imported INTEGER NOT NULL,
    UNIQUE (source, taken, weight_g)
);

-- The daily check-in (see checkin.py), one row per day you answered or skipped.
CREATE TABLE IF NOT EXISTS checkins (
    day TEXT PRIMARY KEY,            -- YYYY-MM-DD, local
    feel TEXT,                       -- worse / normal / better than normal; NULL: skipped
    reason TEXT,                     -- with worse: tired / sore / sick, or NULL
    answered INTEGER NOT NULL
);
"""

# A count every write to any table bumps, whichever process made it (the poller or the web server),
# so the web server can tell when its cached series is out of date (web.page_json).
CHANGES = """
CREATE TABLE IF NOT EXISTS changes (n INTEGER NOT NULL);
INSERT INTO changes SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM changes);
""" + "".join(
    f"CREATE TRIGGER IF NOT EXISTS {t}_{op.lower()} AFTER {op} ON {t} BEGIN UPDATE changes SET n = n + 1; END;\n"
    for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA) for op in ("INSERT", "UPDATE", "DELETE"))


def version(conn: sqlite3.Connection) -> int:
    """Changes whenever anything in the database does."""
    return conn.execute("SELECT n FROM changes").fetchone()[0]


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    conn.executescript(CHANGES)
    # Car rides at the end of a recording came later (store.scan_drives finds them in old workouts).
    if "drive_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(workouts)")}:
        with conn:
            conn.execute("ALTER TABLE workouts ADD COLUMN drive_at INTEGER")
            conn.execute("ALTER TABLE workouts ADD COLUMN keep_drive INTEGER NOT NULL DEFAULT 0")
    # Drives marked by hand, for recordings with no GPS to find one in (a strap's own recording).
    if "drive_by_hand" not in {r["name"] for r in conn.execute("PRAGMA table_info(workouts)")}:
        with conn:
            conn.execute("ALTER TABLE workouts ADD COLUMN drive_by_hand INTEGER NOT NULL DEFAULT 0")
    # Hikes, walks and stair sessions were "other" before hike was a type of its own
    # (fit.SPORTS, takeout.Activity.sport).
    with conn:
        conn.execute("UPDATE workouts SET sport = 'hike' WHERE source = 'fit' AND sport = 'other'"
                     " AND (detail IN ('hiking', 'walking') OR detail LIKE 'hiking/%' OR detail LIKE 'walking/%')")
        conn.execute("UPDATE workouts SET sport = 'hike' WHERE source = 'takeout' AND sport = 'other'"
                     " AND (detail LIKE '%hiking%' OR detail LIKE '%stair%')")
    return conn
