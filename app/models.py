"""Data models, enums, and normalization/validation helpers."""

from enum import Enum
import re
from typing import Optional
from pydantic import BaseModel, Field, field_validator


class PassStatus(str, Enum):
    """Pass lifecycle states (separate from gate entry fields scanned_at/scanned_by)."""
    NOT_PAID = "NOT_PAID"
    PENDING_VERIFICATION = "PENDING_VERIFICATION"  # Yellow: cash collected, QR locked
    ACTIVE = "ACTIVE"                              # Green: cash verified, QR unlocked
    HOLD = "HOLD"                                  # Orange: doubt or short cash
    REVOKED = "REVOKED"                            # Red: blocked with reason


class Role(str, Enum):
    """Staff roles. One account holds exactly one role."""
    TEACHER = "teacher"        # Maker: collects cash, cannot unlock passes
    SUPERADMIN = "superadmin"  # Checker & Head: verifies batches, manages people
    APPADMIN = "appadmin"      # Gate volunteer: scans QR & ID fallback


class BatchStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    VERIFIED = "VERIFIED"


class QueryStatus(str, Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"


# Simple regex helpers
PHONE_RE = re.compile(r"^[6-9]\d{9}$")
EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
STUDENT_ID_RE = re.compile(r"^[A-Z0-9\-_]{3,20}$")
ROLL_NO_RE = re.compile(r"^[A-Z0-9\-_/]{3,25}$")
SECTION_RE = re.compile(r"^[A-Z0-9]{1,8}$")


def normalize_id(value: str) -> str:
    """Trim spaces and uppercase IDs so lookup is always consistent."""
    return (value or "").strip().upper()


def normalize_email(value: str) -> str:
    """Trim spaces and lowercase emails."""
    return (value or "").strip().lower()


def clean_phone(value: str) -> str:
    """Strip common formatting characters (+91, spaces, dashes) from phone."""
    raw = str(value or "").strip()
    if raw.endswith(".0"):  # Excel sometimes reads phone numbers as floats like 9876543210.0
        raw = raw[:-2]
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def is_valid_college_email(email: str, allowed_domain: str = "@jecrc.ac.in") -> bool:
    """Email must be well-formed AND end strictly with @jecrc.ac.in."""
    email = normalize_email(email)
    allowed_domain = allowed_domain.strip().lower()
    if not email or not EMAIL_RE.match(email):
        return False
    # Exact domain match prevents fake domains like @jecrc.ac.in.evil.com or @fakejecrc.ac.in
    return email.endswith(allowed_domain) and email.count("@") == 1 and email.split("@")[1] == allowed_domain.lstrip("@")


def make_batch_prefix(year: int, section: str, day_label: str) -> str:
    """Build human-readable batch code like Y1-SECC-D1."""
    sec = re.sub(r"[^A-Z0-9]", "", normalize_id(section)) or "X"
    if not sec.startswith("SEC"):
        sec_part = f"SEC{sec}"
    else:
        sec_part = sec
    day_part = re.sub(r"[^A-Z0-9]", "", normalize_id(day_label)) or "D1"
    return f"Y{int(year)}-{sec_part}-{day_part}"


class StudentCreate(BaseModel):
    student_id: str
    roll_no: str
    name: str = Field(min_length=2, max_length=120)
    branch: str = Field(min_length=2, max_length=40)
    year: int = Field(ge=1, le=5)
    section: str = Field(min_length=1, max_length=8)
    phone: str
    email: str

    @field_validator("student_id")
    @classmethod
    def check_student_id(cls, v: str) -> str:
        val = normalize_id(v)
        if not STUDENT_ID_RE.match(val):
            raise ValueError("Student ID must be 3-20 letters/digits (e.g. SZ0181)")
        return val

    @field_validator("roll_no")
    @classmethod
    def check_roll_no(cls, v: str) -> str:
        val = normalize_id(v)
        if not ROLL_NO_RE.match(val):
            raise ValueError("Roll No. must be 3-25 letters/digits")
        return val

    @field_validator("name", "branch")
    @classmethod
    def trim_text(cls, v: str) -> str:
        val = " ".join(str(v).strip().split())
        if not val:
            raise ValueError("Field cannot be empty")
        return val

    @field_validator("section")
    @classmethod
    def check_section(cls, v: str) -> str:
        val = normalize_id(v)
        if not SECTION_RE.match(val):
            raise ValueError("Invalid section")
        return val

    @field_validator("phone")
    @classmethod
    def check_phone(cls, v: str) -> str:
        digits = clean_phone(v)
        if not PHONE_RE.match(digits):
            raise ValueError("Phone must be a valid 10-digit Indian mobile number")
        return digits

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str) -> str:
        val = normalize_email(v)
        if not EMAIL_RE.match(val):
            raise ValueError("Invalid email format")
        return val


class GateScanRequest(BaseModel):
    qr_token: str = Field(min_length=8, max_length=200)


class GateLookupRequest(BaseModel):
    student_id: str = Field(min_length=3, max_length=20)
    reason: Optional[str] = Field(default="Dead phone / unreadable QR", max_length=200)
