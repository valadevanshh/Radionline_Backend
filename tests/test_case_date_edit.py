"""Centre date edits wait for Super Admin approval, then move every patient date.

Uses fake patients only. Never connects to Postgres.
"""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="casedate_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "case-date-edit-test-secret-32b"

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(TMP)

from app.database import engine, Base, SessionLocal  # noqa: E402

assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.models import UserDB, CaseDB, ReportDB, StudyDB  # noqa: E402
from app.security import hash_password  # noqa: E402
from sqlalchemy.orm.attributes import flag_modified  # noqa: E402

c = TestClient(app)
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if not cond else ""))


db = SessionLocal()
db.add(UserDB(
    email="sa@date.test",
    name="Date SA",
    role="SUPER_ADMIN",
    metadata_={"password": hash_password("SaPass123!")},
))
db.commit()
db.close()


def login(email, password):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


SA = login("sa@date.test", "SaPass123!")
created_center = c.post("/api/centers", headers=SA, json={
    "centerName": "Date Centre",
    "email": "centre@date.test",
    "contactNumber": "9000000011",
    "username": "centre@date.test",
    "password": "Centre123!",
})
check("create centre", created_center.status_code == 200, created_center.text)
center_id = created_center.json()["id"]
created_doctor = c.post("/api/doctors", headers=SA, json={
    "firstName": "Ada",
    "lastName": "Ray",
    "fullName": "Ada Ray",
    "email": "ada@date.test",
    "contactNumber": "9000000012",
    "username": "ada@date.test",
    "password": "AdaRay123!",
})
check("create doctor", created_doctor.status_code == 200, created_doctor.text)
CENTER = login("centre@date.test", "Centre123!")

created = c.post("/api/reports", headers=CENTER, json={
    "fullName": "DATE PATIENT",
    "patientNumber": "",
    "age": 40,
    "gender": "Female",
    "phone": "9000000099",
    "radiologyCenterId": center_id,
    "radiologyCenterName": "ignored",
    "referringPhysicianId": "ref-1",
    "referringPhysicianName": "DR REF",
    "assignedDoctorIds": ["ALL"],
    "status": "Pending",
    "studyDate": "10-12-2026",
    "modality": "X-Ray",
    "clinicalNotes": "date note",
    "bodyParts": ["CHEST PA"],
    "studyUploads": [{"bodyPart": "CHEST PA", "views": ["PA"], "images": [], "studyDate": "10-12-2026"}],
    "uploadedImages": [],
})
check("create case", created.status_code == 200, created.text)
case_id = created.json()["id"]

db = SessionLocal()
case = db.query(CaseDB).filter(CaseDB.id == case_id).one()
report = db.query(ReportDB).filter(ReportDB.id == case_id).one()
study = db.query(StudyDB).filter(StudyDB.case_id == case_id).one()
case.created_at = "2026-12-10T08:15:00Z"
report.created_at = "2026-12-10T08:15:00Z"
study.created_at = "2026-12-10T08:16:30Z"
study.signed_at = "2026-12-10T18:40:00Z"
study.report_status = "SIGNED"
smeta = dict(study.metadata_ or {})
smeta["studyDate"] = "10-12-2026"
smeta["reportDate"] = "2026-12-11"
study.metadata_ = smeta
flag_modified(study, "metadata_")
case.status = "Completed"
report.status = "Completed"
db.commit()
study_id = study.id
db.close()

edit = c.patch(f"/api/reports/{case_id}", headers=CENTER, json={
    "studyDate": "08-12-2026",
    "studyDates": {study_id: "08-12-2026"},
})
check("centre date edit waits for approval", edit.status_code == 202 and edit.json().get("pendingApproval") is True, edit.text)
approval_id = (edit.json().get("approval") or {}).get("id")
check("approval id returned", bool(approval_id), edit.text)

before = c.get(f"/api/reports/{case_id}", headers=SA).json()
study_before = (before.get("studies") or [{}])[0]
check("dates stay unchanged before approval", before.get("studyDate") == "10-12-2026" and str(before.get("createdAt") or "").startswith("2026-12-10"), before)
check("completed date stays unchanged before approval", str(study_before.get("signedAt") or "").startswith("2026-12-10"), study_before)

approved = c.post(f"/api/approvals/{approval_id}/approve", headers=SA, json={})
check("super admin approves date edit", approved.status_code == 200, approved.text)

after = c.get(f"/api/reports/{case_id}", headers=SA).json()
study_after = (after.get("studies") or [{}])[0]
check("study date updated", after.get("studyDate") == "08-12-2026" and study_after.get("studyDate") == "08-12-2026", after)
check("uploaded date updated and time kept", after.get("createdAt") == "2026-12-08T08:15:00Z" and study_after.get("uploadedAt") == "2026-12-08T08:16:30Z", {"case": after.get("createdAt"), "study": study_after})
# 18:40 UTC is 00:10 IST the next day, so the completed clock time stays 00:10 IST on the new date.
check("completed date updated and time kept", study_after.get("signedAt") == "2026-12-07T18:40:00Z", study_after)
check("report date updated", study_after.get("reportDate") == "2026-12-08", study_after)

centre_view = c.get(f"/api/reports/{case_id}", headers=CENTER).json()
check("centre sees approved dates", centre_view.get("studyDate") == "08-12-2026" and (centre_view.get("studies") or [{}])[0].get("reportDate") == "2026-12-08", centre_view)

failed = [name for name, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
if failed:
    raise SystemExit(1)
