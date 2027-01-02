"""One HRV scale for the whole app: the exports' whole-day figure, and the phone's readings matched to it."""
import math
import unittest
from datetime import date, datetime, time, timedelta

from heartwatch import db, healthconnect, load, store, web, zombie

DAY = timedelta(days=1)
D0 = date(2026, 3, 1)


class HrvTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def phone(self, day: date, values: list[float], start: time = time(0, 5), end: time = time(23, 55)):
        """Readings spread evenly over the day, from start to end, local time."""
        a, b = (int(datetime.combine(day, t).timestamp()) for t in (start, end))
        step = (b - a) / (len(values) - 1)
        self.conn.executemany(
            "INSERT INTO health_records (id, type, start, end, value, origin, received) VALUES (?, 'hrv', ?, ?, ?, 'com.ringconn', 0)",
            [(f"{day}-{i}", t := int(a + i * step), t, v) for i, v in enumerate(values)])

    def export(self, day: date, hrv: float | None):
        self.conn.execute("INSERT INTO vitals (day, hrv, imported) VALUES (?, ?, 0)", (day.isoformat(), hrv))

    def shared(self, n: int, ratios=(1.0,)):
        """n full days that both have: the export says 30, the phone that times the day's ratio."""
        for i in range(n):
            self.phone(D0 + i * DAY, [30.0 * ratios[i % len(ratios)]] * 96)
            self.export(D0 + i * DAY, 30)


class DayTest(HrvTest):
    def test_a_day_is_the_log_average_of_its_readings(self):
        self.phone(D0, [20.0, 80.0] * 48)
        self.assertEqual({d: round(v, 6) for d, v in healthconnect.day_hrv(self.conn).items()}, {D0: 40.0})

    def test_a_day_needs_60_readings(self):
        self.phone(D0, [30.0] * 59)
        self.phone(D0 + DAY, [30.0] * 60)
        self.assertEqual(list(healthconnect.day_hrv(self.conn)), [D0 + DAY])

    def test_part_of_a_day_is_not_a_day(self):
        # Asleep reads lower, so a day still going, or one the phone joined in the morning, is off.
        self.phone(D0, [30.0] * 96, start=time(7, 44))
        self.phone(D0 + DAY, [30.0] * 96, end=time(20, 18))
        self.phone(D0 + 2 * DAY, [30.0] * 96, start=time(1, 14), end=time(23, 11))
        self.assertEqual(list(healthconnect.day_hrv(self.conn)), [D0 + 2 * DAY])


class ScaleTest(HrvTest):
    def test_the_factor_is_the_log_average_of_the_shared_days(self):
        self.shared(10, (0.95, 1.0))
        self.assertAlmostEqual(store.hrv_scale(self.conn), math.sqrt(0.95))

    def test_nine_shared_days_are_too_few(self):
        self.shared(9)
        self.assertIsNone(store.hrv_scale(self.conn))

    def test_shared_days_that_disagree_too_much_give_no_factor(self):
        # Ten days at 1 +- r: the 95% error is about 2.262 * r * sqrt(10 / 9) / sqrt(10), so 0.754 r.
        self.shared(10, (1.044, 1 / 1.044))
        self.assertIsNotNone(store.hrv_scale(self.conn))   # 3.2%
        self.conn.execute("DELETE FROM health_records")
        self.conn.execute("DELETE FROM vitals")
        self.shared(10, (1.049, 1 / 1.049))
        self.assertIsNone(store.hrv_scale(self.conn))      # 3.6%

    def test_only_full_days_with_both_figures_are_compared(self):
        self.shared(9)
        self.phone(D0 + 9 * DAY, [90.0] * 96, start=time(7, 44))
        self.export(D0 + 9 * DAY, 30)
        self.phone(D0 + 10 * DAY, [90.0] * 96)
        self.export(D0 + 10 * DAY, None)
        self.assertIsNone(store.hrv_scale(self.conn))


class ReadingsTest(HrvTest):
    def test_days_since_the_export_come_from_the_phone_on_the_exports_scale(self):
        self.shared(10, (0.9,))
        self.phone(D0 + 10 * DAY, [18.0] * 96)
        got = store.hrv_readings(self.conn)
        self.assertEqual(got[D0], 30)                       # the export's own figure, where it has one
        self.assertAlmostEqual(got[D0 + 10 * DAY], 20.0)    # 18 / 0.9
        self.assertEqual(list(got), sorted(got))

    def test_without_a_factor_only_the_exports_count(self):
        self.shared(9)
        self.phone(D0 + 9 * DAY, [18.0] * 96)
        self.assertEqual(store.hrv_readings(self.conn), {D0 + i * DAY: 30 for i in range(9)})

    def test_the_zombie_index_reads_the_same_hrv(self):
        self.shared(10)
        self.phone(D0 + 10 * DAY, [18.0] * 96)
        self.assertEqual(zombie.series_from(self.conn)["hrv"], store.hrv_readings(self.conn))
        self.assertIn(D0 + 10 * DAY, zombie.series_from(self.conn)["hrv"])


class ReadinessTest(HrvTest):
    """A normal of 29-31 from exports alone, then ten shared days, then six from the phone."""

    def fill(self, shared: int, last: float) -> date:
        for i in range(40):
            self.export(D0 - (i + 1) * DAY, 29 + i % 3)
        self.shared(shared)
        for i in range(6):
            self.phone(D0 + (shared + i) * DAY, [last] * 96)
        return D0 + (shared + 6) * DAY   # the day after: still going, with no HRV of its own yet

    def test_a_low_week_is_a_warning(self):
        r = web.readiness_json(self.conn, self.fill(10, 24.0))
        self.assertEqual((r["status"], r["warnings"], r["counted"], r["hrv_counts"]), ("easier", ["hrv"], ["hrv"], True))
        self.assertEqual(r["why"], load.WARNINGS["hrv"])

    def test_a_normal_week_is_not(self):
        r = web.readiness_json(self.conn, self.fill(10, 30.0))
        self.assertEqual((r["status"], r["warnings"], r["counted"]), ("ready", [], ["hrv"]))

    def test_hrv_sits_out_without_a_factor(self):
        r = web.readiness_json(self.conn, self.fill(9, 24.0))
        self.assertEqual((r["status"], r["counted"], r["hrv_counts"]), ("unknown", [], False))


if __name__ == "__main__":
    unittest.main()
