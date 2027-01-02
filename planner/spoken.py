"""Turns a dictated sentence into a task: "Call Sarah tomorrow at 2pm for 15 minutes".

Used by the iPhone shortcut (views.voice). Anything not understood stays in the title, and the
phone reads the result back, so a misheard time is noticed rather than silently lost.
"""
import re
from datetime import date, datetime, time, timedelta

from .models import Category
from .parsing import DEFAULT_MINUTES, parse_line

WORDS = {w: n for n, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
WORDS |= {"a": 1, "an": 1, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45,
          "forty five": 45, "fifty": 50, "sixty": 60, "ninety": 90}
WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
MONTHS = "january february march april may june july august september october november december".split()

NUM = r"(?:\d+(?:\.\d+)?|" + "|".join(sorted(WORDS, key=len, reverse=True)) + ")"
HOUR = r"(?:\d{1,2}|" + "|".join(w for w in WORDS if w not in ("a", "an") and WORDS[w] <= 12) + ")"
AMPM = r"(?:\s*(?P<{0}>[ap])\.?\s?m\b\.?)"
HOURS, MINS = r"(?:hours?|hrs?)", r"(?:minutes?|mins?)"  # no bare "m": "9 AM" would be a minute
DAY = r"(?P<d>\d{1,2})(?:st|nd|rd|th)?"
MONTH = r"(?P<mon>" + "|".join(MONTHS) + ")"


class NotUnderstood(ValueError):
    """The message is read out by the phone."""


def _number(text):
    return float(WORDS.get(text.lower()) or text)


class _Sentence:
    """The words not used up yet. What is left at the end is the title."""

    def __init__(self, text):
        self.text = text

    def take(self, pattern):
        m = re.search(r"(?<![\w'’])" + pattern + r"(?![\w'’])", self.text, re.I)
        if m:
            self.text = f"{self.text[:m.start()]} {self.text[m.end():]}"
        return m


def _take_duration(s):
    if s.take(r"(?:for\s+)?an?\s+hour\s+and\s+a\s+half"):
        return 90
    if s.take(r"(?:for\s+)?half\s+an?\s+hour"):
        return 30
    m = s.take(rf"(?:for\s+)?(?P<h>{NUM})\s+and\s+a\s+half\s+hours")
    if m:
        return round(_number(m["h"]) * 60) + 30
    m = s.take(rf"(?:for\s+)?(?P<h>{NUM})[\s-]*{HOURS}(?:\s+(?:and\s+)?(?P<m>{NUM})[\s-]*{MINS})?")
    if m:
        return round(_number(m["h"]) * 60 + (_number(m["m"]) if m["m"] else 0))
    m = s.take(rf"(?:for\s+)?(?P<m>{NUM})[\s-]*{MINS}")
    return round(_number(m["m"])) if m else None


def _date(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        raise NotUnderstood("That date doesn't exist. Nothing was added.") from None


def _take_day(s, today):
    """(day or None, part of the day or "")"""
    part = ""
    day = None
    if s.take(r"(?:on\s+)?the\s+day\s+after\s+tomorrow") or s.take(r"day\s+after\s+tomorrow"):
        day = today + timedelta(days=2)
    elif s.take("tomorrow"):
        day = today + timedelta(days=1)
    elif s.take("today"):
        day = today
    elif s.take("tonight"):
        day, part = today, "evening"
    if day is None:
        m = (s.take(rf"(?:on\s+)?(?:(?:{'|'.join(WEEKDAYS)}),?\s+)?(?:the\s+)?{DAY}\s+(?:of\s+)?{MONTH}(?:,?\s+(?P<y>20\d\d))?")
             or s.take(rf"(?:on\s+)?(?:(?:{'|'.join(WEEKDAYS)}),?\s+)?{MONTH}\s+(?:the\s+)?{DAY}(?:,?\s+(?P<y>20\d\d))?"))
        if m:
            month = MONTHS.index(m["mon"].lower()) + 1
            year = int(m["y"]) if m["y"] else today.year
            if not m["y"] and (month, int(m["d"])) < (today.month, today.day):
                year += 1
            day = _date(year, month, int(m["d"]))
    if day is None:
        m = s.take(rf"(?:on\s+)?(?:(?:{'|'.join(WEEKDAYS)}),?\s+)?the\s+(?P<d>\d{{1,2}})(?:st|nd|rd|th)")
        if m:
            year, month = today.year, today.month
            if int(m["d"]) < today.day:
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            day = _date(year, month, int(m["d"]))
    if day is None:
        m = s.take(rf"in\s+(?P<n>{NUM})\s+(?P<unit>days?|weeks?)(?:['’]s?\s+time)?")
        if m:
            n = int(_number(m["n"])) * (7 if m["unit"].lower().startswith("week") else 1)
            if n > 730:
                raise NotUnderstood("That's too far ahead. Nothing was added.")
            day = today + timedelta(days=n)
    if day is None:
        names = "|".join(WEEKDAYS)
        m = (s.take(rf"(?:on\s+)?(?P<w>{names})\s+(?P<next>next\s+week)")
             or s.take(rf"(?P<next>next\s+week)\s+(?:on\s+)?(?P<w>{names})")
             or s.take(rf"(?:on\s+)?(?:(?P<next>next)|this|coming)?\s*(?P<w>{names})"))
        if m:
            w = WEEKDAYS.index(m["w"].lower())
            if m["next"]:  # that day in the week starting next Monday
                day = today + timedelta(days=7 - today.weekday() + w)
            else:  # the next one coming up; "today" is how you say today
                day = today + timedelta(days=(w - today.weekday() - 1) % 7 + 1)
    # "in the morning", or "morning" next to a day: "tomorrow morning", "this evening".
    m = s.take(r"(?:in\s+the|this)\s+(?P<p>morning|afternoon|evening)")
    if m:
        part = m["p"].lower()
        day = day or today
    elif day is not None:
        m = s.take(r"(?P<p>morning|afternoon|evening)(?=\s*(?:$|at\b|from\b|for\b|,))")
        part = m["p"].lower() if m else part
    return day, part


def _clock(hour, minute, ampm, part):
    hour, minute = int(_number(hour)), int(minute or 0)
    ampm = (ampm or "").lower()
    if ampm and not 1 <= hour <= 12 and hour > 23:
        return None
    if ampm == "p" and hour < 12:
        hour += 12
    elif ampm == "a" and hour == 12:
        hour = 0
    elif not ampm and hour < 12:
        # "at 3" almost always means 3pm, unless the sentence says morning.
        if part in ("afternoon", "evening") or (1 <= hour <= 6 and part != "morning"):
            hour += 12
    return time(hour, minute) if hour <= 23 and minute <= 59 else None


def _take_time(s, part):
    """(start, minutes from a "2 to 3pm" range), either may be None"""
    before = s.text
    span = (rf"(?P<h>{HOUR})(?:[:.](?P<m>\d\d))?{AMPM.format('ap')}?\s*(?:to|until|till|and|-|–)\s*"
            rf"(?P<h2>{HOUR})(?:[:.](?P<m2>\d\d))?{AMPM.format('ap2')}")
    # Without "from", only a range ending in am/pm is surely a time.
    m = s.take(rf"(?:from|between)\s+{span}?") or s.take(rf"(?:at\s+)?{span}")
    if m:
        end = _clock(m["h2"], m["m2"], m["ap2"], part)
        start = _clock(m["h"], m["m"], m["ap"], part)
        if start and end and not m["ap"] and m["ap2"]:
            # "from 2 to 3pm" is 2pm, but "from 11 to 1pm" is 11am.
            same = _clock(m["h"], m["m"], m["ap2"], part)
            start = same if same and same < end else _clock(m["h"], m["m"], "a", part)
        if start and end and end > start:
            return start, (end.hour - start.hour) * 60 + end.minute - start.minute
        s.text = before
    if s.take(r"(?:at\s+)?(?:noon|midday)"):
        return time(12), None
    m = s.take(rf"(?:at\s+)?(?P<r>half|quarter)\s+(?P<dir>past|to)\s+(?P<h>{HOUR}){AMPM.format('ap')}?")
    if m:
        base = _clock(m["h"], 0, m["ap"], part)
        shift = {"half": 30, "quarter": 15}[m["r"].lower()] * (1 if m["dir"].lower() == "past" else -1)
        if base:
            return (datetime.combine(date(2000, 1, 2), base) + timedelta(minutes=shift)).time(), None
        s.text = before
    m = (s.take(rf"(?:at\s+|@\s*)?(?P<h>{HOUR})(?:[:.](?P<m>\d\d))?{AMPM.format('ap')}")
         or s.take(rf"(?:at\s+|@\s*)?(?P<h>\d{{1,2}}):(?P<m>\d\d)(?P<ap>)")
         or s.take(r"(?:at\s+)?(?P<h>\d{1,2})h(?P<m>\d\d)(?P<ap>)")
         or s.take(r"at\s+(?P<h>[01]\d|2[0-3])(?P<m>[0-5]\d)(?P<ap>)")
         or s.take(rf"(?:at\s+)?(?P<h>{HOUR})(?P<m>)(?P<ap>)\s+o['’]?clock")
         or s.take(rf"(?:at\s+|@\s*)(?P<h>{HOUR})(?:\.(?P<m>\d\d))?(?P<ap>)"))
    if m:
        start = _clock(m["h"], m["m"], m["ap"], part)
        if start:
            return start, None
        s.text = before
    return None, None


def parse_spoken(text, now):
    """{"day", "title", "start_time", "duration_minutes", "category"}; `now` is local time."""
    s = _Sentence(re.sub(r"\s+", " ", text).strip())
    s.take(r"(?:to|in|on)\s+my\s+(?:calendar|calender|planner|diary)")
    s.text = re.sub(r"^\s*(?:please\s+)?(?:remind\s+me\s+(?:to\s+|about\s+)?|add\s+(?:an?\s+)?(?:event\s+)?|"
                    r"create\s+an?\s+event\s+(?:to\s+|for\s+)?)", "", s.text, flags=re.I)

    start = minutes = day = None
    m = s.take(rf"in\s+(?:(?P<half>half\s+an\s+hour)|(?P<n>{NUM})\s+(?P<unit>{HOURS}|{MINS}))")
    if m:
        ahead = 30 if m["half"] else _number(m["n"]) * (60 if m["unit"].lower().startswith("h") else 1)
        if ahead > 7 * 24 * 60:
            raise NotUnderstood("That's too far ahead. Nothing was added.")
        at = now + timedelta(minutes=ahead)
        day, start = at.date(), time(at.hour, at.minute)
    duration = _take_duration(s)
    if day is None:
        day, part = _take_day(s, now.date())
        start, minutes = _take_time(s, part)

    title = re.sub(r"\s+([,.?!])", r"\1", re.sub(r"\s+", " ", s.text))
    title = re.sub(r"(?:[\s,.\-–]|\b(?:at|on|from|for)\s*$)+$", "", title, flags=re.I).lstrip(" ,.-–!?*•")
    if not title:
        raise NotUnderstood("I didn't catch what the event is. Nothing was added.")
    guess = parse_line(title)
    return {
        "day": day or now.date(),
        "title": (title[0].upper() + title[1:])[:200],
        "start_time": start,
        "duration_minutes": max(5, min(duration or minutes or DEFAULT_MINUTES, 600)),
        "category": guess["category"] if guess else Category.ADMIN,
    }
