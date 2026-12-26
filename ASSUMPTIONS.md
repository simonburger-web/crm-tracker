# Assumptions — leg day rework (2026-11-19)

## How the app stores things (from the audit)
- The programme lives in code (`gym/programme.py`), not the database: `LIFTS` (name, equipment, kind),
  `DAYS` (ordered slots with sets, rep range, rest text + seconds, A1/A2 group, per-side).
- Weight and history are keyed by **track** = a lift at one rep range. The first range a lift appears at
  (walking Day 1→4) keeps the plain slug; extra ranges get `slug_low_high` (e.g. `back_squat_8_8`).
  `LiftState`, `LiftLog` and `WeightEdit` all store that track key as `slug`.
- So "preserve history" means: keep every existing track key unchanged. Verified: all 21 old keys are
  unchanged; only `seated_leg_curl`, `seated_calf_raise` and `bulgarian_split_squat` were added.
  No migration or data change was needed, and nothing is deleted.

## Which day is which
- "Current Leg Day 1" (trap-bar, squat 3×8, leg press, A1/A2 ext/calf) is the app's **Day 4**.
  "Current Leg Day 2" (squat 4×5–6, RDL, leg press, calf, leg curl) is **Day 2**.
- The slugs `day2` / `day4` and their place in the Day 1→2→3→4 rotation are kept, so past workouts, "last
  done" dates and "up next" carry on. Titles changed to "Lower — Quads" (Day 4) and
  "Lower — Strength & Hinge" (Day 2).

## Rep ranges — the "upper limit 10" instruction overrides the listed ranges
Your closing note ("upper limit of any given exercise is 10, most 6–8, some 8–10") conflicts with the
ranges in the spec (10–12, 10–15, 12–15, 12–20). I applied the cap to the **leg days only**, since the
upper-body days must not change. Compounds and hamstring curls went to 6–8, calves/leg extension/BSS to 8–10.
Squat 3×8, squat 4×5–6, trap-bar 3×5 and RDL 3×8 were already under 10 and stay as written.

| Exercise | Spec | Used |
|---|---|---|
| Seated leg curl | 3 × 10–12 | 3 × 6–8 |
| Leg press | 3 × 10–15 | 3 × 6–8 |
| Standing calf raise | 4 × 10–15 | 4 × 8–10 |
| Bulgarian split squat | 3 × 8–12/leg | 3 × 8–10/leg (its old range — see below) |
| Leg extension (both days) | 3 × 12–15 / 10–12 | 3 × 8–10 |
| Standing leg curl | 3 × 10–12 | 3 × 6–8 |
| Seated calf raise | 4 × 12–20 | 4 × 8–10 |

- Changing a lift's only rep range keeps its track key, so the old weight becomes the starting weight at
  the new range. A weight from 10–15 reps is light for 6–8, so expect a few quick "↑" sessions; the
  double progression handles that by itself. Adjust on Edit weights if you'd rather jump straight there.
- Leg extension is now 8–10 on both days, so both days share one weight (same rule as lat pulldown).
- The leg extension note says "5–8 half reps" — that's extra partials after the set, not the logged reps.

## New exercises
- Seated leg curl and seated calf raise: weight stack (2.5 kg jumps), isolation. No saved weight, so the
  "First time" prompt shows.
- Bulgarian split squat already existed under slug `bulgarian_split_squat` (dumbbells, 8–10/leg) before
  it was dropped from Day 4, and its state/logs were never deleted. I reused that slug so any old history
  comes back. If a weight was saved for it, it won't show "First time" — that's intended.
- Leg press: plate-loaded; removed from Day 2 only, history kept (it's the same `leg_press` track).

## Alternating hinge (new — the app had no rotation feature)
- A new `Alternating` entry in a day holds the options (trap-bar 3×5 first, then RDL 3×8). Each option is a
  normal slot with its own track, so each keeps its own weight, history and "Next time set 1" logic.
- Whose turn: the option after whichever hinge was logged in the most recent completed **Day 2** that
  logged one; trap-bar if Day 2 never logged either. Old Day 2 sessions logged RDL, so the first new
  Day 2 should be trap-bar. Trap-bar sessions from the old Day 4 don't count.
- A Day 2 where the hinge wasn't logged doesn't flip the turn (you didn't do it, so it comes up again).
- Undoing a Day 2 also undoes the turn, because the turn comes from the logs.
- Once a running session has sets for one option, that option stays on screen for the session.
- "Weekly" is taken as "every Day 2 session", since Day 2 comes round once per rotation.
- Rest for both hinge options is 2.5 min, as specified (trap-bar used to be 3 min on Day 4).

## Other
- No supersets on either leg day; A1/A2 support stays in the code for the upper days.
- Rest times as specified: squat 2.5 min (Day 4) / 3 min (Day 2), hinge 2.5 min, leg press 2 min, curls /
  extension / BSS 60 s, calves 45 s.
- The plate-per-side calculator still shows for barbell lifts (squat, RDL), not trap-bar (unchanged rule).
- Small fix: a card's "History" link now opens that card's track (e.g. Day 4 squat → the 3×8 history)
  instead of always the lift's first track.
- Tests ran in a throwaway virtualenv without `psycopg2-binary` (it didn't build on Python 3.14 here); the
  tests use SQLite, so it isn't needed for them.
- Nothing is committed; the changes are left in the working tree for you to review.

---

# Assumptions — Altitude 2-week plan into the calendar (2026-11-30)

## Audit
- Repo was clean on `main` at `2291be9`, already live on Railway. This task doesn't change app code;
  only this file is committed.
- Calendar setup: one iCloud account with Calendars on, so Apple Calendar is the target (iCloud).
- First search found no `Altitude_Plan_1-14_Dec.ics` anywhere. On a second search (after you asked) it was in
  `~/Documents` (added 14:43), with 89 events, Tue 1 – Mon 14 Dec (weekdays only), 08:00–18:00 Johannesburg.

## Why it wasn't added to Calendar automatically
- AppleScript to Calendar is blocked for this terminal: `Not authorised to send Apple events (-1743)`.
- EventKit calendar access was requested and macOS answered "denied" straight away (no prompt shown).
- I did not change any privacy settings. Instead I built the final file and opened it in Apple Calendar,
  which shows its import dialog. Choosing **New Calendar** there creates "Altitude Plan" in iCloud.
  A new calendar starts empty, so there are no duplicates; existing calendars and events aren't touched.
- Because Calendar couldn't be read, the in-calendar count and the 1 Dec spot-check were done on the file,
  not in Calendar.

## "Only doing the calls for LMEs and Bluerun"
- Dropped 19 call blocks: Haven Care (3), Burman (2), Lugnut (3), PestOps (3), and
  "Distributor calls (stock & buying offer)" (8). The distributor calls sell a separate stock-review offer,
  not LME or Bluerun, so they count as other calls.
- Kept every LME and Bluerun block (LME calls, LME callbacks / demo slot, Bluerun – pools).
- "LME retries + distributor calls" became "📞 LME retries" (08:00–09:45); its description now keeps only the
  LME retry instruction.
- "Hot-lead follow-ups (all industries)" became "(LME + Bluerun)", with "Only LME and Bluerun leads." added
  above the original description.
- Non-call work stays, including "Build distributor list (part 1)" and "Distributor list (part 2) + one-pager".
  They aren't calls; delete them in Calendar if you've dropped the distributor idea entirely.
- Freed slots (e.g. 09:45–11:00 and the PestOps 16:15 slot) are left empty.

## Gym
- 1.5 h, **11:00–12:30**, "🏋️ Gym", every plan day (10 days). That's the middle of the day and lines up with the
  freed 11:00–12:00 distributor-call slot.
- Lunch moves from 12:00–13:00 to 12:30–13:00 so nothing after 13:00 moves.
- 1 Dec: "DaltronX follow-up" moves 11:00 → 09:45–10:15 and "Book SpiderWebb pitch" moves 11:30 → 10:15–10:45
  (into the freed Haven Care slot). 2 Dec: "Bluerun waitlist page live" moves 11:00 → 09:45–10:45.
- Result: 70 plan events + 10 gym = **80 events**, no overlaps, all within 08:00–18:00. The "should be 89" check
  no longer applies.

## Calendar colour
- White: the file carries `X-APPLE-CALENDAR-COLOR:#FFFFFF`. If Calendar ignores it on import, set it by
  right-clicking "Altitude Plan" → Get Info → Color → Custom → white.

## Files
- Source left untouched: `~/Documents/Altitude_Plan_1-14_Dec.ics`.
- Final file: `~/Documents/Altitude_Plan_1-14_Dec_LME-Bluerun.ics` (also importable into Google Calendar).

## Follow-up: the plan in this app's planner (same day)
- "The text file I just downloaded" = `~/Documents/Altitude_Plan_1-14_Dec.txt`: the same 89 events and call
  lists as the .ics, as plain text. I imported from the .ics version with the LME/Bluerun filter and gym
  already applied (`~/Documents/Altitude_Plan_1-14_Dec_LME-Bluerun.ics`, 80 events), because it's the
  structured copy and parses exactly; the text file was used to confirm the count (89).
- Shell access to the live Railway container was blocked, and the database only accepts connections from inside
  Railway. So the import is a feature: **Planner → Calendar → Import** (`/planner/import/`) takes an .ics
  upload and creates tasks in the live database through the app.
- The GitHub repo is **public**, so the call lists (names, phone numbers) are never committed. They only go
  into the database via the upload. Tests use a made-up sample.
- The app has **no login** anywhere (CRM included), so anyone with the URL can see the planner, call lists
  included. Not changed here; flagged to you.
- Tasks got a new `notes` field (migration `0004_task_notes`), editable on the Day page. The calendar shows
  notes inside blocks of 45 min or more (scrollable) and the full notes of the current/next block in a
  "Now" card; click any block to show its notes there.
- Import rules: one task per timed event; duration = end − start; title + start time already on that day =
  skipped (safe to re-import); all-day events skipped; type from the leading emoji (📞🔁🤝🎙 calls,
  🍽🏋👨 personal, 🛠📋📝🎯📊⚖🗓 deep work, rest admin/word guess). Everything is "Should do"; pick your
  must-dos yourself.
- "Leave out my routines on these days" is ticked by default: the plan has its own lunch and gym, so your
  planner routines would double up. It turns routines off for just the imported days (same as the existing
  per-day switch).
- Shell access to production was blocked, so I did the upload myself through the live Import page (the same
  form you'd use). The first two attempts hit gunicorn's 60 s limit and were killed mid-transaction, so nothing
  was saved. The import now batches per day (~90 queries instead of ~500), and the third attempt finished in 14 s.
- Server errors now print to Railway's logs (`LOGGING` in settings); before, DEBUG=False hid them completely.
- Verified on the live site: "Imported 80 events across 10 days"; every day 1–14 Dec has its plan plus a gym
  block; 1 Dec 08:00 is "📞 LME calls (Loadmark)" with the full call list in its notes.

---

# Assumptions — 1 Dec haircut, Loadmark callbacks, and app fixes (2026-11-30)

## Tomorrow's haircut (08:00–09:15, Tue 1 Dec)
- Added "✂️ Haircut" 08:00–09:15. LME calls moved to 09:15–10:45 (15 min shorter; the 13:30 slot covers
  anyone not reached). DaltronX follow-up → 10:45–11:00 and Book SpiderWebb pitch → 14:45–15:00 (both are one
  message). Gym and everything else unchanged; no overlaps.

## "Not calling anyone back for Loadmark"
- Removed the 1 Dec follow-up line and the "Callbacks (in progress)" list (all leads already called).
  Added the goal to the 1 Dec LME block: 15 conversations with LMEs not called before.
- Kept retrying **no-answers**: they were never spoken to, so they still count as uncalled LMEs. The ten 13:30
  blocks are now "🔁 LME no-answer retries / demo slot"; the 08:00 "📞 LME retries" blocks (9–14 Dec) stay.
  Delete those if you meant no second attempts at all.
- Hot-lead follow-ups (11 and 14 Dec) are now Bluerun only.
- Contact names stay out of this file because the repo is public.

## "Fix the DB issues"
- The real problem: the app ran in Railway's US West (`sfo`) while Postgres and its volume are in EU West, so
  every query crossed the Atlantic (~150 ms each). That's what made the import time out. Moved the app to EU
  West, next to the database (also closer to South Africa). The database itself wasn't touched.
- Checked every main page for queries that grow with the data (N+1): none found.

## "Fix all the issues you can find"
- `railway.toml` deleted: Railway stops reading it on 1 Dec, and the same start command and pre-deploy migrate
  are already in the service settings. The `railway.ts` route wasn't used: it needs an npm package I wasn't
  allowed to install, and it isn't required. Restart policy falls back to Railway's default (on failure).
- HTTPS: production redirects http → https and sends HSTS for 30 days (this host only). The subdomain/preload
  HSTS warnings are silenced on purpose (the domain is Railway's).
- **No logins** left as is: `crm/reps.py` shows logins were replaced on purpose with a rep picker.
- `Procfile` kept (harmless; Railway ignores it).

---

# Assumptions — planner login, January re-plan, Lifemaxxer room (2026-12-26)

## Login
- The planner (only) asks for a username and password; the CRM and gym are unchanged.
- Username and password live in Railway variables `PLANNER_USERNAME` and `PLANNER_PASSWORD_HASH`. Only a
  PBKDF2 hash of the password is stored; the plain password is in no file and not in this public repo.
  To change it, set a new hash with `make_password(...)`.
- A separate check, not a Django user, so the CRM's rep picker doesn't get a third "rep".
- Sign-in lasts 60 days per browser. After 10 failed tries, sign-in pauses for 15 minutes (shared counter).
- The sign-in code was built by a parallel session working on the Lifemaxxer link; I set the variables,
  verified the hash, and released it.

## January re-plan (nothing from 1–14 Dec was done)
- The undone 1–14 Dec plan moved day for day to Mon 11 – Fri 22 Jan 2027 (10 working days); the December
  copies were deleted. Sun 10 Jan (the day you said you'd start) is a short restart: reset the call sheet,
  read the two weeks, rest free.
- Dropped: the 1 Dec haircut. "Ask dad for 3 intros" and "Book SpiderWebb pitch" had already been removed from
  1 Dec in the planner, so they weren't brought back.
- New-year wording: DaltronX follow-up (no "December slowdown"), Bluerun pitch ("ready by February"),
  hot-lead follow-ups (demo in the next two weeks), "Plan rest of December" → "Plan February (Gate 1 mid-Feb)".
- Distributor-list blocks became the growth plan's January work: the 50-company DaltronX lookalike list and
  new-year messages to warm contacts (distributor calls were already dropped).
- Decision day (Loadmark keep/kill, pick the focus SaaS) is Thu 21 Jan.

## Room for Lifemaxxer
- Lifemaxxer tasks land on today's plan as untimed items ("Also today"), so they need free time, not slots.
- Every working day keeps 75–225 min free inside 08:00–18:00 (usually 09:45–11:00; 19–22 Jan also
  13:30–15:00). The afternoon retry blocks on 19–22 Jan were dropped because those mornings are LME retries.
