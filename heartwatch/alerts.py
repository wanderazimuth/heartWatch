"""Phone alerts through ntfy, for problems nobody would otherwise notice.

Runs with the hourly poll. Today it watches one thing: the phone's Health
Connect uploads (HC Webhook), which Android can quietly stop running in the
background, leaving readiness and sleep without new nights.
"""
from __future__ import annotations

import logging
import sqlite3
import time
import urllib.request
from datetime import datetime

from . import healthconnect
from .config import Config
from .dropbox import get_meta, set_meta

log = logging.getLogger(__name__)


def send(url: str, title: str, message: str, tags: str = "warning") -> None:
    req = urllib.request.Request(url, data=message.encode(), method="POST",
                                 headers={"Title": title, "Tags": tags})
    urllib.request.urlopen(req, timeout=20).close()


def check_phone_uploads(conn: sqlite3.Connection, cfg: Config, now: float | None = None) -> str | None:
    """Alert once when the phone hasn't sent an upload for healthconnect_alert_hours.

    Contact, not new records: the phone normally sends every 12 hours or so, while
    days without a new ring reading are common.

    One alert per gap: the next only after uploads have resumed and stopped again.
    Returns the message sent, if any."""
    if not (cfg.ntfy_url and cfg.healthconnect_key and cfg.healthconnect_alert_hours > 0):
        return None
    last = healthconnect.last_contact(conn)
    if last is None:
        return None  # never set up on the phone, so nothing has stopped
    now = time.time() if now is None else now
    hours = (now - last) / 3600
    if hours < cfg.healthconnect_alert_hours or get_meta(conn, "hc_alert_for") == str(last):
        return None
    message = (f"Nothing from the phone's Health Connect since {datetime.fromtimestamp(last):%a %b %d %H:%M}"
               f" ({hours:.0f} h), so no new resting heart rate or sleep. Open HC Webhook and sync now;"
               " if it keeps happening, set its battery use to Unrestricted.")
    send(cfg.ntfy_url, "HeartWatch: no ring data", message)
    set_meta(conn, "hc_alert_for", str(last))
    return message
