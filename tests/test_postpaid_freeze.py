"""Postpaid monthly payment window + centre freeze.

Isolated SQLite. Forward-only — does not mutate pre-seeded settlement rows beyond the flow.
"""
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

TMP = tempfile.mkdtemp(prefix="postpaid_freeze_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "postpaid-freeze-test-secret"

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(TMP)

from app.database import engine, Base, SessionLocal  # noqa: E402

assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.models import CaseDB, CenterDB, InvoiceDB, InvoiceLineItemDB, StudyDB, UserDB, UserNotificationDB  # noqa: E402
from app.security import hash_password  # noqa: E402
from app import postpaid as pp  # noqa: E402
from app import billing as billing_svc  # noqa: E402
from app.routers import wallet as wallet_svc  # noqa: E402
from app.routers.wallet import billing_mode  # noqa: E402
from app.postpaid import ensure_postpaid_columns  # noqa: E402

# Startup-style ensure (no bind) so request paths never ALTER.
ensure_postpaid_columns()
wallet_svc.ensure_wallet_tables()

c = TestClient(app)
results = []


def check(name, cond, extra=""):
    ok = bool(cond)
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (("  -> " + str(extra)[:500]) if not ok else ""))
    assert ok, f"{name}: {extra}"


db = SessionLocal()
if not db.query(UserDB).filter(UserDB.email == "sa@postpaid.test").first():
    db.add(UserDB(
        email="sa@postpaid.test",
        name="Postpaid SA",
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


SA, _ = login("sa@postpaid.test", "SaPass123!")
IST = timezone(timedelta(hours=5, minutes=30))


def make_center(name, email, password):
    r = c.post("/api/centers", headers=SA, json={
        "centerName": name,
        "email": email,
        "contactNumber": "9000000001",
        "username": email,
        "password": password,
    })
    check(f"create centre {name}", r.status_code == 200, r.text)
    return r.json()["id"]


def seed_unpaid_invoice(center_id, center_name, period="2026-11", amount=90, case_id=None):
    db = SessionLocal()
    inv_id = f"inv-center-{center_id}-{period}"
    ts = datetime.now(IST).isoformat()
    inv = InvoiceDB(
        id=inv_id,
        party_type="center",
        party_id=center_id,
        party_name=center_name,
        billing_period=period,
        status="pending",
        locked=False,
        total_amount=amount,
        currency="INR",
        created_at=ts,
        updated_at=ts,
        metadata_={},
    )
    db.add(inv)
    cid = case_id or f"case-due-{center_id}-{period}"
    if not db.query(CaseDB).filter(CaseDB.id == cid).first():
        db.add(CaseDB(
            id=cid,
            patient_number=f"P{abs(hash(cid)) % 10000000:07d}",
            full_name="Due Patient",
            age=40,
            gender="Female",
            phone="9000000099",
            radiology_center_id=center_id,
            radiology_center_name=center_name,
            referring_physician_id="ref-1",
            referring_physician_name="REF",
            status="Completed",
            study_date="01-11-2026",
            created_at=ts,
            metadata_={},
        ))
    db.add(InvoiceLineItemDB(
        id=f"ili-c-{cid}-1",
        invoice_id=inv_id,
        billing_event_id=f"be-{cid}",
        case_id=cid,
        study_id=f"{cid}-chest-pa",
        study_index=1,
        service_date="01-11-2026",
        description="Study",
        patient_name="Due Patient",
        center_id=center_id,
        center_name=center_name,
        unit_amount=amount,
        quantity=1,
        amount=amount,
        currency="INR",
        created_at=ts,
        status="ACTIVE",
    ))
    db.commit()
    db.close()
    return inv_id


def day_ist(d: int, month=12, year=2026) -> datetime:
    return datetime(year, month, d, 10, 0, tzinfo=IST)


def test_day_1_5_shows_due():
    cid = make_center("Due Centre", "due@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Due Centre", "2026-11", 90)
    db = SessionLocal()
    summary = pp.postpaid_due_summary(db, cid, as_of=day_ist(3))
    check("day 3 in payment window", summary["inPaymentWindow"] is True)
    check("due amount 90", summary["amount"] == 90, summary)
    msg = summary["message"] or ""
    check("message has amount and month", "₹90 due for November 2026" in msg or "\u20b990 due for November 2026" in msg, msg)
    check("message pay by 5 month", "Pay by 5 November 2026" in msg, msg)
    check("message freeze warning", "account freeze" in msg and "6th" in msg, msg)
    r = c.get(f"/api/wallet/centers/{cid}/invoice-due", headers=SA)
    check("invoice-due endpoint", r.status_code == 200 and r.json()["amount"] == 90, r.text)
    check("invoice-due message matches", "Pay by 5 November 2026" in (r.json().get("message") or ""), r.text)
    db.close()


def test_daily_due_reminder_days_1_5():
    cid = make_center("Remind Centre", "remind@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Remind Centre", "2026-11", 75)
    db = SessionLocal()
    center_user = db.query(UserDB).filter(UserDB.email == "remind@postpaid.test").first()
    check("remind centre user exists", center_user is not None)

    out1 = pp.run_due_notifications(db, as_of=day_ist(1))
    check("day 1 sends due", out1.get("due", 0) >= 1 and out1.get("reminder", 0) == 0, out1)
    rows = (
        db.query(UserNotificationDB)
        .filter(UserNotificationDB.user_id == center_user.id, UserNotificationDB.kind == "INVOICE_DUE")
        .all()
    )
    check("day 1 notification created", len(rows) >= 1, len(rows))
    body = rows[-1].body or ""
    check("day 1 body has new text", "Pay by 5 November 2026" in body and "6th" in body, body)

    out1b = pp.run_due_notifications(db, as_of=day_ist(1))
    rows_after = (
        db.query(UserNotificationDB)
        .filter(UserNotificationDB.user_id == center_user.id, UserNotificationDB.kind == "INVOICE_DUE")
        .count()
    )
    check("day 1 no duplicate", rows_after == len(rows), {"before": len(rows), "after": rows_after, "out": out1b})

    out2 = pp.run_due_notifications(db, as_of=day_ist(2))
    check("day 2 sends reminder", out2.get("reminder", 0) >= 1 and out2.get("due", 0) == 0, out2)
    rem = (
        db.query(UserNotificationDB)
        .filter(UserNotificationDB.user_id == center_user.id, UserNotificationDB.kind == "INVOICE_DUE_REMINDER")
        .all()
    )
    check("day 2 reminder created", len(rem) >= 1, len(rem))
    check("day 2 same message", "Pay by 5 November 2026" in (rem[-1].body or ""), rem[-1].body)

    out2b = pp.run_due_notifications(db, as_of=day_ist(2))
    rem_after = (
        db.query(UserNotificationDB)
        .filter(UserNotificationDB.user_id == center_user.id, UserNotificationDB.kind == "INVOICE_DUE_REMINDER")
        .count()
    )
    check("day 2 no duplicate", rem_after == len(rem), {"before": len(rem), "after": rem_after, "out": out2b})

    out5 = pp.run_due_notifications(db, as_of=day_ist(5))
    check("day 5 sends reminder", out5.get("reminder", 0) >= 1, out5)
    out6 = pp.run_due_notifications(db, as_of=day_ist(6))
    check("day 6 no due reminder", out6.get("due", 0) == 0 and out6.get("reminder", 0) == 0, out6)
    db.close()


def test_day_6_freezes_unpaid_only():
    cid = make_center("Freeze Me", "freeze@postpaid.test", "Pass123!")
    paid_cid = make_center("Paid Ok", "paidok@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Freeze Me", "2026-11", 60)
    inv = seed_unpaid_invoice(paid_cid, "Paid Ok", "2026-11", 60)
    # Mark paid via API
    r = c.patch(f"/api/invoices/{inv}/status", headers=SA, json={"status": "paid"})
    check("mark paid centre invoice", r.status_code == 200, r.text)

    db = SessionLocal()
    out = pp.run_auto_freeze(db, as_of=day_ist(6))
    check("auto freeze ran", out["frozen"] >= 1, out)
    c1 = db.query(CenterDB).filter(CenterDB.id == cid).first()
    c2 = db.query(CenterDB).filter(CenterDB.id == paid_cid).first()
    check("unpaid centre frozen", pp.center_is_frozen(c1), (c1.frozen_at, c1.frozen_type))
    check("frozen type AUTO_UNPAID", c1.frozen_type == "AUTO_UNPAID")
    check("paid centre not frozen", not pp.center_is_frozen(c2))
    check("prepaid unaffected path", billing_mode(c1) == "postpaid")
    db.close()


def test_pending_request_blocks_freeze():
    cid = make_center("Pending Pay", "pendingpay@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Pending Pay", "2026-11", 45)
    # Create pending invoice payment via API as SA
    r = c.post(f"/api/wallet/centers/{cid}/topups", headers=SA, json={
        "amount": 45, "purpose": "INVOICE_PAYMENT",
    })
    check("create invoice payment request", r.status_code == 200, r.text)
    check("purpose INVOICE_PAYMENT", r.json().get("purpose") == "INVOICE_PAYMENT", r.json())

    db = SessionLocal()
    out = pp.run_auto_freeze(db, as_of=day_ist(6))
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("pending request blocks freeze", not pp.center_is_frozen(center), (out, center.frozen_at))
    db.close()


def test_approve_pays_and_unfreezes():
    cid = make_center("Approve Pay", "approvepay@postpaid.test", "Pass123!")
    inv_id = seed_unpaid_invoice(cid, "Approve Pay", "2026-11", 75)
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    pp.apply_center_freeze(
        db, center, reason="test auto", frozen_type="AUTO_UNPAID", frozen_by="system", commit=True,
    )
    db.close()

    r = c.post(f"/api/wallet/centers/{cid}/topups", headers=SA, json={
        "amount": 75, "purpose": "INVOICE_PAYMENT",
    })
    check("payment request while frozen", r.status_code == 200, r.text)
    tid = r.json()["id"]
    r = c.post(f"/api/wallet/topups/{tid}/approve", headers=SA, json={})
    check("approve invoice payment", r.status_code == 200, r.text)

    db = SessionLocal()
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == inv_id).first()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("invoices marked paid", (inv.status or "").lower() == "paid", inv.status)
    check("auto-unfrozen after approve", not pp.center_is_frozen(center), (center.frozen_at, center.frozen_type))
    db.close()


def test_frozen_centre_403_upload_and_view():
    cid = make_center("Block Centre", "block@postpaid.test", "Pass123!")
    # Upload a case while centre is still active
    r = c.post("/api/reports", headers=SA, json={
        "fullName": "View Block",
        "patientNumber": "",
        "age": 30,
        "gender": "Male",
        "phone": "9000000000",
        "radiologyCenterId": cid,
        "radiologyCenterName": "Block Centre",
        "referringPhysicianId": "ref-1",
        "referringPhysicianName": "REF",
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "03-12-2026",
        "modality": "X-Ray",
        "bodyParts": ["CHEST PA"],
        "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
    })
    check("seed case before freeze", r.status_code == 200, r.text)
    case_id = r.json()["id"]

    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    pp.apply_center_freeze(
        db, center, reason="Manual block test", frozen_type="MANUAL", frozen_by="SA", commit=True,
    )
    db.close()

    CH, user = login("block@postpaid.test", "Pass123!")
    check("frozen centre can still login", user.get("role") == "CENTER")

    r = c.post("/api/reports", headers=CH, json={
        "fullName": "Blocked Upload",
        "patientNumber": "",
        "age": 30,
        "gender": "Male",
        "phone": "9000000000",
        "radiologyCenterId": cid,
        "radiologyCenterName": "Block Centre",
        "referringPhysicianId": "ref-1",
        "referringPhysicianName": "REF",
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "03-12-2026",
        "modality": "X-Ray",
        "bodyParts": ["CHEST PA"],
        "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
    })
    check("frozen upload 403", r.status_code == 403, r.text)
    detail = r.json().get("detail")
    if isinstance(detail, dict):
        check("CENTRE_FROZEN code", detail.get("code") == "CENTRE_FROZEN", detail)
    else:
        check("CENTRE_FROZEN in detail", "CENTRE_FROZEN" in str(detail) or "frozen" in str(detail).lower(), detail)

    r = c.get(f"/api/reports/{case_id}", headers=CH)
    check("frozen centre report view 403", r.status_code == 403, r.text)
    detail = r.json().get("detail")
    if isinstance(detail, dict):
        check("view CENTRE_FROZEN code", detail.get("code") == "CENTRE_FROZEN", detail)


def test_sa_manual_freeze_and_activate():
    cid = make_center("Manual Centre", "manual@postpaid.test", "Pass123!")
    r = c.put(f"/api/centers/{cid}/freeze", headers=SA, json={"frozen": True})
    check("freeze without reason rejected", r.status_code == 400, r.text)

    r = c.put(f"/api/centers/{cid}/freeze", headers=SA, json={
        "frozen": True, "reason": "Compliance hold",
    })
    check("manual freeze with reason", r.status_code == 200, r.text)
    body = r.json()
    check("isFrozen true", body.get("isFrozen") or body.get("frozenAt"), body)
    check("reason stored", body.get("frozenReason") == "Compliance hold", body)
    check("type MANUAL", body.get("frozenType") == "MANUAL", body)

    # Payment should NOT lift manual freeze
    seed_unpaid_invoice(cid, "Manual Centre", "2026-11", 30)
    r = c.post(f"/api/wallet/centers/{cid}/topups", headers=SA, json={
        "amount": 30, "purpose": "INVOICE_PAYMENT",
    })
    tid = r.json()["id"]
    c.post(f"/api/wallet/topups/{tid}/approve", headers=SA, json={})
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("manual freeze not lifted by payment", pp.center_is_frozen(center) and center.frozen_type == "MANUAL")
    db.close()

    r = c.put(f"/api/centers/{cid}/freeze", headers=SA, json={
        "frozen": False, "note": "Cleared after review",
    })
    check("SA activate without payment", r.status_code == 200 and not (r.json().get("isFrozen") or r.json().get("frozenAt")), r.text)


def test_prepaid_unaffected():
    cid = make_center("Prepaid Safe", "prepaidsafe@postpaid.test", "Pass123!")
    r = c.put(f"/api/wallet/centers/{cid}/mode", headers=SA, json={"billingMode": "prepaid"})
    check("set prepaid", r.status_code == 200, r.text)
    seed_unpaid_invoice(cid, "Prepaid Safe", "2026-11", 100)
    db = SessionLocal()
    summary = pp.postpaid_due_summary(db, cid, as_of=day_ist(3))
    check("prepaid due amount 0", summary["amount"] == 0, summary)
    out = pp.run_auto_freeze(db, as_of=day_ist(6))
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("prepaid not auto-frozen", not pp.center_is_frozen(center), out)
    db.close()


def test_activate_auto_keeps_until_next_month():
    cid = make_center("Exempt Centre", "exempt@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Exempt Centre", "2026-11", 50)
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    pp.apply_center_freeze(db, center, reason="auto", frozen_type="AUTO_UNPAID", frozen_by="system", commit=True)
    pp.apply_center_unfreeze(db, center, note="SA activate", actor=None, commit=True, exempt_rest_of_month=True)
    out = pp.run_auto_freeze(db, as_of=day_ist(7))
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("exempt until next month", not pp.center_is_frozen(center), (out, (center.metadata_ or {}).get("postpaidFreezeExemptPeriod")))
    db.close()


def test_manual_freeze_activate_holds_exemption():
    """Any SA activate (incl. MANUAL) sets postpaidFreezeExemptPeriod and holds through day-6."""
    cid = make_center("Manual Exempt", "manualexempt@postpaid.test", "Pass123!")
    seed_unpaid_invoice(cid, "Manual Exempt", "2026-11", 40)
    r = c.put(f"/api/centers/{cid}/freeze", headers=SA, json={
        "frozen": True, "reason": "Manual hold",
    })
    check("manual freeze ok", r.status_code == 200, r.text)
    r = c.put(f"/api/centers/{cid}/freeze", headers=SA, json={
        "frozen": False, "note": "Activate without paying",
    })
    check("manual activate ok", r.status_code == 200, r.text)
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    exempt = (center.metadata_ or {}).get("postpaidFreezeExemptPeriod")
    check("manual activate sets exempt period", bool(exempt), center.metadata_)
    out = pp.run_auto_freeze(db, as_of=day_ist(8))
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("manual activate holds past day-6", not pp.center_is_frozen(center), (out, exempt))
    db.close()


def test_mark_paid_unfreezes_auto():
    cid = make_center("Mark Paid Unfreeze", "markpaid@postpaid.test", "Pass123!")
    inv_id = seed_unpaid_invoice(cid, "Mark Paid Unfreeze", "2026-11", 55)
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    pp.apply_center_freeze(
        db, center, reason="auto unpaid", frozen_type="AUTO_UNPAID", frozen_by="system", commit=True,
    )
    check("precondition frozen AUTO", pp.center_is_frozen(center) and center.frozen_type == "AUTO_UNPAID")
    db.close()

    r = c.patch(f"/api/invoices/{inv_id}/status", headers=SA, json={"status": "paid"})
    check("manual mark paid", r.status_code == 200, r.text)
    db = SessionLocal()
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    check("mark paid unfreezes AUTO", not pp.center_is_frozen(center), (center.is_frozen, center.frozen_type))
    db.close()


def test_frozen_centre_list_blanks_findings():
    cid = make_center("Frozen List", "frozenlist@postpaid.test", "Pass123!")
    # Seed while active (SA upload), then freeze, then centre lists
    r = c.post("/api/reports", headers=SA, json={
        "fullName": "Frozen List Patient",
        "patientNumber": "",
        "age": 33,
        "gender": "Male",
        "phone": "9000000011",
        "radiologyCenterId": cid,
        "radiologyCenterName": "Frozen List",
        "referringPhysicianId": "ref-1",
        "referringPhysicianName": "REF",
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "01-12-2026",
        "modality": "X-Ray",
        "bodyParts": ["CHEST PA"],
        "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
    })
    check("upload for frozen list", r.status_code == 200, r.text)
    case_id = r.json()["id"]
    db = SessionLocal()
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    meta = dict(case.metadata_ or {})
    meta["findings"] = "Secret findings text"
    meta["impression"] = "Secret impression"
    meta["reportsByBodyPart"] = {"CHEST PA": "findings body"}
    meta["impressionsByBodyPart"] = {"CHEST PA": "impression body"}
    meta["docContent"] = "<p>secret</p>"
    case.metadata_ = meta
    case.status = "Completed"
    try:
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(case, "metadata_")
    except Exception:
        pass
    for st in db.query(StudyDB).filter(StudyDB.case_id == case_id).all():
        st.findings = "Study secret findings"
        st.impression = "Study secret impression"
        if hasattr(st, "technique"):
            st.technique = "Study secret technique"
        if hasattr(st, "doc_content"):
            st.doc_content = "<p>study secret</p>"
    center = db.query(CenterDB).filter(CenterDB.id == cid).first()
    pp.apply_center_freeze(
        db, center, reason="list blank test", frozen_type="MANUAL", frozen_by="SA", commit=False,
    )
    db.commit()
    db.close()

    CH, user = login("frozenlist@postpaid.test", "Pass123!")
    check("login includes postpaidDue", isinstance(user.get("postpaidDue"), dict), user)
    check("login postpaidDue frozen", user.get("postpaidDue", {}).get("frozen") is True, user.get("postpaidDue"))
    r = c.get("/api/reports", headers=CH)
    check("frozen list 200", r.status_code == 200, r.text)
    body = r.json()
    items = body.get("items") if isinstance(body, dict) else body
    check("frozen list has items", isinstance(items, list) and len(items) >= 1, body)
    hit = next((it for it in items if it.get("id") == case_id), items[0])
    check("findings blanked", hit.get("findings") in (None, "", {}), hit)
    check("impression blanked", hit.get("impression") in (None, "", {}), hit)
    check("reportsByBodyPart blanked", hit.get("reportsByBodyPart") in (None, {}, []), hit)
    check("impressionsByBodyPart blanked", hit.get("impressionsByBodyPart") in (None, {}, []), hit)
    check("docContent blanked", hit.get("docContent") in (None, ""), hit)
    check("centreFrozen flag", hit.get("centreFrozen") is True or (isinstance(body, dict) and body.get("centreFrozen") is True), hit)
    studies = hit.get("studies") or []
    check("studies present for blank check", isinstance(studies, list) and len(studies) >= 1, hit)
    for i, st in enumerate(studies):
        check(f"study[{i}] findings blanked", st.get("findings") in (None, ""), st)
        check(f"study[{i}] impression blanked", st.get("impression") in (None, ""), st)
        check(f"study[{i}] technique blanked", st.get("technique") in (None, ""), st)
        check(f"study[{i}] docContent blanked", st.get("docContent") in (None, ""), st)


def test_first_wallet_request_after_restart_no_hang():
    """After startup ensure_* (no bind), first wallet call must not re-ALTER / hang."""
    cid = make_center("Restart Wallet", "restartw@postpaid.test", "Pass123!")
    # Simulate process restart flags then re-run startup ensures
    wallet_svc._ensured = False
    pp._ensured = False
    t0 = time.time()
    pp.ensure_postpaid_columns()
    wallet_svc.ensure_wallet_tables()
    startup_ms = (time.time() - t0) * 1000
    check("startup ensure flags set", wallet_svc._ensured is True and pp._ensured is True)
    t1 = time.time()
    r = c.get(f"/api/wallet/centers/{cid}", headers=SA)
    elapsed = time.time() - t1
    check("first wallet after restart 200", r.status_code == 200, r.text)
    check("first wallet after restart fast", elapsed < 3.0, {"elapsed": elapsed, "startup_ms": startup_ms})


def test_concurrent_postpaid_signoffs_all_billed():
    """Eight concurrent first-of-period sign-offs must all land on the open invoice."""
    cid = make_center("Conc Post", "concpost@postpaid.test", "Pass123!")
    # Ensure postpaid mode (default)
    case_ids = []
    for i in range(8):
        r = c.post("/api/reports", headers=SA, json={
            "fullName": f"Conc Post Patient {i}",
            "patientNumber": "",
            "age": 40,
            "gender": "Female",
            "phone": "9000000022",
            "radiologyCenterId": cid,
            "radiologyCenterName": "Conc Post",
            "referringPhysicianId": "ref-1",
            "referringPhysicianName": "REF",
            "assignedDoctorIds": ["ALL"],
            "status": "Pending",
            "studyDate": "01-12-2026",
            "modality": "X-Ray",
            "bodyParts": ["CHEST PA"],
            "studyUploads": [{"bodyPart": "CHEST PA", "images": [], "views": ["PA"]}],
        })
        check(f"upload conc post {i}", r.status_code == 200, r.text)
        case_ids.append(r.json()["id"])

    def bill_one(case_id):
        db = SessionLocal()
        try:
            studies = db.query(StudyDB).filter(StudyDB.case_id == case_id).all()
            for st in studies:
                st.status = "SIGNED"
                st.signed_by = "doc-conc"
                st.signed_by_name = "Conc Doc"
            case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
            if case:
                case.status = "Completed"
            db.commit()
            billing_svc.create_billing_on_sign_off(db, case_id=case_id)
            db.commit()
            return True
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(bill_one, cid_) for cid_ in case_ids]
        for f in as_completed(futs):
            check("concurrent bill ok", f.result() is True)

    db = SessionLocal()
    period = billing_svc.current_billing_period()
    inv = (
        db.query(InvoiceDB)
        .filter(
            InvoiceDB.party_type == "center",
            InvoiceDB.party_id == cid,
            InvoiceDB.billing_period == period,
        )
        .first()
    )
    check("concurrent open invoice exists", inv is not None)
    lines = (
        db.query(InvoiceLineItemDB)
        .filter(InvoiceLineItemDB.invoice_id == inv.id, InvoiceLineItemDB.center_id == cid)
        .all()
    )
    active = [li for li in lines if (li.status or "").upper() not in ("EXCLUDED_DELETED",)]
    check("concurrent 8 centre lines billed", len(active) >= 8, {"n": len(active), "inv": inv.id if inv else None})
    db.close()


if __name__ == "__main__":
    test_day_1_5_shows_due()
    test_daily_due_reminder_days_1_5()
    test_day_6_freezes_unpaid_only()
    test_pending_request_blocks_freeze()
    test_approve_pays_and_unfreezes()
    test_frozen_centre_403_upload_and_view()
    test_sa_manual_freeze_and_activate()
    test_prepaid_unaffected()
    test_activate_auto_keeps_until_next_month()
    test_manual_freeze_activate_holds_exemption()
    test_mark_paid_unfreezes_auto()
    test_frozen_centre_list_blanks_findings()
    test_first_wallet_request_after_restart_no_hang()
    test_concurrent_postpaid_signoffs_all_billed()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        sys.exit(1)
