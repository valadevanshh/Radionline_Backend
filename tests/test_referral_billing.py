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
CENTER = login("refcentre@example.invalid", "CenterPass123!")
centre_refs = c.get(f"/api/centers/{center_id}/referrers", headers=CENTER)
check("centre sees referring doctor names", centre_refs.status_code == 200 and any(row.get("name") == "DR. MEHTA" for row in centre_refs.json()), centre_refs.text)
check("centre does not see referral cut amounts", all(row.get("cutValue") in (None, 0) for row in centre_refs.json()), centre_refs.text)
sa_refs = c.get(f"/api/centers/{center_id}/referrers", headers=SA)
check("super admin sees referral cut amounts", any(row.get("cutValue") == 40 for row in sa_refs.json()), sa_refs.text)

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
check("doctor claim hides referral amount", r.json().get("referralAmount") is None, r.text)
mine = c.get("/api/reports/my-work", headers=DOC)
check("doctor work list hides referral amount", mine.status_code == 200 and all(item.get("referralAmount") is None for item in (mine.json().get("items") or [])), mine.text)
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
payout3 = ((signed3.json() or {}).get("billing") or {}).get("referralPayout")
check("doctor sign-off hides referral payout", payout3 is None, signed3.text)
ref_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": person_id}).json()
check("monthly invoice includes rounded percent", ref_inv and ref_inv[0]["totalAmount"] == 70, ref_inv)
ref_detail = c.get(f"/api/invoices/{ref_inv[0]['id']}", headers=SA).json()
case3_line = next((line for line in ref_detail.get("lineItems") or [] if line.get("caseId") == case3), None)
check("half rupee percent rounds up", case3_line and case3_line.get("amount") == 5, case3_line)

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
check("super admin upload keeps referral amount field", "referralAmount" in r.json(), r.text)
case4 = r.json()["id"]
centre_case = c.get(f"/api/reports/{case4}", headers=CENTER)
check("centre report hides referral amount", centre_case.status_code == 200 and centre_case.json().get("referralAmount") is None, centre_case.text)
sa_case = c.get(f"/api/reports/{case4}", headers=SA)
check("super admin report can read referral amount field", sa_case.status_code == 200 and "referralAmount" in sa_case.json(), sa_case.text)
c.post(f"/api/reports/{case4}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
study4 = c.get(f"/api/reports/{case4}", headers=SA).json()["studies"][0]["id"]
signed4 = c.post(f"/api/reports/{case4}/studies/{study4}/sign", headers=DOC, json={"findings": "Normal.", "impression": "Normal."})
payout4 = ((signed4.json() or {}).get("billing") or {}).get("referralPayout")
check("doctor sign-off hides the saved referral cut", payout4 is None, signed4.text)
kapoor_inv = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": kapoor_id}).json()
kapoor_detail = c.get(f"/api/invoices/{kapoor_inv[0]['id']}", headers=SA).json() if kapoor_inv else {}
kapoor_line = next((line for line in kapoor_detail.get("lineItems") or [] if line.get("caseId") == case4), None)
check("saved referral cut pays on sign-off", kapoor_line and kapoor_line.get("amount") == 20, kapoor_line)

noop = c.patch(f"/api/reports/{case4}", headers=SA, json={"referralAmountClear": True})
check("clearing an unset referral amount is not a change", noop.status_code == 200 and noop.json().get("updated") is False, noop.text)
edited = c.patch(f"/api/reports/{case4}", headers=SA, json={"referralAmount": 15})
check("super admin can change the referral amount", edited.status_code == 200 and edited.json().get("report", {}).get("referralAmount") == 15, edited.text)
notes = c.get(f"/api/reports/{case4}/comments", headers=CENTER)
note_text = " ".join(str(row.get("body") or row.get("text") or row.get("message") or "") for row in (notes.json() or []))
check("centre chat does not show the referral amount", notes.status_code == 200 and "Referral amount updated" in note_text and "15" not in note_text, notes.text)
pending = c.patch(f"/api/reports/{case4}", headers=CENTER, json={"clinicalNotes": "Centre note"})
approval = ((pending.json() or {}).get("approval") or {})
check("centre edit approval hides the referral amount", pending.status_code == 202 and "referralAmount" not in (approval.get("payload") or {}), pending.text)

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


def sign_case(name, body_parts, uploads):
    created = c.post("/api/reports", headers=SA, json={
        "fullName": name,
        "patientNumber": "",
        "age": 44,
        "gender": "Male",
        "phone": "9000000055",
        "radiologyCenterId": center_id,
        "radiologyCenterName": "ignored",
        "referringPhysicianId": kapoor_id,
        "referringPhysicianName": "DR. KAPOOR",
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "11-11-2026",
        "modality": "X-Ray",
        "bodyParts": body_parts,
        "studyUploads": uploads,
    })
    check(f"upload {name}", created.status_code == 200, created.text)
    cid = created.json()["id"]
    c.post(f"/api/reports/{cid}/claim", headers=DOC, json={"doctorId": doctor_id, "doctorName": "Ann Ray"})
    studies = c.get(f"/api/reports/{cid}", headers=SA).json().get("studies") or []
    for study in studies:
        signed = c.post(
            f"/api/reports/{cid}/studies/{study['id']}/sign",
            headers=DOC,
            json={"findings": "Normal.", "impression": "Normal."},
        )
        check(f"sign {name} {study.get('bodyPart')}", signed.status_code == 200, signed.text)
    return cid


def kapoor_amount(case_id):
    invoices = c.get("/api/invoices", headers=SA, params={"partyType": "referrer", "partyId": kapoor_id}).json()
    detail = c.get(f"/api/invoices/{invoices[0]['id']}", headers=SA).json() if invoices else {}
    line = next((row for row in detail.get("lineItems") or [] if row.get("caseId") == case_id), None)
    return None if not line else line.get("amount")


rejected = c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": kapoor_id, "amountType": "view", "amountValue": 10},
])
check("per view is not a referral pay type", rejected.status_code == 400, rejected.text)

c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": kapoor_id, "amountType": "rates", "amountValue": 20, "amountAdditional": 8},
])
rate_case = sign_case(
    "RATE PATIENT",
    ["CHEST PA", "RIGHT HAND"],
    [
        {"bodyPart": "CHEST PA", "images": [], "views": ["PA"]},
        {"bodyPart": "RIGHT HAND", "images": [], "views": ["AP", "OBLIQUE"]},
    ],
)
check("rupee first view plus extra view follows centre pricing", kapoor_amount(rate_case) == 48, kapoor_amount(rate_case))

# Default centre rates are ₹30 first and ₹15 extra. 50% of 30 is 15, 20% of 15 is 3.
# Chest pays 15. Right hand pays 15 + 3. Total 33.
c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": kapoor_id, "amountType": "percent_rates", "amountValue": 50, "amountAdditional": 20},
])
percent_rate_case = sign_case(
    "PERCENT RATE PATIENT",
    ["CHEST PA", "RIGHT HAND"],
    [
        {"bodyPart": "CHEST PA", "images": [], "views": ["PA"]},
        {"bodyPart": "RIGHT HAND", "images": [], "views": ["AP", "OBLIQUE"]},
    ],
)
check("percent first view plus extra view uses centre view charges", kapoor_amount(percent_rate_case) == 33, kapoor_amount(percent_rate_case))

# 10% of the ₹15 extra view is ₹1.50, which rounds up to ₹2. First view 10% of ₹30 is ₹3.
c.put(f"/api/centers/{center_id}/referral-assignments", headers=SA, json=[
    {"referralPersonId": kapoor_id, "amountType": "percent_rates", "amountValue": 10, "amountAdditional": 10},
])
round_case = sign_case("PERCENT ROUND PATIENT", ["RIGHT HAND"], [{"bodyPart": "RIGHT HAND", "images": [], "views": ["AP", "OBLIQUE"]}])
check("half rupee percent on an extra view rounds up", kapoor_amount(round_case) == 5, kapoor_amount(round_case))

failed = [n for n, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
if failed:
    sys.exit(1)
