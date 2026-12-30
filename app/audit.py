"""Append-only audit log helper. Records are never updated or deleted."""

from typing import Any
from app.security import utc_now


async def log_action(
    db,
    *,
    who: str,
    role: str,
    action: str,
    target_type: str,
    target_id: str,
    old_value: dict[str, Any] | None = None,
    new_value: dict[str, Any] | None = None,
    reason: str | None = None,
    ip: str | None = None,
):
    """Insert an immutable audit event into audit_log."""
    await db.audit_log.insert_one(
        {
            "who": who,
            "role": role,
            "when": utc_now(),
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "old_value": old_value,
            "new_value": new_value,
            "reason": reason,
            "ip": ip,
        }
    )
