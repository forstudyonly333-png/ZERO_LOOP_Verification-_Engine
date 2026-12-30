"""Pytest fixtures: isolated MongoDB test database + AsyncClient bound to FastAPI."""

import os
import sys
from pathlib import Path
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# Point tests at a dedicated throwaway database before importing app modules
os.environ["DATABASE_NAME"] = "renaissance27_test_suite"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.database import close_db, connect_db, get_db
from app.main import app
from app.models import PassStatus, Role
from app.security import hash_password, utc_now


@pytest_asyncio.fixture(scope="function")
async def test_db():
    get_settings.cache_clear()
    db = await connect_db(db_name="renaissance27_test_suite")
    await db.client.drop_database("renaissance27_test_suite")
    await close_db()
    db = await connect_db(db_name="renaissance27_test_suite")

    now = utc_now()
    # Seed staff accounts
    await db.staff.insert_many(
        [
            {"username": "admin", "name": "Head", "role": Role.SUPERADMIN.value, "password_hash": hash_password("admin123"), "is_active": True, "session_version": 1, "created_at": now, "updated_at": now},
            {"username": "teacher1", "name": "Teacher One", "role": Role.TEACHER.value, "password_hash": hash_password("teach123"), "is_active": True, "session_version": 1, "created_at": now, "updated_at": now},
            {"username": "teacher2", "name": "Teacher Two", "role": Role.TEACHER.value, "password_hash": hash_password("teach123"), "is_active": True, "session_version": 1, "created_at": now, "updated_at": now},
            {"username": "gate1", "name": "Gate One", "role": Role.APPADMIN.value, "password_hash": hash_password("gate123"), "is_active": True, "session_version": 1, "created_at": now, "updated_at": now},
        ]
    )

    # Seed 10 fake students
    docs = []
    for i in range(1, 11):
        docs.append(
            {
                "student_id": f"SZ{180 + i:04d}",
                "roll_no": f"24EJCCS{i:03d}",
                "name": f"Test Student {i}",
                "branch": "CSE",
                "year": 1,
                "section": "C",
                "phone": f"98765000{i:02d}",
                "email": f"s{i}@jecrc.ac.in",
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
    await db.students.insert_many(docs)

    yield db

    await db.client.drop_database("renaissance27_test_suite")
    await close_db()


@pytest_asyncio.fixture(scope="function")
async def client(test_db):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
