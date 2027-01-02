# HeartWatch build plan

HeartWatch replaces the paid Wahoo plots with two views, Fitness & Training Capacity and
Training Trends, computed from heart rate alone and served from a Raspberry Pi on the home network.

## How it fits together

```
Wahoo app ──.FIT──▶ Dropbox ──(Pi polls daily, or Update button)──▶ importer ──▶ SQLite ──▶ dashboard :8081
Wahoo export + Google Takeout ──(one-time backfill)─────────▲
RingConn ─▶ Health Connect ─▶ HC Webhook app ─▶ POST /api/healthconnect (daily resting HR, sleep)
RingConn app export (zip, by hand) ─▶ Imports page upload ─▶ HRV chart
```

Layout:

- Python, with its own `heartwatch` system user on the Pi.
- Config in `/etc/heartwatch/config.toml`: Dropbox token, resting and max heart rate, averaging windows.
- Data in `/var/lib/heartwatch/`: the database and the raw file archive.
- systemd units installed by `deploy/install.sh`; `deploy/push.sh` ships the code from a workstation.
- Dashboard on port 8081.

## What gets stored

Raw data plus a little derived data, never finished chart values.

- **Raw file archive**: every .FIT file (and the Takeout extracts), copied to the NAS nightly. This is the
  real database.
- **One row per workout**: start, end, type (run / strength / hike / other), source, source file, and a
  type override set from the Imports page, which can also be labor.
- **Heart-rate histogram per workout**: seconds spent at each bpm. Load for any resting or max heart
  rate is recomputed from it in milliseconds, without re-reading files.
- **One row per night of HRV**, once the ring part exists.

Daily load, long-term load, short-term load, fitness score, training capacity and fitness state are
computed when a page loads. Two years of days is trivial work, so there is no cache to go stale.

## The math (`load.py`)

| Step | Definition | Default |
|---|---|---|
| Heart-rate reserve | (HR − resting) / (max − resting) | from the data (`profile.py`), else config |
| Zones | 50/60/70/80/90/100% of reserve; with a threshold test, zones 2–5 at 85/90/95/100% of LTHR | zone 2 = 60–70% of reserve |
| Load | Banister TRIMP per second, split into aerobic (zone 2 and below), threshold (zones 3–4), anaerobic (zone 5) | ~60 per hour in zone 2 |
| Long-term load | EWMA per dimension; labor adds only its aerobic part | 60 / 35 / 18 days |
| Short-term load | EWMA of aerobic + 1.4 × threshold + 2 × anaerobic, labor included in full | 7 days |
| Fitness score | total long-term load, EWMA run forward and backward and averaged (no lag) | 21 days |
| Training capacity | long-term − short-term, smoothed forward and backward the same way | 4 days |
| Readiness | a status, not a number: one warning each for 7-day resting heart rate, 7-day HRV and today's check-in, against your normal (phase 7) | ±0.5 SD of the last 30 well nights |
| Fitness state | rules from the mockup (Overtraining risk below −20, etc.) | |

The numbers in the right-hand column come from config, except readiness, which is fixed in `load.py`.

## Data sources

- **Wahoo export**: the .FIT files of past workouts.
- **Google Takeout** of Google Fit, for history before the export:
  - `Fit/All Data/raw_com.google.heart_rate.bpm_com.wahoofitness.fitness_*.json`: Wahoo heart rate at
    1-second resolution.
  - `Fit/Activities/*.tcx`: sessions (mostly phone-detected walks) with type and times but **no
    heart rate**. Useful only to label the type of a heart-rate session.
  - Ring heart rate may be in there too, but no HRV: Google Fit has no HRV data type.

## Phases

**0. Setup checks**
- Wahoo export and Google Takeout downloaded.
- Wahoo app: Settings > Authorized apps > Dropbox, auto-share on.
- Strength sessions saved as a strength workout type.
- Wahoo's zones set to the heart-rate-reserve numbers so the live display matches HeartWatch.
- A read-only Dropbox app (steps in README) for HeartWatch (full-Dropbox scope: Wahoo writes to its own app folder).

**1. Core, run on Windows first (done)**
Repo skeleton, FIT reading, histogram, `load.py`, tests against real files.
`py -m heartwatch import some.fit` and `py -m heartwatch summary` show today's numbers.
Goal: decide whether the math looks right on real runs and dumbbell sessions before building more.
Found: the TICKR X keeps its own recording that wraps each app recording, so overlapping recordings are
de-duplicated per second; strap-settling glitches are filtered; max HR is best taken from the data.

**2. Imports (done)**
- Wahoo export / single .FIT import.
- Takeout backfill: split the 1-second Wahoo heart-rate stream into sessions (a gap over 10 minutes
  starts a new one), and label each from the Google Fit activity that overlaps it.
- De-duplication: Wahoo files and Takeout can cover the same workouts. A .FIT file wins over a Takeout
  session that overlaps it in time.
- Dropbox poller using Dropbox's change cursor, so each poll fetches only new files. Runs every hour,
  and on demand from the dashboard's Update button (phase 3) or `heartwatch poll`.
- `heartwatch gaps` lists weeks with no workouts.

**3. Dashboard (done)**
Fitness and Training Trends pages ported from the mockups (plain HTML, SVG and JavaScript, like
NetWatch). An Imports page: list of imported workouts, type fix, settings, and the tuning panel.
An Update button that runs a Dropbox poll and redraws the charts.

**4. Deploy (done)**
Install script, dashboard service, hourly import timer, nightly NAS copy of the archive and a
database snapshot (rsync over ssh, never deleting). Deployed with `deploy/push.sh` from a workstation.
Archive paths are stored relative to `archive_dir`, so the archive and database
can move between machines as they are.

**5. Ring data (done)**
Nightly resting heart rate, sleep and vitals come from Health Connect, sent by the HC Webhook app on the
phone to `/api/healthconnect` (shared key in a header). RingConn has shared HRV there since its
December 2026 firmware; before that it only came from manual exports. The normal range leaves out the
current week, so a bad week can't lower it. The ring used to move training capacity; phase 7 replaced
that with a readiness status.

**6. Events and the weekly plan (events list and weekly plan done; matching past events next)**
No race-style peaking: every week has one long, hard weekend day, and a trip (canyon, hike,
snowboard, snowshoe) simply takes its place. About 7 hours a week; Sunday is rest.

- **Events table**: `day`, optional `end_day` for trips of more than one day, `title`,
  `kind` (canyon / hike / snowboard / snowshoe / labor / other), `size` (easy under 3 h / long 3–6 h /
  big over 6 h or several days), optional `climb_m`, `pack_lb`, `notes`, and a `recap`
  (kept up / ok / struggled, plus a note) filled in afterwards. A past date means it happened;
  deleting means cancelled.
- **API**: `GET /api/events`, `POST /api/events` to create, `POST /api/events/<id>` to update or
  delete (`{"deleted": true}`). JSON only, like the other POST routes.
- **Plan tab** (phone-first): this week, Monday to Sunday; upcoming events with a countdown;
  an add form (date, name, kind, size, with "more" for the rest); past events with matched workouts
  and the recap. The Fitness tab gets a one-line "Next: … in N days".
- **Weekly template** (in settings, so sessions and minutes can be changed): Mon strength 40 min (dumbbells),
  Tue uphill ruck/stairs 60, Wed easy run + strength 60, Thu hill repeats or tempo 45,
  Fri easy 30 or off, Sat long day 2.5–4 h, Sun rest.
- **Rules**, written in code so each day can say why:
  - An event takes the long-day slot. If it isn't on Saturday, Saturday becomes easy or rest.
  - Before an event: two easy days for big (no hard Thursday), one for long, none for easy. A
    strength-only day becomes light strength (upper body and core, or rest), not a run.
  - After a big event: the next day is recovery, and the following 3 days are recovery too while
    a night's resting heart rate is more than 1 SD above normal, sick nights left out of it (a future day 2
    is planned easy). After a long one, the next day is easy.
  - Today follows the readiness status (phase 7): Sick makes it recovery, Low makes a hard day easy, Take it
    easier leaves it with a note. An event stays, with a note. Days gone by keep the session they were
    given, so a day you were told to rest isn't marked missed.
  - Snowboard weeks keep Tuesday's uphill session. The Saturday before a spring canyon or hike can
    run a little longer.

Build order: events table, API and the tab without the weekly plan; then the weekly plan from the
template and rules; then matching past events to that day's workouts and Health Connect sessions,
plus the recap. Scoring hikes done without the strap (ring session times + GPX elevation, with an
effort model calibrated by occasional strap hikes) comes after, so an event's actual load can sit
next to its plan.

**7. Readiness from simple rules, with a one-tap check-in (built, except the later switch to asleep-only HRV)**
Readiness becomes its own status instead of points added to training capacity, which goes back to pure
training load. The rule is the one the HRV-guided training trials used: this week against your own normal,
±0.5 SD. No published formula for a combined readiness score has been validated, so there is no score.

*Status*

| Warnings | Status |
|---|---|
| none | Ready |
| one | Take it easier |
| two or three | Low |
| "Sick" tapped today, or an outbreak on the Zombie page | Sick |

- Three things can each give one warning: the 7-day resting heart rate more than 0.5 SD above normal, the
  7-day HRV more than 0.5 SD below normal, and "Worse" in today's check-in.
- Normal is the last 30 well nights before this week, at least 21 of them; the week needs 4. Sick nights
  count in the week but never in normal (as now). Nights you tapped "Sick" are left out of normal too.
- High HRV, low resting heart rate and "Better" earn nothing. They are shown, and don't cancel a warning.
- Whatever has too few nights sits out, and the tile says so. With nothing to go on: "Not enough nights".

*Check-in*

- One question: "How does your body feel, compared with normal?" **Worse / Normal / Better**. Comparing
  with normal means the answers need no baseline of their own.
- In the app only, no notification. The question covers the readiness tile on Today until you answer or skip,
  so the numbers can't sway the answer.
- After "Worse" only, one optional tap: **Tired / Sore / Sick**.
- No reminders, streaks or missed-day marks. After 7 skips in a row the cover stops; a small link on the tile
  stays, and answering there brings it back. Days you don't open the app aren't skips.
- An answer can be changed the same day. Only today can be answered: a page left open overnight asks again.
- `checkins` table: `day` (primary key), `feel` (worse / normal / better, empty for skipped), `reason`
  (tired / sore / sick or empty), `answered`.
- `POST /api/checkin` `{"day", "feel", "reason"}`, JSON only like the other POST routes. Today's answer and
  whether to ask travel in `/api/series`.

*Data fixes*

- **HRV scale**: the old normal (RingConn exports) is an all-day average and the new nightly figure is
  asleep only, which reads lower. Never compare the two: `store.hrv_readings` is whole days only, and the
  nights are charted apart, as dots. The Zombie index compared the two as well, so it now reads the whole
  days too. See step 1 for how the phone's whole days were matched to the exports'.
- **Resting heart rate sent more than once**: keep the last version received for the night's main sleep,
  instead of averaging the versions and any naps.
- **Thin nights**: a night's HRV needs at least 12 readings asleep (about 2 hours). A day's needs at
  least 60, from before 03:00 to after 21:00.
- **Sick nights in resting heart rate** (`profile.resting`): use the last 30 well nights. After an illness this
  moves the zones and all past load a little.

*Build order.* Each step has its tests written first and can ship on its own. All five are done, but for the switch
to asleep-only at the end of step 1.

1. **Match HRV to the old normal** (done 2027-01-01).
   - Found: the two are not the same. Over the four full days shared (Dec 22 to 25) Health Connect's all-day
     average ran 9 to 20% above the export's (plain average, factor 1.12, spread 4.6%). A log average came
     closest (factor 0.97, spread 3.4%). The phone sent 93 to 122 readings a day and the export's daily highs
     show the ring had others; HeartWatch stored every one it was sent.
   - Four days is too few: the factor could be out by about 5% (log) or 7% (plain), and a warning is only 7%
     below normal. Ten full days should bring the log average to about 2.5%.
   - Ten days (Dec 22 to 31) gave the log average factor 0.96, 95% error 2.7%, so it passed; the plain average
     was still at 3.6%. Ten days in a row are much alike, so check the factor again with an export that covers
     a few later weeks.
   - So: log average, with a factor from at least 10 full shared days, used only if its 95% error is under
     3.5%. Days an export covers use the export's own figure; the factor fills in the days since. It is worked
     out from the data each time (`store.hrv_scale`), so a later export sharpens it, or takes HRV back out.
   - Only full days count, so a day's HRV comes in once the day is over and last night's Zombie number is
     without it at first.
   - One HRV for the whole app: whichever is used, the Fitness chart's line, readiness and the Zombie index
     all read it from `store.hrv_readings`, and all switch on the same day. Each keeps its own question (a
     7-day average for readiness, last night for Zombie), but never its own HRV.
   - Without a factor, HRV sits out of readiness, and the Zombie index has it only for days an export covers.
   - Not built yet: switching to asleep-only once there are 21 well asleep nights before the current week, week
     and normal together. That is late January 2027 at the earliest.
2. **Data fixes** (`healthconnect.py`, `profile.py`, `store.py`). Tests: a night sent as 80, 76 then 64
   gives 64; a nap doesn't change the night; a 2-reading night is dropped; sick nights don't move resting
   heart rate; the week and normal are never on different HRV scales.
3. **Status** (`load.py`, `web.py`, Today tile, Fitness text). Remove `readiness_adjust_max` (a config that
   still has it loads fine) and the ring part of training capacity, past days included. Tests: each row of the table; exactly 0.5 SD is not a
   warning; one measure missing; none; an outbreak wins over everything.
4. **Check-in on the Today page** (`checkin.py`, `db.py`, `web.py`, `index.html`). Tests: save, change, skip;
   bad values and any day but today refused; "Worse" is one warning today and none tomorrow; "Sick" gives Sick with
   no ring data; the cover stops after 7 skips and comes back.
5. **Bring the docs up to date**: "The math" table and phase 5 above, and the README.

*After six weeks*: do "Worse" days follow heavier training, or come with a higher heart rate at the same
pace? If neither, take the check-in out. The one-tap version hasn't been tested in a study; the evidence is
for longer questionnaires (Saw 2016, 56 studies).

## Decisions

- **FIT reading**: `fitdecode` in a venv rather than a home-made parser (compressed timestamps and
  developer fields make a maintained library the safer trade).
- **Labor** (digging, roofing) is a type of its own, set by hand. Its load is scored like any workout's
  and all of it is fatigue, but only the aerobic part builds fitness. Two other ways were turned down: a
  label with no effect on the averages, since three 6-hour days would lift the fitness score by more
  than half; and scaling the load down, since any factor would be a guess and would hide the fatigue.
- **Dropbox access**: the Dropbox API, rather than NAS-side Dropbox sync, to avoid depending on the NAS.
- **Fitness state driver**: open. Start with long-term load as in the mockup, compare with the fitness
  score on real data after phase 1.
- **Dashboard password**: open. It is health data on an unauthenticated LAN page that guests could open.

## Risks

- **Silent import failures**: an expired token or a Wahoo change would make the charts drift into
  Detraining. Guards: show "last workout imported" on the page, and ping a weekly healthchecks.io check
  from the importer when a poll finds a new workout, with a 7-day period, so you're alerted if
  nothing arrives for about 8 days.
- **History gaps**: weeks with no heart rate read as Detraining; that's honest, but the first months
  after a long gap are not comparable with continuous training. `heartwatch gaps` lists them.
- **Strength scoring**: strength sessions spend much of their time below zone 2, so they score well
  under a run's load per hour. That is the heart rate, not a bug.
