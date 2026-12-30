"""Automated test suite covering every security, validation, atomicity, and deletion requirement."""

import asyncio
import io
import re
from openpyxl import Workbook
import pytest

from app.excel_utils import parse_and_validate_excel
from app.models import PassStatus


def _csrf(client) -> str:
    return client.cookies.get("ren27_csrf", "")


async def _login(client, username: str, password: str):
    await client.get("/login")
    resp = await client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return resp


def _extract_claim_code(html: str) -> str:
    m = re.search(r"REN-\d{4}", html)
    assert m, "Expected claim code REN-XXXX on receipt page"
    return m.group(0)


@pytest.mark.asyncio
async def test_excel_rejects_wrong_domain_and_duplicates(test_db):
    wb = Workbook()
    ws = wb.active
    ws.append(["Student ID", "Roll No.", "Name", "Branch", "Year", "Section", "Phone", "College Email"])
    # Good row
    ws.append(["SZ0901", "25EJCCS901", "Good Student", "CSE", 1, "C", "9876543210", "good@jecrc.ac.in"])
    # Wrong domain (gmail typo)
    ws.append(["SZ0902", "25EJCCS902", "Typo Student", "CSE", 1, "C", "9876543211", "typo@gamil.com"])
    # Spoofed domain suffix
    ws.append(["SZ0903", "25EJCCS903", "Spoof Student", "CSE", 1, "C", "9876543212", "spoof@jecrc.ac.in.evil.com"])
    # Duplicate student_id inside file
    ws.append(["SZ0901", "25EJCCS904", "Dup File ID", "IT", 1, "C", "9876543213", "dup1@jecrc.ac.in"])
    # Duplicate roll_no already in DB (SZ0181 owns 24EJCCS001)
    ws.append(["SZ0905", "24EJCCS001", "Dup DB Roll", "IT", 1, "C", "9876543214", "dup2@jecrc.ac.in"])

    buf = io.BytesIO()
    wb.save(buf)

    preview = await parse_and_validate_excel(buf.getvalue(), test_db, allowed_domain="@jecrc.ac.in")
    assert preview["summary"]["valid_count"] == 1
    assert preview["summary"]["bad_count"] == 4
    assert preview["valid_rows"][0]["student_id"] == "SZ0901"


@pytest.mark.asyncio
async def test_teacher_cannot_verify_or_unlock_even_by_direct_api(client, test_db):
    await _login(client, "teacher1", "teach123")
    r1 = await client.get("/admin/verify")
    assert r1.status_code == 403
    r2 = await client.post("/admin/verify/Y1-SECC-D1/unlock", data={"counted_amount": 800, "csrf_token": _csrf(client)})
    assert r2.status_code == 403
    r3 = await client.get("/admin/people")
    assert r3.status_code == 403


@pytest.mark.asyncio
async def test_no_qr_before_verification_and_full_demo_flow(client, test_db):
    # 1. Teacher collects cash from 8 students (Y1-SECC-D1 => 8 * 800 = 6400)
    await _login(client, "teacher1", "teach123")
    codes = {}
    for i in range(1, 9):
        sid = f"SZ{180 + i:04d}"
        res = await client.post("/teacher/collect", data={"student_id": sid, "csrf_token": _csrf(client)})
        assert res.status_code == 200
        codes[sid] = _extract_claim_code(res.text)

    batch = await test_db.batches.find_one({"batch_id": "Y1-SECC-D1"})
    assert batch is not None
    assert batch["student_count"] == 8
    assert batch["expected_amount"] == 6400

    # 2. Student checks /my-pass BEFORE verification -> yellow status, NO QR SVG, download blocked!
    await client.post("/logout", data={"csrf_token": _csrf(client)})
    res_pending = await client.post(
        "/my-pass",
        data={"student_id": "SZ0181", "email": "s1@jecrc.ac.in", "claim_code": codes["SZ0181"], "csrf_token": _csrf(client)},
    )
    assert res_pending.status_code == 200
    assert "Pending Verification" in res_pending.text
    assert "<svg" not in res_pending.text
    assert (await client.get("/my-pass/download")).status_code == 401

    # 3. Superadmin tries wrong cash count first (shortfall) -> passes stay locked!
    await _login(client, "admin", "admin123")
    res_short = await client.post(
        "/admin/verify/Y1-SECC-D1/unlock",
        data={"counted_amount": 5600, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert "Cash+mismatch" in res_short.headers["location"]
    stu1 = await test_db.students.find_one({"student_id": "SZ0181"})
    assert stu1["status"] == PassStatus.PENDING_VERIFICATION.value
    assert stu1["qr_id"] is None

    # 4. Superadmin enters exact cash (6400) -> unlocks all 8 passes!
    res_ok = await client.post(
        "/admin/verify/Y1-SECC-D1/unlock",
        data={"counted_amount": 6400, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert "Unlocked+8+passes" in res_ok.headers["location"]

    # 5. Student pulls active pass on /my-pass -> sees QR + downloads PNG
    await client.post("/logout", data={"csrf_token": _csrf(client)})
    res_active = await client.post(
        "/my-pass",
        data={"student_id": "SZ0181", "email": "s1@jecrc.ac.in", "claim_code": codes["SZ0181"], "csrf_token": _csrf(client)},
    )
    assert res_active.status_code == 200
    assert "<svg" in res_active.text
    dl = await client.get("/my-pass/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "image/png"


@pytest.mark.asyncio
async def test_concurrent_cash_entries_count_once(client, test_db):
    await _login(client, "teacher1", "teach123")
    csrf = _csrf(client)

    async def collect():
        return await client.post(
            "/teacher/collect",
            data={"student_id": "SZ0181", "csrf_token": csrf},
            follow_redirects=False,
        )

    r1, r2 = await asyncio.gather(collect(), collect())
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 303]  # Exactly one succeeded; the second redirected with already-collected error
    count = await test_db.cash_entries.count_documents({"student_id": "SZ0181", "type": "COLLECTION"})
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_gate_scans_give_exactly_one_green(client, test_db):
    # Activate SZ0181 with a known QR token
    await test_db.students.update_one(
        {"student_id": "SZ0181"},
        {"$set": {"status": PassStatus.ACTIVE.value, "qr_id": "TOKEN_UNIQUE_1234567890", "has_history": True}},
    )
    await _login(client, "gate1", "gate123")
    csrf = _csrf(client)

    async def scan():
        return await client.post(
            "/api/gate/scan",
            json={"qr_token": "TOKEN_UNIQUE_1234567890"},
            headers={"X-CSRF-Token": csrf},
        )

    res1, res2 = await asyncio.gather(scan(), scan())
    results = sorted([res1.json()["result"], res2.json()["result"]])
    assert results == ["ALLOW", "ALREADY_SCANNED"]


@pytest.mark.asyncio
async def test_held_and_revoked_passes_rejected_at_gate(client, test_db):
    await test_db.students.update_one(
        {"student_id": "SZ0182"},
        {"$set": {"status": PassStatus.HOLD.value, "qr_id": "TOKEN_HOLD_1234567890", "status_reason": "Short cash"}},
    )
    await test_db.students.update_one(
        {"student_id": "SZ0183"},
        {"$set": {"status": PassStatus.REVOKED.value, "qr_id": "TOKEN_REVOKED_12345678", "status_reason": "Fake ID"}},
    )
    await _login(client, "gate1", "gate123")
    csrf = _csrf(client)

    r_hold = await client.post("/api/gate/scan", json={"qr_token": "TOKEN_HOLD_1234567890"}, headers={"X-CSRF-Token": csrf})
    assert r_hold.json()["result"] == "HOLD"

    r_rev = await client.post("/api/gate/scan", json={"qr_token": "TOKEN_REVOKED_12345678"}, headers={"X-CSRF-Token": csrf})
    assert r_rev.json()["result"] == "REVOKED"


@pytest.mark.asyncio
async def test_claim_code_guessing_gets_locked(client, test_db):
    await _login(client, "teacher1", "teach123")
    await client.post("/teacher/collect", data={"student_id": "SZ0181", "csrf_token": _csrf(client)})
    await client.post("/logout", data={"csrf_token": _csrf(client)})

    for attempt in range(5):
        r = await client.post(
            "/my-pass",
            data={"student_id": "SZ0181", "email": "s1@jecrc.ac.in", "claim_code": f"REN-000{attempt}", "csrf_token": _csrf(client)},
        )
        assert r.status_code == 401

    locked_res = await client.post(
        "/my-pass",
        data={"student_id": "SZ0181", "email": "s1@jecrc.ac.in", "claim_code": "REN-9999", "csrf_token": _csrf(client)},
    )
    assert locked_res.status_code == 429
    assert "Temporarily locked" in locked_res.text


@pytest.mark.asyncio
async def test_deletion_never_erases_cash_history_and_last_superadmin_protected(client, test_db):
    # Collect cash for SZ0181 (has history), leave SZ0189 untouched (no history)
    await _login(client, "teacher1", "teach123")
    await client.post("/teacher/collect", data={"student_id": "SZ0181", "csrf_token": _csrf(client)})
    await client.post("/logout", data={"csrf_token": _csrf(client)})

    await _login(client, "admin", "admin123")
    # Bulk remove SZ0181 (must deactivate) + SZ0189 (must permanently delete)
    res_confirm = await client.post(
        "/admin/people/students/bulk-delete-confirm",
        data={"bulk_ids_json": '["SZ0181", "SZ0189"]', "confirm_count": "2", "csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert res_confirm.status_code == 303
    assert "1+deleted,+1+deactivated" in res_confirm.headers["location"]

    # SZ0189 permanently deleted
    assert await test_db.students.find_one({"student_id": "SZ0189"}) is None
    # SZ0181 preserved as deactivated AND cash entry untouched
    s1 = await test_db.students.find_one({"student_id": "SZ0181"})
    assert s1 is not None and s1["is_active"] is False
    assert await test_db.cash_entries.count_documents({"student_id": "SZ0181", "type": "COLLECTION"}) == 1

    # Cannot deactivate last active superadmin
    res_last = await client.post("/admin/people/staff/admin/deactivate", data={"csrf_token": _csrf(client)}, follow_redirects=False)
    assert "last+active+super+admin" in res_last.headers["location"]
    assert (await test_db.staff.find_one({"username": "admin"}))["is_active"] is True
