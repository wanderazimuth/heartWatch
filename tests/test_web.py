import contextlib
import gzip
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from heartwatch import body, config, db, settings, store, web
from heartwatch.config import Config

from fitwriter import write

START = datetime(2026, 10, 1, 14, 0, tzinfo=timezone.utc)


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # The fixed resting and max these tests were worked out with (test_profile.py covers the data-driven ones).
        self.cfg = Config(db_path=str(Path(self.tmp.name) / "hw.db"), archive_dir=self.tmp.name,
                          auto_resting_hr=False, auto_max_hr=False)
        conn = db.connect(self.cfg.db_path)
        # A strap recording wrapping an app run, and a dumbbell session the next day.
        store.import_fit(conn, self.cfg, "strap.fit", write(START, [100] * 600 + [150] * 1200 + [100] * 600, "generic"))
        store.import_fit(conn, self.cfg, "run.fit", write(START + timedelta(minutes=10), [150] * 1200))
        store.import_fit(conn, self.cfg, "lift.fit", write(START + timedelta(days=1), [120] * 2400, "training", "strength_training"))
        conn.close()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return json.load(r)

    def post(self, path, body, content_type="application/json"):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(), {"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_page(self):
        with urllib.request.urlopen(self.base + "/") as r:
            self.assertIn(b"HeartWatch", r.read())

    def test_app_files(self):
        # What makes the page installable on the phone: the manifest, its icons and the service worker.
        for path, kind in (("/manifest.webmanifest", "application/manifest+json"), ("/sw.js", "text/javascript"),
                           ("/icon-192.png", "image/png"), ("/icon-512.png", "image/png")):
            with urllib.request.urlopen(self.base + path) as r:
                self.assertEqual(r.headers.get_content_type(), kind)
        icons = self.get("/manifest.webmanifest")["icons"]
        self.assertEqual({i["sizes"] for i in icons}, {"192x192", "512x512"})

    def test_series(self):
        d = self.get("/api/series")
        self.assertEqual(d["days"][0], "2026-10-01")
        self.assertEqual(len(d["days"]), len(d["fitness"]))
        # The run's load is a run's; the strap's leftover warm-up is "other".
        i = d["days"].index("2026-10-01")
        self.assertGreater(d["load"]["run"]["threshold"][i], 0)
        self.assertEqual(d["load"]["other"]["threshold"][i], 0)
        self.assertEqual(d["sessions"]["strength"][i + 1], 1)
        self.assertEqual(d["peak_hr"]["bpm"], 150)

    def test_recent_workouts_for_today(self):
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        d = web.series_json(conn, self.cfg, date(2026, 10, 2))
        self.assertEqual([w["sport"] for w in d["recent"]], ["strength", "run"])  # newest first
        run = d["recent"][1]
        self.assertAlmostEqual(run["load"], run["aerobic"] + run["threshold"] + run["anaerobic"], delta=0.2)
        self.assertEqual(web.series_json(conn, self.cfg, date(2026, 10, 20))["recent"], [])  # over a week ago

    def test_an_easy_workout_still_counts(self):
        # An app run that hardly reaches zone 1 is a workout; an untyped strap recording like it isn't.
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        easy = [100] * 1800
        store.import_fit(conn, self.cfg, "easy.fit", write(START + timedelta(days=4), easy))
        store.import_fit(conn, self.cfg, "strap2.fit", write(START + timedelta(days=5), easy, "generic"))
        store.import_fit(conn, self.cfg, "slip.fit", write(START + timedelta(days=6), [100] * 200))  # stopped right away
        d = web.series_json(conn, self.cfg, date(2026, 10, 8))
        self.assertEqual([(w["start"][:10], w["sport"], w["minutes"]) for w in d["recent"]],
                         [("2026-10-05", "run", 29), ("2026-10-02", "strength", 39)])
        self.assertEqual(d["last_workout"][:10], "2026-10-05")
        self.assertEqual(d["sessions"]["run"][d["days"].index("2026-10-05")], 1)

    def test_series_is_compressed_for_the_phone(self):
        req = urllib.request.Request(self.base + "/api/series", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.headers["Content-Encoding"], "gzip")
            self.assertEqual(json.loads(gzip.decompress(r.read())), self.get("/api/series"))
        # Without asking for it (the Aria scale, curl) it comes plain.
        with urllib.request.urlopen(self.base + "/api/series") as r:
            self.assertIsNone(r.headers["Content-Encoding"])

    def test_weigh_ins_before_the_first_workout_start_the_charts(self):
        conn = db.connect(self.cfg.db_path)
        body.store(conn, "runkeeper", [(int((START - timedelta(days=3)).timestamp()), 90000, None)])
        conn.close()
        d = self.get("/api/series")
        self.assertEqual((d["days"][0], d["weight"][0], d["weight_unit"]), ("2026-09-28", 198.4, "lb"))
        self.assertEqual(len(d["weight"]), len(d["days"]))

    def test_series_is_built_again_only_after_a_change(self):
        first = self.get("/api/series")
        with mock.patch.object(web, "series_json", side_effect=AssertionError("built again")):
            self.assertEqual(self.get("/api/series"), first)
        # A workout the poller imports (another process, straight into the database).
        conn = db.connect(self.cfg.db_path)
        store.import_fit(conn, self.cfg, "run2.fit", write(START + timedelta(days=2), [150] * 1800))
        conn.close()
        i = first["days"].index("2026-10-03")
        self.assertGreater(self.get("/api/series")["load"]["run"]["threshold"][i], 0)

    def test_requests_at_the_same_time_share_one_build(self):
        # The phone asks again while the first answer is still being built. Each request building its
        # own copy is what once jammed the server for good.
        real, builds = web.series_json, []

        def slow(*args):
            builds.append(1)
            time.sleep(0.3)
            return real(*args)

        with mock.patch.object(web, "series_json", side_effect=slow), ThreadPoolExecutor(8) as pool:
            got = list(pool.map(self.get, ["/api/series"] * 8))
        self.assertEqual(len(builds), 1)
        self.assertTrue(all(g == got[0] for g in got))

    def test_different_pages_are_built_one_at_a_time(self):
        now, most = [], []

        def slow(*args):
            now.append(1)
            most.append(len(now))
            time.sleep(0.2)
            now.pop()
            return {}

        with mock.patch.object(web, "series_json", side_effect=slow), mock.patch.object(web, "week_json", side_effect=slow), \
                mock.patch.object(web, "workouts_json", side_effect=slow), ThreadPoolExecutor(3) as pool:
            list(pool.map(self.get, ["/api/series", "/api/week", "/api/workouts"]))
        self.assertEqual(most, [1, 1, 1])

    def test_everything_is_ready_before_it_is_asked_for(self):
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        paths = ("/api/series", "/api/week", "/api/settings", "/api/zombie", "/api/workouts")
        builders = [mock.patch.object(web, name, side_effect=AssertionError("not ready"))
                    for name in ("series_json", "week_json", "workouts_json")]
        builders += [mock.patch.object(web.zombie, "report", side_effect=AssertionError("not ready")),
                     mock.patch.object(web.profile, "apply", side_effect=AssertionError("not ready"))]
        web.warm(conn, self.cfg)
        with contextlib.ExitStack() as stack:
            for b in builders:
                stack.enter_context(b)
            before = {p: self.get(p) for p in paths}
        # New data, and a changed setting: ready again after the next round, with the new values.
        store.import_fit(conn, self.cfg, "run2.fit", write(START + timedelta(days=2), [150] * 1800))
        settings.save(self.cfg, conn, {"aerobic_days": 20})
        web.warm(conn, self.cfg)
        with contextlib.ExitStack() as stack:
            for b in builders:
                stack.enter_context(b)
            after = {p: self.get(p) for p in paths}
        self.assertEqual(len(after["/api/workouts"]["workouts"]), len(before["/api/workouts"]["workouts"]) + 1)
        self.assertEqual(after["/api/settings"]["values"]["aerobic_days"], 20)
        self.assertNotEqual(after["/api/series"]["ltl"], before["/api/series"]["ltl"])

    def test_a_preview_leaves_the_real_data_ready(self):
        self.get("/api/series")
        self.get("/api/series?aerobic_days=10")
        with mock.patch.object(web, "series_json", side_effect=AssertionError("built again")):
            self.get("/api/series")

    def test_a_failed_build_does_not_block_the_next(self):
        with mock.patch.object(web, "series_json", side_effect=ValueError("broken")), self.assertRaises(Exception):
            self.get("/api/series")
        self.assertTrue(self.get("/api/series")["days"])

    def test_preview_does_not_save(self):
        plain = self.get("/api/series")["ltl"][-1]
        faster = self.get("/api/series?aerobic_days=10&threshold_days=10")["ltl"][-1]
        self.assertNotEqual(plain, faster)
        self.assertEqual(self.get("/api/series")["ltl"][-1], plain)

    def test_save_and_reset_settings(self):
        status, body = self.post("/api/settings", {"max_hr": 180, "fitness_days": 30})
        self.assertEqual(status, 200)
        self.assertEqual(body["values"]["max_hr"], 180)
        self.assertEqual(self.get("/api/series")["settings"]["fitness_days"], 30)
        self.post("/api/settings", {})
        self.assertEqual(self.get("/api/settings")["values"]["max_hr"], self.cfg.max_hr)

    def test_bad_settings_are_refused(self):
        self.assertEqual(self.post("/api/settings", {"max_hr": 500})[0], 400)
        self.assertEqual(self.post("/api/settings", {"resting_hr": 90, "max_hr": 125})[0], 200)
        self.assertEqual(self.post("/api/settings", {"colour": 1})[0], 400)

    def test_form_posts_are_refused(self):
        # Other websites can only send simple form posts; those must not change anything.
        self.assertEqual(self.post("/api/settings", {"max_hr": 180}, "text/plain")[0], 415)

    def test_changing_a_type_moves_the_shared_minutes(self):
        ws = self.get("/api/workouts")["workouts"]
        run = next(w for w in ws if w["sport"] == "run")
        strap = next(w for w in ws if w["sport"] == "other")
        self.assertLess(strap["minutes"], 21)
        # Call the run "other": both are untyped now, and the shorter run still keeps its minutes.
        self.assertEqual(self.post(f"/api/workouts/{run['id']}/sport", {"sport": "other"})[0], 200)
        ws = {w["id"]: w for w in self.get("/api/workouts")["workouts"]}
        self.assertEqual(ws[run["id"]]["sport"], "other")
        self.assertTrue(ws[run["id"]]["overridden"])
        # Typing the strap recording as a run makes it win over the now-untyped app recording.
        self.post(f"/api/workouts/{strap['id']}/sport", {"sport": "run"})
        ws = {w["id"]: w for w in self.get("/api/workouts")["workouts"]}
        self.assertGreater(ws[strap["id"]]["minutes"], 39)
        self.assertLess(ws[run["id"]]["minutes"], 1)
        # null puts the file's own type back.
        self.post(f"/api/workouts/{run['id']}/sport", {"sport": None})
        self.assertFalse({w["id"]: w for w in self.get("/api/workouts")["workouts"]}[run["id"]]["overridden"])

    def test_labor(self):
        # Digging recorded as strength, then called labor: the same load and fatigue, less fitness.
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        store.import_fit(conn, self.cfg, "dig.fit", write(START + timedelta(days=2), [120] * 1200 + [165] * 1200, "training", "strength_training"))
        today = date(2026, 10, 3)
        before = web.series_json(conn, self.cfg, today)
        dig = web.workouts_json(conn, self.cfg)[0]
        self.assertEqual(self.post(f"/api/workouts/{dig['id']}/sport", {"sport": "labor"})[0], 200)
        after = web.series_json(conn, self.cfg, today)
        self.assertEqual(after["stl"], before["stl"])
        self.assertEqual(after["ltl_aerobic"], before["ltl_aerobic"])
        self.assertLess(after["ltl_threshold"][-1], before["ltl_threshold"][-1])
        self.assertLess(after["fitness"][-1], before["fitness"][-1])
        self.assertLess(after["capacity"][-1], before["capacity"][-1])
        # It has its own bars, count and name, and leaves the strength ones.
        self.assertEqual({k: v[-1] for k, v in after["load"]["labor"].items()}, {k: v[-1] for k, v in before["load"]["strength"].items()})
        self.assertEqual((after["sessions"]["labor"][-1], after["sessions"]["strength"][-1]), (1, 0))
        self.assertEqual((after["recent"][0]["sport"], after["recent"][0]["load"]), ("labor", before["recent"][0]["load"]))
        self.assertEqual(web.workouts_json(conn, self.cfg)[0]["load"], dig["load"])
        done = {d["day"]: d["done"] for d in web.week_json(conn, self.cfg, today)["weeks"][0]["days"]}
        self.assertEqual(done["2026-10-03"], ["labor"])

    def test_bad_type(self):
        self.assertEqual(self.post("/api/workouts/1/sport", {"sport": "swim"})[0], 400)
        self.assertEqual(self.post("/api/workouts/999/sport", {"sport": "run"})[0], 404)

    def test_threshold_tests_and_switches(self):
        self.assertEqual(self.post("/api/thresholdtests/999", {"not_test": True})[0], 404)
        self.assertEqual(self.post("/api/thresholdtests/1", {"not_test": "yes"})[0], 400)
        status, body = self.post("/api/settings", {"auto_max_hr": True})
        self.assertEqual((status, body["values"]["auto_max_hr"]), (200, True))
        self.assertEqual(body["derived"]["max_hr"]["bpm"], 150)  # the run's 20 minutes at 150
        self.assertEqual(self.get("/api/series")["settings"]["max_hr"], 150)
        self.assertEqual(self.post("/api/settings", {"auto_max_hr": 1})[0], 400)

    def test_climbs(self):
        self.assertEqual(self.get("/api/series")["climbs"], [])  # nothing here has altitude
        self.assertEqual(self.post("/api/climbs/999", {"pack_lb": 15})[0], 404)
        self.assertEqual(self.post("/api/climbs/1", {"pack_lb": "heavy"})[0], 400)

    def upload(self, data, content_type, name="Data Export.zip"):
        req = urllib.request.Request(self.base + "/api/ringconn", data,
                                     {"Content-Type": content_type, "X-Filename": urllib.parse.quote(name)})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_ringconn_upload(self):
        csv = ("Date,Avg. Heart Rate(bpm),Min. Heart Rate(bpm),Avg. HRV(ms)\n"
               "2026-10-01,66,48,31\n2026-10-02,70,52,27\n")
        self.assertEqual(self.upload(csv.encode(), "text/plain")[0], 415)
        self.assertEqual(self.upload(b"Date,Steps\n2026-10-01,9000\n", "text/csv")[0], 400)
        status, body = self.upload(csv.encode(), "text/csv", "vitals.csv")
        self.assertEqual((status, body["days"]), (200, 2))
        d = self.get("/api/series")
        self.assertEqual(d["hrv"][d["days"].index("2026-10-01")], 31)
        self.assertEqual(d["ring"]["days"], 2)

    def test_readiness(self):
        # 40 nights around 52, the last week above that: a warning from resting heart rate, with HRV
        # sitting out though an export says it was down: the phone has sent none to match (test_hrv.py). Capacity doesn't move.
        before = self.get("/api/series")
        today = date.today()
        conn = db.connect(self.cfg.db_path)
        with conn:
            for k in range(40):
                d = today - timedelta(days=k)
                t = int(datetime.combine(d, datetime.min.time()).timestamp())
                conn.execute("INSERT INTO health_records (id, type, start, end, value, origin, received)"
                             " VALUES (?, 'resting_hr', ?, ?, ?, 'com.ringconn', 0)", (f"r{k}", t, t, 55 if k < 7 else 51 + k % 2 * 2))
                conn.execute("INSERT INTO vitals (day, hrv, imported) VALUES (?, ?, 0)", (d.isoformat(), 28 if k < 7 else 30 + k % 2))
        conn.close()
        d = self.get("/api/series")
        self.assertEqual({k: d["readiness"][k] for k in ("status", "warnings", "counted")},
                         {"status": "easier", "warnings": ["rhr"], "counted": ["rhr"]})
        self.assertFalse(d["readiness"]["hrv_counts"])
        self.assertAlmostEqual(d["rhr_hi"][-1] - d["rhr_lo"][-1], 1.0, delta=0.1)  # half an SD either way
        self.assertEqual(d["capacity"][-1], before["capacity"][-1])
        self.assertNotIn("readiness_adjust", d)

    def test_a_config_with_a_dropped_setting_still_loads(self):
        path = Path(self.tmp.name) / "config.toml"
        path.write_text("fitness_days = 30\nreadiness_adjust_max = 12\n")
        self.assertEqual(config.load(path).fitness_days, 30)
        path.write_text("fitnes_days = 30\n")
        self.assertRaises(ValueError, config.load, path)

    def test_check_in(self):
        q = self.get("/api/series")["checkin"]
        self.assertEqual((q["ask"], q["day"]), (True, date.today().isoformat()))
        status, got = self.post("/api/checkin", {"day": q["day"], "feel": "worse", "reason": None})
        self.assertEqual((status, got["checkin"]), (200, q | {"feel": "worse", "answered": True, "ask": False}))
        d = self.get("/api/series")  # not the copy built before the answer
        self.assertEqual(got, {"checkin": d["checkin"], "readiness": d["readiness"], "week": self.get("/api/week")})
        self.assertEqual((d["checkin"]["feel"], d["readiness"]["status"]), ("worse", "easier"))
        status, body = self.post("/api/checkin", {"day": "2026-10-01", "feel": "worse", "reason": None})
        self.assertEqual(status, 400)
        self.assertIn("Only today", body["error"])
        self.assertEqual(self.post("/api/checkin", {"day": q["day"], "feel": "normal"}, "text/plain")[0], 415)

    def test_an_outbreak_reads_as_sick(self):
        with mock.patch("heartwatch.zombie.outbreak_days", return_value={date.today()}):
            r = self.get("/api/series")["readiness"]
        self.assertEqual((r["status"], r["outbreak"], r["why"]), ("sick", True, "an outbreak on the Zombie page"))

    def test_todays_session_follows_readiness(self):
        today = date.today().isoformat()
        def session():
            return next(d for d in self.get("/api/week")["weeks"][0]["days"] if d["day"] == today)
        self.post("/api/week/template", {"days": [{"session": "hard", "minutes": 45}] * 7})
        self.assertEqual((session()["session"], session()["why"]), ("hard", []))
        self.post("/api/checkin", {"day": today, "feel": "worse", "reason": None})
        self.assertEqual((session()["session"], session()["why"]), ("hard", ["Readiness: Take it easier (you feel worse than normal)."]))
        _, got = self.post("/api/checkin", {"day": today, "feel": "worse", "reason": "sick"})
        self.assertEqual((session()["session"], session()["why"]), ("recovery", ["Readiness: Sick (you said so)."]))
        self.assertIn(session(), got["week"]["weeks"][0]["days"])

    def test_nightly_hrv_is_charted_apart_from_the_exports(self):
        conn = db.connect(self.cfg.db_path)
        with conn:
            conn.execute("INSERT INTO vitals (day, hrv, imported) VALUES ('2026-10-01', 30, 0)")
        conn.close()
        with mock.patch("heartwatch.healthconnect.night_vitals", return_value={"hrv": {date(2026, 10, 2): 20.0}}):
            d = self.get("/api/series")
        i = d["days"].index("2026-10-01")
        self.assertEqual((d["hrv"][i:i + 2], d["hrv_night"][i:i + 2]), ([30, None], [None, 20.0]))

    def test_poll_without_dropbox(self):
        status, body = self.post("/api/poll", {})
        self.assertEqual(status, 409)
        self.assertIn("Dropbox", body["error"])

    def test_events(self):
        status, ev = self.post("/api/events", {"day": "2026-10-30", "title": "Canyon", "kind": "canyon", "size": "big"})
        self.assertEqual(status, 200)
        self.post("/api/events", {"day": "2026-10-03", "title": "Hike"})
        self.assertEqual([e["title"] for e in self.get("/api/events")["events"]], ["Hike", "Canyon"])
        # Only the fields sent change.
        status, changed = self.post(f"/api/events/{ev['id']}", {"pack_lb": 30, "recap": "kept_up"})
        self.assertEqual(status, 200)
        self.assertEqual((changed["title"], changed["size"], changed["pack_lb"], changed["recap"]), ("Canyon", "big", 30, "kept_up"))
        self.assertEqual(self.post(f"/api/events/{ev['id']}", {"deleted": True}), (200, {"ok": True}))
        self.assertEqual([e["title"] for e in self.get("/api/events")["events"]], ["Hike"])
        self.assertEqual(self.post(f"/api/events/{ev['id']}", {"deleted": True})[0], 404)
        self.assertEqual(self.post(f"/api/events/{ev['id']}", {"title": "Gone"})[0], 404)

    def test_drive_route(self):
        ws = self.get("/api/workouts")["workouts"]
        self.assertTrue(all(w["drive_minutes"] is None for w in ws))
        self.assertEqual(self.post(f"/api/workouts/{ws[0]['id']}/drive", {"keep": True})[0], 404)  # no car ride
        self.assertEqual(self.post(f"/api/workouts/{ws[0]['id']}/drive", {"keep": "yes"})[0], 400)

    def test_week(self):
        d = self.get("/api/week")
        self.assertEqual([len(w["days"]) for w in d["weeks"]], [7, 7])
        self.assertEqual(date.fromisoformat(d["weeks"][0]["start"]).weekday(), 0)
        conn = db.connect(self.cfg.db_path)
        days = web.week_json(conn, self.cfg, date(2026, 10, 2))["weeks"][0]["days"]
        conn.close()
        self.assertEqual([x["done"] for x in days[2:6]], [[], ["run"], ["strength"], []])  # Thu run, Fri dumbbells (today)
        tmpl = [dict(t) for t in d["template"]]
        tmpl[0] = {"session": "rest", "minutes": 0}
        status, saved = self.post("/api/week/template", {"days": tmpl})
        self.assertEqual((status, saved["template"][0]["session"]), (200, "rest"))
        self.assertEqual(self.post("/api/week/template", {"days": tmpl[:3]})[0], 400)
        self.assertEqual(self.post("/api/week/template", {"days": None})[1]["template"], d["default"])

    def test_bad_events_are_refused(self):
        for body in ({"title": "No date"}, {"day": "2026-10-30"}, {"day": "2026-10-30", "title": "x", "size": "huge"},
                     {"day": "2026-10-30", "title": "x", "end_day": "2026-10-29"}):
            status, err = self.post("/api/events", body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", err)
        self.assertEqual(self.post("/api/events", {"day": "2026-10-30", "title": "x"}, "text/plain")[0], 415)
        self.assertEqual(self.get("/api/events")["events"], [])

    def test_alertness_tests(self):
        import time
        test = {"started": int(time.time() * 1000), "trials": [{"isi": 2000, "rt": 260}] * 40, "false_starts": [300]}
        status, saved = self.post("/api/pvt", test)
        self.assertEqual(status, 200)
        self.assertEqual((saved["lapses"], saved["false_starts"], saved["practice"]), (0, 1, True))
        got = self.get("/api/pvt")
        self.assertEqual([t["id"] for t in got["tests"]], [saved["id"]])
        self.assertEqual(got["rules"]["lapse_ms"], 355)
        self.assertEqual(self.post("/api/pvt", {**test, "trials": test["trials"][:5]})[0], 400)  # cut short
        self.assertEqual(self.post("/api/pvt", test, "text/plain")[0], 415)
        self.assertEqual(self.post(f"/api/pvt/{saved['id']}", {})[0], 400)
        self.assertEqual(self.post(f"/api/pvt/{saved['id']}", {"deleted": True}), (200, {"ok": True}))
        self.assertEqual(self.post(f"/api/pvt/{saved['id']}", {"deleted": True})[0], 404)
        self.assertEqual(self.get("/api/pvt")["tests"], [])


class SettingsTest(unittest.TestCase):
    def test_saved_values_equal_to_config_are_dropped(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        cfg = Config()
        settings.save(cfg, conn, {"max_hr": cfg.max_hr, "fitness_days": 30})
        self.assertEqual(settings.saved(conn), {"fitness_days": 30})


if __name__ == "__main__":
    unittest.main()
