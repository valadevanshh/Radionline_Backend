"""Isolated SQLite test: centre invoice lines expose the referring doctor.

Uses fake patients only. Never connects to Postgres.
"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="invref_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "invoice-referral-test-secret"

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(TMP)

from app.database import engine, Base, SessionLocal  # noqa: E402

assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.models import CaseDB, ReportDB, UserDB  # noqa: E402
from app.security import hash_password  # noqa: E402

c = TestClient(app)
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if not cond else ""))


db = SessionLocal()
db.add(UserDB(
    email="sa@invref.test",
    name="Invoice SA",
    role="SUPER_ADMIN",
    metadata_={"password": hash_password("SaPass123!")},
))
db.commit()
db.close()


def login(email, password):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
    return {"Authorization": "Bearer " + body["access_token"]}, body["user"]


SA, _ = login("sa@invref.test", "SaPass123!")

r = c.post("/api/centers", headers=SA, json={
    "centerName": "Referral Excel Centre",
    "email": "centre@invref.test",
    "contactNumber": "9000000001",
    "username": "centre@invref.test",
    "password": "Centre123!",
})
check("create centre", r.status_code == 200, r.text)
center_id = r.json()["id"]

r = c.post("/api/doctors", headers=SA, json={
    "firstName": "Ada",
    "lastName": "Ray",
    "fullName": "Ada Ray",
    "email": "ada@invref.test",
    "contactNumber": "9000000002",
    "username": "ada@invref.test",
    "password": "AdaRay123!",
})
check("create doctor", r.status_code == 200, r.text)
ADA, _ = login("ada@invref.test", "AdaRay123!")


def upload_and_sign(full_name, referring_name):
    r = c.post("/api/reports", headers=SA, json={
        "fullName": full_name,
        "patientNumber": "",
        "age": 40,
        "gender": "Female",
        "phone": "9000000099",
        "radiologyCenterId": center_id,
        "radiologyCenterName": "ignored",
        "referringPhysicianId": "ref-1",
        "referringPhysicianName": referring_name,
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "07-11-2026",
        "modality": "X-Ray",
        "bodyParts": ["CHEST PA"],
        "studyUploads": [{"bodyPart": "CHEST PA", "views": ["PA"], "images": [], "studyDate": "07-11-2026"}],
    })
    check(f"upload {full_name}", r.status_code == 200, r.text)
    case_id = r.json()["id"]
    r = c.post(f"/api/reports/{case_id}/claim", headers=ADA, json={
        "doctorId": "ignored",
        "doctorName": "ignored",
    })
    check(f"claim {full_name}", r.status_code == 200, r.text)
    loaded = c.get(f"/api/reports/{case_id}", headers=SA).json()
    study = (loaded.get("studies") or [None])[0]
    r = c.post(
        f"/api/reports/{case_id}/studies/{study['id']}/sign",
        headers=ADA,
        json={"findings": "Normal.", "impression": "Normal."},
    )
    check(f"sign {full_name}", r.status_code == 200, r.text)
    return case_id


named_id = upload_and_sign("FAKE NAMED PATIENT", "DR. MEHTA")
blank_id = upload_and_sign("FAKE BLANK PATIENT", "")

# Blank the stored referring name after sign-off so the invoice row has no referral doctor.
db = SessionLocal()
case = db.query(CaseDB).filter(CaseDB.id == blank_id).first()
case.referring_physician_name = ""
report = db.query(ReportDB).filter(ReportDB.id == blank_id).first()
if report:
    report.referring_physician_name = ""
db.commit()
db.close()

listed = c.get("/api/invoices", headers=SA, params={"partyType": "center", "partyId": center_id})
check("centre invoice list", listed.status_code == 200, listed.text)
rows = listed.json()
check("centre invoice exists", bool(rows), listed.text)
detail = c.get(f"/api/invoices/{rows[0]['id']}", headers=SA)
check("centre invoice detail", detail.status_code == 200, detail.text)
inv = detail.json()
by_patient = {li.get("patientName"): li for li in inv.get("lineItems") or []}

named = by_patient.get("FAKE NAMED PATIENT") or {}
blank = by_patient.get("FAKE BLANK PATIENT") or {}
check("named line has referring doctor", named.get("referringPhysicianName") == "DR. MEHTA", named)
check("named line still has reporting doctor", bool(named.get("doctorName")), named)
check("blank line has empty referring doctor", blank.get("referringPhysicianName") == "", blank)
check(
    "day rows include referring doctor",
    any(
        s.get("patientName") == "FAKE NAMED PATIENT" and s.get("referringPhysicianName") == "DR. MEHTA"
        for day in inv.get("byDay") or []
        for s in day.get("studies") or []
    ),
    inv.get("byDay"),
)

failed = [name for name, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
if failed:
    raise SystemExit(1)
