"""The morning email: today's blocks, call lists and anything left open from the last planned day.

It goes through Brevo's web API because Railway blocks SMTP. A background thread in the web
server sends it, so no separate cron service is needed. The DigestLog row makes sure that
only one server process sends each day's email.
"""
import json
import logging
import re
import threading
import time as clock
import urllib.error
import urllib.request
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import close_old_connections, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from .models import Category, DayPlan, DigestLog

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Africa/Johannesburg")
SEND_FROM, SEND_UNTIL = time(6, 45), time(9, 0)  # after 09:00 a morning email is no longer useful
RETRY_SECONDS = 300
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
EVERYDAY = re.compile(r"\b(gym|lunch)\b", re.I)


class DigestError(Exception):
    pass


def configured():
    return bool(settings.BREVO_API_KEY and settings.PLANNER_DIGEST_TO)


def _worth_listing(task):
    if task.routine_id or task.lifemaxxer_ref:
        return False
    return not (task.category == Category.PERSONAL and EVERYDAY.search(task.title))


def _tasks(plan):
    tasks = [t for t in plan.tasks.all() if _worth_listing(t) and not t.done]
    return sorted(tasks, key=lambda t: (t.start_time is None, t.start_time or time(0), t.order))


def build(day):
    """(subject, text, html) for the day, or None if there is nothing planned."""
    plan = DayPlan.objects.filter(date=day).first()
    tasks = _tasks(plan) if plan else []
    if not tasks:
        return None
    # Friday's leftovers show on Monday, but a plan from weeks ago isn't "yesterday".
    previous = DayPlan.objects.filter(date__lt=day, date__gte=day - timedelta(days=3), tasks__routine=None,
                                      tasks__lifemaxxer_ref="", tasks__isnull=False).distinct().first()
    for t in tasks:
        t.ends = (datetime.combine(day, t.start_time) + timedelta(minutes=t.duration_minutes)
                  if t.start_time and t.duration_minutes else None)
    context = {"day": day, "plan": plan, "tasks": tasks, "previous": previous,
               "leftovers": _tasks(previous) if previous else [], "url": f"{settings.PLANNER_URL}/planner/{day}/"}
    subject = f"{day:%a} {day.day} {day:%b}: {len(tasks)} thing{'s' if len(tasks) != 1 else ''} planned"
    return (subject, render_to_string("planner/email/digest.txt", context),
            render_to_string("planner/email/digest.html", context))


def send(subject, text, html):
    request = urllib.request.Request(
        BREVO_URL,
        data=json.dumps({
            "sender": {"name": "Planner", "email": settings.DEFAULT_FROM_EMAIL},
            "to": [{"email": settings.PLANNER_DIGEST_TO}],
            "subject": subject, "textContent": text, "htmlContent": html,
        }).encode(),
        headers={"api-key": settings.BREVO_API_KEY, "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except urllib.error.HTTPError as error:
        # Brevo says what is wrong (bad key, unverified sender, unknown IP address).
        raise DigestError(f"Brevo refused the email ({error.code}): {error.read(500).decode(errors='replace')}") from error
    except OSError as error:
        raise DigestError(f"Brevo can't be reached: {error}") from error


def send_if_due(now=None):
    """Send today's email once, inside the morning window. Returns True if it went out."""
    now = timezone.localtime(now, TZ)
    if not configured() or not SEND_FROM <= now.time() < SEND_UNTIL:
        return False
    log, _ = DigestLog.objects.get_or_create(date=now.date())
    with transaction.atomic():
        # The other server process skips the row while this one is sending.
        log = DigestLog.objects.select_for_update(skip_locked=True).filter(pk=log.pk, sent_at=None).first()
        if log is None:
            return False
        email = build(now.date())
        if email is None:
            return False
        send(*email)
        log.sent_at = timezone.now()
        log.save(update_fields=["sent_at"])
    logger.info("Morning email sent for %s", now.date())
    return True


def _run():
    while True:
        wait = 60
        try:
            close_old_connections()
            send_if_due()
        except Exception:
            logger.exception("Morning email failed; trying again in %s minutes", RETRY_SECONDS // 60)
            wait = RETRY_SECONDS
        finally:
            close_old_connections()
        clock.sleep(wait)


def start():
    """Called once per web server process, from wsgi.py."""
    if configured():
        threading.Thread(target=_run, daemon=True, name="planner-digest").start()
