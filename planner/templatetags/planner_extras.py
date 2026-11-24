from django import template

register = template.Library()


@register.filter
def hm(minutes):
    """90 -> '1h 30m', 45 -> '45m'."""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return ""
    sign = "-" if minutes < 0 else ""
    h, m = divmod(abs(minutes), 60)
    if h and m:
        return f"{sign}{h}h {m}m"
    return f"{sign}{h}h" if h else f"{sign}{m}m"


@register.filter
def age(dt):
    """How long ago something was added: 'today', '1 day', '5 days', '2 wks'."""
    from django.utils import timezone
    if not dt:
        return ""
    days = (timezone.localdate() - timezone.localtime(dt).date()).days
    if days <= 0:
        return "today"
    if days < 14:
        return f"{days} day{'s' if days != 1 else ''}"
    return f"{days // 7} wks"
