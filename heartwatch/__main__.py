from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config as config_mod
from . import alerts, backup, body, climb, db, dropbox, healthconnect, load, pacetest, profile, pvt, settings, store, takeout, thresholdtest, web, zombie
from .store import MIN_ACTIVE_MINUTES, is_workout

log = logging.getLogger("heartwatch")


def cmd_import(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    counts: dict[str, int] = {}
    for name, data in store.fit_files([Path(p) for p in args.paths]):
        result = store.import_file(conn, cfg, name, data)
        key = result.status.split(":")[0]
        counts[key] = counts.get(key, 0) + 1
        if result.recording:
            r = result.recording
            print(f"added      {r.start.astimezone():%Y-%m-%d %H:%M}  {r.sport:<8} {name}")
        elif key == "failed":
            print(f"FAILED     {name}: {result.status[len('failed: '):]}")
    for path in (Path(p) for p in args.paths):
        if path.suffix.lower() == ".zip" and (n := body.import_runkeeper(conn, cfg, path)):
            print(f"added      {n} weight readings from {path.name}")
    print(", ".join(f"{n} {k}" for k, n in counts.items()) or "no .fit or .gpx files found")


def fmt_change(change: float) -> str:
    return f"{'up' if change >= 0 else 'down'} {abs(round(change * 100))}% from 4 weeks ago"


def cmd_summary(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    ws = store.workouts(conn)
    if not ws:
        print("No workouts imported yet.")
        return
    today = date.today()
    ready = load.readiness(healthconnect.resting_hr(conn), cfg, ws[0].start.date(), today,
                           store.hrv_readings(conn), zombie.sick_days(conn, today))
    days = load.series(store.daily_loads(ws, cfg), cfg, ws[0].start.date(), today, ready.by_day())
    d, h, v, adj = days[-1], ready.rhr[-1], ready.hrv[-1], ready.adjust[-1]
    lt = d.long_term
    print(f"Today, {today:%a %b %d %Y}: {d.state}")
    print(f"  Fitness score      {d.fitness:5.0f}   ({fmt_change(d.change)}, week average)")
    parts = [f"resting HR {h.adjust:+.0f}: 7-day {h.week:.0f} bpm, normal {h.base - h.sd:.0f}-{h.base + h.sd:.0f}"] if h.counts else []
    parts += [f"HRV {v.adjust:+.0f}: 7-day {v.week:.0f} ms, normal {v.base - v.sd:.0f}-{v.base + v.sd:.0f}"] if v.counts else []
    if parts:
        note = f"ring {adj:+.0f} = " + (" and ".join(parts) + (", averaged" if len(parts) > 1 else ""))
    elif max(h.baseline_days, v.baseline_days) < load.MIN_BASELINE:
        note = f"no ring adjustment until {load.MIN_BASELINE} days of ring data; {max(h.baseline_days, v.baseline_days)} so far"
    else:
        note = f"no ring adjustment: under {load.MIN_WEEK} nights of ring data this week"
    print(f"  Training capacity  {d.capacity:+5.0f}   ({note})")
    print(f"  Long-term load     {d.ltl:5.0f}   = aerobic {lt.aerobic:.0f} + threshold {lt.threshold:.0f}"
          f" + anaerobic {lt.anaerobic:.0f}")
    print(f"  Short-term load    {d.short_term:5.0f}")

    bounds = load.zone_bounds(cfg)
    print("\nZones: " + "  ".join(f"z{i} {lo}-{hi}" for i, (lo, hi) in enumerate(bounds, 1)))
    found = {k: v["auto"] and v["bpm"] is not None and v["used"] == v["bpm"] for k, v in args.derived.items() if k != "lthr"}
    print(f"  resting {cfg.resting_hr}{' (ring, 30 days)' if found['resting_hr'] else ''},"
          f" max {cfg.max_hr}{' (held 5 s, last 12 months)' if found['max_hr'] else ''}, "
          + (f"zones 2-5 from LTHR {cfg.lthr}" if cfg.lthr else "zones from heart-rate reserve"))
    z2_lo, z2_hi = bounds[1]

    print(f"\nLast {args.weeks} weeks        workouts   min   aerobic  threshold  anaerobic  zone-2 min   state at week end")
    by_day = {x.day: x for x in days}
    monday = today - timedelta(days=today.weekday())
    for k in range(args.weeks - 1, -1, -1):
        wk = monday - timedelta(weeks=k)
        in_week = [w for w in ws if wk <= w.start.date() < wk + timedelta(days=7)]
        sessions = sum(is_workout(w, cfg) for w in in_week)
        total = load.Load()
        for w in in_week:
            total += load.workout_load(w.hist, cfg)
        z2 = sum(s for w in in_week for b, s in w.hist.items() if z2_lo <= b < z2_hi) / 60
        end = by_day.get(min(wk + timedelta(days=6), today))
        print(f"  week of {wk:%b %d}  {sessions:8d} {sum(w.active_minutes(cfg) for w in in_week):5.0f}"
              f" {total.aerobic:9.0f} {total.threshold:10.0f} {total.anaerobic:10.0f} {z2:11.0f}   {end.state if end else ''}")

    top = max(ws, key=lambda w: w.peak_hr)
    if top.peak_hr > cfg.max_hr and not cfg.auto_max_hr:
        print(f"\nHighest heart rate recorded: {top.peak_hr} on {top.start:%Y-%m-%d}, above max_hr = {cfg.max_hr}."
              f" Consider raising max_hr to {top.peak_hr}; that moves every zone up a little.")


def cmd_takeout(cfg: config_mod.Config, args) -> None:
    zips = [Path(p) for p in args.zips]
    conn = db.connect(cfg.db_path)
    print(f"{body.import_takeout(conn, cfg, zips)} new weight readings")
    samples = takeout.heart_rate(zips)
    if not samples:
        print("No Wahoo heart rate found in these zips.")
        return
    sessions = takeout.sessions(samples, takeout.activities(zips))
    print(f"{len(samples)} heart-rate readings, {len(sessions)} sessions")
    counts: dict[str, int] = {}
    for session in sessions:
        result = store.import_takeout(conn, cfg, session)
        key = result.status.split(":")[0]
        counts[key] = counts.get(key, 0) + 1
        if key == "added" and args.verbose:
            print(f"added      {result.name}  ({session.sport})")
    print(", ".join(f"{n} {k}" for k, n in counts.items()))


def cmd_ringconn(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    for path in args.paths:
        p = Path(path)
        try:
            days = store.import_ringconn(conn, cfg, p.name, p.read_bytes())
        except ValueError as e:
            print(f"FAILED     {p.name}: {e}")
            continue
        print(f"{len(days):3d} days   {days[0].day} to {days[-1].day}  {p.name}")


def dropbox_client(cfg: config_mod.Config) -> dropbox.Client:
    if not cfg.dropbox_app_key:
        raise SystemExit("Set dropbox_app_key in the config first (see README).")
    try:
        token = Path(cfg.dropbox_token_file).read_text().strip()
    except FileNotFoundError:
        raise SystemExit(f"No Dropbox token at {cfg.dropbox_token_file}: run `heartwatch dropbox-login` first.")
    return dropbox.Client(cfg.dropbox_app_key, token)


def cmd_dropbox_login(cfg: config_mod.Config, args) -> None:
    if not cfg.dropbox_app_key:
        raise SystemExit("Set dropbox_app_key in the config first (see README).")
    url, verifier = dropbox.login_url(cfg.dropbox_app_key)
    print("1. Open this link, sign in to Dropbox and allow HeartWatch:\n\n   " + url)
    code = input("\n2. Paste the code Dropbox shows you: ")
    token = dropbox.Client(cfg.dropbox_app_key).finish_login(code, verifier)
    dropbox.save_token(cfg.dropbox_token_file, token)
    print(f"Saved. The token is in {cfg.dropbox_token_file}, readable only by its owner.")


def cmd_dropbox_ls(cfg: config_mod.Config, args) -> None:
    """List a Dropbox folder, to find where the Wahoo app puts its files."""
    page = dropbox_client(cfg).rpc("files/list_folder", {"path": args.path})
    for e in page["entries"]:
        print(("folder  " if e[".tag"] == "folder" else "        ") + e["path_display"])
    if page["has_more"]:
        print("  ... and more")


def cmd_poll(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    # Rides on the hourly poll; first, so a Dropbox outage can't stop it.
    try:
        if alerts.check_phone_uploads(conn, cfg):
            log.info("alerted: no Health Connect upload for %d+ hours", cfg.healthconnect_alert_hours)
    except Exception as e:
        log.warning("phone upload alert failed: %s", e)
    result = dropbox.poll(conn, cfg, dropbox_client(cfg))
    for name in result.added:
        print(f"added      {name}")
    for line in result.failed:
        print(f"FAILED     {line}")
    log.info("dropbox poll: %d .fit files seen, %d new, %d failed", result.seen, len(result.added), len(result.failed))


def cmd_gaps(cfg: config_mod.Config, args) -> None:
    """Stretches of at least --weeks weeks with no workout, so you can see what the backfill missed."""
    days = sorted({w.start.date() for w in store.workouts(db.connect(cfg.db_path)) if is_workout(w, cfg)})
    if not days:
        print("No workouts imported yet.")
        return
    found = False
    for a, b in zip(days + [date.today()], days[1:] + [date.today()]):
        if (b - a).days >= 7 * args.weeks:
            found = True
            print(f"{a + timedelta(days=1):%Y-%m-%d} to {b - timedelta(days=1):%Y-%m-%d}  ({(b - a).days // 7} weeks)")
    print(f"First workout {days[0]}, {len(days)} days with a workout." + ("" if found else " No gaps."))


def cmd_mark_drive(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    at = datetime.fromisoformat(args.time).astimezone()  # no time zone given = this machine's
    row = store.mark_drive(conn, cfg, int(at.timestamp()), args.clear)
    if row is None:
        raise SystemExit(f"no .FIT workout was recording at {at:%Y-%m-%d %H:%M}")
    local = lambda t: datetime.fromtimestamp(t).astimezone()
    what = f"drive from {local(row['drive_at']):%H:%M:%S} left out" if row["drive_at"] else "no drive"
    print(f"workout {row['id']} ({local(row['start']):%Y-%m-%d %H:%M}): {what}")


def cmd_backup(cfg: config_mod.Config, args) -> None:
    backup.run(cfg)


def cmd_web(cfg: config_mod.Config, args) -> None:
    web.serve(cfg, args.host, args.port)


def cmd_rebuild(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    print(f"found {store.scan_drives(conn, cfg)} workouts that ended with a car ride")
    print(f"rebuilt {store.rebuild_all(conn, cfg)} workouts")
    print(f"reloaded {healthconnect.reload(conn, cfg)} Health Connect payloads")
    print(f"found {body.reload(conn, cfg)} new weight readings")
    print(f"found {pacetest.scan(conn, cfg)} pace tests")
    print(f"found {thresholdtest.scan(conn, cfg)} laps that could be threshold tests")
    print(f"found {climb.scan(conn, cfg)} climbs")
    print(f"rescored {pvt.rescore(conn)} alertness tests")


def cmd_workouts(cfg: config_mod.Config, args) -> None:
    conn = db.connect(cfg.db_path)
    ws = [w for w in store.workouts(conn) if args.all or is_workout(w, cfg)][-args.last:]
    print("date              type      min  avg  max  load  aerobic thresh anaer  time in zones 1-5 (min)")
    for w in ws:
        l = load.workout_load(w.hist, cfg)
        zones = [0.0] * 6
        for b, s in w.hist.items():
            zones[load.zone(b, cfg)] += s / 60
        print(f"{w.start:%Y-%m-%d %H:%M}  {w.sport:<8} {w.minutes:4.0f} {w.avg_hr:4.0f} {w.peak_hr:4d} {l.total:5.0f}"
              f" {l.aerobic:8.0f} {l.threshold:6.0f} {l.anaerobic:5.0f}  " + " ".join(f"{z:4.0f}" for z in zones[1:]))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="heartwatch", description="Training load and fitness from heart rate")
    parser.add_argument("--config", help="path to config.toml (defaults built in)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import", help="import .fit and .gpx files, folders of them, or zips")
    p.add_argument("paths", nargs="+")
    p = sub.add_parser("summary", help="today's numbers and recent weeks")
    p.add_argument("--weeks", type=int, default=8)
    p = sub.add_parser("workouts", help="list recent workouts with their load")
    p.add_argument("--last", type=int, default=20)
    p.add_argument("--all", action="store_true", help=f"include strap leftovers under {MIN_ACTIVE_MINUTES} active minutes")
    p = sub.add_parser("takeout", help="backfill Wahoo heart rate from Google Takeout zips")
    p.add_argument("zips", nargs="+")
    p = sub.add_parser("ringconn", help="import RingConn data exports (zip or Vital Signs CSV)")
    p.add_argument("paths", nargs="+")
    sub.add_parser("dropbox-login", help="connect HeartWatch to your Dropbox (once)")
    p = sub.add_parser("dropbox-ls", help="list a Dropbox folder")
    p.add_argument("path", nargs="?", default="")
    sub.add_parser("poll", help="import new workouts from Dropbox")
    p = sub.add_parser("gaps", help="list stretches with no workouts")
    p.add_argument("--weeks", type=int, default=2)
    sub.add_parser("rebuild", help="recompute workouts, pace tests and phone data from the archived files, and rescore alertness tests")
    p = sub.add_parser("mark-drive", help="mark where a car ride began in a workout with no GPS (rebuild keeps it)")
    p.add_argument("time", help="local date and time, e.g. 2026-11-26T10:17")
    p.add_argument("--clear", action="store_true", help="take a hand-marked drive off that workout")
    sub.add_parser("backup", help="copy the archive and a database snapshot to backup_target")
    p = sub.add_parser("web", help="serve the dashboard")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8081)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = config_mod.load(args.config)
    if args.cmd in ("summary", "workouts", "gaps"):
        # Settings saved from the dashboard win over config.toml; then heart rates from the data.
        conn = db.connect(cfg.db_path)
        cfg, args.derived = profile.apply(settings.effective(cfg, conn), conn)
        conn.close()
    commands = {"import": cmd_import, "summary": cmd_summary, "workouts": cmd_workouts, "takeout": cmd_takeout, "ringconn": cmd_ringconn,
                "dropbox-login": cmd_dropbox_login, "dropbox-ls": cmd_dropbox_ls, "poll": cmd_poll,
                "gaps": cmd_gaps, "rebuild": cmd_rebuild, "mark-drive": cmd_mark_drive, "backup": cmd_backup, "web": cmd_web}
    commands[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
