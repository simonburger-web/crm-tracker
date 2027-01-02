import json
from datetime import date as date_cls, timedelta
from functools import wraps
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.db import transaction
from django.db.models import Max
from django.forms import modelform_factory
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import lifemaxxer
from .forms import PlanForm, ReviewForm, RoutineForm, TaskForm
from .models import Category, DayPlan, LaterItem, Priority, Routine, Task
from .ics import parse_ics
from .parsing import parse_line
from .scheduling import auto_schedule, calendar_layout, capacity, reorder, timeline, timeline_order, to_min
from .spoken import NotUnderstood, parse_spoken


# Same clock as the gym: "today", "tomorrow" and the now-marker use local time, not the server's UTC.
PLANNER_TZ = ZoneInfo("Africa/Johannesburg")


def planner_view(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if settings.PLANNER_LOGIN and not request.session.get("planner_ok"):
            here = request.get_full_path() if request.method == "GET" else reverse("planner:today")
            return redirect(f"{reverse('planner:sign_in')}?{urlencode({'next': here})}")
        with timezone.override(PLANNER_TZ):
            return view(request, *args, **kwargs)
    return wrapper


MAX_SIGN_IN_FAILURES = 8  # per server process, then a 15 minute wait


def _credentials_match(username, password):
    if not settings.PLANNER_USERNAME or not settings.PLANNER_PASSWORD_HASH:
        return False
    # Check the password even when the name is wrong, so timing doesn't reveal the name.
    password_ok = check_password(password, settings.PLANNER_PASSWORD_HASH)
    return constant_time_compare(username.strip().lower(), settings.PLANNER_USERNAME.lower()) and password_ok


def sign_in(request):
    """The planner is private, with its own username and password. The CRM itself is unchanged."""
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        nxt = reverse("planner:today")
    error, username = "", request.POST.get("username", "")
    if request.method == "POST":
        failures = cache.get("planner:sign-in-failures", 0)
        if failures >= MAX_SIGN_IN_FAILURES:
            error = "Too many attempts. Wait 15 minutes and try again."
        elif _credentials_match(username, request.POST.get("password", "")):
            cache.delete("planner:sign-in-failures")
            request.session.cycle_key()
            request.session["planner_ok"] = True
            request.session.set_expiry(60 * 24 * 3600)
            return redirect(nxt)
        else:
            cache.set("planner:sign-in-failures", failures + 1, 15 * 60)
            error = "That username and password do not match."
    return render(request, "planner/sign_in.html", {"next": nxt, "error": error, "username": username})


def _sync(plan):
    """Pull Lifemaxxer's list into today's plan. Returns a message if that failed."""
    if not lifemaxxer.configured() or plan.date != timezone.localdate():
        return ""
    try:
        lifemaxxer.sync(plan)
    except lifemaxxer.LifemaxxerError as e:
        return f"{e} Its tasks may be out of date."
    return ""


# ---------------------------------------------------------------- helpers

def _now_minutes():
    now = timezone.localtime()
    return now.hour * 60 + now.minute


def _next_order(plan):
    return (plan.tasks.aggregate(m=Max("order"))["m"] or 0) + 1


def _apply_routines(plan):
    if plan.routines_off:
        return 0
    existing = set(plan.tasks.exclude(routine=None).values_list("routine_id", flat=True))
    added = 0
    for r in Routine.objects.filter(active=True):
        if r.runs_on(plan.date) and r.id not in existing:
            Task.objects.create(
                plan=plan, routine=r, title=r.title, start_time=r.start_time,
                duration_minutes=r.duration_minutes, category=r.category,
                priority=Priority.SHOULD, order=_next_order(plan),
            )
            added += 1
    return added


def get_plan(day, routines=True):
    """The day's plan, created on first visit. `routines=False` creates it with routines off."""
    plan, created = DayPlan.objects.get_or_create(date=day, defaults={"routines_off": not routines})
    if created:
        # Inherit working hours from your most recent plan.
        last = DayPlan.objects.exclude(pk=plan.pk).filter(date__lt=day).first()
        if last:
            plan.day_start, plan.day_end = last.day_start, last.day_end
            plan.save(update_fields=["day_start", "day_end"])
        _apply_routines(plan)
    return plan


def _safe_next(request):
    nxt = request.POST.get("next", "")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return nxt
    return None


def _back(request, plan, anchor=""):
    # Actions taken from the calendar page send `next` so you land back on it.
    nxt = _safe_next(request)
    if nxt:
        return redirect(nxt)
    url = reverse("planner:day", args=[plan.date])
    return redirect(f"{url}#{anchor}" if anchor else url)


def _own_task(request, pk):
    return get_object_or_404(Task.objects.select_related("plan"), pk=pk)


# ---------------------------------------------------------------- pages

@planner_view
def today(request):
    return redirect("planner:day", day=timezone.localdate())


def manifest(request):
    # A home-screen icon opens /planner/, which always redirects to today,
    # whichever day was on screen when the icon was added.
    data = {
        "name": "Planner", "short_name": "Planner",
        "start_url": reverse("planner:today"), "scope": reverse("planner:today"),
        "display": "standalone", "background_color": "#f3f5f8", "theme_color": "#f3f5f8",
        "icons": [{"src": static(f"planner/icon-{n}.png"), "sizes": f"{n}x{n}", "type": "image/png"}
                  for n in (192, 512)],
    }
    return JsonResponse(data, content_type="application/manifest+json")


@planner_view
def go(request):
    try:
        day = date_cls.fromisoformat(request.GET.get("d", ""))
    except ValueError:
        day = timezone.localdate()
    return redirect("planner:day", day=day)


@planner_view
def day_view(request, day):
    plan = get_plan(day)
    sync_error = _sync(plan)
    tasks = list(plan.tasks.all())
    real_today = timezone.localdate()
    is_today = day == real_today
    now_min = _now_minutes() if is_today else None

    groups = [
        {"value": p.value, "label": p.label, "tasks": [t for t in tasks if t.priority == p.value]}
        for p in Priority
    ]
    musts = groups[0]["tasks"]
    frog = next((t for t in tasks if t.is_frog), None)

    prev_plan = (
        DayPlan.objects.filter(date__lt=day, tasks__done=False, tasks__routine=None,
                               tasks__lifemaxxer_ref="")
        .distinct().first()
    )
    carry_count = prev_plan.tasks.filter(done=False, routine=None, lifemaxxer_ref="").count() if prev_plan else 0

    done = sum(t.done for t in tasks)
    evening = is_today and timezone.localtime().hour >= 17
    active_routines = list(Routine.objects.filter(active=True))

    return render(request, "planner/day.html", {
        "sync_error": sync_error,
        "plan": plan,
        "tasks": tasks,
        "groups": groups,
        "frog": frog,
        "must_done": sum(t.done for t in musts),
        "must_total": len(musts),
        "too_many_musts": len(musts) > 3,
        "done": done,
        "total": len(tasks),
        "unscheduled": sum(1 for t in tasks if t.start_time is None and not t.done and t.duration_minutes is not None),
        "anytime": [t for t in tasks if t.is_anytime],
        "cap": capacity(plan, tasks),
        "timeline": timeline(plan, tasks, now_min),
        "is_today": is_today,
        "is_tomorrow": day == real_today + timedelta(days=1),
        "is_past": day < real_today,
        "prev_day": day - timedelta(days=1),
        "next_day": day + timedelta(days=1),
        "real_today": real_today,
        "real_tomorrow": real_today + timedelta(days=1),
        "evening": evening,
        "show_plan_tomorrow": evening,
        "carry_plan": prev_plan,
        "carry_count": carry_count,
        "plan_form": PlanForm(instance=plan),
        "review_form": ReviewForm(instance=plan),
        "later_items": LaterItem.objects.filter(done=False)[:5],
        "later_count": LaterItem.objects.filter(done=False).count(),
        "has_routines": bool(active_routines),
        "routines_scheduled": any(t.routine_id for t in tasks)
        or any(r.runs_on(day) for r in active_routines),
        "priorities": Priority.choices,
        "categories": Category.choices,
    })


@planner_view
def calendar(request, day=None):
    """One screen for the working day: the whole day on a grid, plus everything without a slot.

    /planner/calendar/ always shows today (so a tab left open rolls over to the new day
    when it refreshes); /planner/<date>/calendar/ shows a specific day.
    """
    real_today = timezone.localdate()
    live = day is None
    day = day or real_today
    plan = get_plan(day)
    sync_error = _sync(plan)
    tasks = list(plan.tasks.all())
    musts = [t for t in tasks if t.priority == Priority.MUST]
    return render(request, "planner/calendar.html", {
        "sync_error": sync_error,
        "plan": plan,
        "cal": calendar_layout(plan, tasks),
        "live": live,
        "is_today": day == real_today,
        "is_tomorrow": day == real_today + timedelta(days=1),
        "is_past": day < real_today,
        "real_today": real_today,
        "prev_day": day - timedelta(days=1),
        "next_day": day + timedelta(days=1),
        "frog": next((t for t in tasks if t.is_frog), None),
        "anytime": [t for t in tasks if t.is_anytime],
        "unplaced": [t for t in tasks if t.start_time is None and t.duration_minutes is not None],
        "must_done": sum(t.done for t in musts),
        "must_total": len(musts),
        "done": sum(t.done for t in tasks),
        "total": len(tasks),
        "later_items": LaterItem.objects.filter(done=False),
        "here": request.get_full_path(),
    })


# ---------------------------------------------------------------- plan actions

@planner_view
@require_POST
def update_plan(request, day):
    plan = get_plan(day)
    fields = [f for f in PlanForm.Meta.fields if f in request.POST]
    Form = modelform_factory(DayPlan, form=PlanForm, fields=fields)
    form = Form(request.POST, instance=plan)
    if form.is_valid():
        form.save()
        messages.success(request, "Saved.")
    else:
        messages.error(request, " ".join(e for errs in form.errors.values() for e in errs))
    return _back(request, plan, request.POST.get("anchor", ""))


@planner_view
@require_POST
def review(request, day):
    plan = get_plan(day)
    form = ReviewForm(request.POST, instance=plan)
    if form.is_valid():
        form.save()
        messages.success(request, "Day closed out. Now plan tomorrow while it's fresh.")
    return _back(request, plan, "review")


@planner_view
@require_POST
def add_tasks(request, day):
    plan = get_plan(day)
    parsed = [p for p in (parse_line(l) for l in request.POST.get("lines", "").splitlines()) if p]
    order = _next_order(plan)
    with transaction.atomic():
        for i, data in enumerate(parsed):
            if data["is_frog"]:
                plan.tasks.update(is_frog=False)
            Task.objects.create(plan=plan, order=order + i, **data)
    if parsed:
        messages.success(request, f"Added {len(parsed)} task{'s' if len(parsed) != 1 else ''}.")
    return _back(request, plan, "dump")


def _say(text, status=200):
    return HttpResponse(text, status=status, content_type="text/plain; charset=utf-8")


@csrf_exempt  # no cookies involved: the phone proves itself with the key
@require_POST
def voice(request):
    """One dictated event from the iPhone shortcut. Answers with a sentence for the phone to read out.

    The key can only add: nothing already in the planner is ever sent back.
    """
    key = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not settings.PLANNER_VOICE_KEY or not constant_time_compare(key, settings.PLANNER_VOICE_KEY):
        return _say("The planner didn't accept this phone's key. Nothing was added.", 403)
    try:
        body = json.loads(request.body)
    except ValueError:
        body = None
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return _say("I didn't hear anything. Nothing was added.", 400)
    if len(text) > 500:
        return _say("That was too long for one event. Nothing was added.", 400)

    with timezone.override(PLANNER_TZ):
        try:
            event = parse_spoken(text, timezone.localtime())
        except NotUnderstood as e:
            return _say(str(e), 400)
        day = event.pop("day")
        with transaction.atomic():
            plan = get_plan(day)
            # The phone may send the same sentence twice if the signal drops.
            same = plan.tasks.filter(title=event["title"], start_time=event["start_time"], done=False).exists()
            if not same:
                Task.objects.create(plan=plan, order=_next_order(plan), **event)
        today = timezone.localdate()
    when = {today: "today", today + timedelta(days=1): "tomorrow"}.get(day, f"{day:%A} {day.day} {day:%B}")
    if day.year != today.year:
        when += f" {day.year}"
    start = event["start_time"]
    at = f"at {start:%H:%M}" if start else "with no set time"
    return _say(f"{'Already there' if same else 'Added'}: {event['title']}, {when} {at}, "
                f"{event['duration_minutes']} minutes.")


@planner_view
@require_POST
def schedule(request, day):
    plan = get_plan(day)
    tasks = list(plan.tasks.all())
    if request.POST.get("action") == "clear":
        n = (plan.tasks.filter(done=False, routine=None).exclude(start_time=None)
             .exclude(duration_minutes=None).update(start_time=None))
        messages.info(request, f"Cleared times on {n} task{'s' if n != 1 else ''}. Routines and checkpoints kept.")
        return _back(request, plan, "timeblock")

    earliest = _now_minutes() if plan.date == timezone.localdate() else None
    placed, overflow = auto_schedule(tasks, plan.day_start, plan.day_end, earliest)
    Task.objects.bulk_update(placed, ["start_time"])
    if placed:
        messages.success(request, f"Time-blocked {len(placed)} task{'s' if len(placed) != 1 else ''}.")
    if overflow:
        names = ", ".join(t.title for t in overflow[:3]) + ("…" if len(overflow) > 3 else "")
        messages.warning(
            request,
            f"{len(overflow)} didn't fit ({names}). Cut them, shorten them, or push them to tomorrow.",
        )
    if not placed and not overflow:
        messages.info(request, "Nothing left to schedule.")
    return _back(request, plan, "timeblock")


@planner_view
@require_POST
def carry_over(request, day):
    plan = get_plan(day)
    source = get_object_or_404(DayPlan, pk=request.POST.get("from"), date__lt=day)
    order = _next_order(plan)
    moved = 0
    for i, t in enumerate(source.tasks.filter(done=False, routine=None, lifemaxxer_ref="")):
        t.plan, t.order, t.start_time = plan, order + i, None
        t.carried_count += 1
        if t.is_frog and plan.tasks.filter(is_frog=True).exists():
            t.is_frog = False
        t.save()
        moved += 1
    messages.success(request, f"Brought over {moved} unfinished task{'s' if moved != 1 else ''}.")
    return _back(request, plan, "prioritise")


@planner_view
@require_POST
def apply_routines(request, day):
    plan = get_plan(day)
    if plan.routines_off:
        messages.info(request, "Routines are switched off for this day. Switch them back on to add them.")
        return _back(request, plan, "timeblock")
    n = _apply_routines(plan)
    messages.info(request, f"Added {n} routine block{'s' if n != 1 else ''}." if n else "Routines already on the plan.")
    return _back(request, plan, "timeblock")


@planner_view
@require_POST
def toggle_routines(request, day):
    plan = get_plan(day)
    # The form says which state it wants, so a double-tap can't flip it straight back.
    want_off = request.POST.get("state", "off" if not plan.routines_off else "on") == "off"
    if want_off == plan.routines_off:
        return _back(request, plan, "timeblock")
    with transaction.atomic():
        plan.routines_off = want_off
        plan.save(update_fields=["routines_off"])
        if want_off:
            # Blocks already ticked off stay as a record of what you did.
            n, _ = plan.tasks.filter(routine__isnull=False, done=False).delete()
        else:
            n = _apply_routines(plan)
    if want_off:
        messages.info(
            request,
            f"Routines off for {plan.date:%a %d %b} only – removed {n} routine block{'s' if n != 1 else ''}. "
            "Other days keep their routines.",
        )
    else:
        messages.success(request, f"Routines back on – added {n} block{'s' if n != 1 else ''}.")
    return _back(request, plan, "timeblock")


@planner_view
@require_POST
def reorder_timeline(request, day):
    """Drag-and-drop on the timeline: body is {"moved": id, "order": [task ids in new order]}."""
    plan = get_plan(day)
    try:
        body = json.loads(request.body)
        ids, moved = [int(i) for i in body["order"]], int(body["moved"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "bad request"}, status=400)
    with transaction.atomic():
        current = timeline_order(plan.tasks.select_for_update())
        try:
            changed = reorder(current, ids, moved)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=409)
        for t in changed:
            t.save(update_fields=["start_time"])
    return JsonResponse({"changed": len(changed)})


# ---------------------------------------------------------------- task actions

@planner_view
@require_POST
def task_action(request, pk, action):
    task = _own_task(request, pk)
    plan = task.plan
    anchor = f"task-{task.pk}"

    if task.lifemaxxer_ref and action in ("toggle", "defer", "later", "delete"):
        return _lifemaxxer_action(request, task, action)

    if action == "toggle":
        task.done = not task.done
        task.save(update_fields=["done"])
    elif action == "frog":
        with transaction.atomic():
            becoming = not task.is_frog
            plan.tasks.update(is_frog=False)
            task.is_frog = becoming
            if becoming and task.priority != Priority.MUST:
                task.priority = Priority.MUST
            task.save(update_fields=["is_frog", "priority"])
    elif action == "edit":
        form = TaskForm(request.POST, instance=task)
        if form.is_valid():
            form.save()
        else:
            messages.error(request, "Couldn't save that task – check the fields.")
    elif action == "defer":
        target = get_plan(plan.date + timedelta(days=1))
        task.plan, task.start_time, task.done, task.is_frog = target, None, False, False
        task.carried_count += 1
        task.order = _next_order(target)
        task.save()
        messages.info(request, f"Moved “{task.title}” to {target.date:%a %d %b}.")
        anchor = "prioritise"
    elif action == "later":
        with transaction.atomic():
            LaterItem.objects.create(title=task.title)
            task.delete()
        messages.info(request, f"Parked “{task.title}” on your Later list.")
        anchor = "later"
    elif action == "unschedule":
        task.start_time = None
        task.save(update_fields=["start_time"])
        anchor = "timeblock"
    elif action == "delete":
        task.delete()
        anchor = "prioritise"
    return _back(request, plan, anchor)


def _lifemaxxer_action(request, task, action):
    plan, anchor = task.plan, f"task-{task.pk}"
    if action != "toggle":
        lifemaxxer.skip_today(task)
        messages.info(request, f"“{task.title}” is off this day. It returns tomorrow if it's still open in Lifemaxxer.")
        return _back(request, plan, "prioritise")
    if plan.date != timezone.localdate():
        messages.error(request, "Lifemaxxer tasks can only be ticked on today's plan.")
        return _back(request, plan, anchor)
    done = request.POST["state"] == "done" if "state" in request.POST else not task.done
    try:
        said = lifemaxxer.set_done(task, done, request.POST.get("value", "").strip())
        if said:
            messages.success(request, said)
    except lifemaxxer.LifemaxxerError as e:
        messages.error(request, f"Not saved. {e}")
    return _back(request, plan, anchor)


# ---------------------------------------------------------------- later list

def _later_back(request, anchor=""):
    nxt = _safe_next(request)
    if nxt:
        return redirect(nxt)
    url = reverse("planner:later")
    return redirect(f"{url}#{anchor}" if anchor else url)


@planner_view
def later(request):
    if request.method == "POST":
        lines = [l.strip().lstrip("-*• ").strip() for l in request.POST.get("lines", "").splitlines()]
        lines = [l[:200] for l in lines if l]
        LaterItem.objects.bulk_create([LaterItem(title=l) for l in lines])
        if lines:
            messages.success(request, f"Added {len(lines)} to Later.")
        return _later_back(request)
    today_ = timezone.localdate()
    return render(request, "planner/later.html", {
        "open_items": LaterItem.objects.filter(done=False),
        "done_items": LaterItem.objects.filter(done=True)[:15],
        "real_today": today_,
        "real_tomorrow": today_ + timedelta(days=1),
    })


@planner_view
@require_POST
def later_action(request, pk, action):
    item = get_object_or_404(LaterItem, pk=pk)
    if action == "toggle":
        item.done = not item.done
        item.done_at = timezone.now() if item.done else None
        item.save(update_fields=["done", "done_at"])
    elif action == "edit":
        title = request.POST.get("title", "").strip()
        if title:
            item.title = title[:200]
            item.note = request.POST.get("note", "").strip()
            item.save(update_fields=["title", "note"])
    elif action == "delete":
        item.delete()
    elif action == "plan":
        # Move it onto a day as a task; the title takes the brain-dump shortcuts (!, 45m, @2pm…).
        try:
            day = date_cls.fromisoformat(request.POST.get("day", ""))
        except ValueError:
            day = timezone.localdate()
        plan = get_plan(day)
        data = parse_line(item.title) or {"title": item.title}
        if data.get("is_frog"):
            plan.tasks.update(is_frog=False)
        with transaction.atomic():
            Task.objects.create(plan=plan, order=_next_order(plan), **data)
            item.delete()
        messages.success(request, f"“{data['title']}” added to {plan.date:%a %d %b}.")
    return _later_back(request, "list")


# ---------------------------------------------------------------- import

def _imported_category(title):
    """Type from the event's leading emoji, else the brain-dump word guess."""
    lead = {"📞": Category.MEETING, "🔁": Category.MEETING, "🤝": Category.MEETING, "🎙": Category.MEETING,
            "🍽": Category.PERSONAL, "🏋": Category.PERSONAL, "👨": Category.PERSONAL,
            "🛠": Category.DEEP, "📋": Category.DEEP, "📝": Category.DEEP, "🎯": Category.DEEP,
            "📊": Category.DEEP, "⚖": Category.DEEP, "🗓": Category.DEEP}
    for mark, cat in lead.items():
        if title.startswith(mark):
            return cat
    parsed = parse_line(title.replace("#", ""))
    return parsed["category"] if parsed else Category.ADMIN


@planner_view
def import_plan(request):
    """Upload an .ics and turn its timed events into tasks on each day's plan."""
    if request.method != "POST":
        return render(request, "planner/import.html", {"real_today": timezone.localdate()})
    upload = request.FILES.get("file")
    if not upload:
        messages.error(request, "Choose an .ics file first.")
        return redirect("planner:import_plan")
    if upload.size > 2 * 1024 * 1024:
        messages.error(request, "That file is over 2 MB – is it really a calendar file?")
        return redirect("planner:import_plan")
    events = parse_ics(upload.read(), PLANNER_TZ)
    if not events:
        messages.error(request, "No timed events found in that file.")
        return redirect("planner:import_plan")

    skip_routines = request.POST.get("skip_routines") == "on"
    # Group by day so each day costs a handful of queries, not several per event: the
    # production database is a slow round trip away and the request has to finish in time.
    by_day = {}
    for ev in sorted(events, key=lambda e: e["start"]):
        by_day.setdefault(ev["start"].astimezone(PLANNER_TZ).date(), []).append(ev)
    added = skipped = 0
    with transaction.atomic():
        for day, day_events in by_day.items():
            plan = get_plan(day, routines=not skip_routines)
            if skip_routines and not plan.routines_off:
                plan.routines_off = True
                plan.save(update_fields=["routines_off"])
                plan.tasks.filter(routine__isnull=False, done=False).delete()
            # Re-importing the same file adds nothing twice: same title + same start = already there.
            existing = set(plan.tasks.values_list("title", "start_time"))
            order = _next_order(plan)
            new_tasks = []
            for ev in day_events:
                title = ev["title"][:200]
                start = ev["start"].astimezone(PLANNER_TZ).time().replace(second=0, microsecond=0)
                if (title, start) in existing:
                    skipped += 1
                    continue
                existing.add((title, start))
                minutes = None
                if ev["end"]:
                    minutes = round((ev["end"] - ev["start"]).total_seconds() / 60)
                    minutes = max(5, min(minutes, 600)) if minutes > 0 else None
                new_tasks.append(Task(
                    plan=plan, title=title, notes=ev["notes"], start_time=start, duration_minutes=minutes,
                    category=_imported_category(title), priority=Priority.SHOULD, order=order + len(new_tasks),
                ))
            Task.objects.bulk_create(new_tasks)
            added += len(new_tasks)
    days = set(by_day)
    first, last = min(days), max(days)
    span = f"{first:%a %d %b}" if first == last else f"{first:%a %d %b} – {last:%a %d %b}"
    msg = f"Imported {added} event{'s' if added != 1 else ''} across {len(days)} day{'s' if len(days) != 1 else ''} ({span})."
    if skipped:
        msg += f" Skipped {skipped} already on the plan."
    messages.success(request, msg)
    return redirect("planner:calendar", day=first)


# ---------------------------------------------------------------- routines

@planner_view
def routines(request):
    if request.method == "POST":
        form = RoutineForm(request.POST)
        if form.is_valid():
            r = form.save()
            messages.success(request, f"Routine “{r.title}” added. It'll appear on new days automatically.")
            return redirect("planner:routines")
    else:
        form = RoutineForm()
    items = [(r, RoutineForm(instance=r, prefix=f"r{r.pk}")) for r in Routine.objects.all()]
    return render(request, "planner/routines.html", {"form": form, "items": items})


@planner_view
@require_POST
def routine_action(request, pk, action):
    r = get_object_or_404(Routine, pk=pk)
    if action == "delete":
        r.delete()
        messages.info(request, "Routine removed.")
    elif action == "edit":
        form = RoutineForm(request.POST, instance=r, prefix=f"r{r.pk}")
        if form.is_valid():
            form.save()
            messages.success(request, "Routine updated (applies to newly created days).")
        else:
            messages.error(request, "Couldn't save – check the fields.")
    return redirect("planner:routines")
