import math
import unittest
from datetime import date, timedelta

from heartwatch import load
from heartwatch.config import Config
from heartwatch.load import Load

CFG = Config(resting_hr=60, max_hr=180)  # the numbers the zone tests were worked out with


class ZoneTest(unittest.TestCase):
    def test_zone_2_matches_the_plan(self):
        self.assertEqual(load.zone_bounds(CFG)[1], (132, 144))
        self.assertEqual(load.zone(131, CFG), 1)
        self.assertEqual(load.zone(138, CFG), 2)
        self.assertEqual(load.zone(180, CFG), 5)
        self.assertEqual(load.zone(60, CFG), 0)

    def test_reserve_is_clamped(self):
        self.assertEqual(load.reserve(40, CFG), 0.0)
        self.assertEqual(load.reserve(200, CFG), 1.0)


class ThresholdZoneTest(unittest.TestCase):
    LT = Config(resting_hr=60, max_hr=180, lthr=160)

    def test_zones_2_to_5_from_lthr(self):
        self.assertEqual(load.zone_bounds(self.LT), [(120, 136), (136, 144), (144, 152), (152, 160), (160, 180)])
        self.assertEqual([load.zone(b, self.LT) for b in (119, 120, 135, 136, 143, 144, 151, 152, 159, 160)],
                         [0, 1, 1, 2, 2, 3, 3, 4, 4, 5])

    def test_load_is_scored_up_to_threshold(self):
        # With a threshold, load treats LTHR as the top: same as no LTHR and max = LTHR.
        same = Config(resting_hr=60, max_hr=160)
        for hist in ({130: 600}, {150: 600}, {170: 600}):
            a, b = load.workout_load(hist, self.LT), load.workout_load(hist, same)
            self.assertEqual((a.aerobic, a.threshold, a.anaerobic), (b.aerobic, b.threshold, b.anaerobic))

    def test_max_doesnt_change_load_when_there_is_a_threshold(self):
        hist = {125: 900, 145: 900, 165: 300}
        a = load.workout_load(hist, self.LT)
        b = load.workout_load(hist, Config(resting_hr=60, max_hr=195, lthr=160))
        self.assertEqual(a, b)

    def test_split_uses_the_reserve_to_threshold(self):
        # 150 is zone 3 on the LTHR zones shown (94%), but 90% of the way to threshold: anaerobic.
        self.assertEqual(load.zone(150, self.LT), 3)
        got = load.workout_load({150: 600}, self.LT)
        self.assertGreater(got.anaerobic, 0)
        self.assertEqual((got.aerobic, got.threshold), (0, 0))


class WorkoutLoadTest(unittest.TestCase):
    def test_trimp_formula(self):
        bpm = 138  # reserve 0.65, zone 2
        r = (bpm - 60) / 120
        got = load.workout_load({bpm: 3600}, CFG)
        self.assertAlmostEqual(got.aerobic, 60 * r * 0.64 * math.exp(1.92 * r))
        self.assertEqual((got.threshold, got.anaerobic), (0, 0))

    def test_split_by_intensity(self):
        got = load.workout_load({138: 60, 160: 60, 175: 60}, CFG)
        self.assertTrue(got.aerobic > 0 and got.threshold > 0 and got.anaerobic > 0)
        # Harder minutes score more.
        self.assertLess(got.aerobic, got.threshold)
        self.assertLess(got.threshold, got.anaerobic)

    def test_resting_heart_rate_scores_nothing(self):
        self.assertEqual(load.workout_load({60: 3600}, CFG).total, 0)


class SeriesTest(unittest.TestCase):
    start = date(2026, 1, 1)

    def run_series(self, daily, days):
        return load.series(daily, CFG, self.start, self.start + timedelta(days=days - 1))

    def test_steady_training_converges(self):
        daily = {self.start + timedelta(days=i): Load(aerobic=50) for i in range(400)}
        last = self.run_series(daily, 400)[-1]
        self.assertAlmostEqual(last.ltl, 50, delta=0.1)
        self.assertAlmostEqual(last.short_term, 50, delta=0.1)
        self.assertAlmostEqual(last.fitness, 50, delta=0.1)
        self.assertAlmostEqual(last.capacity, 0, delta=0.1)
        self.assertEqual(last.state, "Maintaining")

    def test_fitness_is_smoothed_long_term_load(self):
        daily = {self.start + timedelta(days=i): Load(aerobic=50) for i in range(0, 60, 3)}
        days = self.run_series(daily, 60)
        # Smoother: its day-to-day steps are smaller.
        step = lambda xs: max(abs(b - a) for a, b in zip(xs, xs[1:]))
        self.assertLess(step([d.fitness for d in days]), step([d.ltl for d in days]))
        self.assertLess(step([d.capacity for d in days]), step([d.ltl - d.short_term for d in days]))

    def test_zero_lag_does_not_lag(self):
        # A single spike stays centred on its day, where a forward-only average would peak after it.
        xs = [0.0] * 10 + [10.0] + [0.0] * 10
        smooth = load.zero_lag(xs, 4)
        self.assertEqual(smooth.index(max(smooth)), 10)
        self.assertAlmostEqual(smooth[0], smooth[-1])
        self.assertEqual(load.zero_lag([5.0, 5.0, 5.0], 4), [5.0, 5.0, 5.0])

    def test_hard_block_is_fatiguing(self):
        daily = {self.start + timedelta(days=i): Load(aerobic=40) for i in range(200)}
        daily.update({self.start + timedelta(days=i): Load(aerobic=60, threshold=40) for i in range(200, 210)})
        d = self.run_series(daily, 210)[-1]
        self.assertLess(d.capacity, 0)
        self.assertIn(d.state, ("Building", "Overtraining risk"))

    def test_stopping_is_detraining(self):
        daily = {self.start + timedelta(days=i): Load(aerobic=50) for i in range(200)}
        d = self.run_series(daily, 240)[-1]
        # Fresh, but six weeks off: fading fitness outranks feeling rested.
        self.assertGreater(d.capacity, 8)
        self.assertEqual(d.state, "Detraining")

    def test_state_rules(self):
        self.assertEqual(load.state_of(-26, 0.0), "Overtraining risk")
        # Hovering just above -25 stays overtraining risk until it clears -20.
        self.assertEqual(load.state_of(-24, 0.0, "Overtraining risk"), "Overtraining risk")
        self.assertEqual(load.state_of(-24, 0.0, "Building"), "Maintaining")
        self.assertNotEqual(load.state_of(-19, 0.0, "Overtraining risk"), "Overtraining risk")
        # Falling fitness is only detraining when rested, not while carrying fatigue.
        self.assertEqual(load.state_of(-10, -0.2), "Maintaining")
        self.assertEqual(load.state_of(2, -0.2), "Detraining")

    def test_one_big_day_four_weeks_ago_does_not_flip_the_trend(self):
        daily = {self.start + timedelta(days=i): Load(aerobic=40) for i in range(0, 200, 2)}
        daily[self.start + timedelta(days=150)] = Load(aerobic=400)
        days = self.run_series(daily, 200)
        # Comparing single days, the trend leapt from +24% to -7% overnight when the big day left
        # the 4-week window; as week averages it slides a little each day.
        steps = [abs(b.change - a.change) for a, b in zip(days[170:190], days[171:190])]
        self.assertLess(max(steps), 0.02)

    def test_tuning_changes_the_answer(self):
        daily = {self.start: Load(aerobic=100)}
        fast = load.series(daily, Config(aerobic_days=10), self.start, self.start + timedelta(days=30))[-1]
        slow = load.series(daily, Config(aerobic_days=90), self.start, self.start + timedelta(days=30))[-1]
        self.assertLess(fast.ltl, slow.ltl)

    def test_labor_tires_you_but_only_its_easy_part_builds_fitness(self):
        week = {self.start + timedelta(days=i): Load(aerobic=40, threshold=10) for i in range(60)}
        digging = {self.start + timedelta(days=59): Load(aerobic=100, threshold=120, anaerobic=20)}
        day = max(digging)
        both = week | {day: Load(aerobic=140, threshold=130, anaerobic=20)}
        end = self.start + timedelta(days=59)
        as_run = load.series(both, CFG, self.start, end)[-1]
        as_labor = load.series(both, CFG, self.start, end, labor=digging)[-1]
        self.assertAlmostEqual(as_labor.short_term, as_run.short_term)            # just as tiring
        self.assertEqual(as_labor.load.total, as_run.load.total)                  # and the day scores the same
        self.assertAlmostEqual(as_labor.long_term.aerobic, as_run.long_term.aerobic)
        # Its harder part adds nothing: threshold and anaerobic are what the rest of the day left them at.
        rest = load.series(week | {day: Load(aerobic=140, threshold=10)}, CFG, self.start, end)[-1]
        self.assertAlmostEqual(as_labor.long_term.threshold, rest.long_term.threshold)
        self.assertAlmostEqual(as_labor.long_term.anaerobic, rest.long_term.anaerobic)
        self.assertLess(as_labor.capacity, as_run.capacity)

    def test_capacity_is_training_load_and_nothing_else(self):
        d = self.run_series({self.start: Load(aerobic=50)}, 1)[-1]
        self.assertAlmostEqual(d.capacity, d.ltl - d.short_term)


if __name__ == "__main__":
    unittest.main()
