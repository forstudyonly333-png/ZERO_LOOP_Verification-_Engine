"""Excel import validation, preview builder, and backup export utilities using openpyxl."""

import io
import re
from typing import Any
from openpyxl import Workbook, load_workbook

from app.models import (
    clean_phone,
    is_valid_college_email,
    normalize_email,
    normalize_id,
    PHONE_RE,
    ROLL_NO_RE,
    SECTION_RE,
    STUDENT_ID_RE,
)

# Flexible header aliases so slightly different column titles still map cleanly
HEADER_ALIASES = {
    "student_id": {"student id", "student_id", "studentid", "id", "sid"},
    "roll_no": {"roll no", "roll no.", "roll_no", "rollno", "roll number", "roll"},
    "name": {"name", "student name", "full name"},
    "branch": {"branch", "dept", "department"},
    "year": {"year", "yr"},
    "section": {"section", "sec"},
    "phone": {"phone", "mobile", "phone number", "mobile number", "contact"},
    "email": {"college email", "email", "email id", "jecrc email", "college_email"},
}

REQUIRED_FIELDS = ["student_id", "roll_no", "name", "branch", "year", "section", "phone", "email"]


def _normalize_header(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _parse_year(raw: Any) -> int | None:
    text = str(raw or "").strip().upper()
    if not text:
        return None
    if text.endswith(".0"):
        text = text[:-2]
    match = re.search(r"([1-5])", text)
    if match:
        return int(match.group(1))
    return None


def _email_hint(email: str, allowed_domain: str) -> str:
    """Give a friendly plain-English explanation when an email fails validation."""
    if not email:
        return "Missing college email"
    if "@" not in email:
        return f"Invalid email '{email}'"
    domain = email.split("@", 1)[1]
    common_typos = {"gamil.com", "gmial.com", "gmail.com", "yahoo.com", "jecrc.in", "jecrcu.edu.in", "jerc.ac.in"}
    if domain in common_typos:
        return f"Wrong domain '@{domain}' (must end in {allowed_domain})"
    return f"Email must end exactly in {allowed_domain}"


async def parse_and_validate_excel(file_bytes: bytes, db, allowed_domain: str = "@jecrc.ac.in") -> dict:
    """
    Parse an uploaded .xlsx file, validate every row against schema rules AND
    existing database IDs, and return a preview dict without modifying students.
    """
    wb = load_workbook(filename=io.BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.active

    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        wb.close()
        return {"error": "The Excel file is empty.", "valid_rows": [], "bad_rows": [], "summary": {}}

    # Map Excel column positions to canonical field names
    col_map: dict[str, int] = {}
    for idx, cell_val in enumerate(header_row):
        norm = _normalize_header(cell_val)
        for field_name, aliases in HEADER_ALIASES.items():
            if norm in aliases and field_name not in col_map:
                col_map[field_name] = idx

    missing_headers = [f for f in REQUIRED_FIELDS if f not in col_map]
    if missing_headers:
        wb.close()
        return {
            "error": (
                "Missing required columns: "
                + ", ".join(h.replace("_", " ").title() for h in missing_headers)
                + ". Expected: Student ID, Roll No., Name, Branch, Year, Section, Phone, College Email."
            ),
            "valid_rows": [],
            "bad_rows": [],
            "summary": {},
        }

    # Pre-load existing student IDs and Roll Nos in one query for fast duplicate checks
    existing_by_sid: dict[str, dict] = {}
    existing_by_roll: dict[str, str] = {}
    async for doc in db.students.find({}, {"student_id": 1, "roll_no": 1, "status": 1, "is_active": 1}):
        existing_by_sid[doc["student_id"]] = doc
        existing_by_roll[doc["roll_no"]] = doc["student_id"]

    seen_sids: set[str] = set()
    seen_rolls: set[str] = set()

    valid_rows: list[dict] = []
    bad_rows: list[dict] = []
    update_count = 0
    new_count = 0

    for row_num, raw_row in enumerate(rows_iter, start=2):
        # Skip completely blank rows
        if not raw_row or all(v is None or str(v).strip() == "" for v in raw_row):
            continue

        def get_cell(field: str) -> Any:
            idx = col_map[field]
            return raw_row[idx] if idx < len(raw_row) else None

        student_id = normalize_id(str(get_cell("student_id") or ""))
        roll_no = normalize_id(str(get_cell("roll_no") or ""))
        name = " ".join(str(get_cell("name") or "").strip().split())
        branch = " ".join(str(get_cell("branch") or "").strip().split()).upper()
        year = _parse_year(get_cell("year"))
        section = normalize_id(str(get_cell("section") or ""))
        phone = clean_phone(str(get_cell("phone") or ""))
        email = normalize_email(str(get_cell("email") or ""))

        errors: list[str] = []

        if not student_id:
            errors.append("Missing Student ID")
        elif not STUDENT_ID_RE.match(student_id):
            errors.append(f"Invalid Student ID '{student_id}'")

        if not roll_no:
            errors.append("Missing Roll No.")
        elif not ROLL_NO_RE.match(roll_no):
            errors.append(f"Invalid Roll No. '{roll_no}'")

        if not name or len(name) < 2:
            errors.append("Missing Name")

        if not branch:
            errors.append("Missing Branch")

        if year is None:
            errors.append("Invalid or missing Year (use 1-5)")

        if not section or not SECTION_RE.match(section):
            errors.append("Invalid or missing Section")

        if not phone:
            errors.append("Missing Phone")
        elif not PHONE_RE.match(phone):
            errors.append(f"Invalid Phone '{phone}' (need 10 digits)")

        if not is_valid_college_email(email, allowed_domain):
            errors.append(_email_hint(email, allowed_domain))

        # Duplicate checks INSIDE the uploaded file
        if student_id:
            if student_id in seen_sids:
                errors.append(f"Duplicate Student ID '{student_id}' in file")
            seen_sids.add(student_id)
        if roll_no:
            if roll_no in seen_rolls:
                errors.append(f"Duplicate Roll No. '{roll_no}' in file")
            seen_rolls.add(roll_no)

        # Duplicate / conflict checks against DATABASE
        action = "INSERT"
        existing_status = None
        if student_id and student_id in existing_by_sid:
            # Re-upload of an existing student updates profile fields only (never payment/scan)
            action = "UPDATE_PROFILE"
            existing_status = existing_by_sid[student_id].get("status", "NOT_PAID")
        if roll_no and roll_no in existing_by_roll:
            owner_sid = existing_by_roll[roll_no]
            if owner_sid != student_id:
                errors.append(f"Roll No. '{roll_no}' already belongs to student '{owner_sid}' in database")

        row_obj = {
            "row_num": row_num,
            "student_id": student_id,
            "roll_no": roll_no,
            "name": name,
            "branch": branch,
            "year": year,
            "section": section,
            "phone": phone,
            "email": email,
            "action": action,
            "existing_status": existing_status,
        }

        if errors:
            row_obj["errors"] = errors
            bad_rows.append(row_obj)
        else:
            valid_rows.append(row_obj)
            if action == "INSERT":
                new_count += 1
            else:
                update_count += 1

    wb.close()

    return {
        "error": None,
        "valid_rows": valid_rows,
        "bad_rows": bad_rows,
        "summary": {
            "total_rows": len(valid_rows) + len(bad_rows),
            "valid_count": len(valid_rows),
            "bad_count": len(bad_rows),
            "new_count": new_count,
            "update_count": update_count,
        },
    }


def build_backup_workbook(collections_data: dict[str, list[dict]]) -> bytes:
    """Create a multi-sheet Excel backup workbook for event-day safety."""
    wb = Workbook()
    first = True
    for sheet_name, docs in collections_data.items():
        if first:
            ws = wb.active
            ws.title = sheet_name[:31]
            first = False
        else:
            ws = wb.create_sheet(title=sheet_name[:31])

        if not docs:
            ws.append(["(no records)"])
            continue

        # Collect union of keys while skipping sensitive secret fields
        skip_keys = {"_id", "password_hash", "claim_code_hash"}
        headers: list[str] = []
        seen = set()
        for doc in docs:
            for k in doc.keys():
                if k not in skip_keys and k not in seen:
                    seen.add(k)
                    headers.append(k)
        ws.append(headers)
        for doc in docs:
            row = []
            for h in headers:
                val = doc.get(h)
                if isinstance(val, (dict, list)):
                    row.append(str(val))
                elif hasattr(val, "isoformat"):
                    row.append(val.isoformat())
                else:
                    row.append(val)
            ws.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
