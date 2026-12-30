"""Seed the database with fake development data (40 students, 2 teachers, 1 superadmin, 1 gate volunteer).

Run from d:\\renaissance-27-passes:
    python -m scripts.seed
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.database import close_db, connect_db
from app.models import PassStatus, Role
from app.security import hash_password, utc_now

FIRST_NAMES = [
    "Aarav", "Ananya", "Rohan", "Priya", "Kabir", "Ishita", "Vihaan", "Meera",
    "Arjun", "Diya", "Aditya", "Sneha", "Karan", "Neha", "Siddharth", "Pooja",
    "Rahul", "Kavya", "Dev", "Tanvi", "Harsh", "Riya", "Nikhil", "Simran",
    "Yash", "Aditi", "Manav", "Shruti", "Varun", "Kriti", "Om", "Nisha",
    "Tushar", "Palak", "Kunal", "Manya", "Ayush", "Bhavya", "Samar", "Esha",
]
LAST_NAMES = ["Sharma", "Verma", "Agarwal", "Jain", "Mehta", "Gupta", "Singh", "Khandelwal"]
BRANCHES = ["CSE", "ECE", "IT", "AI-DS", "ME"]
SECTIONS = ["A", "B", "C"]


async def seed():
    settings = get_settings()
    db = await connect_db()
    now = utc_now()

    staff_accounts = [
        ("admin", "Tech Team Head", Role.SUPERADMIN.value, "admin123"),
        ("teacher1", "Prof. Rajesh Kumar", Role.TEACHER.value, "teach123"),
        ("teacher2", "Prof. Sunita Joshi", Role.TEACHER.value, "teach123"),
        ("gate1", "Gate Volunteer 1", Role.APPADMIN.value, "gate123"),
    ]
    for username, name, role, plain_pw in staff_accounts:
        existing = await db.staff.find_one({"username": username})
        if not existing:
            await db.staff.insert_one(
                {
                    "username": username,
                    "name": name,
                    "role": role,
                    "password_hash": hash_password(plain_pw),
                    "is_active": True,
                    "session_version": 1,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            print(f"Created staff: {username} ({role})")
        else:
            print(f"Staff exists: {username}")

    created_students = 0
    for i in range(1, 41):
        sid = f"SZ{180 + i:04d}"  # Starts at SZ0181
        roll = f"24EJCCS{i:03d}"
        fname = FIRST_NAMES[i - 1]
        lname = LAST_NAMES[(i - 1) % len(LAST_NAMES)]
        branch = BRANCHES[(i - 1) % len(BRANCHES)]
        # Make the first 10 students Year 1 Section C for an easy 8-student batch demo!
        year = 1 if i <= 16 else (2 if i <= 28 else 3)
        section = "C" if i <= 10 else SECTIONS[(i - 1) % len(SECTIONS)]
        phone = f"98290{10000 + i}"
        email = f"{fname.lower()}.{sid.lower()}{settings.allowed_email_domain}"

        existing = await db.students.find_one({"student_id": sid})
        if not existing:
            await db.students.insert_one(
                {
                    "student_id": sid,
                    "roll_no": roll,
                    "name": f"{fname} {lname}",
                    "branch": branch,
                    "year": year,
                    "section": section,
                    "phone": phone,
                    "email": email,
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
            created_students += 1

    print(f"Seed complete. Added {created_students} new fake students (total 40 expected).")
    print("\n--- DEMO STAFF LOGINS ---")
    print("Super Admin (Verifier & Head): admin / admin123")
    print("Teacher 1 (Cash Desk):         teacher1 / teach123")
    print("Teacher 2 (Cash Desk):         teacher2 / teach123")
    print("Gate Volunteer:                gate1 / gate123")
    await close_db()


if __name__ == "__main__":
    asyncio.run(seed())
