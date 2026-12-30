"""Teacher Desk (Maker): lookup student, collect cash atomically, auto-batch, reissue code, query."""

import secrets
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.audit import log_action
from app.config import get_settings
from app.database import get_db
from app.dependencies import check_csrf_form, get_client_ip, require_role
from app.models import BatchStatus, PassStatus, QueryStatus, Role, make_batch_prefix, normalize_id
from app.security import generate_claim_code, generate_receipt_no, hash_claim_code, utc_now
from app.templates_env import render

router = APIRouter(prefix="/teacher")


async def _get_or_create_open_batch(db, teacher_username: str, year: int, section: str, day_label: str) -> dict:
    """
    Find the teacher's current OPEN batch for (year, section, day_label),
    or safely create a new one (e.g. Y1-SECC-D1, or Y1-SECC-D1-2 if taken).
    """
    query = {
        "teacher_username": teacher_username,
        "year": int(year),
        "section": normalize_id(section),
        "day_label": normalize_id(day_label),
        "status": BatchStatus.OPEN.value,
    }
    existing = await db.batches.find_one(query)
    if existing:
        return existing

    prefix = make_batch_prefix(year, section, day_label)
    suffix = 1
    while True:
        candidate_id = prefix if suffix == 1 else f"{prefix}-{suffix}"
        now = utc_now()
        doc = {
            "batch_id": candidate_id,
            "teacher_username": teacher_username,
            "year": int(year),
            "section": normalize_id(section),
            "day_label": normalize_id(day_label),
            "status": BatchStatus.OPEN.value,
            "student_ids": [],
            "student_count": 0,
            "eligible_count": 0,
            "expected_amount": 0,
            "counted_amount": None,
            "shortfall": None,
            "opened_at": now,
            "closed_at": None,
            "verified_by": None,
            "verified_at": None,
        }
        try:
            await db.batches.insert_one(doc)
            return doc
        except DuplicateKeyError:
            # Either another teacher/day took candidate_id OR a parallel click created our OPEN batch
            existing = await db.batches.find_one(query)
            if existing:
                return existing
            suffix += 1


async def _refresh_batch_totals(db, batch_id: str, ticket_price: int):
    """Recalculate student count and expected cash from current student records in the batch."""
    batch = await db.batches.find_one({"batch_id": batch_id})
    if not batch:
        return
    sids = batch.get("student_ids", [])
    if not sids:
        eligible_count = 0
    else:
        eligible_count = await db.students.count_documents(
            {
                "student_id": {"$in": sids},
                "is_active": True,
                "status": PassStatus.PENDING_VERIFICATION.value,
            }
        )
    await db.batches.update_one(
        {"batch_id": batch_id},
        {
            "$set": {
                "student_count": len(sids),
                "eligible_count": eligible_count,
                "expected_amount": eligible_count * ticket_price,
            }
        },
    )


@router.get("")
async def teacher_desk(
    request: Request,
    q: str = "",
    msg: str = "",
    err: str = "",
    staff: dict = Depends(require_role(Role.TEACHER)),
):
    db = get_db()
    settings = get_settings()
    search_id = normalize_id(q)
    student = None
    search_error = None

    if search_id:
        student = await db.students.find_one({"student_id": search_id})
        if not student:
            search_error = f"No student found with Student ID '{search_id}'."

    # Teacher's summary stats (only their own collections)
    my_entries_count = await db.cash_entries.count_documents(
        {"collected_by": staff["username"], "type": "COLLECTION"}
    )
    my_cash_agg = await db.cash_entries.aggregate(
        [
            {"$match": {"collected_by": staff["username"], "type": "COLLECTION"}},
            {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
        ]
    )
    my_cash_list = await my_cash_agg.to_list(length=1)
    my_total_cash = my_cash_list[0]["total"] if my_cash_list else 0

    batches = await db.batches.find({"teacher_username": staff["username"]}).sort("opened_at", -1).to_list(length=50)
    my_recent = (
        await db.cash_entries.find({"collected_by": staff["username"], "type": "COLLECTION"})
        .sort("collected_at", -1)
        .limit(15)
        .to_list(length=15)
    )

    return render(
        request,
        "teacher/desk.html",
        {
            "staff": staff,
            "q": search_id,
            "student": student,
            "search_error": search_error,
            "my_entries_count": my_entries_count,
            "my_total_cash": my_total_cash,
            "batches": batches,
            "my_recent": my_recent,
            "msg": msg,
            "err": err,
        },
    )


@router.post("/collect", dependencies=[Depends(check_csrf_form)])
async def collect_cash(
    request: Request,
    student_id: str = Form(...),
    staff: dict = Depends(require_role(Role.TEACHER)),
):
    """
    ATOMIC cash collection:
    One conditional find_one_and_update guarantees two simultaneous requests
    can NEVER charge the same student twice.
    """
    db = get_db()
    settings = get_settings()
    sid = normalize_id(student_id)

    # First read basic student info to find their group (year/section) for batching
    preview = await db.students.find_one({"student_id": sid})
    if not preview:
        return RedirectResponse(url=f"/teacher?q={sid}&err=Student+not+found", status_code=303)
    if not preview.get("is_active", True):
        return RedirectResponse(url=f"/teacher?q={sid}&err=Student+account+is+deactivated", status_code=303)

    batch = await _get_or_create_open_batch(
        db,
        teacher_username=staff["username"],
        year=preview["year"],
        section=preview["section"],
        day_label=settings.fest_day_label,
    )

    claim_code = generate_claim_code()
    code_hash = hash_claim_code(sid, claim_code)
    receipt_no = generate_receipt_no(sid)
    now = utc_now()

    # ATOMIC UPDATE: only succeeds if student is still active AND status == NOT_PAID
    updated = await db.students.find_one_and_update(
        {
            "student_id": sid,
            "is_active": True,
            "status": PassStatus.NOT_PAID.value,
        },
        {
            "$set": {
                "status": PassStatus.PENDING_VERIFICATION.value,
                "status_reason": None,
                "claim_code_hash": code_hash,
                "claim_issued_at": now,
                "receipt_no": receipt_no,
                "current_batch_id": batch["batch_id"],
                "collected_by": staff["username"],
                "collected_at": now,
                "has_history": True,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated:
        return RedirectResponse(
            url=f"/teacher?q={sid}&err=Cash+already+collected+or+student+is+not+eligible+(status+changed).",
            status_code=303,
        )

    # Record immutable payment ledger row
    await db.cash_entries.insert_one(
        {
            "receipt_no": receipt_no,
            "student_id": sid,
            "roll_no": updated["roll_no"],
            "name": updated["name"],
            "amount": settings.ticket_price,
            "batch_id": batch["batch_id"],
            "collected_by": staff["username"],
            "collected_at": now,
            "claim_code_hash": code_hash,
            "type": "COLLECTION",
        }
    )

    # Add student to the open batch & recalculate expected cash
    await db.batches.update_one(
        {"batch_id": batch["batch_id"]},
        {"$addToSet": {"student_ids": sid}},
    )
    await _refresh_batch_totals(db, batch["batch_id"], settings.ticket_price)

    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="CASH_COLLECTED",
        target_type="student",
        target_id=sid,
        old_value={"status": PassStatus.NOT_PAID.value},
        new_value={
            "status": PassStatus.PENDING_VERIFICATION.value,
            "batch_id": batch["batch_id"],
            "receipt_no": receipt_no,
            "amount": settings.ticket_price,
        },
        ip=get_client_ip(request),
    )

    # Show claim code ONCE on the receipt page (plain code is never stored in DB)
    return render(
        request,
        "teacher/receipt.html",
        {
            "staff": staff,
            "student": updated,
            "claim_code": claim_code,
            "receipt_no": receipt_no,
            "batch_id": batch["batch_id"],
            "amount": settings.ticket_price,
            "is_reissue": False,
        },
    )


@router.post("/reissue-code", dependencies=[Depends(check_csrf_form)])
async def teacher_reissue_code(
    request: Request,
    student_id: str = Form(...),
    staff: dict = Depends(require_role(Role.TEACHER)),
):
    """After checking the student's physical ID card, issue a new claim code (old stops working)."""
    db = get_db()
    settings = get_settings()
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
        {
            "$set": {
                "claim_code_hash": new_hash,
                "claim_issued_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return RedirectResponse(url=f"/teacher?q={sid}&err=Cannot+reissue+code+for+this+student+status.", status_code=303)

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
        old_value={"claim_code_hash": "[old-hash-invalidated]"},
        new_value={"claim_code_hash": "[new-hash-set]"},
        reason="Lost claim code; verified physical ID card",
        ip=get_client_ip(request),
    )

    return render(
        request,
        "teacher/receipt.html",
        {
            "staff": staff,
            "student": updated,
            "claim_code": new_code,
            "receipt_no": updated.get("receipt_no") or "REISSUED",
            "batch_id": updated.get("current_batch_id") or "—",
            "amount": settings.ticket_price,
            "is_reissue": True,
        },
    )


@router.post("/batches/{batch_id}/close", dependencies=[Depends(check_csrf_form)])
async def close_batch(
    request: Request,
    batch_id: str,
    staff: dict = Depends(require_role(Role.TEACHER)),
):
    db = get_db()
    settings = get_settings()
    now = utc_now()
    updated = await db.batches.find_one_and_update(
        {
            "batch_id": batch_id,
            "teacher_username": staff["username"],
            "status": BatchStatus.OPEN.value,
        },
        {"$set": {"status": BatchStatus.CLOSED.value, "closed_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Open batch not found for your account.")

    await _refresh_batch_totals(db, batch_id, settings.ticket_price)
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="BATCH_CLOSED",
        target_type="batch",
        target_id=batch_id,
        old_value={"status": BatchStatus.OPEN.value},
        new_value={"status": BatchStatus.CLOSED.value, "student_count": updated.get("student_count", 0)},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/teacher?msg=Batch+{batch_id}+closed.+New+entries+will+start+a+new+batch.", status_code=303)


@router.post("/query", dependencies=[Depends(check_csrf_form)])
async def teacher_flag_query(
    request: Request,
    student_id: str = Form(""),
    message: str = Form(...),
    staff: dict = Depends(require_role(Role.TEACHER)),
):
    db = get_db()
    sid = normalize_id(student_id)
    text = message.strip()
    if not text:
        return RedirectResponse(url="/teacher?err=Please+enter+a+query+message", status_code=303)

    query_id = f"QRY-{secrets.token_hex(3).upper()}"
    await db.queries.insert_one(
        {
            "query_id": query_id,
            "source": "TEACHER",
            "student_id": sid or None,
            "name": staff["name"],
            "branch": None,
            "year": None,
            "email": None,
            "message": text,
            "status": QueryStatus.OPEN.value,
            "created_by": staff["username"],
            "created_at": utc_now(),
            "resolved_by": None,
            "resolved_at": None,
            "resolution_note": None,
        }
    )
    await log_action(
        db,
        who=staff["username"],
        role=staff["role"],
        action="TEACHER_QUERY_CREATED",
        target_type="query",
        target_id=query_id,
        new_value={"student_id": sid or None, "message": text},
        ip=get_client_ip(request),
    )
    return RedirectResponse(url=f"/teacher?q={sid}&msg=Query+{query_id}+sent+to+Tech+Team.", status_code=303)
