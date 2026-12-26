"""The link to Lifemaxxer. Its tasks for today appear on the plan, and ticks go back to it.

Lifemaxxer is always the authority: a tick only shows once Lifemaxxer has recorded it.
"""
import json
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction
from django.db.models import Max

from .models import Category, LifemaxxerSkip, Priority, Task


class LifemaxxerError(Exception):
    """The message is safe to show on the page."""


def configured():
    return bool(settings.LIFEMAXXER_URL and settings.LIFEMAXXER_KEY)


def _call(path, body=None):
    request = urllib.request.Request(
        f"{settings.LIFEMAXXER_URL}/api/planner/{path}/",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {settings.LIFEMAXXER_KEY}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            detail = json.load(error).get("detail")
        except (ValueError, AttributeError):
            detail = None
        if error.code in (401, 403) or not detail:
            detail = "Lifemaxxer refused the connection." if error.code in (401, 403) else "Lifemaxxer had a problem."
        raise LifemaxxerError(detail) from error
    except (OSError, ValueError) as error:
        raise LifemaxxerError("Lifemaxxer can't be reached right now.") from error


def sync(plan):
    """Bring today's plan in line with Lifemaxxer."""
    apply(plan, _call("today"))


def set_done(task, done, value=""):
    """Record a tick or untick there first, then mirror the answer here."""
    body = {"ref": task.lifemaxxer_ref, "done": done}
    if value:
        body["value"] = value
    answer = _call("done", body)
    apply(task.plan, answer)
    return answer["message"]


def skip_today(task):
    LifemaxxerSkip.objects.get_or_create(date=task.plan.date, ref=task.lifemaxxer_ref)
    task.delete()


@transaction.atomic
def apply(plan, answer):
    if answer["date"] != plan.date.isoformat():
        return
    skipped = set(LifemaxxerSkip.objects.filter(date=plan.date).values_list("ref", flat=True))
    items = {i["ref"]: i for i in answer["items"]}
    have = {t.lifemaxxer_ref: t for t in plan.tasks.exclude(lifemaxxer_ref="")}
    for ref, task in have.items():
        item = items.get(ref)
        if item is None:
            # Finished, moved or archived over there. What was ticked stays as a record.
            if not task.done:
                task.delete()
        elif task.done != item["done"]:
            task.done = item["done"]
            task.save(update_fields=["done"])
    order = (plan.tasks.aggregate(m=Max("order"))["m"] or 0) + 1
    # The unique constraint makes two pages loading at once harmless.
    Task.objects.bulk_create([
        Task(plan=plan, lifemaxxer_ref=ref, title=item["title"][:200], done=item["done"], order=order + n,
             needs_value=item["needs_value"], category=Category.PERSONAL, notes=_notes(item),
             priority=Priority.MUST if item["overdue"] or item["due_today"] else Priority.SHOULD)
        for n, (ref, item) in enumerate(items.items()) if ref not in have and ref not in skipped
    ], ignore_conflicts=True)


def _notes(item):
    where = f"{item['aspect']}, {item['branch']}" if item["branch"] else item["aspect"]
    when = "Overdue" if item["overdue"] else "Due today" if item["due_today"] else ""
    return " · ".join(p for p in (where, item["detail"], when) if p)
