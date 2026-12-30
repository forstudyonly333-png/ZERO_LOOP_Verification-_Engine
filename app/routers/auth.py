"""Staff authentication routes: login and logout with signed HTTP-only cookies."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.audit import log_action
from app.config import get_settings
from app.database import get_db
from app.dependencies import check_csrf_form, get_client_ip, get_current_staff_optional
from app.models import Role
from app.security import (
    clear_attempts,
    generate_csrf_token,
    is_locked,
    record_failed_attempt,
    set_csrf_cookie,
    set_staff_cookie,
    verify_password,
)
from app.templates_env import render

router = APIRouter()


def _home_for_role(role: str) -> str:
    if role == Role.TEACHER.value:
        return "/teacher"
    if role == Role.SUPERADMIN.value:
        return "/admin"
    if role == Role.APPADMIN.value:
        return "/gate"
    return "/"


@router.get("/login")
async def login_page(request: Request):
    staff = await get_current_staff_optional(request)
    if staff:
        return RedirectResponse(url=_home_for_role(staff["role"]), status_code=303)
    return render(request, "login.html", {"error": None, "username": ""})


@router.post("/login", dependencies=[Depends(check_csrf_form)])
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    db = get_db()
    settings = get_settings()
    uname = username.strip().lower()
    ip = get_client_ip(request)
    lock_keys = [f"staff:{uname}", f"staff_ip:{ip}"]

    locked, rem = await is_locked(db, lock_keys)
    if locked:
        mins = max(1, (rem + 59) // 60)
        return render(
            request,
            "login.html",
            {"error": f"Too many failed attempts. Try again in {mins} minute(s).", "username": uname},
            status_code=429,
        )

    staff = await db.staff.find_one({"username": uname})
    if not staff or not staff.get("is_active", False) or not verify_password(password, staff["password_hash"]):
        await record_failed_attempt(db, lock_keys)
        await log_action(
            db,
            who=uname or "unknown",
            role="anonymous",
            action="LOGIN_FAILED",
            target_type="staff",
            target_id=uname or "unknown",
            ip=ip,
        )
        # Same generic message regardless of whether username exists or is deactivated
        return render(
            request,
            "login.html",
            {"error": "Invalid username or password.", "username": uname},
            status_code=401,
        )

    await clear_attempts(db, lock_keys)
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="LOGIN_SUCCESS",
        target_type="staff",
        target_id=staff["username"],
        ip=ip,
    )

    resp = RedirectResponse(url=_home_for_role(staff["role"]), status_code=303)
    set_staff_cookie(resp, staff["username"], staff["role"], staff.get("session_version", 1))
    # Rotate CSRF token after login
    set_csrf_cookie(resp, generate_csrf_token())
    return resp


@router.post("/logout", dependencies=[Depends(check_csrf_form)])
async def logout(request: Request):
    settings = get_settings()
    staff = await get_current_staff_optional(request)
    if staff:
        db = get_db()
        await log_action(
            db,
            who=staff["username"],
            role=staff["role"],
            action="LOGOUT",
            target_type="staff",
            target_id=staff["username"],
            ip=get_client_ip(request),
        )
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(settings.session_cookie_name, path="/")
    return resp
