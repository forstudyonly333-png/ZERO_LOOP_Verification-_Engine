"""Load test with 5,000 fake students in an isolated MongoDB database (cleans up automatically).

Run:
    python -m scripts.load_test
"""

import asyncio
import sys
import time
from pathlib import Path
from pymongo import ReturnDocument

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import close_db, connect_db
from app.models import PassStatus
from app.security import generate_qr_token, utc_now


async def main():
    db_name = "renaissance27_loadtest"
    db = await connect_db(db_name=db_name)
    await db.client.drop_database(db_name)
    await close_db()
    db = await connect_db(db_name=db_name)

    now = utc_now()
    docs = [
        {
            "student_id": f"LD{i:05d}",
            "roll_no": f"25LD{i:05d}",
            "name": f"Load Student {i}",
            "branch": "CSE" if i % 2 == 0 else "IT",
            "year": (i % 4) + 1,
            "section": "A",
            "phone": f"98000{i:05d}",
            "email": f"ld{i:05d}@jecrc.ac.in",
            "status": PassStatus.ACTIVE.value,
            "qr_id": generate_qr_token(),
            "scanned_at": None,
            "scanned_by": None,
            "has_history": True,
            "is_active": True,
            "created_at": now,
            "updated_at": now,
        }
        for i in range(1, 5001)
    ]

    t0 = time.perf_counter()
    await db.students.insert_many(docs)
    t_insert = (time.perf_counter() - t0) * 1000

    # Benchmark 500 indexed Student ID lookups
    t1 = time.perf_counter()
    for i in range(1, 501):
        res = await db.students.find_one({"student_id": f"LD{i * 10:05d}"})
        assert res is not None
    t_lookup = (time.perf_counter() - t1) * 1000

    # Benchmark 20 concurrent atomic gate scans on ONE pass (must admit EXACTLY 1)
    target = docs[2500]

    async def try_scan():
        return await db.students.find_one_and_update(
            {"qr_id": target["qr_id"], "status": "ACTIVE", "is_active": True, "scanned_at": None},
            {"$set": {"scanned_at": utc_now(), "scanned_by": "gate_load"}},
            return_document=ReturnDocument.AFTER,
        )

    results = await asyncio.gather(*(try_scan() for _ in range(20)))
    winners = sum(1 for r in results if r is not None)
    assert winners == 1, f"Expected exactly 1 winner, got {winners}"

    # Cleanup temp database
    await db.client.drop_database(db_name)
    await close_db()

    print(f"5,000-student load test PASSED!")
    print(f"  Bulk insert 5,000 rows:     {t_insert:.1f} ms")
    print(f"  500 indexed ID lookups:     {t_lookup:.1f} ms ({t_lookup/500:.2f} ms/lookup)")
    print(f"  20 concurrent gate scans:   {winners} GREEN (19 rejected as duplicate)")


if __name__ == "__main__":
    asyncio.run(main())
