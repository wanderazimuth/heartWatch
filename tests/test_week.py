import unittest
from datetime import date, timedelta

from heartwatch import db, load, week

MON = date(2026, 10, 26)
TUE = MON + timedelta(days=1)
TMPL = week.DEFAULT_TEMPLATE


def ev(day, size="big", kind="canyon", title="Canyon", end_day=None, id=1):
    return {"id": id, "day": day, "end_day": end_day, "title": title, "kind": kind, "size": size}


def plan(events, today=TUE, high=None, start=MON, ready=None):
    return {d.day.weekday(): d for d in week.week(start, events, TMPL, today, high or {}, ready)}


def ready(status, why="resting heart rate up"):
    return {"status": status, "word": load.STATUS[status], "why": why}


class WeekTest(unittest.TestCase):
    def test_no_events_is_the_template(self):
        days = plan([])
        self.assertEqual([(d.session, d.minutes) for d in days.values()], [(t["session"], t["minutes"]) for t in TMPL])
        self.assertTrue(all(not d.why for d in days.values()))

    def test_friday_canyon(self):
        days = plan([ev("2026-10-30")])
        self.assertEqual((days[2].session, days[2].minutes), ("easy", 45))  # Wednesday, two days before
        self.assertEqual((days[3].session, days[3].minutes), ("short", 30))  # Thursday, the day before
        self.assertIn("Fresh legs", days[3].why[0])
        self.assertEqual((days[4].session, days[4].event["title"]), ("event", "Canyon"))
        # The canyon is the week's long day, and Saturday is right after it.
        self.assertEqual((days[5].session, days[5].why), ("rest", ["Canyon is this week's long day."]))
        self.assertEqual(days[1].session, "uphill")

    def test_midweek_long_hike(self):
        days = plan([ev("2026-10-28", size="long", kind="hike", title="Hike")])
        self.assertEqual(days[1].session, "easy")  # the day before
        self.assertEqual(days[3].session, "easy")  # the day after
        self.assertIn("Easy after Hike", days[3].why[0])
        self.assertEqual((days[5].session, days[5].minutes), ("easy", 45))  # not beside it, so an easy day

    def test_strength_before_an_event_is_light(self):
        # A big Wednesday: Monday's strength two days before, and on a week with them the day before too.
        days = plan([ev("2026-10-28")])
        self.assertEqual((days[0].session, days[0].minutes), ("light", 40))
        self.assertIn("in 2 days", days[0].why[0])
        tmpl = [dict(t) for t in TMPL]
        tmpl[1] = {"session": "weights", "minutes": 40}
        days = {d.day.weekday(): d for d in week.week(MON, [ev("2026-10-28")], tmpl, TUE, {})}
        self.assertEqual((days[1].session, days[1].minutes), ("light", 30))
        self.assertEqual(week.label(days[1]), "Light strength: upper body and core, or rest")

    def test_easy_event_changes_only_the_long_day(self):
        days = plan([ev("2026-10-31", size="easy", kind="snowboard", title="Snowboard")])
        self.assertEqual(days[3].session, "hard")
        self.assertEqual(days[5].session, "event")
        self.assertIn("doesn't train climbing", days[1].why[0])

    def test_trip_of_several_days(self):
        days = plan([ev("2026-10-31", end_day="2026-11-01")])
        self.assertEqual((days[5].session, days[6].session), ("event", "event"))
        nxt = plan([ev("2026-10-31", end_day="2026-11-01")], start=MON + timedelta(days=7))
        self.assertEqual(nxt[0].session, "recovery")
        self.assertEqual(nxt[1].session, "easy")  # Tuesday: easy unless resting heart rate is back to normal

    def test_event_early_next_week_eases_this_weekend(self):
        days = plan([ev("2026-11-02")])
        self.assertEqual(days[5].session, "easy")  # two days before; not this week's event, so no long-day rule
        self.assertIn("in 2 days", days[5].why[0])

    def test_recovery_follows_resting_heart_rate(self):
        # A big Saturday last week; resting heart rate is still up on Tuesday.
        events = [ev("2026-10-24")]
        days = plan(events, high={TUE: (60.0, 50.0, 52.0)})
        self.assertEqual(days[0].session, "weights")  # Monday was fine
        self.assertEqual(days[1].session, "recovery")
        self.assertIn("resting heart rate 60, above your normal 50–52", days[1].why[0])
        self.assertEqual(plan(events)[1].session, "uphill")

    def test_sick_today_is_recovery(self):
        days = plan([], ready={TUE: ready("sick", "an outbreak on the Zombie page")})
        self.assertEqual((days[1].session, days[1].minutes), ("recovery", None))
        self.assertEqual(days[1].why, ["Readiness: Sick (an outbreak on the Zombie page)."])
        self.assertEqual([d.session for i, d in days.items() if i != 1], [t["session"] for i, t in enumerate(TMPL) if i != 1])
        # An easy day gives way too; a rest day is already there.
        self.assertEqual(plan([], today=MON + timedelta(days=4), ready={MON + timedelta(days=4): ready("sick")})[4].session, "recovery")
        sunday = plan([], today=MON + timedelta(days=6), ready={MON + timedelta(days=6): ready("sick")})[6]
        self.assertEqual((sunday.session, sunday.why), ("rest", []))

    def test_low_today_is_easy(self):
        days = plan([], ready={TUE: ready("low")})
        self.assertEqual((days[1].session, days[1].minutes), ("easy", 45))
        self.assertEqual(days[1].why, ["Readiness: Low (resting heart rate up)."])
        self.assertEqual(plan([], today=MON, ready={MON: ready("low")})[0].session, "light")  # strength, made light
        friday = MON + timedelta(days=4)
        self.assertEqual((plan([], today=friday, ready={friday: ready("low")})[4].why), [])  # easy as it is

    def test_low_drops_the_reasons_for_doing_more(self):
        # The long day before a big canyon runs longer, unless you're run down.
        saturday = MON + timedelta(days=5)
        day = plan([ev("2026-11-07")], today=saturday, ready={saturday: ready("low")})[5]
        self.assertEqual((day.session, day.minutes, day.why), ("easy", 45, ["Readiness: Low (resting heart rate up)."]))

    def test_take_it_easier_is_a_note(self):
        days = plan([], ready={TUE: ready("easier")})
        self.assertEqual((days[1].session, days[1].minutes), ("uphill", 60))
        self.assertEqual(days[1].why, ["Readiness: Take it easier (resting heart rate up)."])

    def test_ready_or_unknown_changes_nothing(self):
        for status in ("ready", "unknown"):
            self.assertEqual((plan([], ready={TUE: ready(status, "")})[1].session, plan([], ready={TUE: ready(status, "")})[1].why),
                             ("uphill", []))

    def test_an_event_stays_with_a_note(self):
        days = plan([ev("2026-10-27")], ready={TUE: ready("sick")})
        self.assertEqual((days[1].session, days[1].event["title"]), ("event", "Canyon"))
        self.assertEqual(days[1].why, ["Readiness: Sick (resting heart rate up)."])

    def test_days_gone_by_keep_what_they_were_told(self):
        # Otherwise a day you were told to rest would turn into missed hill repeats overnight.
        wed, thu = MON + timedelta(days=2), MON + timedelta(days=3)
        days = plan([], today=thu, ready={MON: ready("sick"), TUE: ready("low"), wed: ready("easier"), thu: ready("ready", "")})
        self.assertEqual([days[i].session for i in range(4)], ["recovery", "easy", "strength", "hard"])
        self.assertEqual(days[2].why, [])  # a note about the day itself is no use once it's over

    def test_building_toward_a_big_canyon(self):
        days = plan([ev("2026-11-07")])
        self.assertEqual(days[5].minutes, 150 + week.BUILD_MINUTES)
        self.assertEqual(plan([ev("2026-11-07", kind="snowshoe")])[5].minutes, 150)

    def test_high_rhr_from_readings(self):
        rhr = {MON - timedelta(days=i): 50.0 + i % 3 for i in range(1, 45)}
        rhr[TUE] = 60.0
        high = week.high_rhr(rhr, MON, TUE)
        self.assertEqual(list(high), [TUE])
        self.assertEqual(high[TUE][0], 60.0)
        # Ten sick nights just before would raise "normal" enough to hide it.
        sick = {MON - timedelta(days=i) for i in range(8, 18)}
        rhr |= {d: 75.0 for d in sick}
        self.assertEqual(week.high_rhr(rhr, MON, TUE), {})
        self.assertEqual(list(week.high_rhr(rhr, MON, TUE, sick)), [TUE])


class TemplateTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_save_and_reset(self):
        days = [dict(t) for t in TMPL]
        days[4] = {"session": "rest", "minutes": 30}
        self.assertEqual(week.save_template(self.conn, days)[4], {"session": "rest", "minutes": 0})
        self.assertEqual(week.template(self.conn)[4]["session"], "rest")
        self.assertEqual(week.save_template(self.conn, None), TMPL)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM meta WHERE key = 'week_template'").fetchone())

    def test_refused(self):
        for bad in (TMPL[:6], [{"session": "swim", "minutes": 30}] * 7, [{"session": "easy", "minutes": 999}] * 7,
                    [{"session": "easy", "minutes": "45"}] * 7, "easy"):
            with self.assertRaises(ValueError, msg=bad):
                week.validate_template(bad)


if __name__ == "__main__":
    unittest.main()
