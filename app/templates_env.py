"""Shared Jinja2 template engine and clean formatting helpers."""

from datetime import timezone, timedelta
from pathlib import Path
from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.dependencies import get_or_create_csrf

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# India Standard Time (UTC+5:30) for clean display to students and faculty
IST = timezone(timedelta(hours=5, minutes=30))


def format_ist(dt) -> str:
    """Format a UTC datetime into readable IST text."""
    if not dt:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


def format_inr(amount) -> str:
    """Format an integer amount as Indian Rupees (e.g. ₹6,400)."""
    try:
        return f"₹{int(amount):,}"
    except (TypeError, ValueError):
        return "₹0"


def mask_email(email: str) -> str:
    """Mask email slightly for public views (e.g. aa***@jecrc.ac.in)."""
    if not email or "@" not in email:
        return "—"
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked = local[0] + "*"
    else:
        masked = local[:2] + "***" + local[-1]
    return f"{masked}@{domain}"


def mask_phone(phone: str) -> str:
    """Show only last 4 digits of a phone number."""
    if not phone or len(phone) < 4:
        return "—"
    return f"******{phone[-4:]}"


templates.env.filters["ist"] = format_ist
templates.env.filters["inr"] = format_inr
templates.env.filters["mask_email"] = mask_email
templates.env.filters["mask_phone"] = mask_phone


def render(request: Request, template_name: str, context: dict, status_code: int = 200):
    """Render a Jinja2 template with common config & CSRF values injected."""
    settings = get_settings()
    csrf_token = get_or_create_csrf(request)
    full_ctx = {
        "request": request,
        "event_name": settings.event_name,
        "college_name": settings.college_name,
        "ticket_price": settings.ticket_price,
        "event_date_iso": settings.event_date_iso,
        "fest_day_label": settings.fest_day_label,
        "allowed_email_domain": settings.allowed_email_domain,
        "help_whatsapp_number": settings.help_whatsapp_number,
        "google_form_url": settings.google_form_url,
        "csrf_token": csrf_token,
        **context,
    }
    return templates.TemplateResponse(request, template_name, full_ctx, status_code=status_code)
