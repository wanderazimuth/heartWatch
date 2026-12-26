import unittest
from datetime import date, timedelta

from heartwatch import checkin, db, profile, web

TODAY = date(2027, 1, 4)


class CheckinTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def say(self, feel, reason=None, day=TODAY):
        return checkin.save(self.conn, {"day": day.isoformat(), "feel": feel, "reason": reason}, day)

    def status(self, day=TODAY):
        r = web.readiness_json(self.conn, day)
        return r["status"], r["warnings"]

    def test_answer_change_and_skip(self):
        self.assertEqual(checkin.today_json(self.conn, TODAY),
                         {"day": "2027-01-04", "feel": None, "reason": None, "answered": False, "ask": True})
        got = self.say("worse", "sore")
        self.assertEqual((got["feel"], got["reason"], got["answered"], got["ask"]), ("worse", "sore", True, False))
        self.assertEqual(got, checkin.today_json(self.conn, TODAY))
        got = self.say("normal")  # changed: the reason goes with the answer it belonged to
        self.assertEqual((got["feel"], got["reason"]), ("normal", None))
        # A skip from a page left open elsewhere doesn't wipe out the answer.
        self.assertEqual(self.say(None)["feel"], "normal")
        tomorrow = TODAY + timedelta(days=1)
        self.assertTrue(checkin.today_json(self.conn, tomorrow)["ask"])
        got = self.say(None, day=tomorrow)
        self.assertEqual((got["feel"], got["answered"], got["ask"]), (None, True, False))
        self.assertEqual(self.say("better", day=tomorrow)["feel"], "better")  # after a skip you still can

    def test_bad_answers_are_refused(self):
        ok = {"day": TODAY.isoformat(), "feel": "worse", "reason": None}
        for change in ({"feel": "awful"}, {"feel": 3}, {"feel": ["worse"]}, {"reason": "bored"}, {"reason": 1}, {"feel": "normal", "reason": "sick"},
                       {"feel": None, "reason": "sick"}, {"day": "2027-01-03"}, {"day": "2027-01-05"}, {"day": None}, {"rating": 7}):
            with self.subTest(change), self.assertRaises(ValueError):
                checkin.save(self.conn, ok | change, TODAY)
        with self.assertRaises(ValueError):  # leaving it out isn't a skip
            checkin.save(self.conn, {"day": TODAY.isoformat()}, TODAY)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM checkins").fetchone()[0], 0)

    def test_worse_is_one_warning_today_only(self):
        self.assertEqual(self.status(), ("unknown", []))
        self.say("worse", "tired")
        self.assertEqual(self.status(), ("easier", ["feel"]))
        self.assertEqual(self.status(TODAY + timedelta(days=1)), ("unknown", []))
        self.say("normal")
        self.assertEqual(self.status(), ("ready", []))
        self.say("better")
        self.assertEqual(self.status(), ("ready", []))

    def test_readiness_on_days_gone_by(self):
        # Each day by its own answer, as it read at the time.
        self.say("worse", "sick")
        self.say("worse", "sore", day=TODAY + timedelta(days=1))
        self.say(None, day=TODAY + timedelta(days=2))
        got = web.readiness_days(self.conn, TODAY, TODAY + timedelta(days=3))
        self.assertEqual([r["status"] for r in got.values()], ["sick", "easier", "unknown", "unknown"])
        self.assertEqual([r["why"] for r in got.values()], ["you said so", "you feel worse than normal", "", ""])

    def test_a_skip_says_nothing(self):
        self.say(None)
        self.assertEqual(self.status(), ("unknown", []))

    def test_sick_wins_with_no_ring_data_and_stays_out_of_normal(self):
        self.say("worse", "sick")
        self.assertEqual(self.status()[0], "sick")
        self.assertEqual(self.status(TODAY + timedelta(days=1))[0], "unknown")
        self.assertIn(TODAY, profile.sick_days(self.conn, TODAY + timedelta(days=1)))
        self.say("worse", "tired")
        self.assertNotIn(TODAY, profile.sick_days(self.conn, TODAY + timedelta(days=1)))

    def test_seven_skips_in_a_row_stop_the_question(self):
        # Days the page wasn't opened (every other one here) neither count nor break the run.
        day = TODAY
        for i in range(checkin.SKIPS):
            self.assertTrue(checkin.today_json(self.conn, day)["ask"], i)
            self.say(None, day=day)
            day += timedelta(days=2)
        self.assertFalse(checkin.today_json(self.conn, day)["ask"])
        self.assertFalse(checkin.today_json(self.conn, day)["answered"])
        self.say("normal", day=day)  # from the small link on the tile
        self.assertTrue(checkin.today_json(self.conn, day + timedelta(days=1))["ask"])


if __name__ == "__main__":
    unittest.main()
