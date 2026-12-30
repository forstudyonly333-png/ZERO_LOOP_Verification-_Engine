"""Public student routes: landing page, pull-based /my-pass, QR image/download, and help queries."""

import secrets
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response, RedirectResponse

from app.audit import log_action
from app.config import get_settings
from app.database import get_db
from app.dependencies import check_csrf_form, get_client_ip
from app.models import PassStatus, QueryStatus, is_valid_college_email, normalize_email, normalize_id
from app.qr import make_qr_png_bytes, make_qr_svg
from app.security import (
    clear_attempts,
    is_locked,
    normalize_claim_code,
    read_signed_data,
    record_failed_attempt,
    set_pass_cookie,
    utc_now,
    verify_claim_code,
)
from app.templates_env import render

router = APIRouter()

GENERIC_LOOKUP_ERROR = (
    "We could not verify those details. Check your Student ID, @jecrc.ac.in email, and claim code. "
    "If you lost your code, visit your faculty desk with your college ID card."
)


@router.get("/")
async def landing_page(request: Request):
    settings = get_settings()
    wa_text = quote(f"Hi Renaissance '27 team, I need help with my pass. Student ID: ")
    wa_url = f"https://wa.me/{settings.help_whatsapp_number}?text={wa_text}"
    return render(request, "landing.html", {"wa_url": wa_url})


@router.get("/my-pass")
async def my_pass_page(request: Request):
    settings = get_settings()
    wa_text = quote(f"Hi Renaissance '27 team, I need help with my pass.")
    wa_url = f"https://wa.me/{settings.help_whatsapp_number}?text={wa_text}"
    return render(
        request,
        "my_pass.html",
        {
            "error": None,
            "student": None,
            "qr_svg": None,
            "wa_url": wa_url,
            "form": {"student_id": "", "email": "", "claim_code": ""},
        },
    )


@router.post("/my-pass", dependencies=[Depends(check_csrf_form)])
async def my_pass_lookup(
    request: Request,
    student_id: str = Form(...),
    email: str = Form(...),
    claim_code: str = Form(...),
):
    """
    Pull-based pass lookup:
    Requires Student ID + College Email + Claim Code.
    Zero email login/OTP needed. Locked after repeated wrong attempts.
    Returns the exact same error message for any mismatch so attackers cannot probe IDs.
    """
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    em = normalize_email(email)
    code = normalize_claim_code(claim_code)
    ip = get_client_ip(request)

    lock_keys = [f"pass:{sid}", f"pass_ip:{ip}"]
    locked, rem = await is_locked(db, lock_keys)
    wa_url = f"https://wa.me/{settings.help_whatsapp_number}?text=" + quote(
        f"Hi Renaissance '27 team, I need help with my pass. Student ID: {sid}"
    )

    form_echo = {"student_id": sid, "email": em, "claim_code": ""}

    if locked:
        mins = max(1, (rem + 59) // 60)
        return render(
            request,
            "my_pass.html",
            {
                "error": f"Too many wrong attempts. Temporarily locked for {mins} minute(s) to protect your pass.",
                "student": None,
                "qr_svg": None,
                "wa_url": wa_url,
                "form": form_echo,
            },
            status_code=429,
        )

    student = await db.students.find_one({"student_id": sid})

    # Validate student exists, is active, email matches exactly, and claim code hash matches
    valid = (
        student is not None
        and student.get("is_active", True)
        and student.get("email") == em
        and verify_claim_code(sid, code, student.get("claim_code_hash"))
    )

    if not valid:
        await record_failed_attempt(db, lock_keys)
        return render(
            request,
            "my_pass.html",
            {
                "error": GENERIC_LOOKUP_ERROR,
                "student": None,
                "qr_svg": None,
                "wa_url": wa_url,
                "form": form_echo,
            },
            status_code=401,
        )

    await clear_attempts(db, lock_keys)

    # IMPORTANT: QR is generated ONLY when pass is ACTIVE and qr_id exists.
    qr_svg = None
    if student["status"] == PassStatus.ACTIVE.value and student.get("qr_id"):
        qr_svg = make_qr_svg(student["qr_id"])

    # Build a safe view dict (never expose claim_code_hash, qr_id raw token, phone, or internal notes)
    safe_student = {
        "student_id": student["student_id"],
        "name": student["name"],
        "branch": student["branch"],
        "year": student["year"],
        "section": student["section"],
        "status": student["status"],
        "status_reason": student.get("status_reason"),
        "receipt_no": student.get("receipt_no"),
        "scanned_at": student.get("scanned_at"),
    }

    wa_status_url = f"https://wa.me/{settings.help_whatsapp_number}?text=" + quote(
        f"Hi Renaissance '27 team, Student ID: {sid}, Status: {student['status']}. Need help with my pass."
    )

    resp = render(
        request,
        "my_pass.html",
        {
            "error": None,
            "student": safe_student,
            "qr_svg": qr_svg,
            "wa_url": wa_status_url,
            "form": form_echo,
        },
    )
    if qr_svg:
        set_pass_cookie(resp, sid, student["claim_code_hash"][:16])
    return resp


async def _get_verified_pass_student(request: Request) -> dict:
    """Validate temporary pass-session cookie before serving downloadable QR."""
    settings = get_settings()
    data = read_signed_data(request.cookies.get(settings.pass_cookie_name), max_age=60 * 15)
    if not data or data.get("scope") != "pass":
        raise HTTPException(status_code=401, detail="Please unlock your pass on /my-pass first.")
    db = get_db()
    student = await db.students.find_one({"student_id": data.get("sid")})
    if not student or not student.get("is_active", True):
        raise HTTPException(status_code=403, detail="Pass is not available.")
    if not (student.get("claim_code_hash") or "").startswith(data.get("ch", "NOPE")):
        raise HTTPException(status_code=401, detail="Claim code was reissued. Please sign in again.")
    if student["status"] != PassStatus.ACTIVE.value or not student.get("qr_id"):
        raise HTTPException(status_code=403, detail="Pass QR is locked until cash verification.")
    return student


@router.get("/my-pass/download")
async def download_pass_qr(request: Request):
    """Download the verified student's QR code as a crisp PNG file."""
    student = await _get_verified_pass_student(request)
    png_bytes = make_qr_png_bytes(student["qr_id"], scale=12)
    filename = f"Renaissance27-Pass-{student['student_id']}.png"
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/query")
async def query_form_page(request: Request, msg: str = ""):
    settings = get_settings()
    wa_url = f"https://wa.me/{settings.help_whatsapp_number}?text=" + quote(
        "Hi Renaissance '27 team, I need help with my pass."
    )
    return render(request, "query_form.html", {"error": None, "msg": msg, "wa_url": wa_url, "form": {}})


@router.post("/query", dependencies=[Depends(check_csrf_form)])
async def query_form_submit(
    request: Request,
    student_id: str = Form(""),
    name: str = Form(...),
    branch: str = Form(...),
    year: str = Form(...),
    email: str = Form(...),
    message: str = Form(...),
):
    """Create a help query. NEVER edits any student record directly."""
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    em = normalize_email(email)
    msg_clean = message.strip()
    wa_url = f"https://wa.me/{settings.help_whatsapp_number}?text=" + quote(
        f"Hi Renaissance '27 team, I submitted a query. Student ID: {sid or 'N/A'}"
    )

    if not msg_clean or len(msg_clean) < 5:
        return render(
            request,
            "query_form.html",
            {
                "error": "Please describe your issue briefly (at least 5 characters).",
                "msg": "",
                "wa_url": wa_url,
                "form": {"student_id": sid, "name": name, "branch": branch, "year": year, "email": em, "message": message},
            },
            status_code=400,
        )

    if not em or "@" not in em:
        return render(
            request,
            "query_form.html",
            {
                "error": "Please provide a valid email address so the team can follow up.",
                "msg": "",
                "wa_url": wa_url,
                "form": {"student_id": sid, "name": name, "branch": branch, "year": year, "email": em, "message": message},
            },
            status_code=400,
        )

    query_id = f"QRY-{secrets.token_hex(3).upper()}"
    await db.queries.insert_one(
        {
            "query_id": query_id,
            "source": "STUDENT",
            "student_id": sid or None,
            "name": name.strip(),
            "branch": branch.strip().upper(),
            "year": year.strip(),
            "email": em,
            "message": msg_clean,
            "status": QueryStatus.OPEN.value,
            "created_by": "public",
            "created_at": utc_now(),
            "resolved_by": None,
            "resolved_at": None,
            "resolution_note": None,
        }
    )
    await log_action(
        db,
        who="public",
        role="student",
        action="STUDENT_QUERY_CREATED",
        target_type="query",
        target_id=query_id,
        new_value={"student_id": sid or None, "email_valid_domain": is_valid_college_email(em, settings.allowed_email_domain)},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/query?msg=Query+{query_id}+submitted!+The+Tech+Team+will+review+it.", status_code=303)
