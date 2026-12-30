"""Super Admin routes: dashboard, Excel import, queries, people management, audit log, backup export."""

from datetime import timedelta
import json
import secrets
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from app.audit import log_action
from app.config import get_settings
from app.database import get_db
from app.dependencies import check_csrf_form, get_client_ip, require_role
from app.excel_utils import build_backup_workbook, parse_and_validate_excel
from app.models import (
    PassStatus,
    QueryStatus,
    Role,
    StudentCreate,
    is_valid_college_email,
    normalize_email,
    normalize_id,
)
from app.security import generate_claim_code, generate_receipt_no, hash_claim_code, hash_password, utc_now
from app.templates_env import render

router = APIRouter(prefix="/admin")


# ---------------------------------------------------------------------------
# 1. Dashboard
# ---------------------------------------------------------------------------

@router.get("")
async def admin_dashboard(
    request: Request,
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()

    total_students = await db.students.count_documents({"is_active": True})
    pending_verification = await db.students.count_documents(
        {"is_active": True, "status": PassStatus.PENDING_VERIFICATION.value}
    )
    active_passes = await db.students.count_documents({"is_active": True, "status": PassStatus.ACTIVE.value})
    hold_count = await db.students.count_documents({"is_active": True, "status": PassStatus.HOLD.value})
    revoked_count = await db.students.count_documents({"is_active": True, "status": PassStatus.REVOKED.value})
    open_queries = await db.queries.count_documents({"status": QueryStatus.OPEN.value})
    entered_count = await db.students.count_documents({"scanned_at": {"$ne": None}})

    # Teacher-wise cash totals from immutable cash_entries ledger
    teacher_agg = await db.cash_entries.aggregate(
        [
            {"$match": {"type": "COLLECTION"}},
            {
                "$group": {
                    "_id": "$collected_by",
                    "students": {"$sum": 1},
                    "total_cash": {"$sum": "$amount"},
                }
            },
            {"$sort": {"total_cash": -1}},
        ]
    )
    teacher_totals = await teacher_agg.to_list(length=100)

    # Map teacher names
    staff_docs = await db.staff.find({}, {"username": 1, "name": 1, "role": 1, "is_active": 1}).to_list(length=200)
    staff_names = {s["username"]: s["name"] for s in staff_docs}
    for row in teacher_totals:
        row["name"] = staff_names.get(row["_id"], row["_id"])

    recent_logs = await db.audit_log.find({}).sort("when", -1).limit(12).to_list(length=12)

    return render(
        request,
        "admin/dashboard.html",
        {
            "staff": staff,
            "stats": {
                "total_students": total_students,
                "pending_verification": pending_verification,
                "active_passes": active_passes,
                "hold_count": hold_count,
                "revoked_count": revoked_count,
                "open_queries": open_queries,
                "entered_count": entered_count,
            },
            "teacher_totals": teacher_totals,
            "recent_logs": recent_logs,
        },
    )


# ---------------------------------------------------------------------------
# 2. Master Excel Upload & Preview (safe: never overwrites payment/scan data)
# ---------------------------------------------------------------------------

@router.get("/import")
async def import_page(
    request: Request,
    msg: str = "",
    err: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    return render(
        request,
        "admin/import.html",
        {"staff": staff, "preview": None, "preview_id": None, "msg": msg, "err": err},
    )


@router.post("/import/preview", dependencies=[Depends(check_csrf_form)])
async def import_preview(
    request: Request,
    excel_file: UploadFile = File(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()

    if not excel_file.filename or not excel_file.filename.lower().endswith(".xlsx"):
        return render(
            request,
            "admin/import.html",
            {"staff": staff, "preview": None, "preview_id": None, "msg": "", "err": "Please upload a valid .xlsx Excel file."},
            status_code=400,
        )

    data = await excel_file.read()
    if len(data) > 15 * 1024 * 1024:
        return render(
            request,
            "admin/import.html",
            {"staff": staff, "preview": None, "preview_id": None, "msg": "", "err": "File too large (max 15 MB)."},
            status_code=400,
        )

    preview = await parse_and_validate_excel(data, db, allowed_domain=settings.allowed_email_domain)
    if preview["error"]:
        return render(
            request,
            "admin/import.html",
            {"staff": staff, "preview": None, "preview_id": None, "msg": "", "err": preview["error"]},
            status_code=400,
        )

    preview_id = f"IMP-{secrets.token_hex(6).upper()}"
    await db.import_previews.insert_one(
        {
            "preview_id": preview_id,
            "created_by": staff["username"],
            "valid_rows": preview["valid_rows"],
            "bad_rows_count": len(preview["bad_rows"]),
            "expires_at": utc_now() + timedelta(minutes=30),
        }
    )

    return render(
        request,
        "admin/import.html",
        {
            "staff": staff,
            "preview": preview,
            "preview_id": preview_id,
            "msg": "",
            "err": "",
        },
    )


@router.post("/import/confirm", dependencies=[Depends(check_csrf_form)])
async def import_confirm(
    request: Request,
    preview_id: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    cache = await db.import_previews.find_one_and_delete(
        {"preview_id": preview_id, "created_by": staff["username"]}
    )
    if not cache:
        return RedirectResponse(url="/admin/import?err=Preview+expired+or+already+imported.+Please+upload+again.", status_code=303)

    valid_rows = cache.get("valid_rows", [])
    inserted = 0
    updated = 0
    skipped = 0
    now = utc_now()

    for row in valid_rows:
        sid = row["student_id"]
        existing = await db.students.find_one({"student_id": sid})
        try:
            if not existing:
                await db.students.insert_one(
                    {
                        "student_id": sid,
                        "roll_no": row["roll_no"],
                        "name": row["name"],
                        "branch": row["branch"],
                        "year": int(row["year"]),
                        "section": row["section"],
                        "phone": row["phone"],
                        "email": row["email"],
                        "status": PassStatus.NOT_PAID.value,
                        "status_reason": None,
                        "hold_from_status": None,
                        "claim_code_hash": None,
                        "receipt_no": None,
                        "claim_issued_at": None,
                        "qr_id": None,
                        "current_batch_id": None,
                        "collected_by": None,
                        "collected_at": None,
                        "verified_by": None,
                        "verified_at": None,
                        "scanned_at": None,
                        "scanned_by": None,
                        "has_history": False,
                        "is_active": True,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                inserted += 1
            else:
                # Re-upload updates ONLY profile fields — NEVER payment, claim code, QR, or scan fields!
                await db.students.update_one(
                    {"student_id": sid},
                    {
                        "$set": {
                            "roll_no": row["roll_no"],
                            "name": row["name"],
                            "branch": row["branch"],
                            "year": int(row["year"]),
                            "section": row["section"],
                            "phone": row["phone"],
                            "email": row["email"],
                            "updated_at": now,
                        }
                    },
                )
                updated += 1
        except DuplicateKeyError:
            skipped += 1

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="EXCEL_IMPORT_CONFIRMED",
        target_type="import",
        target_id=preview_id,
        new_value={
            "inserted": inserted,
            "updated_profile_only": updated,
            "skipped_conflict": skipped,
            "rejected_in_preview": cache.get("bad_rows_count", 0),
        },
        ip=get_client_ip(request),
    )
    return RedirectResponse(
        url=(
            f"/admin/import?msg=Import+complete:+{inserted}+added,+{updated}+profile+updated,+"
            f"{skipped}+skipped.+Invalid+rows+were+not+imported."
        ),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 3. Queries
# ---------------------------------------------------------------------------

@router.get("/queries")
async def queries_list(
    request: Request,
    msg: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    queries = await db.queries.find({}).sort("created_at", -1).to_list(length=300)
    return render(request, "admin/queries.html", {"staff": staff, "queries": queries, "msg": msg})


@router.post("/queries/{query_id}/resolve", dependencies=[Depends(check_csrf_form)])
async def resolve_query(
    request: Request,
    query_id: str,
    resolution_note: str = Form("Resolved"),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    now = utc_now()
    await db.queries.update_one(
        {"query_id": query_id},
        {
            "$set": {
                "status": QueryStatus.RESOLVED.value,
                "resolved_by": staff["username"],
                "resolved_at": now,
                "resolution_note": resolution_note.strip() or "Resolved",
            }
        },
    )
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="QUERY_RESOLVED",
        target_type="query",
        target_id=query_id,
        new_value={"status": QueryStatus.RESOLVED.value, "note": resolution_note.strip()},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/queries?msg=Query+{query_id}+marked+resolved.", status_code=303)


# ---------------------------------------------------------------------------
# 4. People Management (safe delete, restore, bulk preview + typed count)
# ---------------------------------------------------------------------------

@router.get("/people")
async def people_page(
    request: Request,
    q: str = "",
    status_filter: str = "",
    show_inactive: str = "",
    msg: str = "",
    err: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    query: dict = {}
    if not show_inactive:
        query["is_active"] = True
    if status_filter:
        query["status"] = status_filter
    if q.strip():
        needle = q.strip()
        query["$or"] = [
            {"student_id": {"$regex": needle, "$options": "i"}},
            {"roll_no": {"$regex": needle, "$options": "i"}},
            {"name": {"$regex": needle, "$options": "i"}},
            {"email": {"$regex": needle, "$options": "i"}},
        ]

    students = await db.students.find(query).sort("student_id", 1).limit(200).to_list(length=200)
    staff_list = await db.staff.find({}, {"password_hash": 0}).sort("username", 1).to_list(length=200)
    active_superadmins = sum(1 for s in staff_list if s.get("role") == Role.SUPERADMIN.value and s.get("is_active", False))

    return render(
        request,
        "admin/people.html",
        {
            "staff": staff,
            "students": students,
            "staff_list": staff_list,
            "active_superadmins": active_superadmins,
            "q": q,
            "status_filter": status_filter,
            "show_inactive": show_inactive,
            "bulk_preview": None,
            "msg": msg,
            "err": err,
        },
    )


@router.post("/people/students", dependencies=[Depends(check_csrf_form)])
async def add_student(
    request: Request,
    student_id: str = Form(...),
    roll_no: str = Form(...),
    name: str = Form(...),
    branch: str = Form(...),
    year: int = Form(...),
    section: str = Form(...),
    phone: str = Form(...),
    email: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    try:
        data = StudentCreate(
            student_id=student_id,
            roll_no=roll_no,
            name=name,
            branch=branch,
            year=year,
            section=section,
            phone=phone,
            email=email,
        )
    except ValidationError as exc:
        return RedirectResponse(url=f"/admin/people?err={exc.errors()[0]['msg']}", status_code=303)

    if not is_valid_college_email(data.email, settings.allowed_email_domain):
        return RedirectResponse(
            url=f"/admin/people?err=Email+must+end+exactly+in+{settings.allowed_email_domain}",
            status_code=303,
        )

    now = utc_now()
    try:
        await db.students.insert_one(
            {
                **data.model_dump(),
                "branch": data.branch.upper(),
                "status": PassStatus.NOT_PAID.value,
                "status_reason": None,
                "hold_from_status": None,
                "claim_code_hash": None,
                "receipt_no": None,
                "claim_issued_at": None,
                "qr_id": None,
                "current_batch_id": None,
                "collected_by": None,
                "collected_at": None,
                "verified_by": None,
                "verified_at": None,
                "scanned_at": None,
                "scanned_by": None,
                "has_history": False,
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            }
        )
    except DuplicateKeyError:
        return RedirectResponse(url="/admin/people?err=Student+ID+or+Roll+No.+already+exists.", status_code=303)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STUDENT_ADDED",
        target_type="student",
        target_id=data.student_id,
        new_value=data.model_dump(),
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?msg=Added+student+{data.student_id}.", status_code=303)


@router.post("/people/students/{student_id}/edit", dependencies=[Depends(check_csrf_form)])
async def edit_student(
    request: Request,
    student_id: str,
    name: str = Form(...),
    branch: str = Form(...),
    year: int = Form(...),
    section: str = Form(...),
    phone: str = Form(...),
    email: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    current = await db.students.find_one({"student_id": sid})
    if not current:
        raise HTTPException(status_code=404, detail="Student not found")

    em = normalize_email(email)
    if not is_valid_college_email(em, settings.allowed_email_domain):
        return RedirectResponse(
            url=f"/admin/people?q={sid}&err=Email+must+end+exactly+in+{settings.allowed_email_domain}",
            status_code=303,
        )

    new_vals = {
        "name": " ".join(name.strip().split()),
        "branch": branch.strip().upper(),
        "year": int(year),
        "section": normalize_id(section),
        "phone": phone.strip(),
        "email": em,
        "updated_at": utc_now(),
    }
    old_vals = {k: current.get(k) for k in ("name", "branch", "year", "section", "phone", "email")}

    await db.students.update_one({"student_id": sid}, {"$set": new_vals})
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STUDENT_EDITED",
        target_type="student",
        target_id=sid,
        old_value=old_vals,
        new_value={k: new_vals[k] for k in old_vals},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?q={sid}&msg=Updated+{sid}+details.", status_code=303)


@router.post("/people/students/{student_id}/reissue-code", dependencies=[Depends(check_csrf_form)])
async def admin_reissue_code(
    request: Request,
    student_id: str,
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    sid = normalize_id(student_id)
    new_code = generate_claim_code()
    new_hash = hash_claim_code(sid, new_code)
    now = utc_now()

    updated = await db.students.find_one_and_update(
        {
            "student_id": sid,
            "is_active": True,
            "status": {"$in": [PassStatus.PENDING_VERIFICATION.value, PassStatus.ACTIVE.value, PassStatus.HOLD.value]},
        },
        {"$set": {"claim_code_hash": new_hash, "claim_issued_at": now, "updated_at": now}},
    )
    if not updated:
        return RedirectResponse(url=f"/admin/people?q={sid}&err=Cannot+reissue+code+for+unpaid+or+revoked+student.", status_code=303)

    await db.cash_entries.insert_one(
        {
            "receipt_no": generate_receipt_no(sid),
            "student_id": sid,
            "roll_no": updated["roll_no"],
            "name": updated["name"],
            "amount": 0,
            "batch_id": updated.get("current_batch_id"),
            "collected_by": staff["username"],
            "collected_at": now,
            "claim_code_hash": new_hash,
            "type": "CODE_REISSUE",
        }
    )
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="CLAIM_CODE_REISSUED",
        target_type="student",
        target_id=sid,
        reason="Super admin reissued lost claim code after ID check",
        ip=get_client_ip(request),
    )
    return RedirectResponse(
        url=f"/admin/people?q={sid}&msg=New+claim+code+for+{sid}:+{new_code}+(shown+once!+Old+code+stopped+working.)",
        status_code=303,
    )


async def _classify_bulk_ids(db, raw_ids: list[str]) -> dict:
    """Split IDs into permanent delete (no history), deactivate (has history), or skipped."""
    clean_ids = []
    seen = set()
    for item in raw_ids:
        sid = normalize_id(item)
        if sid and sid not in seen:
            seen.add(sid)
            clean_ids.append(sid)

    will_delete = []
    will_deactivate = []
    will_skip = []

    for sid in clean_ids:
        stu = await db.students.find_one({"student_id": sid})
        if not stu:
            will_skip.append({"student_id": sid, "reason": "Not found"})
            continue
        if not stu.get("is_active", True):
            will_skip.append({"student_id": sid, "reason": "Already deactivated"})
            continue
        # Check immutable history: cash_entries OR has_history flag OR scanned_at OR non-NOT_PAID status
        cash_count = await db.cash_entries.count_documents({"student_id": sid})
        has_history = (
            stu.get("has_history", False)
            or stu.get("scanned_at") is not None
            or stu.get("status") != PassStatus.NOT_PAID.value
            or cash_count > 0
        )
        if has_history:
            will_deactivate.append({"student_id": sid, "name": stu["name"], "status": stu["status"]})
        else:
            will_delete.append({"student_id": sid, "name": stu["name"], "status": stu["status"]})

    return {
        "will_delete": will_delete,
        "will_deactivate": will_deactivate,
        "will_skip": will_skip,
        "actionable_count": len(will_delete) + len(will_deactivate),
    }


@router.post("/people/students/bulk-delete-preview", dependencies=[Depends(check_csrf_form)])
async def bulk_delete_preview(
    request: Request,
    ids_text: str = Form(""),
    selected_ids: list[str] = Form(default=[]),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    combined = list(selected_ids)
    for token in ids_text.replace(",", "\n").splitlines():
        if token.strip():
            combined.append(token.strip())

    preview = await _classify_bulk_ids(db, combined)
    students = await db.students.find({"is_active": True}).sort("student_id", 1).limit(200).to_list(length=200)
    staff_list = await db.staff.find({}, {"password_hash": 0}).sort("username", 1).to_list(length=200)
    active_superadmins = sum(1 for s in staff_list if s.get("role") == Role.SUPERADMIN.value and s.get("is_active", False))

    return render(
        request,
        "admin/people.html",
        {
            "staff": staff,
            "students": students,
            "staff_list": staff_list,
            "active_superadmins": active_superadmins,
            "q": "",
            "status_filter": "",
            "show_inactive": "",
            "bulk_preview": preview,
            "bulk_ids_json": json.dumps(combined),
            "msg": "",
            "err": "",
        },
    )


@router.post("/people/students/bulk-delete-confirm", dependencies=[Depends(check_csrf_form)])
async def bulk_delete_confirm(
    request: Request,
    bulk_ids_json: str = Form(...),
    confirm_count: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    try:
        raw_ids = json.loads(bulk_ids_json)
    except json.JSONDecodeError:
        return RedirectResponse(url="/admin/people?err=Invalid+bulk+selection.", status_code=303)

    plan = await _classify_bulk_ids(db, raw_ids)
    expected = plan["actionable_count"]
    if confirm_count.strip() != str(expected):
        return RedirectResponse(
            url=f"/admin/people?err=Confirmation+mismatch:+please+type+{expected}+to+confirm+removal.",
            status_code=303,
        )

    now = utc_now()
    for item in plan["will_delete"]:
        sid = item["student_id"]
        await db.students.delete_one({"student_id": sid, "has_history": False, "scanned_at": None})
        await log_action(
            db,
            who=staff["username"],
            role=staff["role"],
            action="STUDENT_PERMANENT_DELETE",
            target_type="student",
            target_id=sid,
            old_value=item,
            reason="No payment or scan history",
            ip=get_client_ip(request),
        )

    for item in plan["will_deactivate"]:
        sid = item["student_id"]
        await db.students.update_one(
            {"student_id": sid},
            {"$set": {"is_active": False, "updated_at": now}},
        )
        await log_action(
            db,
            who=staff["username"],
            role=staff["role"],
            action="STUDENT_DEACTIVATED",
            target_type="student",
            target_id=sid,
            old_value={"is_active": True, "status": item["status"]},
            new_value={"is_active": False},
            reason="Has payment/scan history; preserved safely",
            ip=get_client_ip(request),
        )

    return RedirectResponse(
        url=(
            f"/admin/people?msg=Removed:+{len(plan['will_delete'])}+deleted,+{len(plan['will_deactivate'])}+"
            f"deactivated+(history+preserved),+{len(plan['will_skip'])}+skipped."
        ),
        status_code=303,
    )


@router.post("/people/students/restore", dependencies=[Depends(check_csrf_form)])
async def restore_student(
    request: Request,
    student_id: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    sid = normalize_id(student_id)
    await db.students.update_one({"student_id": sid}, {"$set": {"is_active": True, "updated_at": utc_now()}})
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STUDENT_RESTORED",
        target_type="student",
        target_id=sid,
        old_value={"is_active": False},
        new_value={"is_active": True},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?q={sid}&msg=Restored+{sid}.", status_code=303)


@router.post("/people/staff", dependencies=[Depends(check_csrf_form)])
async def add_staff(
    request: Request,
    username: str = Form(...),
    name: str = Form(...),
    role: str = Form(...),
    password: str = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    uname = username.strip().lower()
    if role not in {r.value for r in Role}:
        return RedirectResponse(url="/admin/people?err=Invalid+role.", status_code=303)
    if len(password) < 6:
        return RedirectResponse(url="/admin/people?err=Password+must+be+at+least+6+characters.", status_code=303)

    now = utc_now()
    try:
        await db.staff.insert_one(
            {
                "username": uname,
                "name": name.strip(),
                "role": role,
                "password_hash": hash_password(password),
                "is_active": True,
                "session_version": 1,
                "created_at": now,
                "updated_at": now,
            }
        )
    except DuplicateKeyError:
        return RedirectResponse(url=f"/admin/people?err=Staff+username+{uname}+already+exists.", status_code=303)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STAFF_ADDED",
        target_type="staff",
        target_id=uname,
        new_value={"name": name.strip(), "role": role},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?msg=Added+staff+{uname}+({role}).", status_code=303)


@router.post("/people/staff/{username}/deactivate", dependencies=[Depends(check_csrf_form)])
async def deactivate_staff(
    request: Request,
    username: str,
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    uname = username.strip().lower()
    target = await db.staff.find_one({"username": uname})
    if not target:
        return RedirectResponse(url="/admin/people?err=Staff+account+not+found.", status_code=303)

    if target["role"] == Role.SUPERADMIN.value and target.get("is_active", False):
        active_supers = await db.staff.count_documents({"role": Role.SUPERADMIN.value, "is_active": True})
        if active_supers <= 1:
            return RedirectResponse(
                url="/admin/people?err=Blocked:+Cannot+deactivate+the+last+active+super+admin.",
                status_code=303,
            )

    # Bump session_version so the deactivated staff member is logged out IMMEDIATELY
    await db.staff.update_one(
        {"username": uname},
        {"$set": {"is_active": False, "updated_at": utc_now()}, "$inc": {"session_version": 1}},
    )
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STAFF_DEACTIVATED",
        target_type="staff",
        target_id=uname,
        old_value={"is_active": True},
        new_value={"is_active": False},
        reason="Past cash records preserved; active sessions revoked",
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?msg=Deactivated+{uname}.+Sessions+revoked.", status_code=303)


@router.post("/people/staff/{username}/restore", dependencies=[Depends(check_csrf_form)])
async def restore_staff(
    request: Request,
    username: str,
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    uname = username.strip().lower()
    await db.staff.update_one({"username": uname}, {"$set": {"is_active": True, "updated_at": utc_now()}})
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="STAFF_RESTORED",
        target_type="staff",
        target_id=uname,
        old_value={"is_active": False},
        new_value={"is_active": True},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/admin/people?msg=Restored+staff+{uname}.", status_code=303)


# ---------------------------------------------------------------------------
# 5. Audit log & Event-Day Backup Export
# ---------------------------------------------------------------------------

@router.get("/audit")
async def audit_log_page(
    request: Request,
    q: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    filt = {}
    if q.strip():
        needle = q.strip()
        filt["$or"] = [
            {"who": {"$regex": needle, "$options": "i"}},
            {"action": {"$regex": needle, "$options": "i"}},
            {"target_id": {"$regex": needle, "$options": "i"}},
        ]
    logs = await db.audit_log.find(filt).sort("when", -1).limit(300).to_list(length=300)
    return render(request, "admin/audit.html", {"staff": staff, "logs": logs, "q": q})


@router.get("/backup/export")
async def export_backup(
    request: Request,
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    data = {
        "students": await db.students.find({}).to_list(length=20000),
        "batches": await db.batches.find({}).to_list(length=5000),
        "cash_entries": await db.cash_entries.find({}).to_list(length=20000),
        "queries": await db.queries.find({}).to_list(length=5000),
        "audit_log": await db.audit_log.find({}).sort("when", -1).to_list(length=20000),
    }
    xlsx_bytes = build_backup_workbook(data)
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="BACKUP_EXPORTED",
        target_type="backup",
        target_id="full_xlsx",
        new_value={k: len(v) for k, v in data.items()},
        ip=get_client_ip(request),
    )
    stamp = utc_now().strftime("%Y%m%d-%H%M")
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="renaissance27-backup-{stamp}.xlsx"'},
    )
