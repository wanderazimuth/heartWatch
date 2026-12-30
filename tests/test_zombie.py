import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

from heartwatch import db, healthconnect, store, zombie
from heartwatch.config import Config

START = date(2026, 10, 1)
WOBBLE = [-1, 0, 1, 0, -0.5, 0.5]


def series(days: int, sick: dict[int, dict[str, float]] | None = None, skip: tuple = ()) -> dict:
    """Normal nights with a little wobble; sick[i] overrides night i's readings."""
    out = {k: {} for k in ("rhr", "resp", "skin", "spo2", "hrv")}
    for i in range(days):
        d, w = START + timedelta(days=i), WOBBLE[i % len(WOBBLE)]
        night = {"rhr": 58 + 2 * w, "resp": 15.0 + 0.15 * w, "skin": 0.2 * w, "spo2": 95.5 + 0.4 * w}
        night |= (sick or {}).get(i, {})
        for k, v in night.items():
            if k not in skip:
                out[k][d] = v
    return out


ILL = {"rhr": 85, "resp": 16.2, "skin": 2.4, "spo2": 93.0}
LINGER = {"rhr": 66, "resp": 16.0}


class ZombieTest(unittest.TestCase):
    def test_quiet_nights_are_human(self):
        ns, obs = zombie.nights(series(45), START + timedelta(days=44))
        self.assertEqual(obs, [])
        self.assertTrue(all(n.zri is None for n in ns[:zombie.MIN_BASE]))   # still learning
        self.assertTrue(all(n.zri < 20 for n in ns[zombie.MIN_BASE:]))

    def test_outbreak_runs_until_two_normal_nights(self):
        sick = {40: ILL, 41: ILL, 42: LINGER, 43: LINGER, 44: {}, 45: {}, 46: {}}
        ns, obs = zombie.nights(series(48, sick), START + timedelta(days=47))
        [o] = obs
        self.assertEqual((o.start, o.end), (START + timedelta(days=40), START + timedelta(days=45)))
        self.assertGreaterEqual(o.peak_zri, 80)
        self.assertEqual(o.peak["rhr"], 85)
        self.assertEqual(zombie.level(ns[40].zri), "Full zombie")
        self.assertIsNone(ns[46].outbreak)
        # The sick nights stay out of the normal the next nights are judged against.
        self.assertAlmostEqual(ns[47].base["rhr"], 58, delta=0.5)

    def test_outbreak_days(self):
        # From the first night to the first normal one: the second normal night ends it.
        sick = {40: ILL, 41: ILL, 42: LINGER, 43: LINGER}
        s = series(48, sick)
        for k in s:
            s[k].pop(START + timedelta(days=42), None)  # the ring was off: still in the outbreak
        day = lambda i: START + timedelta(days=i)
        self.assertEqual(zombie.outbreak_days(s, day(47)), {day(i) for i in range(40, 45)})
        self.assertEqual(zombie.outbreak_days(s, day(43)), {day(i) for i in range(40, 44)})  # still going
        self.assertEqual(zombie.outbreak_days({}, day(43)), set())

    def test_a_long_outbreak_still_ends(self):
        # Four weeks of it leaves few well nights in the last 30: the normal reaches back past them,
        # so every night is still judged and two normal ones still end it.
        sick = {i: ILL if i < 43 else LINGER for i in range(40, 68)}
        day = lambda i: START + timedelta(days=i)
        ns, [o] = zombie.nights(series(72, sick), day(71))
        self.assertNotIn(None, [n.zri for n in ns[40:]])
        self.assertAlmostEqual(ns[67].base["rhr"], 58, delta=0.5)
        self.assertEqual((o.end, o.timed_out), (day(69), False))

    def test_ring_off_during_an_outbreak(self):
        # Nights without the ring aren't well nights: they don't use up the 30, and once it's back
        # on, two normal nights end the outbreak.
        s = series(75, {40: ILL, 41: ILL})
        day = lambda i: START + timedelta(days=i)
        for k in s:
            for i in range(42, 72):
                s[k].pop(day(i), None)
        _, [o] = zombie.nights(s, day(74))
        self.assertEqual((o.end, o.timed_out), (day(73), False))

    def test_what_is_left_after_six_weeks_is_the_new_normal(self):
        # Readings that moved and stayed there (a firmware change, say) are one outbreak, not one after another.
        sick = {i: {"rhr": 72 + WOBBLE[i % 6], "resp": 16.2, "skin": 1.5} for i in range(40, 120)}
        day = lambda i: START + timedelta(days=i)
        ns, [o] = zombie.nights(series(120, sick), day(119))
        self.assertEqual((o.end, o.timed_out), (day(40 + zombie.MAX_OUTBREAK - 1), True))
        self.assertLess(ns[-1].zri, 20)

    def test_one_odd_measure_is_not_an_outbreak(self):
        # A late night: resting heart rate way up, nothing else.
        ns, obs = zombie.nights(series(45, {40: {"rhr": 72}}), START + timedelta(days=44))
        self.assertEqual(obs, [])
        self.assertIn("rhr", ns[40].off)
        self.assertGreater(ns[40].zri, 20)

    def test_stages_follow_the_recovery(self):
        sick = {40: ILL, 41: ILL, 42: LINGER, 43: {"rhr": 60, "resp": 15.1}, 44: {}, 45: {}}
        ser = series(46, sick)
        stages = []
        for i in (41, 42, 43, 45):
            r = zombie.report({k: {d: v for d, v in s.items() if d <= START + timedelta(days=i)} for k, s in ser.items()},
                              START + timedelta(days=i))
            stages.append(r["today"]["stage"])
        self.assertEqual(stages, ["quarantine", "shambling", "reanimating", "mostly_human"])

    def test_report(self):
        # Without skin temperature the other measures carry its weight, so a mild third night.
        sick = {40: ILL, 41: ILL, 42: {"rhr": 63, "resp": 15.6}}
        r = zombie.report(series(43, sick, skip=("skin",)), START + timedelta(days=42), days=30)
        self.assertEqual(len(r["days"]), 30)
        self.assertEqual(r["sick"][-3:], [True, True, True])
        t = r["today"]
        self.assertEqual((t["stage"], t["outbreak_day"]), ("shambling", 3))
        self.assertTrue(0 < t["recovery"] < 100)
        states = {x["key"]: x["state"] for x in t["readings"]}
        self.assertEqual(states, {"rhr": "off", "resp": "off", "skin": "learning", "spo2": "normal", "hrv": "learning"})
        [o] = r["outbreaks"]
        self.assertIsNone(o["end"])
        self.assertEqual(o["peak"]["rhr"], 85)

    def test_cautions(self):
        sick = {40: ILL, 41: ILL, 42: ILL | {"spo2": 91.5}, 43: ILL | {"spo2": 91.0}}
        r = zombie.report(series(44, sick), START + timedelta(days=43))
        text = " ".join(r["today"]["cautions"])
        self.assertIn("under 92%", text)
        self.assertIn("up 4 nights", text)

    def test_empty(self):
        self.assertIsNone(zombie.report({k: {} for k in ("rhr", "resp", "skin", "spo2", "hrv")}, START)["today"])


class NightVitalsTest(unittest.TestCase):
    def test_readings_while_asleep(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(db_path=":memory:", archive_dir=tmp.name)
        # Local times: asleep 23:30 to 07:00; the evening and morning-after readings don't count.
        tz = datetime.now().astimezone().tzinfo
        at = lambda h, m=0, d=5: datetime(2026, 12, d, h, m, tzinfo=tz).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = lambda i: {"id": i, "data_origin": "com.gdjztech.ringconn"}
        payload = {
            "sleep": [{"session_end_time": at(7), "duration_seconds": int(7.5 * 3600), "metadata": meta("s")}],
            "respiratory_rate": [{"time": at(21, d=4), "rate": 20.0, "metadata": meta("r0")},
                                 {"time": at(2), "rate": 15.0, "metadata": meta("r1")},
                                 {"time": at(5), "rate": 16.0, "metadata": meta("r2")},
                                 {"time": at(9), "rate": 22.0, "metadata": meta("r3")}],
            "heart_rate_variability": [*({"time": at(3, m), "rmssd_millis": 30.0, "metadata": meta(f"h{m}")} for m in range(12)),
                                       {"time": at(8), "rmssd_millis": 20.0, "metadata": meta("late")}],
            "skin_temperature": [{"time": at(23, d=4), "delta_celsius": 0.5, "metadata": meta("k1")}],
            "oxygen_saturation": [{"time": at(4), "percentage": 95.0, "metadata": meta("o1")}],
        }
        got = healthconnect.receive(conn, cfg, json.dumps(payload).encode())
        self.assertEqual(got.vitals, 19)
        v = healthconnect.night_vitals(conn)
        d = date(2026, 12, 5)
        self.assertEqual(v["resp"], {d: 15.5})
        self.assertEqual(v["hrv"], {d: 30.0})
        self.assertEqual(v["spo2"], {d: 95.0})
        self.assertEqual(v["skin_temp"], {d: 0.5})   # any time in the night counts
        self.assertAlmostEqual(zombie.series_from(conn)["skin"][d], 0.9)
        # HRV: an export's figure is a whole-day average and the night's is asleep only, which reads
        # lower, so the two never share a series (or a normal range).
        conn.executemany("INSERT INTO vitals (day, hrv, imported) VALUES (?, ?, 0)", [("2026-12-03", 28.0), ("2026-12-04", 25.0)])
        self.assertEqual(store.hrv_readings(conn), {date(2026, 12, 3): 28.0, date(2026, 12, 4): 25.0})
        self.assertEqual(zombie.series_from(conn)["hrv"], store.hrv_readings(conn))


if __name__ == "__main__":
    unittest.main()
