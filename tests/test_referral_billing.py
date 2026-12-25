"""Isolated SQLite tests: referral person, centre amount, per-report payout, monthly invoice."""
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="referral_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "referral-billing-test-secret"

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
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if not cond else ""))


db = SessionLocal()
db.add(UserDB(email="sa@ref.test", name="Ref SA", role="SUPER_ADMIN", metadata_={"password": hash_password("SaPass123!")}))
db.commit()
db.close()


def login(email, password):
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


SA = login("sa@ref.test", "SaPass123!")

r = c.post("/api/referral-persons", headers=SA, json={"name": "Mehta", "phone": "9000000011", "email": "mehta@example.invalid"})
check("create referral person", r.status_code == 200 and r.json()["name"] == "DR. MEHTA", r.text)
person_id = r.json()["id"]

r = c.post("/api/centers", headers=SA, json={
    "centerName": "REF CENTRE",
    "email": "refcentre@example.invalid",
    "contactNumber": "9000000012",
    "username": "refcentre@example.invalid",
    "password": "CenterPass123!",
    "referralAssignments": [{"referralPersonId": person_id, "amountType": "fixed", "amountValue": 40}],
})
check("create centre with referral amount", r.status_code == 200, r.text)
center_id = r.json()["id"]

r = c.get(f"/api/centers/{center_id}/referral-assignments", headers=SA)
check("centre assignment saved", r.status_code == 200 and r.json() and r.json()[0]["amountValue"] == 40, r.text)

r = c.post("/api/doctors", headers=SA, json={
    "firstName": "Ann", "lastName": "Ray", "fullName": "Ann Ray",
    "email": "ann.ref@example.invalid", "contactNumber": "9000000013",
    "username": "ann.ref@example.invalid", "password": "DocPass123!",
})
check("create doctor", r.status_code == 200, r.text)
doctor_id = r.json()["id"]
DOC = login("ann.ref@example.invalid", "DocPass123!")

r = c.post("/api/reports", headers=SA, json={
    "fullName": "FAKE PATIENT",
    "patientNumber": "",
    "age": 40,
    "gender": "Female",
    "phone": "9000000099",
    "radiologyCenterId": center_id,
    "radiologyCenterName": "ignored",
    "referringPhysicianId": person_id,
    "referringPhysicianName": "DR. MEHTA",
    "referralPersonId": person_id,
    "referralAmount": 25,
    "assignedDoctorIds": ["ALL"],
    "status": "Pending",
    "studyDate": "07-11-2026",
    "modality": "X-Ray",
    "bodyParts": ["CHEST PA"],
    "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
})
check("upload report with per-report referral amount", r.status_code == 200, r.text)
case_id = r.json()["id"]
check("report stores referral override", r.json().get("referralAmount") == 25, r.json())

r = c.post(f"/api/reports/{case_id}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
check("claim", r.status_code == 200, r.text)
loaded = c.get(f"/api/reports/{case_id}", headers=SA).json()
study_id = loaded["studies"][0]["id"]
r = c.post(
    f"/api/reports/{case_id}/studies/{study_id}/sign",
    headers=DOC,
    json={"findings": "No acute fake finding.", "impression": "Normal fake study."},
)
check("sign report", r.status_code == 200, r.text)

center_inv = c.get("/api/invoices", headers=SA, params={"partyType": "center", "partyId": center_id}).json()
doctor_inv = c.get("/api/invoices", headers=SA, params={"partyType": "doctor", "partyId": doctor_id}).json()
ref_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("centre invoice created", len(center_inv) == 1, center_inv)
check("doctor invoice created", len(doctor_inv) == 1, doctor_inv)
check("referral monthly invoice created", len(ref_inv) == 1 and ref_inv[0]["totalAmount"] == 25, ref_inv)

center_total = center_inv[0]["totalAmount"]
doctor_total = doctor_inv[0]["totalAmount"]
profit = center_total - doctor_total - 25
check("profit is centre charge minus doctor and referral", profit == center_total - doctor_total - ref_inv[0]["totalAmount"], profit)

r = c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": person_id, "amountType": "fixed", "amountValue": 55},
])
check("edit centre referral amount", r.status_code == 200 and r.json()[0]["amountValue"] == 55, r.text)

# A later report with no override uses the updated centre amount.
r = c.post("/api/reports", headers=SA, json={
    "fullName": "FAKE PATIENT TWO",
    "patientNumber": "",
    "age": 41,
    "gender": "Male",
    "phone": "9000000088",
    "radiologyCenterId": center_id,
    "radiologyCenterName": "ignored",
    "referringPhysicianId": person_id,
    "referringPhysicianName": "DR. MEHTA",
    "referralPersonId": person_id,
    "assignedDoctorIds": ["ALL"],
    "status": "Pending",
    "studyDate": "08-11-2026",
    "modality": "X-Ray",
    "bodyParts": ["CHEST PA"],
    "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
})
check("upload second report", r.status_code == 200, r.text)
case2 = r.json()["id"]
c.post(f"/api/reports/{case2}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
study2 = c.get(f"/api/reports/{case2}", headers=SA).json()["studies"][0]["id"]
r = c.post(f"/api/reports/{case2}/studies/{study2}/sign", headers=DOC, json={"findings": "Normal.", "impression": "Normal."})
check("sign second report", r.status_code == 200, r.text)
ref_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("monthly referral invoice adds later centre amount", ref_inv and ref_inv[0]["totalAmount"] == 80, ref_inv)

# Editing the report amount after sign-off must rewrite the open invoice line.
edit = c.patch(f"/api/reports/{case_id}", headers=SA, json={"referralAmount": 10})
check("edit signed report referral amount", edit.status_code == 200 and edit.json().get("report", {}).get("referralAmount") == 10, edit.text)
ref_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("open referral invoice follows the edited amount", ref_inv and ref_inv[0]["totalAmount"] == 65, ref_inv)

# 10% of a two-view ₹45 charge is ₹4.50, which rounds up to ₹5.
r = c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": person_id, "amountType": "percent", "amountValue": 10},
])
check("switch centre amount to 10 percent", r.status_code == 200, r.text)
r = c.post("/api/reports", headers=SA, json={
    "fullName": "FAKE PATIENT THREE",
    "patientNumber": "",
    "age": 42,
    "gender": "Female",
    "phone": "9000000077",
    "radiologyCenterId": center_id,
    "radiologyCenterName": "ignored",
    "referringPhysicianId": person_id,
    "referringPhysicianName": "DR. MEHTA",
    "referralPersonId": person_id,
    "assignedDoctorIds": ["ALL"],
    "status": "Pending",
    "studyDate": "09-11-2026",
    "modality": "X-Ray",
    "bodyParts": ["RIGHT HAND"],
    "studyUploads": [{"bodyPart": "RIGHT HAND", "images": [], "views": ["AP", "OBLIQUE"]}],
})
check("upload two-view report", r.status_code == 200, r.text)
case3 = r.json()["id"]
c.post(f"/api/reports/{case3}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
study3 = c.get(f"/api/reports/{case3}", headers=SA).json()["studies"][0]["id"]
signed3 = c.post(f"/api/reports/{case3}/studies/{study3}/sign", headers=DOC, json={"findings": "Normal.", "impression": "Normal."})
check("sign two-view report", signed3.status_code == 200, signed3.text)
payout3 = ((signed3.json() or {}).get("billing") or {}).get("referralPayout") or {}
check("half rupee percent rounds up", payout3.get("amount") == 5, payout3)
ref_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("monthly invoice includes rounded percent", ref_inv and ref_inv[0]["totalAmount"] == 70, ref_inv)

# A referral cut saved with a new referring name must pay on sign-off.
cut = c.post(f"/api/centers/{center_id}/referrers", headers=SA, json={
    "name": "DR. KAPOOR",
    "hasCut": True,
    "cutType": "fixed",
    "cutValue": 20,
})
check("save referring doctor with a cut", cut.status_code == 200 and cut.json().get("referralPersonId"), cut.text)
kapoor_id = cut.json()["referralPersonId"]
r = c.post("/api/reports", headers=SA, json={
    "fullName": "FAKE PATIENT FOUR",
    "patientNumber": "",
    "age": 43,
    "gender": "Male",
    "phone": "9000000066",
    "radiologyCenterId": center_id,
    "radiologyCenterName": "ignored",
    "referringPhysicianId": "ref-doc-1",
    "referringPhysicianName": "DR. KAPOOR",
    "assignedDoctorIds": ["ALL"],
    "status": "Pending",
    "studyDate": "10-11-2026",
    "modality": "X-Ray",
    "bodyParts": ["CHEST PA"],
    "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
})
check("upload report for the new referring doctor", r.status_code == 200, r.text)
case4 = r.json()["id"]
c.post(f"/api/reports/{case4}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
study4 = c.get(f"/api/reports/{case4}", headers=SA).json()["studies"][0]["id"]
signed4 = c.post(f"/api/reports/{case4}/studies/{study4}/sign", headers=DOC, json={"findings": "Normal.", "impression": "Normal."})
payout4 = ((signed4.json() or {}).get("billing") or {}).get("referralPayout") or {}
check("saved referral cut pays on sign-off", payout4.get("amount") == 20 and payout4.get("referralPersonId") == kapoor_id, payout4)

ren = c.put(f"/api/referral-persons/{person_id}", headers=SA, json={"name": "Shah"})
check("rename referral person", ren.status_code == 200 and ren.json()["name"] == "DR. SHAH", ren.text)
names = [row.get("name") for row in c.get(f"/api/centers/{center_id}/referrers", headers=SA).json()]
check("rename replaces the old centre name", "DR. SHAH" in names and "DR. MEHTA" not in names, names)

dele = c.delete(f"/api/referral-persons/{person_id}", headers=SA)
check("delete referral person", dele.status_code == 204, dele.text)
names = [row.get("name") for row in c.get(f"/api/centers/{center_id}/referrers", headers=SA).json()]
check("delete removes the centre name", "DR. SHAH" not in names and "DR. KAPOOR" in names, names)
past = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("past referral invoice stays after delete", past and past[0]["totalAmount"] == 70, past)

failed = [n for n, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
if failed:
    sys.exit(1)
