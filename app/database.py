"""MongoDB connection and index setup using PyMongo's native AsyncMongoClient."""

from pymongo import AsyncMongoClient, ASCENDING, DESCENDING
from app.config import get_settings

# Global client/database references managed by FastAPI lifespan (and tests)
_client: AsyncMongoClient | None = None
_db = None


async def connect_db(uri: str | None = None, db_name: str | None = None):
    """Open the async MongoDB client and ensure all required indexes exist."""
    global _client, _db
    settings = get_settings()
    _client = AsyncMongoClient(
        uri or settings.mongodb_uri,
        maxPoolSize=50,
        serverSelectionTimeoutMS=5000,
    )
    _db = _client[db_name or settings.database_name]
    await ensure_indexes(_db)
    return _db


async def close_db():
    """Close MongoDB client cleanly on shutdown."""
    global _client, _db
    if _client is not None:
        await _client.close()
        _client = None
        _db = None


def get_db():
    """Return the active async database handle."""
    if _db is None:
        raise RuntimeError("Database is not initialized. Call connect_db() first.")
    return _db


async def ensure_indexes(db):
    """Create unique, partial, and lookup indexes. Safe to run repeatedly."""
    # Students: single identity via unique student_id AND unique roll_no
    await db.students.create_index([("student_id", ASCENDING)], unique=True, name="uniq_student_id")
    await db.students.create_index([("roll_no", ASCENDING)], unique=True, name="uniq_roll_no")
    # Partial unique index for qr_id because unpaid/unverified students have qr_id = None
    await db.students.create_index(
        [("qr_id", ASCENDING)],
        unique=True,
        partialFilterExpression={"qr_id": {"$type": "string"}},
        name="uniq_qr_id_when_set",
    )
    await db.students.create_index([("status", ASCENDING), ("is_active", ASCENDING)], name="idx_status_active")
    await db.students.create_index([("current_batch_id", ASCENDING)], name="idx_student_batch")
    await db.students.create_index([("year", ASCENDING), ("section", ASCENDING)], name="idx_year_section")
    await db.students.create_index([("collected_by", ASCENDING)], name="idx_collected_by")

    # Staff accounts
    await db.staff.create_index([("username", ASCENDING)], unique=True, name="uniq_staff_username")
    await db.staff.create_index([("role", ASCENDING), ("is_active", ASCENDING)], name="idx_staff_role_active")

    # Batches: unique batch_id, and at most ONE OPEN batch per (teacher, year, section, day)
    await db.batches.create_index([("batch_id", ASCENDING)], unique=True, name="uniq_batch_id")
    await db.batches.create_index(
        [
            ("teacher_username", ASCENDING),
            ("year", ASCENDING),
            ("section", ASCENDING),
            ("day_label", ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"status": "OPEN"},
        name="uniq_open_batch_per_group",
    )
    await db.batches.create_index([("status", ASCENDING), ("opened_at", DESCENDING)], name="idx_batch_status_time")

    # Immutable cash ledger
    await db.cash_entries.create_index([("receipt_no", ASCENDING)], unique=True, name="uniq_receipt_no")
    await db.cash_entries.create_index([("student_id", ASCENDING)], name="idx_cash_student")
    await db.cash_entries.create_index([("batch_id", ASCENDING)], name="idx_cash_batch")
    await db.cash_entries.create_index([("collected_by", ASCENDING)], name="idx_cash_teacher")

    # Queries
    await db.queries.create_index([("query_id", ASCENDING)], unique=True, name="uniq_query_id")
    await db.queries.create_index([("status", ASCENDING), ("created_at", DESCENDING)], name="idx_query_status_time")

    # Append-only audit log
    await db.audit_log.create_index([("when", DESCENDING)], name="idx_audit_time")
    await db.audit_log.create_index([("target_id", ASCENDING)], name="idx_audit_target")

    # Lockout records for /my-pass and /login brute-force protection
    await db.auth_lockouts.create_index([("key", ASCENDING)], unique=True, name="uniq_lockout_key")

    # Short-lived Excel import preview cache (automatically cleaned up by MongoDB TTL)
    await db.import_previews.create_index([("preview_id", ASCENDING)], unique=True, name="uniq_preview_id")
    await db.import_previews.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_import_previews")
