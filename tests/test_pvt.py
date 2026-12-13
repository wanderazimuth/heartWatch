import json
import time
import unittest

from heartwatch import db, pvt


def trials(rts, isi=2000):
    return [{"isi": isi, "rt": rt} for rt in rts]


def body(rts, early=(), started=None):
    return {"started": started or int(time.time() * 1000), "trials": trials(rts), "false_starts": list(early), "device": "Android 412x915"}


class ScoreTest(unittest.TestCase):
    def test_paper_definitions(self):
        # 40 responses: 30 at 250 ms, 8 at 400 ms (lapses), one at 50 ms (a false start), one timeout (a lapse).
        s = pvt.score(trials([250] * 30 + [400] * 8 + [50, None]), [700, 1200])
        self.assertEqual(s.responses, 39)
        self.assertEqual(s.lapses, 9)  # 400 ms and the 30 s timeout
        self.assertEqual(s.false_starts, 3)  # two taps while waiting and the 50 ms one
        speeds = [4.0] * 30 + [2.5] * 8 + [1 / 30]
        self.assertAlmostEqual(s.speed, sum(speeds) / len(speeds))
        self.assertAlmostEqual(s.slowest_speed, (1 / 30 + 2.5 * 3) / 4)  # slowest 10% of 39 = 4
        self.assertEqual(s.median_rt, 250)
        self.assertAlmostEqual(s.performance, 100 * (1 - 12 / 42))

    def test_lapse_threshold_is_inclusive(self):
        s = pvt.score(trials([354.9] * 10 + [355] * 10), [])
        self.assertEqual(s.lapses, 10)

    def test_too_few_responses(self):
        with self.assertRaisesRegex(ValueError, "at least"):
            pvt.score(trials([250] * 19 + [50] * 10), [])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def test_save_and_baseline(self):
        start = int(time.time() * 1000) - 20 * 86400_000
        # Practice first, then six tests at 250 ms, then a slow one.
        for i, rt in enumerate([500] + [250, 245, 255, 250, 248, 252] + [330]):
            saved = pvt.save(self.conn, body([rt] * 40, started=start + i * 86400_000))
        tests = pvt.tests_json(self.conn)
        self.assertTrue(tests[0]["practice"])
        self.assertIsNone(tests[5]["baseline"])  # 4 tests before it after practice
        self.assertEqual(tests[6]["baseline"]["tests"], 5)  # the practice test's 500 ms is left out
        self.assertEqual(tests[6]["verdict"], "usual")
        self.assertEqual(saved["verdict"], "slower")
        self.assertEqual(saved["id"], tests[-1]["id"])

    def test_rescore_from_raw_trials(self):
        saved = pvt.save(self.conn, body([250] * 40))
        self.conn.execute("UPDATE pvt_tests SET speed = 0, lapses = 99")
        self.assertEqual(pvt.rescore(self.conn), 1)
        row = self.conn.execute("SELECT speed, lapses, trials FROM pvt_tests").fetchone()
        self.assertEqual((row["speed"], row["lapses"]), (4.0, 0))
        self.assertEqual(len(json.loads(row["trials"])), 40)
        self.assertTrue(pvt.delete(self.conn, saved["id"]))
        self.assertFalse(pvt.delete(self.conn, saved["id"]))

    def test_validation(self):
        for bad, msg in ((dict(body([250] * 40), extra=1), "unknown field"),
                         (dict(body([250] * 40), started=12), "believable"),
                         (dict(body([250] * 40), trials=[]), "trials"),
                         (dict(body([250] * 40), trials=[{"isi": 2000, "rt": -5}] * 30), "rt must be"),
                         (dict(body([250] * 40), trials=[{"isi": 2000, "rt": True}] * 30), "rt must be"),
                         (dict(body([250] * 40), device="x" * 201), "device")):
            with self.subTest(msg), self.assertRaisesRegex(ValueError, msg):
                pvt.save(self.conn, bad)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM pvt_tests").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
