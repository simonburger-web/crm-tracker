from datetime import date, datetime, time, timedelta
from unittest import mock

from django.contrib.staticfiles import finders
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import digest, lifemaxxer
from .models import Category, DayPlan, DigestLog, LaterItem, Priority, Routine, Task
from .parsing import parse_line
from .scheduling import auto_schedule, capacity
from .spoken import NotUnderstood, parse_spoken
from .urls import urlpatterns
from .views import PLANNER_TZ


class ParseTests(TestCase):
    def test_full_syntax(self):
        p = parse_line("!Send Acme proposal 90m #deep #frog")
        self.assertEqual(p["title"], "Send Acme proposal")
        self.assertEqual(p["priority"], Priority.MUST)
        self.assertEqual(p["duration_minutes"], 90)
        self.assertEqual(p["category"], Category.DEEP)
        self.assertTrue(p["is_frog"])

    def test_time_and_hours(self):
        p = parse_line("Call Sarah @2pm 1.5h")
        self.assertEqual(p["start_time"], time(14, 0))
        self.assertEqual(p["duration_minutes"], 90)
        self.assertEqual(p["category"], Category.MEETING)
        self.assertEqual(parse_line("Standup @9:30")["start_time"], time(9, 30))
        self.assertEqual(parse_line("Gym @3")["start_time"], time(15, 0))

    def test_could_and_defaults(self):
        p = parse_line("?tidy notes")
        self.assertEqual(p["priority"], Priority.COULD)
        self.assertEqual(p["duration_minutes"], 30)   # no length given = 30 minutes
        self.assertIsNone(parse_line("   "))
        self.assertIsNone(parse_line("!"))

    def test_unknown_hashtag_kept(self):
        self.assertEqual(parse_line("Fix bug #42")["title"], "Fix bug #42")


class ScheduleTests(TestCase):
    def setUp(self):
        self.plan = DayPlan.objects.create(date=date(2026, 1, 5),
                                           day_start=time(9), day_end=time(12))

    def t(self, title, **kw):
        return Task.objects.create(plan=self.plan, title=title, **kw)

    def test_frog_first_and_fixed_blocks_respected(self):
        self.t("meeting", start_time=time(9, 30), duration_minutes=30, category=Category.MEETING)
        small = self.t("email", priority=Priority.COULD, duration_minutes=30)
        frog = self.t("frog", priority=Priority.SHOULD, duration_minutes=60, is_frog=True, category=Category.DEEP)
        placed, overflow = auto_schedule(list(self.plan.tasks.all()), self.plan.day_start, self.plan.day_end)
        by = {t.title: t.start_time for t in placed}
        self.assertEqual(by["frog"], time(10, 0))   # first 60-min slot after the 9:30 meeting
        self.assertEqual(by["email"], time(9, 0))   # fills the gap before the meeting
        self.assertEqual(overflow, [])

    def test_break_after_long_stretch_and_overflow(self):
        self.t("a", duration_minutes=90, priority=Priority.MUST)
        self.t("b", duration_minutes=60)
        self.t("c", duration_minutes=60)
        placed, overflow = auto_schedule(list(self.plan.tasks.all()), self.plan.day_start, self.plan.day_end)
        by = {t.title: t.start_time for t in placed}
        self.assertEqual(by["a"], time(9, 0))
        self.assertEqual(by["b"], time(10, 40))      # 10-minute break after 90 minutes
        self.assertEqual([t.title for t in overflow], ["c"])

    def test_earliest_rounds_to_quarter(self):
        self.t("a", duration_minutes=30)
        placed, _ = auto_schedule(list(self.plan.tasks.all()), self.plan.day_start, self.plan.day_end, earliest=9 * 60 + 52)
        self.assertEqual(placed[0].start_time, time(10, 0))

    def test_checkpoints_and_anytime_are_not_scheduled_or_blocking(self):
        wake = self.t("Out of bed", start_time=time(9, 0))           # checkpoint, no length
        self.t("Call 30 people", priority=Priority.MUST)             # anytime
        self.t("a", duration_minutes=30)
        placed, overflow = auto_schedule(list(self.plan.tasks.all()), self.plan.day_start, self.plan.day_end)
        self.assertEqual([(t.title, t.start_time) for t in placed], [("a", time(9, 0))])
        self.assertEqual(overflow, [])
        cap = capacity(self.plan, list(self.plan.tasks.all()))
        self.assertEqual((cap["load"], cap["untimed"]), (30, 2))
        self.assertTrue(wake.is_checkpoint)

    def test_capacity(self):
        self.t("a", duration_minutes=200)
        cap = capacity(self.plan, list(self.plan.tasks.all()))
        self.assertTrue(cap["over"])
        self.assertEqual(cap["over_by"], 20)


class ViewTests(TestCase):
    def setUp(self):
        # Two days out so it's never "today" on the planner's Johannesburg clock (auto-schedule
        # would then start from the current time).
        self.day = timezone.localdate() + timedelta(days=2)
        self.url = reverse("planner:day", args=[self.day])

    def test_full_flow(self):
        Routine.objects.create(title="Lunch", start_time=time(12), duration_minutes=45, weekdays="0123456")
        r = self.client.get(self.url)
        self.assertContains(r, "Brain dump")
        self.assertContains(r, "Lunch")
        self.assertContains(r, "Tomorrow")

        self.client.post(reverse("planner:add_tasks", args=[self.day]),
                         {"lines": "!Write proposal 2h #frog\nCall Bob @3pm\n?Inbox 30m\n\n"})
        plan = DayPlan.objects.get(date=self.day)
        self.assertEqual(plan.tasks.count(), 4)
        self.assertEqual(plan.tasks.get(is_frog=True).title, "Write proposal")

        self.client.post(reverse("planner:schedule", args=[self.day]), {"action": "auto"})
        self.assertFalse(plan.tasks.filter(start_time=None).exists())
        self.assertEqual(plan.tasks.get(title="Write proposal").start_time, time(8))

        r = self.client.get(self.url)
        self.assertContains(r, "8:00 AM")

        inbox = plan.tasks.get(title="Inbox")
        self.client.post(reverse("planner:task_action", args=[inbox.pk, "toggle"]))
        inbox.refresh_from_db()
        self.assertTrue(inbox.done)

        bob = plan.tasks.get(title="Call Bob")
        self.client.post(reverse("planner:task_action", args=[bob.pk, "defer"]))
        bob.refresh_from_db()
        self.assertEqual(bob.plan.date, self.day + timedelta(days=1))
        self.assertEqual(bob.carried_count, 1)
        # Next day got the routine too.
        self.assertTrue(bob.plan.tasks.filter(title="Lunch").exists())

        self.client.post(reverse("planner:task_action", args=[bob.pk, "edit"]),
                         {"title": "Call Bob re renewal", "priority": 1, "category": "meeting",
                          "duration_minutes": 20, "start_time": "16:00"})
        bob.refresh_from_db()
        self.assertEqual((bob.title, bob.start_time), ("Call Bob re renewal", time(16)))

        self.client.post(reverse("planner:update_plan", args=[self.day]), {"intention": "Proposal sent"})
        self.client.post(reverse("planner:review", args=[self.day]), {"wins": "Shipped", "improve": "", "rating": 4})
        plan.refresh_from_db()
        self.assertEqual((plan.intention, plan.rating, plan.day_start), ("Proposal sent", 4, time(8)))

    def test_carry_over_moves_unfinished_only(self):
        prev = DayPlan.objects.create(date=self.day - timedelta(days=1))
        Task.objects.create(plan=prev, title="left", done=False)
        Task.objects.create(plan=prev, title="finished", done=True)
        r = self.client.get(self.url)
        self.assertContains(r, "1 unfinished")
        self.client.post(reverse("planner:carry_over", args=[self.day]), {"from": prev.pk})
        self.assertEqual(list(DayPlan.objects.get(date=self.day).tasks.values_list("title", flat=True)), ["left"])

    def test_bad_hours_rejected(self):
        self.client.post(reverse("planner:update_plan", args=[self.day]), {"day_start": "18:00", "day_end": "09:00"})
        self.assertEqual(DayPlan.objects.get(date=self.day).day_start, time(8))

    def test_untimed_routine_and_task_render(self):
        Routine.objects.create(title="Out of bed", start_time=time(7), weekdays="0123456")
        Routine.objects.create(title="Drink water", weekdays="0123456")
        self.client.post(reverse("planner:add_tasks", args=[self.day]), {"lines": "Call 30 people"})
        r = self.client.get(self.url)
        self.assertContains(r, 'class="marker')
        self.assertContains(r, "Anytime today")
        self.assertContains(r, "Call 30 people")
        self.assertContains(r, "Drink water")
        r = self.client.post(reverse("planner:routines"), {
            "title": "Make bed", "start_time": "", "duration_minutes": "", "category": "personal",
            "days": ["0"], "active": "on"})
        self.assertEqual(r.status_code, 302)

    def test_routines_page(self):
        r = self.client.post(reverse("planner:routines"), {
            "title": "Gym", "start_time": "07:00", "duration_minutes": 60, "category": "personal",
            "days": ["0", "2", "4"], "active": "on"})
        self.assertEqual(r.status_code, 302)
        g = Routine.objects.get(title="Gym")
        self.assertEqual(g.weekdays, "024")
        self.assertContains(self.client.get(reverse("planner:routines")), "Mon, Wed, Fri")


class RoutineToggleTests(TestCase):
    def setUp(self):
        self.day = timezone.localdate() + timedelta(days=2)
        self.url = reverse("planner:day", args=[self.day])
        Routine.objects.create(title="Gym", start_time=time(7), duration_minutes=60, weekdays="0123456")

    def test_toggle_off_only_affects_that_day(self):
        self.client.get(self.url)
        plan = DayPlan.objects.get(date=self.day)
        self.assertTrue(plan.tasks.filter(routine__isnull=False).exists())
        self.assertContains(self.client.get(self.url), "Switch off for this day")

        self.client.post(reverse("planner:toggle_routines", args=[self.day]))
        plan.refresh_from_db()
        self.assertTrue(plan.routines_off)
        self.assertFalse(plan.tasks.filter(routine__isnull=False).exists())

        # The same weekday next week is untouched.
        next_week = self.day + timedelta(days=7)
        self.client.get(reverse("planner:day", args=[next_week]))
        next_plan = DayPlan.objects.get(date=next_week)
        self.assertFalse(next_plan.routines_off)
        self.assertTrue(next_plan.tasks.filter(title="Gym").exists())

        # "Add routines" can't sneak them back while they're switched off.
        self.client.post(reverse("planner:apply_routines", args=[self.day]))
        self.assertFalse(plan.tasks.filter(routine__isnull=False).exists())

    def test_toggle_back_on_restores_routines(self):
        self.client.get(self.url)
        self.client.post(reverse("planner:toggle_routines", args=[self.day]))
        self.client.post(reverse("planner:toggle_routines", args=[self.day]))
        plan = DayPlan.objects.get(date=self.day)
        self.assertFalse(plan.routines_off)
        self.assertEqual(plan.tasks.filter(title="Gym").count(), 1)

    def test_custom_tasks_survive_toggle_off(self):
        self.client.post(reverse("planner:add_tasks", args=[self.day]), {"lines": "Call Bob"})
        self.client.post(reverse("planner:toggle_routines", args=[self.day]))
        plan = DayPlan.objects.get(date=self.day)
        self.assertFalse(plan.tasks.filter(routine__isnull=False).exists())
        self.assertTrue(plan.tasks.filter(title="Call Bob", routine=None).exists())

    def test_no_switch_when_no_routine_runs_that_day(self):
        Routine.objects.all().delete()
        other_days = "".join(str(i) for i in range(7) if i != self.day.weekday())
        Routine.objects.create(title="Gym", weekdays=other_days)
        self.assertNotContains(self.client.get(self.url), "Switch off for this day")

    def test_double_tap_does_not_flip_back(self):
        self.client.get(self.url)
        url = reverse("planner:toggle_routines", args=[self.day])
        self.client.post(url, {"state": "off"})
        self.client.post(url, {"state": "off"})
        plan = DayPlan.objects.get(date=self.day)
        self.assertTrue(plan.routines_off)
        self.assertFalse(plan.tasks.filter(routine__isnull=False).exists())

    def test_done_routine_blocks_are_kept(self):
        self.client.get(self.url)
        plan = DayPlan.objects.get(date=self.day)
        plan.tasks.filter(title="Gym").update(done=True)
        self.client.post(reverse("planner:toggle_routines", args=[self.day]), {"state": "off"})
        self.assertTrue(plan.tasks.filter(title="Gym", done=True).exists())
        self.client.post(reverse("planner:toggle_routines", args=[self.day]), {"state": "on"})
        self.assertEqual(plan.tasks.filter(title="Gym").count(), 1)


from .views import PLANNER_TZ  # noqa: E402


class HomeScreenTests(TestCase):
    def test_manifest_starts_on_today(self):
        r = self.client.get(reverse("planner:manifest"))
        self.assertEqual(r.json()["start_url"], reverse("planner:today"))
        for icon in r.json()["icons"]:
            self.assertIsNotNone(finders.find(icon["src"].split("static/")[1]))
        with timezone.override(PLANNER_TZ):
            today = timezone.localdate()
        self.assertRedirects(self.client.get(r.json()["start_url"]),
                             reverse("planner:day", args=[today]), fetch_redirect_response=False)


class ReorderTests(TestCase):
    def setUp(self):
        self.plan = DayPlan.objects.create(date=date(2026, 11, 12))

    def add(self, title, start, dur):
        return Task.objects.create(plan=self.plan, title=title, start_time=start, duration_minutes=dur)

    def times(self):
        return {t.title: t.start_time for t in self.plan.tasks.all()}

    def post(self, moved, *tasks):
        url = reverse("planner:reorder", args=[self.plan.date])
        return self.client.post(url, data={"moved": moved.pk, "order": [t.pk for t in tasks]},
                                content_type="application/json")

    def test_drop_between_two_tasks_retimes_and_ripples(self):
        a = self.add("a", time(8, 0), 30)
        b = self.add("b", time(8, 30), 30)
        c = self.add("c", time(9, 0), 30)
        d = self.add("d", time(9, 40), 10)
        e = self.add("e", time(11, 0), 30)
        # Drag c up between a and b: c takes 8:30, b is pushed to 9:00, d and e don't clash so stay.
        r = self.post(c, a, c, b, d, e)
        self.assertEqual(r.status_code, 200)
        t = self.times()
        self.assertEqual((t["a"], t["c"], t["b"]), (time(8, 0), time(8, 30), time(9, 0)))
        self.assertEqual((t["d"], t["e"]), (time(9, 40), time(11, 0)))

    def test_drop_at_top_and_cascade(self):
        a = self.add("a", time(8, 0), 30)
        b = self.add("b", time(8, 30), 30)
        c = self.add("c", time(9, 0), 60)
        d = self.add("d", time(10, 0), 30)
        self.post(c, c, a, b, d)
        t = self.times()
        self.assertEqual((t["c"], t["a"], t["b"], t["d"]), (time(8, 0), time(9, 0), time(9, 30), time(10, 0)))

    def test_drag_down_leaves_earlier_tasks_alone(self):
        cp = self.add("cp", time(7, 0), None)
        a = self.add("a", time(8, 0), 30)
        b = self.add("b", time(8, 30), 30)
        self.post(cp, a, cp, b)
        t = self.times()
        self.assertEqual((t["a"], t["cp"], t["b"]), (time(8, 0), time(8, 30), time(8, 30)))
        # The timeline still shows the checkpoint before b.
        r = self.client.get(reverse("planner:day", args=[self.plan.date]))
        rows = [row["task"].title for row in r.context["timeline"] if not row["gap"]]
        self.assertEqual(rows, ["a", "cp", "b"])

    def test_rejects_mismatched_ids(self):
        a = self.add("a", time(8, 0), 30)
        self.add("b", time(8, 30), 30)
        self.assertEqual(self.post(a, a).status_code, 409)


class LaterTests(TestCase):
    def setUp(self):
        self.url = reverse("planner:later")
        self.day = date(2026, 1, 5)

    def test_add_lines_and_list(self):
        self.client.post(self.url, {"lines": "Renew licence\n\n- Book dentist\n"})
        self.assertEqual(list(LaterItem.objects.values_list("title", flat=True)), ["Renew licence", "Book dentist"])
        r = self.client.get(self.url)
        self.assertContains(r, "Renew licence")
        self.assertContains(r, "Book dentist")

    def test_toggle_edit_delete(self):
        it = LaterItem.objects.create(title="Tax docs")
        self.client.post(reverse("planner:later_action", args=[it.pk, "toggle"]))
        it.refresh_from_db()
        self.assertTrue(it.done)
        self.assertIsNotNone(it.done_at)
        self.client.post(reverse("planner:later_action", args=[it.pk, "edit"]), {"title": "Tax docs 2026", "note": "Ask accountant"})
        it.refresh_from_db()
        self.assertEqual((it.title, it.note), ("Tax docs 2026", "Ask accountant"))
        self.client.post(reverse("planner:later_action", args=[it.pk, "delete"]))
        self.assertFalse(LaterItem.objects.exists())

    def test_plan_onto_day_uses_shortcuts(self):
        it = LaterItem.objects.create(title="!Book dentist 15m")
        r = self.client.post(reverse("planner:later_action", args=[it.pk, "plan"]),
                             {"day": self.day.isoformat(), "next": reverse("planner:day", args=[self.day])})
        self.assertRedirects(r, reverse("planner:day", args=[self.day]), fetch_redirect_response=False)
        task = Task.objects.get(plan__date=self.day, title="Book dentist")
        self.assertEqual((task.priority, task.duration_minutes), (Priority.MUST, 15))
        self.assertFalse(LaterItem.objects.exists())

    def test_unsafe_next_ignored(self):
        it = LaterItem.objects.create(title="x")
        r = self.client.post(reverse("planner:later_action", args=[it.pk, "toggle"]), {"next": "https://evil.example/"})
        self.assertTrue(r["Location"].startswith(self.url))

    def test_park_task_and_show_on_day(self):
        plan = DayPlan.objects.create(date=self.day)
        t = Task.objects.create(plan=plan, title="Clean garage")
        self.client.post(reverse("planner:task_action", args=[t.pk, "later"]))
        self.assertFalse(Task.objects.filter(pk=t.pk).exists())
        self.assertTrue(LaterItem.objects.filter(title="Clean garage").exists())
        r = self.client.get(reverse("planner:day", args=[self.day]))
        self.assertContains(r, "On your radar")
        self.assertContains(r, "Clean garage")


class CalendarTests(TestCase):
    def setUp(self):
        self.day = timezone.localdate() + timedelta(days=2)
        self.plan = DayPlan.objects.create(date=self.day, day_start=time(8), day_end=time(18))
        self.url = reverse("planner:calendar", args=[self.day])

    def t(self, title, **kw):
        return Task.objects.create(plan=self.plan, title=title, **kw)

    def test_layout_positions_and_lanes(self):
        from .scheduling import calendar_layout
        a = self.t("A", start_time=time(9), duration_minutes=60)
        b = self.t("B", start_time=time(9, 30), duration_minutes=60)
        c = self.t("C", start_time=time(13), duration_minutes=60)
        self.t("Gym", start_time=time(6), duration_minutes=60)
        self.t("Up", start_time=time(7))
        self.t("Lunch check", start_time=time(12))
        cal = calendar_layout(self.plan, list(self.plan.tasks.all()))
        by = {x["task"].title: x for x in cal["blocks"]}
        self.assertEqual(set(by), {"A", "B", "C"})
        self.assertEqual(by["A"]["top"], 10.0)          # 9am is 60 of 600 minutes in
        self.assertEqual(by["A"]["height"], 10.0)
        self.assertEqual((by["A"]["lanes"], by["B"]["lanes"]), (2, 2))
        self.assertNotEqual(by["A"]["lane"], by["B"]["lane"])
        self.assertEqual(by["C"]["lanes"], 1)
        self.assertEqual([o["task"].title for o in cal["outside"]], ["Gym", "Up"])
        self.assertEqual([m["task"].title for m in cal["markers"]], ["Lunch check"])

    def test_page_shows_day_anytime_and_later(self):
        self.t("Proposal", start_time=time(9), duration_minutes=90)
        self.t("Read contract")
        self.t("Write notes", duration_minutes=30)
        LaterItem.objects.create(title="Renew licence")
        r = self.client.get(self.url)
        for text in ("Proposal", "Read contract", "Write notes", "Renew licence"):
            self.assertContains(r, text)
        self.assertEqual(self.client.get(reverse("planner:calendar_today")).status_code, 200)

    def test_actions_return_to_calendar(self):
        task = self.t("Proposal", start_time=time(9), duration_minutes=90)
        r = self.client.post(reverse("planner:task_action", args=[task.pk, "toggle"]), {"next": self.url})
        self.assertRedirects(r, self.url)
        task.refresh_from_db()
        self.assertTrue(task.done)
        r = self.client.post(reverse("planner:add_tasks", args=[self.day]), {"lines": "Call Sam 15m", "next": self.url})
        self.assertRedirects(r, self.url)
        self.assertTrue(self.plan.tasks.filter(title="Call Sam").exists())
        r = self.client.post(reverse("planner:task_action", args=[task.pk, "toggle"]), {"next": "https://evil.example/"})
        self.assertRedirects(r, reverse("planner:day", args=[self.day]) + "#task-%d" % task.pk, fetch_redirect_response=False)


SAMPLE_ICS = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nX-WR-TIMEZONE:Africa/Johannesburg\r\n"
    "BEGIN:VEVENT\r\nUID:a\r\nDTSTART;TZID=Africa/Johannesburg:20261201T080000\r\n"
    "DTEND;TZID=Africa/Johannesburg:20261201T094500\r\nSUMMARY:📞 Calls (Test)\r\n"
    "DESCRIPTION:Call in order:\\n#1 Acme – 010 000 0000\\; ask for Sam\\, MD\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:b\r\nDTSTART:20261201T090000Z\r\nDTEND:20261201T103000Z\r\n"
    "SUMMARY:🏋️ Gym\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:c\r\nDTSTART;VALUE=DATE:20261202\r\nSUMMARY:All day thing\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
).encode()


class IcsTests(TestCase):
    def test_parse_folding_escapes_and_timezones(self):
        from zoneinfo import ZoneInfo
        from .ics import parse_ics
        tz = ZoneInfo("Africa/Johannesburg")
        # Fold a line in the middle of the multi-byte en dash, as real exporters do.
        data = SAMPLE_ICS.replace("Acme –".encode(), "Acme \xe2\x80".encode("latin-1") + b"\r\n \x93")
        evs = parse_ics(data, tz)
        self.assertEqual([e["title"] for e in evs], ["📞 Calls (Test)", "🏋️ Gym"])  # all-day skipped
        self.assertEqual(evs[0]["notes"], "Call in order:\n#1 Acme – 010 000 0000; ask for Sam, MD")
        self.assertEqual(evs[0]["start"].astimezone(tz).hour, 8)
        self.assertEqual(evs[1]["start"].astimezone(tz).hour, 11)  # 09:00Z is 11:00 in Johannesburg

    def test_import_view_creates_tasks_once(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        Routine.objects.create(title="Lunch", start_time=time(12), duration_minutes=60, weekdays="0123456")
        url = reverse("planner:import_plan")
        self.assertEqual(self.client.get(url).status_code, 200)
        r = self.client.post(url, {"file": SimpleUploadedFile("p.ics", SAMPLE_ICS), "skip_routines": "on"})
        self.assertRedirects(r, reverse("planner:calendar", args=[date(2026, 12, 1)]))
        plan = DayPlan.objects.get(date=date(2026, 12, 1))
        self.assertTrue(plan.routines_off)
        self.assertFalse(plan.tasks.filter(routine__isnull=False).exists())
        calls = plan.tasks.get(title="📞 Calls (Test)")
        self.assertEqual((calls.start_time, calls.duration_minutes, calls.category), (time(8), 105, Category.MEETING))
        self.assertIn("ask for Sam, MD", calls.notes)
        gym = plan.tasks.get(title="🏋️ Gym")
        self.assertEqual((gym.start_time, gym.duration_minutes, gym.category), (time(11), 90, Category.PERSONAL))
        # Same file again: nothing new.
        self.client.post(url, {"file": SimpleUploadedFile("p.ics", SAMPLE_ICS), "skip_routines": "on"})
        self.assertEqual(plan.tasks.count(), 2)
        # Notes show on the calendar page.
        self.assertContains(self.client.get(reverse("planner:calendar", args=[plan.date])), "ask for Sam, MD")

    def test_notes_editable(self):
        plan = DayPlan.objects.create(date=date(2026, 1, 5))
        t = Task.objects.create(plan=plan, title="Calls", duration_minutes=30)
        self.client.post(reverse("planner:task_action", args=[t.pk, "edit"]), {
            "title": "Calls", "priority": 2, "category": "meeting", "duration_minutes": 30,
            "start_time": "", "notes": "line 1\nline 2"})
        t.refresh_from_db()
        self.assertEqual(t.notes, "line 1\nline 2")


class FakeLifemaxxer:
    """Stands in for the other server: answers calls and remembers what it was told."""

    def __init__(self):
        self.items, self.calls, self.down = {}, [], False

    def add(self, ref, title, **extra):
        self.items[ref] = {"ref": ref, "title": title, "done": False, "detail": "3 of 4 this week", "aspect": "Body",
                           "branch": "", "overdue": False, "due_today": False, "needs_value": False, **extra}

    def __call__(self, path, body=None):
        self.calls.append((path, body))
        if self.down:
            raise lifemaxxer.LifemaxxerError("Lifemaxxer can't be reached right now.")
        if path == "done":
            self.items[body["ref"]]["done"] = body["done"]
        today = timezone.now().astimezone(PLANNER_TZ).date().isoformat()
        return {"date": today, "items": [dict(i) for i in self.items.values()], "message": "Gym: 4 of 4 (+30 XP)"}


@override_settings(LIFEMAXXER_URL="https://life.test", LIFEMAXXER_KEY="k")
class LifemaxxerTests(TestCase):
    def setUp(self):
        self.life = FakeLifemaxxer()
        patcher = mock.patch.object(lifemaxxer, "_call", self.life)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.today = timezone.now().astimezone(PLANNER_TZ).date()
        self.calendar = reverse("planner:calendar_today")

    def act(self, task, action, **data):
        return self.client.post(reverse("planner:task_action", args=[task.pk, action]),
                                {"next": self.calendar, **data}, follow=True)

    def test_appears_once_on_both_pages_and_only_today(self):
        self.life.add("habit:1:x:1", "Gym")
        self.assertContains(self.client.get(self.calendar), "Gym")
        self.assertContains(self.client.get(reverse("planner:day", args=[self.today])), "Lifemaxxer")
        self.client.get(reverse("planner:day", args=[self.today + timedelta(days=1)]))
        self.assertEqual(Task.objects.filter(title="Gym").count(), 1)

    def test_tick_goes_out_and_double_tap_does_not_flip_back(self):
        self.life.add("habit:1:x:1", "Gym")
        self.assertContains(self.client.get(self.calendar), 'name="state" value="done"')
        task = Task.objects.get()
        self.assertContains(self.act(task, "toggle", state="done"), "+30 XP")
        self.act(task, "toggle", state="done")
        task.refresh_from_db()
        self.assertTrue(task.done)
        self.act(task, "toggle", state="open")
        self.assertFalse(self.life.items["habit:1:x:1"]["done"])

    def test_done_over_there_shows_ticked_and_gone_disappears(self):
        self.life.add("oneoff:1", "A"), self.life.add("oneoff:2", "B")
        self.client.get(self.calendar)
        self.life.items["oneoff:1"]["done"] = True
        del self.life.items["oneoff:2"]
        self.client.get(self.calendar)
        self.assertTrue(Task.objects.get().done)

    def test_failed_tick_is_not_shown_as_done(self):
        self.life.add("oneoff:1", "A")
        self.client.get(self.calendar)
        self.life.down = True
        self.assertContains(self.act(Task.objects.get(), "toggle", state="done"), "Not saved.")
        self.assertFalse(Task.objects.get().done)
        self.assertContains(self.client.get(self.calendar), "may be out of date")

    def test_own_edits_survive_and_not_today_sticks(self):
        self.life.add("oneoff:1", "A")
        self.client.get(self.calendar)
        Task.objects.update(start_time=time(9), duration_minutes=30)
        self.client.get(self.calendar)
        self.assertEqual(Task.objects.get().start_time, time(9))
        self.act(Task.objects.get(), "defer")
        self.client.get(self.calendar)
        self.assertFalse(Task.objects.exists())
        self.assertFalse(any(path == "done" for path, _ in self.life.calls))

    def test_unfinished_ones_are_not_carried_over(self):
        old = DayPlan.objects.create(date=self.today - timedelta(days=1))
        Task.objects.create(plan=old, title="Old", lifemaxxer_ref="oneoff:1")
        self.assertNotContains(self.client.get(reverse("planner:day", args=[self.today])), "unfinished from")

    def test_measured_target_asks_for_a_number(self):
        self.life.add("measure:1", "Weight", needs_value=True)
        self.assertContains(self.client.get(self.calendar), "data-ask")
        self.act(Task.objects.get(), "toggle", state="done", value="82,5")
        self.assertIn(("done", {"ref": "measure:1", "done": True, "value": "82,5"}), self.life.calls)


@override_settings(PLANNER_LOGIN=True, PLANNER_USERNAME="sam", PLANNER_PASSWORD_HASH=make_password("right"))
class SignInTests(TestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse("planner:sign_in")
        self.today = timezone.now().astimezone(PLANNER_TZ).date()

    def sign_in(self, username="sam", password="right", **extra):
        return self.client.post(self.url, {"username": username, "password": password, **extra})

    def test_sign_in(self):
        self.assertContains(self.sign_in(password="wrong"), "do not match")
        self.assertContains(self.sign_in(username="other"), "do not match")
        r = self.sign_in(username="Sam ", next="https://evil.test/")
        self.assertEqual(r.url, reverse("planner:today"))
        self.assertEqual(self.client.get(reverse("planner:calendar_today")).status_code, 200)

    def test_too_many_attempts(self):
        for _ in range(8):
            self.sign_in(password="wrong")
        self.assertContains(self.sign_in(), "Too many attempts")

    @override_settings(PLANNER_PASSWORD_HASH="")
    def test_stays_locked_without_a_password_set(self):
        self.assertContains(self.sign_in(password=""), "do not match")

    def test_the_whole_planner_is_locked(self):
        task = Task.objects.create(plan=DayPlan.objects.create(date=self.today), title="Mine")
        args = {"day": self.today, "pk": task.pk, "action": "delete"}
        for p in urlpatterns:
            if p.name in ("sign_in", "manifest", "voice"):  # voice has its own key
                continue
            url = reverse(f"planner:{p.name}", kwargs={k: args[k] for k in p.pattern.converters})
            for method in (self.client.get, self.client.post):
                self.assertIn(self.url, getattr(method(url), "url", ""), p.name)
        self.assertTrue(Task.objects.exists())


@override_settings(BREVO_API_KEY="key", PLANNER_DIGEST_TO="me@example.com")
class DigestTests(TestCase):
    def setUp(self):
        self.monday = date(2027, 1, 11)
        self.plan = DayPlan.objects.create(date=self.monday)

    def add(self, title, plan=None, **kwargs):
        return Task.objects.create(plan=plan or self.plan, title=title, **kwargs)

    def at(self, hour, minute=0):
        return datetime.combine(self.monday, time(hour, minute), tzinfo=PLANNER_TZ)

    def test_lists_work_but_not_routines_gym_or_lifemaxxer(self):
        self.add("Call owners", start_time=time(8), duration_minutes=90, notes="Acme & Co – 011 000 0000")
        self.add("Haircut", category=Category.PERSONAL)
        self.add("Gym", category=Category.PERSONAL, start_time=time(11), duration_minutes=90)
        self.add("Shower", routine=Routine.objects.create(title="Shower"))
        self.add("Row", lifemaxxer_ref="x1")
        self.add("Finished thing", done=True)
        subject, text, html = digest.build(self.monday)
        self.assertEqual(subject, "Mon 11 Jan: 2 things planned")
        self.assertIn("08:00-09:30  Call owners\nAcme & Co – 011 000 0000", text)
        self.assertIn("Acme &amp; Co", html)
        self.assertIn("Haircut", text)
        for hidden in ("Gym", "Shower", "Row", "Finished"):
            self.assertNotIn(hidden, text)

    def test_monday_shows_fridays_leftovers_but_not_old_ones(self):
        self.add("Call owners")
        self.add("Ancient", DayPlan.objects.create(date=date(2026, 12, 14)))
        self.assertNotIn("Still open", digest.build(self.monday)[1])
        friday = DayPlan.objects.create(date=date(2027, 1, 8))
        self.add("Send quote", friday)
        self.add("Sent already", friday, done=True)
        text = digest.build(self.monday)[1]
        self.assertIn("Still open from Friday:\n- Send quote", text)
        self.assertNotIn("Sent already", text)

    def test_blank_day_sends_nothing(self):
        self.add("Gym", category=Category.PERSONAL)
        with mock.patch.object(digest, "send") as send:
            self.assertFalse(digest.send_if_due(self.at(7)))
        send.assert_not_called()

    def test_sent_once_and_only_in_the_morning(self):
        self.add("Call owners")
        with mock.patch.object(digest, "send") as send:
            self.assertFalse(digest.send_if_due(self.at(6, 44)))
            self.assertFalse(digest.send_if_due(self.at(9)))
            self.assertTrue(digest.send_if_due(self.at(6, 45)))
            self.assertFalse(digest.send_if_due(self.at(6, 46)))
        send.assert_called_once()

    def test_failure_is_retried(self):
        self.add("Call owners")
        with mock.patch.object(digest, "send", side_effect=digest.DigestError("no")):
            with self.assertRaises(digest.DigestError):
                digest.send_if_due(self.at(6, 45))
        self.assertIsNone(DigestLog.objects.get().sent_at)
        with mock.patch.object(digest, "send"):
            self.assertTrue(digest.send_if_due(self.at(6, 50)))

    @override_settings(BREVO_API_KEY="")
    def test_off_without_a_key(self):
        self.add("Call owners")
        self.assertFalse(digest.send_if_due(self.at(7)))


class SpokenTests(TestCase):
    now = datetime(2027, 1, 6, 10, 20, tzinfo=PLANNER_TZ)  # a Wednesday

    def check(self, text, title, day, start=None, minutes=30):
        e = parse_spoken(text, self.now)
        self.assertEqual((e["title"], e["day"], e["start_time"], e["duration_minutes"]),
                         (title, day, start, minutes), text)

    def test_sentences(self):
        jan = lambda d: date(2027, 1, d)
        self.check("Call Sarah tomorrow at 2pm for 15 minutes", "Call Sarah", jan(7), time(14), 15)
        self.check("call Sarah tomorrow at 2:30 p.m. for an hour.", "Call Sarah", jan(7), time(14, 30), 60)
        self.check("Tomorrow at 9 AM dentist", "Dentist", jan(7), time(9))
        self.check("Remind me to phone dad tonight at 7", "Phone dad", jan(6), time(19))
        self.check("Meeting with Thabo on Friday from 2 to 3:30 PM", "Meeting with Thabo", jan(8), time(14), 90)
        self.check("Workshop Friday from 11 to 1 PM", "Workshop", jan(8), time(11), 120)
        self.check("Haircut next Friday at half past ten", "Haircut", jan(15), time(10, 30))
        self.check("Haircut Wednesday at 14:00", "Haircut", jan(13), time(14))
        self.check("Dentist on the 15th at 3", "Dentist", jan(15), time(15))
        self.check("Renew licence on the 2nd", "Renew licence", date(2027, 2, 2))
        self.check("Pitch on 3rd of March at noon for an hour and a half", "Pitch", date(2027, 3, 3), time(12), 90)
        self.check("Pitch January 5th 2028 at 8 a.m.", "Pitch", date(2028, 1, 5), time(8))
        self.check("Gym tomorrow morning at 6 for 1 hour 30 minutes", "Gym", jan(7), time(6), 90)
        self.check("Check the oven in 20 minutes", "Check the oven", jan(6), time(10, 40))
        self.check("Follow up with Acme in two weeks", "Follow up with Acme", jan(20))
        self.check("Add lunch with Sam to my calendar today at quarter to one", "Lunch with Sam", jan(6), time(12, 45))

        self.check("Sales call Friday 10 to 11 AM", "Sales call", jan(8), time(10), 60)
        self.check("Call Sarah at 14h30", "Call Sarah", jan(6), time(14, 30))
        self.check("Call Sarah at 1400 tomorrow", "Call Sarah", jan(7), time(14))

    def test_ordinary_words_are_left_alone(self):
        today = self.now.date()
        for title in ("Call 5 people", "Read the March report", "Plan today's route", "Buy a mattress"):
            self.check(title, title, today)

    def test_not_understood(self):
        for text in ("tomorrow at 2pm", "Pitch on 31 February"):
            with self.assertRaises(NotUnderstood):
                parse_spoken(text, self.now)


@override_settings(PLANNER_VOICE_KEY="secret", PLANNER_LOGIN=True)
class VoiceTests(TestCase):
    def say(self, text, key="secret"):
        return self.client.post(reverse("planner:voice"), {"text": text}, content_type="application/json",
                                headers={"Authorization": f"Bearer {key}"})

    def test_adds_once_and_reads_it_back(self):
        r = self.say("Call Sarah tomorrow at 2pm for 15 minutes")
        self.assertEqual(r.content.decode(), "Added: Call Sarah, tomorrow at 14:00, 15 minutes.")
        self.assertIn("Already there", self.say("Call Sarah tomorrow at 2pm for 15 minutes").content.decode())
        task = Task.objects.get()
        self.assertEqual(task.plan.date, timezone.now().astimezone(PLANNER_TZ).date() + timedelta(days=1))
        self.assertEqual(task.category, Category.MEETING)

    def test_needs_the_key(self):
        self.assertEqual(self.say("Call Sarah", key="wrong").status_code, 403)
        self.assertEqual(self.say("Call Sarah", key="").status_code, 403)
        with override_settings(PLANNER_VOICE_KEY=""):
            self.assertEqual(self.say("Call Sarah", key="").status_code, 403)
        self.assertFalse(Task.objects.exists())

    def test_bad_requests_add_nothing(self):
        for text in ("", "tomorrow at 2pm", "x" * 501, 5):
            self.assertEqual(self.say(text).status_code, 400)
        r = self.client.post(reverse("planner:voice"), "[]", content_type="application/json",
                             headers={"Authorization": "Bearer secret"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Task.objects.exists())
