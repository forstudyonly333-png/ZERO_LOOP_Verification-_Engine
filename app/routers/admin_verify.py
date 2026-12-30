"""Verifier / Super Admin routes (/admin/verify): verify cash batches and unlock passes atomically."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pymongo import ReturnDocument

from app.audit import log_action
from app.config import get_settings
from app.database import get_db
from app.dependencies import check_csrf_form, get_client_ip, require_role
from app.models import BatchStatus, PassStatus, Role, normalize_id
from app.routers.teacher import _refresh_batch_totals
from app.security import generate_qr_token, utc_now
from app.templates_env import render

router = APIRouter(prefix="/admin/verify")


@router.get("")
async def verify_batches_list(
    request: Request,
    msg: str = "",
    err: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    batches = await db.batches.find({}).sort("opened_at", -1).to_list(length=200)
    # Refresh totals for non-verified batches so hold/revoke changes show accurately
    for b in batches:
        if b["status"] != BatchStatus.VERIFIED.value:
            await _refresh_batch_totals(db, b["batch_id"], settings.ticket_price)
    batches = await db.batches.find({}).sort("opened_at", -1).to_list(length=200)

    return render(
        request,
        "verify/list.html",
        {"staff": staff, "batches": batches, "msg": msg, "err": err},
    )


@router.get("/{batch_id}")
async def verify_batch_detail(
    request: Request,
    batch_id: str,
    msg: str = "",
    err: str = "",
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    batch = await db.batches.find_one({"batch_id": batch_id})
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    if batch["status"] != BatchStatus.VERIFIED.value:
        await _refresh_batch_totals(db, batch_id, settings.ticket_price)
        batch = await db.batches.find_one({"batch_id": batch_id})

    sids = batch.get("student_ids", [])
    students = []
    if sids:
        students = await db.students.find({"student_id": {"$in": sids}}).sort("student_id", 1).to_list(length=1000)

    eligible_students = [
        s for s in students if s.get("is_active", True) and s.get("status") == PassStatus.PENDING_VERIFICATION.value
    ]
    expected_amount = len(eligible_students) * settings.ticket_price

    return render(
        request,
        "verify/detail.html",
        {
            "staff": staff,
            "batch": batch,
            "students": students,
            "eligible_count": len(eligible_students),
            "expected_amount": expected_amount,
            "msg": msg,
            "err": err,
        },
    )


@router.post("/{batch_id}/unlock", dependencies=[Depends(check_csrf_form)])
async def verify_and_unlock_batch(
    request: Request,
    batch_id: str,
    counted_amount: int = Form(...),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    """
    Verify physically counted cash against eligible students in the batch.
    Only activates passes if counted_amount == eligible_count * TICKET_PRICE.
    Held or revoked students are skipped automatically.
    """
    db = get_db()
    settings = get_settings()

    batch = await db.batches.find_one({"batch_id": batch_id})
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    if batch["status"] == BatchStatus.VERIFIED.value:
        return RedirectResponse(url=f"/admin/verify/{batch_id}?err=Batch+is+already+verified.", status_code=303)

    sids = batch.get("student_ids", [])
    eligible_docs = await db.students.find(
        {
            "student_id": {"$in": sids},
            "is_active": True,
            "status": PassStatus.PENDING_VERIFICATION.value,
        }
    ).to_list(length=2000)

    eligible_count = len(eligible_docs)
    expected_amount = eligible_count * settings.ticket_price
    shortfall = expected_amount - int(counted_amount)

    if eligible_count == 0:
        return RedirectResponse(
            url=f"/admin/verify/{batch_id}?err=No+eligible+PENDING_VERIFICATION+students+in+this+batch.",
            status_code=303,
        )

    if counted_amount != expected_amount:
        # Store counted amount and shortfall for audit visibility, DO NOT unlock passes!
        await db.batches.update_one(
            {"batch_id": batch_id, "status": {"$in": [BatchStatus.OPEN.value, BatchStatus.CLOSED.value]}},
            {
                "$set": {
                    "eligible_count": eligible_count,
                    "expected_amount": expected_amount,
                    "counted_amount": int(counted_amount),
                    "shortfall": shortfall,
                }
            },
        )
        await log_action(
            db,
            who=staff["username"],
            role=staff["role"],
            action="BATCH_CASH_MISMATCH",
            target_type="batch",
            target_id=batch_id,
            new_value={
                "expected_amount": expected_amount,
                "counted_amount": int(counted_amount),
                "shortfall": shortfall,
            },
            reason="Counted cash did not match eligible students; passes kept locked",
            ip=get_client_ip(request),
        )
        return RedirectResponse(
            url=(
                f"/admin/verify/{batch_id}?err=Cash+mismatch:+expected+{expected_amount}+"
                f"for+{eligible_count}+eligible+students,+but+counted+{counted_amount}+(shortfall:+{shortfall}).+"
                "Put+unpaid+students+on+HOLD+first."
            ),
            status_code=303,
        )

    now = utc_now()
    # Atomic lock on batch: only one concurrent verify call can flip status to VERIFIED
    locked_batch = await db.batches.find_one_and_update(
        {
            "batch_id": batch_id,
            "status": {"$in": [BatchStatus.OPEN.value, BatchStatus.CLOSED.value]},
        },
        {
            "$set": {
                "status": BatchStatus.VERIFIED.value,
                "closed_at": batch.get("closed_at") or now,
                "eligible_count": eligible_count,
                "expected_amount": expected_amount,
                "counted_amount": int(counted_amount),
                "shortfall": 0,
                "verified_by": staff["username"],
                "verified_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not locked_batch:
        return RedirectResponse(url=f"/admin/verify/{batch_id}?err=Batch+was+already+verified.", status_code=303)

    unlocked_count = 0
    for student in eligible_docs:
        sid = student["student_id"]
        qr_token = generate_qr_token()
        res = await db.students.find_one_and_update(
            {
                "student_id": sid,
                "is_active": True,
                "status": PassStatus.PENDING_VERIFICATION.value,
            },
            {
                "$set": {
                    "status": PassStatus.ACTIVE.value,
                    "status_reason": None,
                    "qr_id": qr_token,
                    "verified_by": staff["username"],
                    "verified_at": now,
                    "has_history": True,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if res:
            unlocked_count += 1
            await log_action(
                db,
                who=staff["username"],
                role=staff["role"],
                action="PASS_ACTIVATED",
                target_type="student",
                target_id=sid,
                old_value={"status": PassStatus.PENDING_VERIFICATION.value},
                new_value={"status": PassStatus.ACTIVE.value, "batch_id": batch_id},
                ip=get_client_ip(request),
            )

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="BATCH_VERIFIED",
        target_type="batch",
        target_id=batch_id,
        old_value={"status": batch["status"]},
        new_value={
            "status": BatchStatus.VERIFIED.value,
            "unlocked_count": unlocked_count,
            "counted_amount": int(counted_amount),
            "shortfall": 0,
        },
        ip=get_client_ip(request),
    )

    return RedirectResponse(
        url=f"/admin/verify/{batch_id}?msg=Verified!+Unlocked+{unlocked_count}+passes+(₹{counted_amount:,}).",
        status_code=303,
    )


@router.post("/student/{student_id}/hold", dependencies=[Depends(check_csrf_form)])
async def hold_student(
    request: Request,
    student_id: str,
    reason: str = Form(...),
    batch_id: str = Form(""),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    reason_clean = reason.strip()
    if not reason_clean:
        dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/verify"
        return RedirectResponse(url=f"{dest}?err=Reason+is+required+to+put+a+pass+on+HOLD.", status_code=303)

    current = await db.students.find_one({"student_id": sid})
    if not current:
        raise HTTPException(status_code=404, detail="Student not found")

    old_status = current["status"]
    if old_status not in (PassStatus.PENDING_VERIFICATION.value, PassStatus.ACTIVE.value):
        dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/verify"
        return RedirectResponse(url=f"{dest}?err=Only+pending+or+active+passes+can+be+placed+on+HOLD.", status_code=303)

    await db.students.update_one(
        {"student_id": sid},
        {
            "$set": {
                "status": PassStatus.HOLD.value,
                "status_reason": reason_clean,
                "hold_from_status": old_status,
                "has_history": True,
                "updated_at": utc_now(),
            }
        },
    )
    if batch_id:
        await _refresh_batch_totals(db, batch_id, settings.ticket_price)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="PASS_HOLD",
        target_type="student",
        target_id=sid,
        old_value={"status": old_status},
        new_value={"status": PassStatus.HOLD.value},
        reason=reason_clean,
        ip=get_client_ip(request),
    )
    dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/people"
    return RedirectResponse(url=f"{dest}?msg={sid}+placed+on+HOLD.", status_code=303)


@router.post("/student/{student_id}/unhold", dependencies=[Depends(check_csrf_form)])
async def unhold_student(
    request: Request,
    student_id: str,
    batch_id: str = Form(""),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    """Return a HOLD student back to PENDING_VERIFICATION (re-verification required before QR)."""
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    updated = await db.students.find_one_and_update(
        {"student_id": sid, "status": PassStatus.HOLD.value},
        {
            "$set": {
                "status": PassStatus.PENDING_VERIFICATION.value,
                "status_reason": None,
                "hold_from_status": None,
                "updated_at": utc_now(),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/verify"
        return RedirectResponse(url=f"{dest}?err=Student+is+not+on+HOLD.", status_code=303)

    if batch_id:
        await _refresh_batch_totals(db, batch_id, settings.ticket_price)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="PASS_UNHOLD",
        target_type="student",
        target_id=sid,
        old_value={"status": PassStatus.HOLD.value},
        new_value={"status": PassStatus.PENDING_VERIFICATION.value},
        ip=get_client_ip(request),
    )
    dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/people"
    return RedirectResponse(url=f"{dest}?msg={sid}+returned+to+PENDING_VERIFICATION.", status_code=303)


@router.post("/student/{student_id}/revoke", dependencies=[Depends(check_csrf_form)])
async def revoke_student(
    request: Request,
    student_id: str,
    reason: str = Form(...),
    batch_id: str = Form(""),
    staff: dict = Depends(require_role(Role.SUPERADMIN)),
):
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)
    reason_clean = reason.strip()
    if not reason_clean:
        dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/verify"
        return RedirectResponse(url=f"{dest}?err=Reason+is+mandatory+to+revoke+a+pass.", status_code=303)

    current = await db.students.find_one({"student_id": sid})
    if not current:
        raise HTTPException(status_code=404, detail="Student not found")

    await db.students.update_one(
        {"student_id": sid},
        {
            "$set": {
                "status": PassStatus.REVOKED.value,
                "status_reason": reason_clean,
                "has_history": True,
                "updated_at": utc_now(),
            }
        },
    )
    if batch_id:
        await _refresh_batch_totals(db, batch_id, settings.ticket_price)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="PASS_REVOKED",
        target_type="student",
        target_id=sid,
        old_value={"status": current["status"]},
        new_value={"status": PassStatus.REVOKED.value},
        reason=reason_clean,
        ip=get_client_ip(request),
    )
    dest = f"/admin/verify/{batch_id}" if batch_id else "/admin/people"
    return RedirectResponse(url=f"{dest}?msg={sid}+pass+REVOKED.", status_code=303)
