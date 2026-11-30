"""Read timed events out of an .ics file (as exported by Apple/Google Calendar or written by hand).

Small on purpose: it handles what a day plan needs (title, start, end, description) and
skips all-day events. No dependency beyond the standard library.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _unfold(data):
    # Unfold at the byte level: long lines are split every 75 octets, sometimes in the
    # middle of a multi-byte character, so decoding line by line would break emoji and dashes.
    data = data.replace(b"\r\n", b"\n")
    data = data.replace(b"\n ", b"").replace(b"\n\t", b"")
    return data.decode("utf-8", errors="replace").split("\n")


def _unescape(text):
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            n = text[i + 1]
            out.append("\n" if n in "nN" else n)
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _when(params, value, default_tz):
    if params.get("VALUE") == "DATE" or "T" not in value:
        return None  # all-day
    if value.endswith("Z"):
        return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(params["TZID"]) if "TZID" in params else default_tz
    except ZoneInfoNotFoundError:
        tz = default_tz
    return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=tz)


def parse_ics(data, default_tz):
    """Return [{"title", "start", "end", "notes"}] for each timed VEVENT; start/end are aware."""
    events, current, cal_tz = [], None, default_tz
    for line in _unfold(data):
        if not line.strip():
            continue
        head, _, value = line.partition(":")
        name, *raw = head.split(";")
        name = name.upper()
        params = {k.upper(): v.strip('"') for k, _, v in (p.partition("=") for p in raw)}
        if name == "X-WR-TIMEZONE" and current is None:
            try:
                cal_tz = ZoneInfo(value.strip())
            except (ZoneInfoNotFoundError, ValueError):
                pass
        elif name == "BEGIN" and value.upper() == "VEVENT":
            current = {}
        elif name == "END" and value.upper() == "VEVENT" and current is not None:
            if current.get("start"):
                events.append({
                    "title": current.get("title", "").strip() or "(untitled)",
                    "start": current["start"],
                    "end": current.get("end"),
                    "notes": current.get("notes", "").strip(),
                })
            current = None
        elif current is not None:
            if name == "SUMMARY":
                current["title"] = _unescape(value)
            elif name == "DESCRIPTION":
                current["notes"] = _unescape(value)
            elif name in ("DTSTART", "DTEND"):
                current["start" if name == "DTSTART" else "end"] = _when(params, value.strip(), cal_tz)
    return events
