from __future__ import annotations

import sys
from dataclasses import dataclass, fields
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


@dataclass
class Config:
    db_path: str = "/var/lib/heartwatch/heartwatch.db"
    # Every imported file is copied here. It is the real database: everything
    # else can be rebuilt from it.
    archive_dir: str = "/var/lib/heartwatch/archive"

    # Dropbox app (read-only, full Dropbox) that reads the folder the Wahoo app shares into.
    dropbox_app_key: str = ""
    dropbox_folder: str = "/Apps/WahooFitness"
    # Written by `heartwatch dropbox-login`, run as the service user.
    dropbox_token_file: str = "/var/lib/heartwatch/dropbox_token"
    # Pinged after a poll that found a new workout; a monitor set to a week's
    # period then alerts you when workouts stop arriving.
    heartbeat_url: str = ""

    # Nightly copy of the archive and a database snapshot. Either a NAS share
    # (e.g. "//nas.local/heartwatch"), which install.sh mounts at /mnt/heartwatch
    # only while the backup runs, or an rsync-over-ssh target
    # (e.g. "heartwatch@nas.local:/volume1/Backup/heartwatch"). Both empty: no copy.
    backup_share: str = ""
    backup_target: str = ""
    backup_ssh_key: str = "/var/lib/heartwatch/.ssh/id_ed25519"

    # Heart-rate reserve zones (Karvonen).
    resting_hr: int = 60
    max_hr: int = 180
    # Found in your own data instead (profile.py), falling back to the numbers above when there's
    # too little: resting from the ring's last 30 days, max from the highest heart rate held for
    # 5 seconds in the last 12 months.
    auto_resting_hr: bool = True
    auto_max_hr: bool = True
    # Zones 2-5 from your lactate threshold heart rate (LTHR) rather than the reserve: lthr if set,
    # else the latest threshold test (thresholdtest.py). Off, or neither: reserve zones.
    lthr_zones: bool = True
    lthr: int = 0

    # Averaging windows, in days. Fitness score and training capacity are smoothed forward
    # and backward (load.zero_lag) over fitness_days and capacity_days.
    fitness_days: float = 21
    capacity_days: float = 4
    aerobic_days: float = 60
    threshold_days: float = 35
    anaerobic_days: float = 18
    fatigue_days: float = 7

    # Training capacity moves by up to this much when your 7-day resting heart
    # rate (from the ring) is below or above your normal range. 0: off.
    readiness_adjust_max: float = 12
    # Shared secret the phone's Health Connect app sends in the X-HeartWatch-Key
    # header. Empty: /api/healthconnect is off.
    healthconnect_key: str = ""
    # Also keep every Health Connect payload exactly as the phone sent it, every data
    # type included, under <archive_dir>/healthconnect-all (and so in the backup).
    healthconnect_keep_all: bool = False
    # Alert (through ntfy_url) when no upload has come from the phone for this many hours. 0: off.
    healthconnect_alert_hours: int = 18

    # An ntfy topic URL (e.g. "https://ntfy.sh/<your topic>") for phone alerts. Empty: no alerts.
    ntfy_url: str = ""

    # An original Fitbit Aria scale sending to HeartWatch (aria.py): its MAC address, as
    # "00:1d:c9:..."; empty: off. The rest is what it needs to recognise you and estimate
    # body fat. aria_sex is "male", "female" or "" (weight only); aria_units "lb", "kg" or "stone".
    aria_mac: str = ""
    aria_name: str = "ME"
    aria_height_mm: int = 0
    aria_birth_year: int = 0
    aria_sex: str = ""
    aria_units: str = "lb"

    # Hard work tires you more than its load suggests.
    threshold_fatigue: float = 1.4
    anaerobic_fatigue: float = 2.0


def load(path: str | Path | None) -> Config:
    if path is None:
        return Config()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    config = Config(**raw)
    if not 0 < config.resting_hr < config.max_hr:
        raise ValueError("need 0 < resting_hr < max_hr")
    if config.lthr and not config.resting_hr < config.lthr < config.max_hr:
        raise ValueError("need resting_hr < lthr < max_hr, or lthr = 0")
    if config.aria_sex not in ("male", "female", ""):
        raise ValueError('aria_sex must be "male", "female" or ""')
    if config.aria_units not in ("lb", "kg", "stone"):
        raise ValueError('aria_units must be "lb", "kg" or "stone"')
    return config
