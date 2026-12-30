"""Gate Entry routes (role appadmin): mobile QR scanner + Student ID fallback with atomic checks."""

from fastapi import APIRouter, Depends, Request
from pymongo import ReturnDocument

from app.audit import log_action
from app.database import get_db
from app.dependencies import check_csrf_header, get_client_ip, require_role
from app.models import GateLookupRequest, GateScanRequest, PassStatus, Role, normalize_id
from app.security import utc_now
from app.templates_env import format_ist, render

router = APIRouter()


def _student_badge(doc: dict) -> dict:
    """Minimal info needed by gate volunteer to match physical college ID card."""
    return {
        "student_id": doc["student_id"],
        "name": doc["name"],
        "branch": doc["branch"],
        "year": doc["year"],
        "section": doc["section"],
    }


async def _atomic_admit(db, *, filter_key: dict, staff: dict, method: str, ip: str) -> dict:
    """
    Single atomic find_one_and_update ensures two gate phones scanning at the
    same millisecond produce EXACTLY ONE GREEN entry.
    """
    now = utc_now()
    admitted = await db.students.find_one_and_update(
        {
            **filter_key,
            "is_active": True,
            "status": PassStatus.ACTIVE.value,
            "scanned_at": None,
        },
        {
            "$set": {
                "scanned_at": now,
                "scanned_by": staff["username"],
                "has_history": True,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if admitted:
        await log_action(
            db,
            who=staff["username"],
            role=staff["role"],
            action="GATE_ENTRY_ALLOWED",
            target_type="student",
            target_id=admitted["student_id"],
            old_value={"scanned_at": None},
            new_value={"scanned_at": now.isoformat(), "scanned_by": staff["username"], "method": method},
            ip=ip,
        )
        return {
            "result": "ALLOW",
            "title": "ALLOW ENTRY",
            "message": "Match student face and details with physical JECRC ID card.",
            "student": _student_badge(admitted),
            "scanned_at": format_ist(now),
        }

    # Not admitted — inspect current record to show the EXACT clear status screen
    existing = await db.students.find_one(filter_key)
    if not existing:
        return {
            "result": "INVALID",
            "title": "INVALID PASS",
            "message": "No student pass matches this QR / ID.",
            "student": None,
        }

    if not existing.get("is_active", True):
        return {
            "result": "DEACTIVATED",
            "title": "ACCOUNT DEACTIVATED",
            "message": "This student record has been deactivated. Send to Tech Team desk.",
            "student": _student_badge(existing),
        }

    st = existing.get("status")
    if st == PassStatus.REVOKED.value:
        return {
            "result": "REVOKED",
            "title": "PASS REVOKED",
            "message": existing.get("status_reason") or "Revoked by Tech Team. Do not allow entry.",
            "student": _student_badge(existing),
        }
    if st == PassStatus.HOLD.value:
        return {
            "result": "HOLD",
            "title": "PASS ON HOLD",
            "message": existing.get("status_reason") or "Cash or verification issue. Send to Tech Team desk.",
            "student": _student_badge(existing),
        }
    if st in (PassStatus.NOT_PAID.value, PassStatus.PENDING_VERIFICATION.value):
        return {
            "result": "NOT_VERIFIED",
            "title": "NOT VERIFIED",
            "message": (
                "Cash not yet collected."
                if st == PassStatus.NOT_PAID.value
                else "Cash collected, waiting for Tech Team verification."
            ),
            "student": _student_badge(existing),
        }

    # Status is ACTIVE and active=True, so the only reason atomic update missed is ALREADY SCANNED
    if existing.get("scanned_at"):
        return {
            "result": "ALREADY_SCANNED",
            "title": "ALREADY SCANNED",
            "message": f"First entered at {format_ist(existing['scanned_at'])} (by {existing.get('scanned_by', 'gate')}).",
            "student": _student_badge(existing),
            "first_scanned_at": format_ist(existing["scanned_at"]),
            "first_scanned_by": existing.get("scanned_by"),
        }

    return {
        "result": "INVALID",
        "title": "NOT VERIFIED",
        "message": "Unable to verify this pass. Send to Tech Team desk.",
        "student": _student_badge(existing),
    }


@router.get("/gate")
async def gate_scanner_page(
    request: Request,
    staff: dict = Depends(require_role(Role.APPADMIN)),
):
    db = get_db()
    entered_count = await db.students.count_documents({"scanned_at": {"$ne": None}})
    return render(
        request,
        "gate/scanner.html",
        {"staff": staff, "entered_count": entered_count},
    )


@router.post("/api/gate/scan", dependencies=[Depends(check_csrf_header)])
async def gate_scan_qr(
    request: Request,
    payload: GateScanRequest,
    staff: dict = Depends(require_role(Role.APPADMIN)),
):
    db = get_db()
    token = payload.qr_token.strip()
    outcome = await _atomic_admit(
        db,
        filter_key={"qr_id": token},
        staff=staff,
        method="QR_SCAN",
        ip=get_client_ip(request),
    )
    entered_count = await db.students.count_documents({"scanned_at": {"$ne": None}})
    outcome["entered_count"] = entered_count
    return outcome


@router.post("/api/gate/lookup", dependencies=[Depends(check_csrf_header)])
async def gate_fallback_lookup(
    request: Request,
    payload: GateLookupRequest,
    staff: dict = Depends(require_role(Role.APPADMIN)),
):
    """Dead-phone fallback: check physical ID card and run the exact same atomic entry check."""
    db = get_db()
    sid = normalize_id(payload.student_id)
    outcome = await _atomic_admit(
        db,
        filter_key={"student_id": sid},
        staff=staff,
        method="ID_FALLBACK",
        ip=get_client_ip(request),
    )
    entered_count = await db.students.count_documents({"scanned_at": {"$ne": None}})
    outcome["entered_count"] = entered_count
    return outcome
