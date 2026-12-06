import sqlite3
import time
import unittest
from unittest import mock

from heartwatch import alerts, db
from heartwatch.config import Config


class PhoneUploadAlertTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.cfg = Config(ntfy_url="https://ntfy.example/topic", healthconnect_key="k", healthconnect_alert_hours=18)
        self.now = time.time()

    def received(self, hours_ago):
        with self.conn:
            self.conn.execute("INSERT INTO health_records (id, type, start, end, value, origin, detail, received)"
                              " VALUES (?, 'steps', 0, 0, 1, 'x', NULL, ?)",
                              (str(hours_ago), int(self.now - hours_ago * 3600)))

    def check(self):
        with mock.patch.object(alerts, "send") as send:
            msg = alerts.check_phone_uploads(self.conn, self.cfg, self.now)
        return msg, send

    def test_quiet_while_uploads_arrive(self):
        self.received(10)
        msg, send = self.check()
        self.assertIsNone(msg)
        send.assert_not_called()

    def test_alerts_once_per_gap(self):
        self.received(20)
        msg, send = self.check()
        self.assertIn("20 h", msg)
        send.assert_called_once()
        self.assertIsNone(self.check()[0])  # same gap: no second alert
        self.received(1)  # uploads came back...
        self.assertIsNone(self.check()[0])
        self.now += 30 * 3600  # ...then stopped again
        self.assertIsNotNone(self.check()[0])

    def test_an_upload_with_nothing_new_still_counts(self):
        self.received(40)
        with self.conn:
            self.conn.execute("INSERT INTO meta (key, value) VALUES ('hc_last_contact', ?)", (str(int(self.now - 3600)),))
        self.assertIsNone(self.check()[0])

    def test_off_without_ntfy_or_data(self):
        self.assertIsNone(self.check()[0])  # nothing ever received
        self.received(48)
        self.cfg.ntfy_url = ""
        self.assertIsNone(self.check()[0])
