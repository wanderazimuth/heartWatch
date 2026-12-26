import gzip
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

from heartwatch import db, healthconnect, load, store, web
from heartwatch.config import Config

from fitwriter import write

TZ = timezone(timedelta(hours=-6))
RING = "com.example.ringconn"


def rhr(day: date, bpm: int, origin: str = RING, rid: str | None = None) -> dict:
    return {"bpm": bpm, "time": datetime(day.year, day.month, day.day, 7, 0, tzinfo=TZ).isoformat(),
            "metadata": {"id": rid or f"rhr-{day}-{origin}", "data_origin": origin}}


def night(end_day: date, hours: float, awake_min: int = 0) -> dict:
    end = datetime(end_day.year, end_day.month, end_day.day, 6, 30, tzinfo=TZ)
    stages = [{"stage": "AWAKE", "duration_seconds": awake_min * 60}] if awake_min else []
    return {"session_end_time": end.isoformat(), "duration_seconds": int(hours * 3600), "stages": stages,
            "metadata": {"id": f"sleep-{end_day}", "data_origin": RING}}


class ReceiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(db_path=":memory:", archive_dir=tmp.name)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def send(self, payload: dict):
        return healthconnect.receive(self.conn, self.cfg, json.dumps(payload).encode())

    def test_resting_hr_and_sleep(self):
        d = date(2024, 3, 4)
        got = self.send({"timestamp": "x", "resting_heart_rate": [rhr(d, 51)], "sleep": [night(d, 7.5, awake_min=30)],
                         "heart_rate": [{"bpm": 90, "time": "2024-03-04T12:00:00Z"}]})
        self.assertEqual((got.resting_hr, got.sleep), (1, 1))
        self.assertEqual(healthconnect.resting_hr(self.conn), {d: 51})
        self.assertEqual(healthconnect.sleep(self.conn), {d: 7.0})
        self.assertEqual(len(list(Path(self.cfg.archive_dir, "healthconnect").rglob("*.json.gz"))), 1)

    def test_resent_and_deleted_records(self):
        d = date(2024, 3, 4)
        self.send({"resting_heart_rate": [rhr(d, 51, rid="a")]})
        self.send({"resting_heart_rate": [rhr(d, 53, rid="a")]})
        self.assertEqual(healthconnect.resting_hr(self.conn), {d: 53})
        self.send({"deleted": [{"type": "resting_heart_rate", "id": "a"}]})
        self.assertEqual(healthconnect.resting_hr(self.conn), {})

    def test_the_ring_wins_over_other_apps(self):
        d = date(2024, 3, 4)
        self.send({"resting_heart_rate": [rhr(d, 60, origin="com.other.app"), rhr(d, 51)]})
        self.assertEqual(healthconnect.resting_hr(self.conn), {d: 51})

    def test_test_payloads_are_not_stored(self):
        got = self.send({"test": True, "resting_heart_rate": [rhr(date(2024, 3, 4), 57)]})
        self.assertTrue(got.test)
        self.assertEqual(healthconnect.resting_hr(self.conn), {})
        self.assertFalse(Path(self.cfg.archive_dir, "healthconnect").exists())

    def test_ring_style_nights_and_bedtime_readings(self):
        # RingConn: the night as one session plus its stages as unlabelled sessions, no ids,
        # and the resting heart rate stamped at bedtime the evening before.
        end = datetime(2024, 3, 5, 6, 30, tzinfo=TZ)
        part = lambda secs, back: {"session_end_time": (end - timedelta(seconds=back)).isoformat(), "duration_seconds": secs,
                                   "stages": [], "metadata": {"data_origin": RING}}
        evening = {"bpm": 52, "time": datetime(2024, 3, 4, 23, 40, tzinfo=TZ).isoformat(), "metadata": {"data_origin": RING}}
        payload = {"sleep": [part(7 * 3600, 0), part(1800, 0), part(3600, 1800), part(300, 7000)],
                   "resting_heart_rate": [evening], "heart_rate": [{"bpm": 140, "time": end.isoformat()}]}
        self.send(payload)
        self.send(payload)
        self.assertEqual(healthconnect.sleep(self.conn), {date(2024, 3, 5): 7.0})
        self.assertEqual(healthconnect.resting_hr(self.conn), {date(2024, 3, 5): 52})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM health_records").fetchone()[0], 5)
        archived = [json.loads(gzip.decompress(p.read_bytes())) for p in Path(self.cfg.archive_dir, "healthconnect").rglob("*.json.gz")]
        self.assertTrue(archived and all("heart_rate" not in a for a in archived))
        self.assertEqual(healthconnect.reload(self.conn, self.cfg), 2)
        self.assertEqual(healthconnect.resting_hr(self.conn), {date(2024, 3, 5): 52})

    def test_keep_all(self):
        body = {"distance": [{"meters": 5}], "resting_heart_rate": [rhr(date(2024, 3, 4), 51)]}
        self.send(body)
        self.assertFalse(Path(self.cfg.archive_dir, "healthconnect-all").exists())
        self.cfg.healthconnect_keep_all = True
        self.send(body)
        self.send({"test": True, "distance": [{"meters": 5}]})
        self.send({"distance": [{"meters": 7}]})  # nothing HeartWatch uses, still kept whole
        kept = sorted(Path(self.cfg.archive_dir, "healthconnect-all").rglob("*.json.gz"))
        self.assertEqual([json.loads(gzip.decompress(p.read_bytes()))["distance"][0]["meters"] for p in kept], [5, 7])
        # The trimmed first payload, and the two whole ones read in place of their trimmed copies.
        self.assertEqual(healthconnect.reload(self.conn, self.cfg), 3)
        self.assertEqual(healthconnect.resting_hr(self.conn), {date(2024, 3, 4): 51})

    def test_staged_night(self):
        # Full sleep detail: the whole night as stage 2 ("sleeping"), then each stage as its own
        # session with Health Connect's number. Time asleep is light + deep + REM.
        end = datetime(2024, 3, 5, 6, 30, tzinfo=TZ)
        def piece(stage, secs, back):
            e = end - timedelta(seconds=back)
            return {"session_end_time": e.isoformat(), "duration_seconds": secs, "metadata": {"data_origin": RING},
                    "stages": [{"stage": stage, "start_time": (e - timedelta(seconds=secs)).isoformat(),
                                "end_time": e.isoformat(), "duration_seconds": secs}]}
        self.send({"sleep": [piece("2", 8 * 3600, 0), piece("4", 3 * 3600, 5 * 3600), piece("1", 3600, 4 * 3600),
                             piece("5", 3600, 3 * 3600), piece("6", 2 * 3600, 3600), piece("7", 3600, 0)]})
        self.assertEqual(healthconnect.sleep(self.conn), {date(2024, 3, 5): 6.0})
        # RingConn re-analyses the night and writes overlapping stages again: still 6 h. The night
        # began before midnight (22:30), and an 11:00 nap the next day joins that day's night.
        self.send({"sleep": [piece("4", 2 * 3600, 5 * 3600), piece("6", 1800, 2 * 3600)]})
        nap = {"session_end_time": (end + timedelta(hours=5)).isoformat(), "duration_seconds": 1800, "metadata": {"data_origin": RING},
               "stages": [{"stage": "4", "duration_seconds": 1800}]}
        self.send({"sleep": [nap]})
        self.assertEqual(healthconnect.sleep(self.conn), {date(2024, 3, 5): 6.5})
        self.assertEqual(healthconnect.sleep_stages(self.conn), {date(2024, 3, 5): {"light": 210, "deep": 60, "rem": 120}})
        self.assertEqual([healthconnect._stage({"stage": s}) for s in ("4", "SLEEP_STAGE_DEEP", "rem", "Awake in bed", "9")],
                         ["light", "deep", "rem", "awake_in_bed", "unknown"])

    def test_a_resent_night_keeps_the_last_version(self):
        # RingConn sent 23 December three times over two days as it re-analysed the night,
        # each reading stamped with the start it then gave the sleep.
        end = datetime(2026, 12, 23, 10, 15, tzinfo=TZ)
        at = lambda h, m, d=23: datetime(2026, 12, d, h, m, tzinfo=TZ)
        def version(start, bpm, received):
            meta = lambda kind: {"id": f"{kind}-{start:%d%H%M}", "data_origin": RING}
            healthconnect._store(self.conn, {
                "sleep": [{"session_end_time": end.isoformat(), "duration_seconds": int((end - start).total_seconds()),
                           "stages": [], "metadata": meta("sleep")}],
                "resting_heart_rate": [{"bpm": bpm, "time": start.isoformat(), "metadata": meta("rhr")}]}, received)
        version(at(23, 9, 22), 80, 100)
        version(at(0, 0), 76, 100)
        version(at(0, 3), 64, 200)
        self.assertEqual(healthconnect.resting_hr(self.conn), {date(2026, 12, 23): 64})
        # A nap that afternoon belongs to the next night and doesn't stand in for it, even sent last.
        nap = at(16, 14)
        healthconnect._store(self.conn, {
            "sleep": [{"session_end_time": (nap + timedelta(minutes=59)).isoformat(), "duration_seconds": 3540, "stages": [],
                       "metadata": {"id": "nap", "data_origin": RING}}],
            "resting_heart_rate": [{"bpm": 70, "time": nap.isoformat(), "metadata": {"id": "nap-rhr", "data_origin": RING}}]}, 900)
        healthconnect._store(self.conn, {
            "sleep": [{"session_end_time": at(8, 0, 24).isoformat(), "duration_seconds": 7 * 3600, "stages": [],
                       "metadata": {"id": "n24", "data_origin": RING}}],
            "resting_heart_rate": [{"bpm": 61, "time": at(1, 0, 24).isoformat(), "metadata": {"id": "r24", "data_origin": RING}}]}, 300)
        self.assertEqual(healthconnect.resting_hr(self.conn), {date(2026, 12, 23): 64, date(2026, 12, 24): 61})

    def test_a_night_with_few_hrv_readings_has_no_hrv(self):
        end = datetime(2026, 12, 21, 6, 30, tzinfo=TZ)  # night() ends then
        hrv = lambda n: [{"time": (end - timedelta(minutes=10 * (i + 1))).isoformat(), "rmssd_millis": 20.0 + i % 2,
                          "metadata": {"id": f"h{i}", "data_origin": RING}} for i in range(n)]
        self.send({"sleep": [night(date(2026, 12, 21), 7.5)], "heart_rate_variability": hrv(healthconnect.MIN_NIGHT_HRV - 1)})
        self.assertEqual(healthconnect.night_vitals(self.conn)["hrv"], {})
        self.send({"heart_rate_variability": hrv(healthconnect.MIN_NIGHT_HRV)})
        self.assertEqual(healthconnect.night_vitals(self.conn)["hrv"], {date(2026, 12, 21): 20.5})

    def test_nothing_useful_is_not_archived(self):
        self.assertEqual(self.send({"timestamp": "x", "distance": [{"meters": 5}]}).resting_hr, 0)
        self.assertFalse(Path(self.cfg.archive_dir, "healthconnect").exists())


class ReadinessTest(unittest.TestCase):
    start = date(2024, 1, 1)

    def last(self, values, exclude=frozenset()):
        days = {self.start + timedelta(days=i): v for i, v in enumerate(values) if v is not None}
        return load.baseline_series(days, self.start, self.start + timedelta(days=len(values) - 1), exclude)[-1]

    def reading(self, week, base=52.0, sd=2.0, days=30):
        return load.Baseline(self.start, week, week, base, sd, days)

    def test_the_table(self):
        ok, high = self.reading(52), self.reading(54)          # resting heart rate
        hrv, low = self.reading(30, 30, 4), self.reading(27, 30, 4)
        for want, args in {
            "ready": [(ok, hrv, "normal"), (ok, None, None), (ok, hrv, "better")],
            "easier": [(high, hrv, "normal"), (ok, low, "normal"), (ok, hrv, "worse")],
            "low": [(high, low, None), (high, hrv, "worse"), (ok, low, "worse"), (high, low, "worse")],
        }.items():
            for rhr, h, feel in args:
                with self.subTest(want=want, rhr=rhr.week, hrv=h and h.week, feel=feel):
                    self.assertEqual(load.readiness(rhr, h, feel).status, want)
        self.assertEqual(load.readiness(high, low, "worse").warnings, ["rhr", "hrv", "feel"])

    def test_sick_wins_over_everything(self):
        r = load.readiness(self.reading(50), self.reading(36, 30, 4), "better", sick=True)
        self.assertEqual((r.status, r.warnings), ("sick", []))
        # Even with nothing from the ring to go on.
        self.assertEqual(load.readiness(self.last([None] * 7), None, None, sick=True).status, "sick")

    def test_good_signs_do_not_cancel_a_warning(self):
        self.assertEqual(load.readiness(self.reading(54), self.reading(40, 30, 4), "better").status, "easier")

    def test_exactly_half_an_sd_is_not_a_warning(self):
        self.assertEqual(load.readiness(self.reading(53), self.reading(28, 30, 4), None).warnings, [])
        self.assertEqual(load.readiness(self.reading(53.01), self.reading(27.99, 30, 4), None).warnings, ["rhr", "hrv"])

    def test_too_few_nights_sit_out(self):
        learning, short_week = self.last([50, 54] * 13 + [70]), self.last([50, 54] * 15 + [None] * 4 + [70] * 3)
        self.assertEqual(learning.baseline_days, 20)       # one short of a normal
        self.assertIsNone(short_week.week)                 # 3 nights aren't a week
        for b in (learning, short_week):
            r = load.readiness(b, None, None)
            self.assertEqual((r.status, r.counted), ("unknown", []))
            # The others still decide.
            self.assertEqual(load.readiness(b, None, "worse").status, "easier")
            self.assertEqual(load.readiness(b, self.reading(30, 30, 4), None).status, "ready")
        self.assertEqual(load.readiness(self.reading(52), None, "normal").counted, ["rhr", "feel"])

    def test_sick_nights_stay_out_of_the_baseline(self):
        # 30 normal nights, 10 sick ones, then a week back at normal.
        values = [50, 54] * 15 + [70] * 10 + [52] * 7
        sick = {self.start + timedelta(days=i) for i in range(30, 40)}
        self.assertGreater(self.last(values).base, 55)    # the sick nights drag "normal" up
        skipped = self.last(values, sick)
        self.assertAlmostEqual(skipped.base, 52)          # skipped, the window reaches back to the normal nights
        self.assertEqual(skipped.baseline_days, 30)
        # The week itself still counts even when its nights were sick.
        self.assertEqual(load.readiness(self.last(values[:37], sick), None, None).warnings, ["rhr"])


class EndpointTest(unittest.TestCase):
    KEY = "test-key-123"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(db_path=str(Path(tmp.name) / "hw.db"), archive_dir=tmp.name, healthconnect_key=self.KEY)
        conn = db.connect(self.cfg.db_path)
        store.import_fit(conn, self.cfg, "run.fit", write(datetime(2026, 10, 1, 14, tzinfo=timezone.utc), [150] * 1200))
        conn.close()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.cfg))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def post(self, payload, key=KEY, content_type="application/json", query=""):
        headers = {"Content-Type": content_type}
        if key is not None:
            headers["X-HeartWatch-Key"] = key
        req = urllib.request.Request(self.base + "/api/healthconnect" + query, json.dumps(payload).encode(), headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_key_is_required(self):
        payload = {"resting_heart_rate": [rhr(date(2026, 10, 2), 51)]}
        self.assertEqual(self.post(payload, key=None)[0], 401)
        self.assertEqual(self.post(payload, key="wrong")[0], 401)
        self.assertEqual(self.post(payload, content_type="text/plain")[0], 415)
        status, body = self.post(payload)
        self.assertEqual((status, body["resting_hr"]), (200, 1))
        with urllib.request.urlopen(self.base + "/api/series") as r:
            d = json.load(r)
        self.assertEqual(d["rhr"][d["days"].index("2026-10-02")], 51)
        self.assertEqual(d["phone"]["last_rhr_day"], "2026-10-02")
        self.assertEqual(len(d["sleep_week"]), len(d["days"]))
        # The 20-minute workout at 150 bpm, as minutes in one zone.
        zones = [sum(col) for sport in d["zone_minutes"].values() for col in sport]
        self.assertAlmostEqual(sum(zones), 20, delta=1)
        self.assertEqual(sum(z > 0 for z in zones), 1)
        self.assertIsNone(d["phone"]["last_sleep"])

    def test_key_in_the_url(self):
        payload = {"resting_heart_rate": [rhr(date(2026, 10, 2), 51)]}
        self.assertEqual(self.post(payload, key=None, query="?key=wrong")[0], 401)
        with self.assertLogs("heartwatch.web", "WARNING") as logs:
            self.post(payload, key=None, query="?key=wrong")
        self.assertNotIn("wrong", "".join(logs.output).replace("wrong or missing", ""))
        self.assertEqual(self.post(payload, key=None, query=f"?key={self.KEY}")[0], 200)

    def test_bad_payload(self):
        self.assertEqual(self.post({"resting_heart_rate": [{"time": "not a time", "bpm": 5}]})[0], 400)

    def test_off_without_a_key(self):
        self.cfg.healthconnect_key = ""
        self.assertEqual(self.post({"resting_heart_rate": []})[0], 503)


if __name__ == "__main__":
    unittest.main()
