import io
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from heartwatch import climb, db, fit, pacetest, store
from heartwatch.config import Config

from fitwriter import write

START = datetime(2026, 10, 17, 16, 0, tzinfo=timezone.utc)


class ReadTest(unittest.TestCase):
    def test_run(self):
        rec = fit.read(io.BytesIO(write(START, [100] * 30 + [100, 105, 110])))
        self.assertEqual(rec.sport, "run")
        self.assertEqual(rec.start, START)
        self.assertEqual(rec.hr, [(30.0, 100), (31.0, 105), (32.0, 110)])

    def test_strength(self):
        rec = fit.read(io.BytesIO(write(START, [110] * 40, "training", "strength_training")))
        self.assertEqual(rec.sport, "strength")
        self.assertEqual(rec.fit_sport, "training/strength_training")

    def test_hike(self):
        self.assertEqual(fit.read(io.BytesIO(write(START, [110] * 40, "hiking"))).sport, "hike")
        self.assertEqual(fit.read(io.BytesIO(write(START, [110] * 40, "walking"))).sport, "hike")

    def test_unknown_sport_is_other(self):
        self.assertEqual(fit.read(io.BytesIO(write(START, [110] * 40, "generic"))).sport, "other")

    def test_a_field_shorter_than_its_type(self):
        # The Wahoo app wrote one in a session (Dec 2026) and fitdecode gave up on the whole file.
        data = dict(bpms=[110] * 40, sport="training", sub_sport="strength_training",
                    distances=[2.0 * i for i in range(40)], altitudes=[1500.0 + i for i in range(40)],
                    laps=[(5, 35, "manual")])
        good, odd = write(START, **data), write(START, **data, short_field=True)
        self.assertEqual(fit.read(io.BytesIO(odd)), fit.read(io.BytesIO(good)))
        self.assertEqual(pacetest.read(io.BytesIO(odd)), pacetest.read(io.BytesIO(good)))
        self.assertEqual(climb.read(io.BytesIO(odd)), climb.read(io.BytesIO(good)))

    def test_no_heart_rate_fails(self):
        with self.assertRaises(ValueError):
            fit.read(io.BytesIO(write(START, [])))
        with self.assertRaises(ValueError):
            fit.read(io.BytesIO(write(START, [120] * 20)))  # all inside the settling period


class CleanTest(unittest.TestCase):
    def test_settling_period_is_dropped(self):
        # A strap settling in: 38 -> 197 in a few seconds, as seen in real files.
        hr = [(t, b) for t, b in enumerate([38, 85, 158, 197, 197, 120] + [70] * 40)]
        self.assertEqual(max(b for _, b in fit.clean(hr)), 70)

    def test_single_spike_is_dropped_and_the_next_sample_kept(self):
        hr = [(30 + t, b) for t, b in enumerate([140, 141, 190, 142, 143])]
        self.assertEqual([b for _, b in fit.clean(hr)], [140, 141, 142, 143])

    def test_real_change_after_a_dropout_is_kept(self):
        hr = [(30, 120), (31, 121), (60, 160), (61, 161)]
        self.assertEqual([b for _, b in fit.clean(hr)], [120, 121, 160, 161])

    def test_read_cleans(self):
        rec = fit.read(io.BytesIO(write(START, [197] * 5 + [120] * 40)))
        self.assertEqual({b for _, b in rec.hr}, {120})
        self.assertEqual(rec.hr[0][0], 30)


class HistogramTest(unittest.TestCase):
    def test_each_sample_holds_until_the_next(self):
        self.assertEqual(fit.histogram([(0, 120), (1, 120), (3, 130), (4, 130)]), {120: 3.0, 130: 1.0})

    def test_gaps_are_capped(self):
        # A 10-minute dropout counts as 5 seconds, not 10 minutes.
        self.assertEqual(fit.histogram([(0, 120), (600, 125), (601, 125)]), {120: 5.0, 125: 1.0})


# A hike with the recording left running: 20 minutes walking, a minute at the car, then 5 minutes driving.
HIKE = [1.3] * 1200 + [0.2] * 60 + [3.0] * 20 + [14.0] * 280


class DriveTest(unittest.TestCase):
    def test_drive_at_the_end_is_cut_at_the_car(self):
        self.assertEqual(fit.find_drive(list(enumerate(HIKE))), 1259)

    def test_no_drive(self):
        self.assertIsNone(fit.find_drive(list(enumerate([1.3] * 1500))))
        self.assertIsNone(fit.find_drive([]))

    def test_a_fast_stretch_followed_by_walking_is_not_a_drive(self):
        # Downhill on a bike, or a GPS glitch: fast for a minute, then walking pace for twenty.
        self.assertIsNone(fit.find_drive(list(enumerate([1.3] * 600 + [9.0] * 60 + [1.3] * 1200))))

    def test_a_short_spike_is_not_a_drive(self):
        self.assertIsNone(fit.find_drive(list(enumerate([1.3] * 600 + [20.0] * 10 + [1.3] * 60))))

    def test_read_finds_it(self):
        rec = fit.read(io.BytesIO(write(START, [120] * len(HIKE), "hiking", speeds=HIKE)))
        self.assertEqual(rec.drive, 1259)
        self.assertIsNone(fit.read(io.BytesIO(write(START, [120] * 100, "hiking", speeds=[1.3] * 100))).drive)


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(db_path=":memory:", archive_dir=self.tmp.name)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_import_archives_and_skips_duplicates(self):
        data = write(START, [120] * 91)
        self.assertEqual(store.import_fit(self.conn, self.cfg, "a.fit", data).status, "added")
        self.assertEqual(store.import_fit(self.conn, self.cfg, "renamed.fit", data).status, "duplicate")
        self.assertEqual((Path(self.tmp.name) / "2026" / "a.fit").read_bytes(), data)
        [w] = store.workouts(self.conn)
        self.assertEqual(w.hist, {120: 60.0})
        self.assertEqual(w.sport, "run")

    def test_car_ride_is_left_out_until_kept(self):
        bpms = [130] * 1260 + [95] * 300
        store.import_fit(self.conn, self.cfg, "ruck.fit", write(START, bpms, "hiking", speeds=HIKE))
        [w] = store.workouts(self.conn)
        self.assertNotIn(95, w.hist)
        self.assertAlmostEqual(w.minutes, (1259 - fit.SETTLE_SECONDS) / 60, places=1)
        self.assertTrue(store.keep_drive(self.conn, self.cfg, w.id, True))
        self.assertIn(95, store.workouts(self.conn)[0].hist)
        store.keep_drive(self.conn, self.cfg, w.id, False)
        self.assertNotIn(95, store.workouts(self.conn)[0].hist)

    def test_scan_finds_drives_in_old_workouts(self):
        store.import_fit(self.conn, self.cfg, "ruck.fit", write(START, [130] * 1260 + [95] * 300, "hiking", speeds=HIKE))
        store.import_fit(self.conn, self.cfg, "run.fit", write(START + timedelta(days=1), [150] * 600))
        self.assertFalse(store.keep_drive(self.conn, self.cfg, 2, True))  # no car ride in the run
        self.conn.execute("UPDATE workouts SET drive_at = NULL")  # imported before drives were looked for
        store.rebuild_all(self.conn, self.cfg)
        self.assertIn(95, store.workouts(self.conn)[0].hist)
        self.assertEqual(store.scan_drives(self.conn, self.cfg), 1)
        self.assertNotIn(95, store.workouts(self.conn)[0].hist)

    def test_rebuild_keeps_a_drive_marked_by_hand(self):
        # A strap recording: no speed, so no drive can be found in it.
        store.import_fit(self.conn, self.cfg, "strap.fit", write(START, [130] * 1260 + [85] * 300))
        self.assertIn(85, store.workouts(self.conn)[0].hist)
        at = int(START.timestamp()) + 1260
        self.assertIsNone(store.mark_drive(self.conn, self.cfg, at + 10**6))  # nothing recording then
        self.assertEqual(store.mark_drive(self.conn, self.cfg, at)["drive_at"], at)
        self.assertNotIn(85, store.workouts(self.conn)[0].hist)
        self.assertEqual(store.scan_drives(self.conn, self.cfg), 1)
        store.rebuild_all(self.conn, self.cfg)
        self.assertNotIn(85, store.workouts(self.conn)[0].hist)
        self.assertEqual(self.conn.execute("SELECT drive_at FROM workouts").fetchone()[0], at)
        self.assertIsNone(store.mark_drive(self.conn, self.cfg, at, clear=True)["drive_at"])
        self.assertIn(85, store.workouts(self.conn)[0].hist)
        self.assertEqual(store.scan_drives(self.conn, self.cfg), 0)

    def test_clear_leaves_a_drive_found_in_the_file(self):
        store.import_fit(self.conn, self.cfg, "ruck.fit", write(START, [130] * 1260 + [95] * 300, "hiking", speeds=HIKE))
        found = self.conn.execute("SELECT drive_at FROM workouts").fetchone()[0]
        self.assertIsNotNone(found)
        self.assertEqual(store.mark_drive(self.conn, self.cfg, found + 30, clear=True)["drive_at"], found)

    def test_old_database_gets_the_drive_columns(self):
        path = Path(self.tmp.name) / "old.db"
        conn = db.connect(path)
        conn.executescript("ALTER TABLE workouts DROP COLUMN keep_drive; ALTER TABLE workouts DROP COLUMN drive_at;"
                           " ALTER TABLE workouts DROP COLUMN drive_by_hand;")
        conn.close()
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertLessEqual({"drive_at", "keep_drive", "drive_by_hand"}, {r["name"] for r in conn.execute("PRAGMA table_info(workouts)")})

    def test_bad_file_is_reported_not_raised(self):
        result = store.import_fit(self.conn, self.cfg, "bad.fit", b"not a fit file")
        self.assertTrue(result.status.startswith("failed"))
        self.assertEqual(store.workouts(self.conn), [])

    def test_override_wins(self):
        store.import_fit(self.conn, self.cfg, "a.fit", write(START, [120] * 40))
        self.conn.execute("UPDATE workouts SET sport_override = 'strength'")
        self.assertEqual(store.workouts(self.conn)[0].sport, "strength")

    def test_old_hikes_become_hikes(self):
        # Imported as "other" before hike was a type; connecting again types them.
        path = Path(self.tmp.name) / "old.db"
        conn = db.connect(path)
        store.import_fit(conn, self.cfg, "hike.fit", write(START, [110] * 1200, "hiking"))
        conn.execute("UPDATE workouts SET sport = 'other'")
        conn.commit()
        conn.close()
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT sport FROM workouts").fetchone()[0], "hike")

    def test_zip_and_folder(self):
        folder = Path(self.tmp.name) / "in"
        folder.mkdir()
        (folder / "one.fit").write_bytes(write(START, [120] * 40))
        (folder / "notes.txt").write_text("ignored")
        with zipfile.ZipFile(folder / "two.zip", "w") as zf:
            zf.writestr("WahooFitness/two.fit", write(START, [130] * 40))
        self.assertEqual(sorted(n for n, _ in store.fit_files([folder])), ["one.fit", "two.fit"])


class OverlapTest(unittest.TestCase):
    """The TICKR X's own recording wraps the app's recording of the same workout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(db_path=":memory:", archive_dir=self.tmp.name)
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        # Strap: 10 min warm-up at 100, 20 min at 140, 10 min cool-down at 100.
        self.strap = write(START, [100] * 600 + [140] * 1200 + [100] * 600, "generic")
        # App: the 20-minute run in the middle.
        self.app = write(START + timedelta(minutes=10), [140] * 1200)

    def check(self):
        strap, run = sorted(store.workouts(self.conn), key=lambda w: w.sport)
        self.assertEqual((strap.sport, run.sport), ("other", "run"))
        # The run owns its 20 minutes (less the settling period); the strap keeps only warm-up and cool-down.
        self.assertAlmostEqual(run.minutes, 20 - 0.5, delta=0.1)
        self.assertNotIn(140, strap.hist)
        self.assertAlmostEqual(strap.minutes, 20 - 0.5, delta=0.2)
        # Total time counted once.
        self.assertAlmostEqual(strap.minutes + run.minutes, 40 - 1, delta=0.3)

    def test_strap_first(self):
        store.import_fit(self.conn, self.cfg, "strap.fit", self.strap)
        store.import_fit(self.conn, self.cfg, "app.fit", self.app)
        self.check()

    def test_app_first(self):
        store.import_fit(self.conn, self.cfg, "app.fit", self.app)
        store.import_fit(self.conn, self.cfg, "strap.fit", self.strap)
        self.check()

    def test_rebuild_all_gives_the_same(self):
        store.import_fit(self.conn, self.cfg, "strap.fit", self.strap)
        store.import_fit(self.conn, self.cfg, "app.fit", self.app)
        self.assertEqual(store.rebuild_all(self.conn, self.cfg), 2)
        self.check()


if __name__ == "__main__":
    unittest.main()
