"""Security helpers: password hashing, claim code hashing, cookies, CSRF, lockouts."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from fastapi import Response

from app.config import get_settings


def utc_now() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """MongoDB may return naive UTC datetimes; normalize them to aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 1. Password hashing using Python's built-in scrypt (memory-hard, zero C deps)
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """Hash a staff password with a random 16-byte salt using scrypt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against its stored scrypt hash in constant time."""
    try:
        scheme, salt_hex, hash_hex = stored_hash.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# 2. Claim code generation & hashing (format: REN-8421)
# ---------------------------------------------------------------------------

def generate_claim_code() -> str:
    """Generate a cryptographically random claim code like REN-8421."""
    digits = secrets.randbelow(10000)
    return f"REN-{digits:04d}"


def normalize_claim_code(code: str) -> str:
    """Normalize user input like 'ren 8421' or '8421' to 'REN-8421'."""
    raw = (code or "").strip().upper().replace(" ", "")
    if raw.startswith("REN") and not raw.startswith("REN-") and len(raw) == 7:
        raw = f"REN-{raw[3:]}"
    elif raw.isdigit() and len(raw) == 4:
        raw = f"REN-{raw}"
    return raw


def hash_claim_code(student_id: str, code: str) -> str:
    """Store only HMAC-SHA256 hash of (student_id:code) with server secret."""
    settings = get_settings()
    msg = f"{student_id.strip().upper()}:{normalize_claim_code(code)}".encode("utf-8")
    key = settings.claim_code_secret.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify_claim_code(student_id: str, code: str, stored_hash: str | None) -> bool:
    """Constant-time check for student claim code."""
    if not stored_hash:
        return False
    candidate = hash_claim_code(student_id, code)
    return hmac.compare_digest(candidate, stored_hash)


def generate_qr_token() -> str:
    """Generate a long unguessable random token for QR codes (no personal data)."""
    return secrets.token_urlsafe(24)


def generate_receipt_no(student_id: str) -> str:
    """Create a short readable unique receipt number."""
    stamp = utc_now().strftime("%y%m%d%H%M")
    rand_part = secrets.token_hex(2).upper()
    return f"RCP-{stamp}-{rand_part}"


# ---------------------------------------------------------------------------
# 3. Signed HTTP-only cookies (staff session & student pass viewing session)
# ---------------------------------------------------------------------------

def _get_serializer() -> URLSafeTimedSerializer:
    settings = get_settings()
    return URLSafeTimedSerializer(settings.session_secret, salt="ren27-cookie")


def sign_data(payload: dict) -> str:
    return _get_serializer().dumps(payload)


def read_signed_data(token: str | None, max_age: int = 60 * 60 * 12) -> dict | None:
    if not token:
        return None
    try:
        return _get_serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


def set_staff_cookie(response: Response, username: str, role: str, session_version: int):
    settings = get_settings()
    token = sign_data({"u": username, "r": role, "v": session_version})
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=60 * 60 * 12,
        path="/",
    )


def set_pass_cookie(response: Response, student_id: str, code_hash_prefix: str):
    """Temporary cookie allowing a verified student to fetch their QR image/download."""
    settings = get_settings()
    token = sign_data({"sid": student_id, "ch": code_hash_prefix, "scope": "pass"})
    response.set_cookie(
        key=settings.pass_cookie_name,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=60 * 15,  # 15 minutes
        path="/",
    )


# ---------------------------------------------------------------------------
# 4. CSRF Protection (double-submit cookie matched against form/header token)
# ---------------------------------------------------------------------------

def generate_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def set_csrf_cookie(response: Response, token: str):
    settings = get_settings()
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=token,
        httponly=False,  # JS reads this or forms include hidden input
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=60 * 60 * 12,
        path="/",
    )


def verify_csrf(cookie_token: str | None, submitted_token: str | None) -> bool:
    if not cookie_token or not submitted_token:
        return False
    return hmac.compare_digest(cookie_token, submitted_token)


# ---------------------------------------------------------------------------
# 5. Brute-force lockout helpers (stored in MongoDB auth_lockouts)
# ---------------------------------------------------------------------------

async def is_locked(db, keys: list[str]) -> tuple[bool, int]:
    """Return (locked?, remaining_seconds) if any key is currently locked."""
    now = utc_now()
    max_remaining = 0
    for key in keys:
        doc = await db.auth_lockouts.find_one({"key": key})
        if doc and doc.get("locked_until"):
            until = ensure_utc(doc["locked_until"])
            if until and until > now:
                remaining = int((until - now).total_seconds()) + 1
                max_remaining = max(max_remaining, remaining)
    return (max_remaining > 0, max_remaining)


async def record_failed_attempt(db, keys: list[str]):
    """Increment failure count for each key; lock when threshold reached."""
    settings = get_settings()
    now = utc_now()
    for key in keys:
        doc = await db.auth_lockouts.find_one({"key": key})
        if doc and doc.get("locked_until") and ensure_utc(doc["locked_until"]) > now:
            continue
        # Reset counter if a previous lock already expired
        if doc and doc.get("locked_until") and ensure_utc(doc["locked_until"]) <= now:
            new_count = 1
        else:
            new_count = (doc.get("fail_count", 0) if doc else 0) + 1
        update = {"fail_count": new_count, "updated_at": now}
        if new_count >= settings.max_failed_attempts:
            update["locked_until"] = now + timedelta(minutes=settings.lockout_minutes)
        else:
            update["locked_until"] = None
        await db.auth_lockouts.update_one(
            {"key": key},
            {"$set": update},
            upsert=True,
        )


async def clear_attempts(db, keys: list[str]):
    """Clear lockout counters after a valid lookup or login."""
    if keys:
        await db.auth_lockouts.delete_many({"key": {"$in": keys}})
