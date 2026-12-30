"""FastAPI dependencies for authentication, live role checks, and CSRF protection."""

from fastapi import Depends, HTTPException, Request, status
from app.config import get_settings
from app.database import get_db
from app.models import Role
from app.security import read_signed_data, verify_csrf, generate_csrf_token


def get_client_ip(request: Request) -> str:
    """Return client IP (respects X-Forwarded-For when behind HTTPS proxy)."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def get_or_create_csrf(request: Request) -> str:
    """Read CSRF token from cookie or generate a fresh one for templates."""
    settings = get_settings()
    token = request.cookies.get(settings.csrf_cookie_name)
    if not token:
        token = generate_csrf_token()
        request.state.new_csrf_token = token
    return token


async def get_current_staff_optional(request: Request) -> dict | None:
    """
    Read the signed session cookie AND verify the staff member is still active
    in MongoDB with matching session_version (so deactivation logs them out at once).
    """
    settings = get_settings()
    cookie_val = request.cookies.get(settings.session_cookie_name)
    data = read_signed_data(cookie_val)
    if not data:
        return None
    username = data.get("u")
    version = data.get("v")
    if not username or version is None:
        return None
    db = get_db()
    staff = await db.staff.find_one({"username": username})
    if not staff or not staff.get("is_active", False):
        return None
    if staff.get("session_version", 1) != version:
        return None
    return {
        "username": staff["username"],
        "name": staff["name"],
        "role": staff["role"],
        "session_version": staff.get("session_version", 1),
    }


async def get_current_staff(request: Request) -> dict:
    """Require a valid logged-in staff member."""
    staff = await get_current_staff_optional(request)
    if not staff:
        accept = request.headers.get("accept", "")
        if "text/html" in accept and not request.url.path.startswith("/api/"):
            raise HTTPException(
                status_code=status.HTTP_303_SEE_OTHER,
                headers={"Location": "/login"},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return staff


def require_role(*allowed_roles: Role):
    """Server-side role guard dependency. Enforced on every protected route."""
    allowed_values = {r.value for r in allowed_roles}

    async def _guard(staff: dict = Depends(get_current_staff)) -> dict:
        if staff["role"] not in allowed_values:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: your account role does not have permission for this action.",
            )
        return staff

    return _guard


async def check_csrf_form(request: Request):
    """Verify CSRF token from form field `csrf_token` or header `X-CSRF-Token`."""
    settings = get_settings()
    cookie_token = request.cookies.get(settings.csrf_cookie_name)
    submitted = request.headers.get("x-csrf-token")
    if not submitted:
        form = await request.form()
        submitted = form.get("csrf_token")
    if not verify_csrf(cookie_token, str(submitted) if submitted else None):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token. Please refresh the page and try again.",
        )


def check_csrf_header(request: Request):
    """Verify CSRF token strictly from `X-CSRF-Token` header (used by JSON API routes)."""
    settings = get_settings()
    cookie_token = request.cookies.get(settings.csrf_cookie_name)
    submitted = request.headers.get("x-csrf-token")
    if not verify_csrf(cookie_token, submitted):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token.",
        )
