"""Isolated test: /api/reports/dashboard (date range, buckets, scoping) and the reports date/OPEN filters.
SQLite only, never Postgres."""
import os, sys, tempfile, uuid
from datetime import datetime, timedelta, timezone
TMP = tempfile.mkdtemp(prefix="dashtest_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"  # unreachable -> sqlite
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "test-secret"
_HERE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_WIN = r"C:\Project\Radionline\Radionline_Backend"
BACKEND = _WIN if os.path.isdir(_WIN) else _HERE
sys.path.insert(0, BACKEND)
os.chdir(TMP)

from app.database import engine, Base
assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa
Base.metadata.create_all(bind=engine)
from app.main import app
from fastapi.testclient import TestClient
from app.database import SessionLocal
from app.models import UserDB, CaseDB, StudyDB, InvoiceDB
from app.security import hash_password

c = TestClient(app)
results = []
def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:400]) if not cond else ""))

db = SessionLocal()
db.add(UserDB(email="sa@test.local", name="SA", role="SUPER_ADMIN", metadata_={"password": hash_password("SaPass123!")}))
db.commit(); db.close()

def login(e, p):
    r = c.post("/api/auth/login", json={"email": e, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}
SA = login("sa@test.local", "SaPass123!")

r = c.post("/api/centers", headers=SA, json={"centerName": "Alpha Scan", "email": "alpha@test.local", "contactNumber": "9999999999", "username": "alpha@test.local", "password": "Alpha123!"})
assert r.status_code == 200, r.text
alpha = r.json()["id"]
r = c.post("/api/centers", headers=SA, json={"centerName": "Beta Diagnostics", "email": "beta@test.local", "contactNumber": "9999999998", "username": "beta@test.local", "password": "Beta1234!"})
assert r.status_code == 200, r.text
beta = r.json()["id"]
r = c.post("/api/doctors", headers=SA, json={"firstName": "Ann", "lastName": "Ray", "fullName": "Ann Ray", "email": "ann@test.local", "contactNumber": "8888888888", "username": "ann@test.local", "password": "AnnRay123!"})
assert r.status_code == 200, r.text

ist_today = (datetime.now(timezone.utc) + timedelta(minutes=330)).date()
today_dmy = ist_today.strftime("%d-%m-%Y")
names = {alpha: "Alpha Scan", beta: "Beta Diagnostics"}
rows = [
    # study_date (DD-MM-YYYY as stored), centre, status, urgent, body part, deleted
    ("01-03-2026", alpha, "Completed", True, "Chest", False),
    ("02-03-2026", alpha, "Pending", False, "Knee", False),
    ("02-03-2026", beta, "In Review", True, "Chest", False),
    ("10-03-2026", beta, "Completed", False, "Spine", False),
    ("02-03-2026", beta, "Pending", False, "Chest", True),   # deleted: never counted
    ("15-01-2025", alpha, "Completed", False, "Hand", False),
    (today_dmy, alpha, "Pending", False, "Chest", False),
]
db = SessionLocal()
for i, (sd, cid, st, urg, part, deleted) in enumerate(rows):
    case_id = str(uuid.uuid4())
    db.add(CaseDB(id=case_id, patient_number=f"P{i}", full_name=f"Patient {i}", age=40, gender="Male", phone="1",
                  radiology_center_id=cid, radiology_center_name=names[cid], referring_physician_id="r", referring_physician_name="Ref",
                  status=st, is_urgent=urg, study_date=sd, created_at="2026-03-01T00:00:00Z", metadata_={},
                  deleted_at="2026-03-05T00:00:00Z" if deleted else None))
    db.add(StudyDB(id=str(uuid.uuid4()), case_id=case_id, body_part=part, status="UNCLAIMED", created_at="2026-03-01T00:00:00Z"))
now = "2026-03-01T00:00:00Z"
db.add(InvoiceDB(id="i1", party_type="center", party_id=alpha, party_name="Alpha Scan", billing_period="2026-03", total_amount=1000, created_at=now, updated_at=now))
db.add(InvoiceDB(id="i2", party_type="doctor", party_id="d", party_name="Ann Ray", billing_period="2026-03", total_amount=400, created_at=now, updated_at=now))
db.add(InvoiceDB(id="i3", party_type="center", party_id=alpha, party_name="Alpha Scan", billing_period="2026-05", total_amount=999, created_at=now, updated_at=now))
db.commit(); db.close()

def dash(headers, **q):
    return c.get("/api/reports/dashboard", headers=headers, params=q)

r = dash(SA, from_date="2026-03-01", to_date="2026-03-10")
check("dashboard 200", r.status_code == 200, r.text)
d = r.json()
t = d["totals"]
check("totals for the range", (t["total"], t["completed"], t["pending"], t["in_review"], t["unclaimed"]) == (4, 2, 2, 1, 1), t)
check("urgent in range / urgent open", (t["urgent"], t["urgent_open"]) == (2, 1), t)
check("status mix adds up to total", t["unclaimed"] + t["in_review"] + t["completed"] == t["total"], t)
check("day buckets cover every day", d["range"]["bucket"] == "day" and len(d["series"]) == 10 and d["series"][0]["key"] == "2026-03-01", d["range"])
check("series counts", [s["n"] for s in d["series"]] == [1, 2, 0, 0, 0, 0, 0, 0, 0, 1], d["series"])
check("series sum = total", sum(s["n"] for s in d["series"]) == t["total"])
cen = {x["name"]: x for x in d["centres"]}
check("centre comparison pending/signed", cen.get("Alpha Scan", {}).get("pending") == 1 and cen["Alpha Scan"]["signed"] == 1
      and cen.get("Beta Diagnostics", {}).get("pending") == 1 and cen["Beta Diagnostics"]["signed"] == 1, d["centres"])
check("body parts top", d["bodyParts"] and d["bodyParts"][0]["name"] == "CHEST" and d["bodyParts"][0]["n"] == 2, d["bodyParts"])
rev = d["revenue"]
check("SA revenue = invoice months in range", rev and rev["fromPeriod"] == "2026-03" and rev["centerBilling"] == 1000 and rev["doctorPayouts"] == 400 and rev["net"] == 600, rev)
check("doctorCount", d["doctorCount"] == 1, d["doctorCount"])
check("today = IST today, independent of range", t["today"] == 1, t)

r = dash(SA, from_date="10-03-2026", to_date="01-03-2026")
check("DD-MM-YYYY input and reversed range are accepted", r.status_code == 200 and r.json()["totals"]["total"] == 4 and r.json()["range"]["from"] == "2026-03-01", r.text)
r = dash(SA, from_date="2026-03-02", to_date="2026-03-02")
check("single day", r.json()["totals"]["total"] == 2 and len(r.json()["series"]) == 1, r.json()["totals"])
r = dash(SA, from_date="2026-01-01", to_date="2026-03-31")
check("~3 months -> week buckets", r.json()["range"]["bucket"] == "week" and sum(s["n"] for s in r.json()["series"]) == 4, r.json()["range"])
r = dash(SA, from_date="2025-01-01", to_date="2026-03-31")
dd = r.json()
check("15 months -> month buckets", dd["range"]["bucket"] == "month" and len(dd["series"]) == 15 and dd["series"][0]["n"] == 1 and dd["totals"]["total"] == 5, dd["range"])
r = dash(SA)
check("default range = last 7 IST days", r.status_code == 200 and r.json()["range"]["days"] == 7 and r.json()["range"]["to"] == ist_today.isoformat(), r.text)
r = dash(SA, from_date="2000-01-01", to_date="2026-03-31")
check("over 10 years rejected", r.status_code == 400, r.status_code)

CEN = login("alpha@test.local", "Alpha123!")
r = dash(CEN, from_date="2026-03-01", to_date="2026-03-10")
check("centre user sees only its own cases", r.status_code == 200 and r.json()["totals"]["total"] == 2 and r.json()["revenue"] is None, r.text)
DOC = login("ann@test.local", "AnnRay123!")
r = dash(DOC, from_date="2026-03-01", to_date="2026-03-10")
s = c.get("/api/reports/stats", headers=DOC, params={"from_date": "2026-03-01", "to_date": "2026-03-10"}).json()
check("doctor uses the same visibility as /reports/stats, no revenue", r.status_code == 200 and r.json()["revenue"] is None
      and r.json()["totals"]["total"] == s["total"] and r.json()["totals"]["completed"] == s["completed"], (r.text[:200], s))

# All Reports filters used by the dashboard links
r = c.get("/api/reports", headers=SA, params={"from_date": "2026-03-02", "to_date": "2026-03-02", "page": 1, "page_size": 50})
check("reports date filter works on DD-MM-YYYY data", r.status_code == 200 and r.json()["total"] == 2, r.text)
r = c.get("/api/reports/stats", headers=SA, params={"from_date": "2026-03-01", "to_date": "2026-03-10", "status": "OPEN"})
check("stats status=OPEN = not completed", r.status_code == 200 and r.json()["total"] == 2, r.text)
r = c.get("/api/reports/stats", headers=SA, params={"from_date": "2026-03-01", "to_date": "2026-03-10", "status": "OPEN", "is_urgent": "true"})
check("stats OPEN + urgent", r.status_code == 200 and r.json()["total"] == 1, r.text)
r = c.get("/api/reports/stats", headers=SA)
check("stats without filters unchanged (all non-deleted)", r.json()["total"] == 6, r.text)

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
