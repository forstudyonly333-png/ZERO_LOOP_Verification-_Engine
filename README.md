# Renaissance '27 — Cash Verification & Pass System

Pull-based digital pass & cash verification portal for JECRC's Renaissance '27 (~5,000 students).
Built with **Python**, **FastAPI**, **MongoDB** (PyMongo `AsyncMongoClient`), **Jinja2**, **plain CSS**, **segno**, and **openpyxl**.
**Zero email dependency:** students pull their verified pass directly from `/my-pass`.

## Demo Logins (fake seed data)

| Role | Username | Password | Portal |
|---|---|---|---|
| Super Admin (Verifier & Head) | `admin` | `admin123` | `/admin` and `/admin/verify` |
| Teacher 1 (Cash Desk) | `teacher1` | `teach123` | `/teacher` |
| Teacher 2 (Cash Desk) | `teacher2` | `teach123` | `/teacher` |
| Gate Volunteer | `gate1` | `gate123` | `/gate` |

## Local Setup

```bash
cd d:\renaissance-27-passes
pip install -r requirements.txt
copy .env.example .env   # Already pre-created for local dev
python -m scripts.seed
python -m scripts.make_demo_excel
uvicorn app.main:app --reload --port 8000
```

Open **http://127.0.0.1:8000**.

## Run Automated Tests & 5,000-Student Load Test

```bash
pytest -v
python -m scripts.load_test
```

## End-to-End Demo Script

1. Log in as `admin` → `/admin/import` → upload `sample_bad_students.xlsx` → see 2 valid & 5 rejected rows (typo `@gamil.com`, spoofed domain, duplicates, missing phone).
2. Log in as `teacher1` → `/teacher` → search `SZ0181`..`SZ0188` → click **Collect Cash (₹800)** on each → write down each `REN-XXXX` claim code → batch `Y1-SECC-D1` shows **8 students = ₹6,400**.
3. Log in as `admin` → `/admin/verify/Y1-SECC-D1` → test entering `5600` (blocked with shortfall warning) → enter `6400` → click **Verify & Unlock Batch**.
4. Open `/my-pass` as student → enter `SZ0181`, `s1@jecrc.ac.in`, claim code → see green verified QR + **Download QR Pass (PNG)**.
5. Log in as `gate1` → `/gate` → scan QR or type `SZ0181` → **GREEN Allow Entry** → submit again → **RED Already Scanned** with first timestamp.

## Production Deployment (HTTPS Required for Phone Camera)

1. Provision a **MongoDB Atlas** cluster and set `MONGODB_URI` in the host's environment variables.
2. Generate strong random values for `SESSION_SECRET` and `CLAIM_CODE_SECRET`.
3. Set `COOKIE_SECURE=true` (requires HTTPS — Render, Railway, Fly.io, or Nginx + Let's Encrypt).
4. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.
5. Change all seeded staff passwords immediately before going live.

## Event-Day Checklist

- [ ] Download a fresh Excel backup from `/admin/backup/export` before gates open.
- [ ] Verify `COOKIE_SECURE=true` and phone camera permissions work on at least 2 gate devices.
- [ ] Keep 1 printed master list of active `student_id`s at the help desk in case of campus network drops.
- [ ] Remind gate volunteers: **Never allow entry on an orange/red/offline "Not verified" screen**, and always match the physical JECRC ID card on green.
- [ ] Remind faculty: Teachers never unlock passes; always close the batch when handing cash over.

## What Is Unfinished / Notes

- **HTTPS certificate:** Local preview runs over HTTP (`http://127.0.0.1:8000`). Phone camera APIs (`html5-qrcode`) require HTTPS in production deployment.
- **Google Form link & WhatsApp number:** Placeholder values are set in `.env` — replace before event day.
- **Mock/fake data only:** All 40 seeded students and the 5,000-row load test use fake data.
