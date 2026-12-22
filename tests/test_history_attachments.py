"""Isolated SQLite test: centre history attachments stay visible after claim.

Uses fake patients only. Never connects to Postgres.
"""
import os
import sys
import tempfile
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="histatt_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "history-attach-test-secret-32b"

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(TMP)

from app.database import engine, Base, SessionLocal  # noqa: E402

assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.models import UserDB  # noqa: E402
from app.security import hash_password  # noqa: E402

c = TestClient(app)
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:400]) if not cond else ""))


db = SessionLocal()
db.add(UserDB(
    email="sa@hist.test",
    name="History SA",
    role="SUPER_ADMIN",
    metadata_={"password": hash_password("SaPass123!")},
))
db.commit()
db.close()


def login(email, password):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


SA = login("sa@hist.test", "SaPass123!")
created_center = c.post("/api/centers", headers=SA, json={
    "centerName": "History Centre",
    "email": "centre@hist.test",
    "contactNumber": "9000000001",
    "username": "centre@hist.test",
    "password": "Centre123!",
})
check("create centre", created_center.status_code == 200, created_center.text)
center_id = created_center.json()["id"]
created_doctor = c.post("/api/doctors", headers=SA, json={
    "firstName": "Ada",
    "lastName": "Ray",
    "fullName": "Ada Ray",
    "email": "ada@hist.test",
    "contactNumber": "9000000002",
    "username": "ada@hist.test",
    "password": "AdaRay123!",
})
check("create doctor", created_doctor.status_code == 200, created_doctor.text)
ADA = login("ada@hist.test", "AdaRay123!")
CENTER = login("centre@hist.test", "Centre123!")

jpeg = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000"
    "ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432"
    "ffc0000b080001000101011100"
    "ffc40014100100000000000000000000000000000000"
    "ffda00080001000100003f00d2cf20ffd9"
)
uploaded = c.post(
    "/api/files/upload",
    headers=CENTER,
    files={"file": ("history.jpg", BytesIO(jpeg), "image/jpeg")},
    data={"category": "cases", "entity_id": "history-case", "subfolder": "clinical"},
)
check("upload history attachment", uploaded.status_code == 200, uploaded.text)
path = uploaded.json()["path"]

created = c.post("/api/reports", headers=CENTER, json={
    "fullName": "HISTORY PATIENT",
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
    "studyDate": "07-11-2026",
    "modality": "X-Ray",
    "clinicalNotes": "history note",
    "bodyParts": ["CHEST PA"],
    "studyUploads": [{"bodyPart": "CHEST PA", "views": ["PA"], "images": [], "studyDate": "07-11-2026"}],
    "clinicalHistoryImages": [path],
    "dicomSnapshots": [path],
    "uploadedImages": [],
})
check("create case with history attachment", created.status_code == 200, created.text)
case_id = created.json()["id"]

claim = c.post(f"/api/reports/{case_id}/claim", headers=ADA, json={"doctorId": "ignored", "doctorName": "ignored"})
check("doctor accepts case", claim.status_code == 200, claim.text)

for label, headers in (("doctor", ADA), ("super admin", SA), ("centre", CENTER)):
    got = c.get(f"/api/reports/{case_id}", headers=headers)
    body = got.json() if got.status_code == 200 else {}
    urls = body.get("clinicalHistoryImages") or []
    check(f"{label} can read history attachment after accept", got.status_code == 200 and len(urls) == 1, body)
    if urls:
        rel = urls[0].split("/api/files/")[-1]
        file_res = c.get("/api/files/" + rel.lstrip("/"))
        check(f"{label} can open history attachment file", file_res.status_code == 200 and file_res.content == jpeg, file_res.status_code)

failed = [name for name, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
if failed:
    raise SystemExit(1)
