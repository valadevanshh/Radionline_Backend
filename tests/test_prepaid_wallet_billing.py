"""Prepaid/postpaid wallet billing: concurrency, upload guard, refund, mode, invoices.

Forward-only: does not mutate pre-seeded invoice/wallet rows beyond what the flows create.
Uses isolated SQLite (unreachable DATABASE_URL).
"""
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

TMP = tempfile.mkdtemp(prefix="prepaid_wallet_")
os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/none"
os.environ["ALLOW_SQLITE_FALLBACK"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["FILE_STORAGE_TRANSPORT"] = "local"
os.environ["FILE_STORAGE_ROOT"] = os.path.join(TMP, "files")
os.environ["JWT_SECRET"] = "prepaid-wallet-test-secret"

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.chdir(TMP)

from app.database import engine, Base, SessionLocal  # noqa: E402

assert engine.dialect.name == "sqlite", engine.url
import app.models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
from app.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app.models import (  # noqa: E402
    CaseDB,
    CenterDB,
    CenterWalletDB,
    DoctorDB,
    InvoiceDB,
    InvoiceLineItemDB,
    StudyDB,
    UserDB,
    WalletTransactionDB,
)
from app.security import hash_password  # noqa: E402
from app.routers import wallet as wallet_svc  # noqa: E402
from app import billing as billing_svc  # noqa: E402
from app.soft_delete import soft_delete_case, soft_restore_case  # noqa: E402

c = TestClient(app)
results = []


def check(name, cond, extra=""):
    ok = bool(cond)
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (("  -> " + str(extra)[:500]) if not ok else ""))
    assert ok, f"{name}: {extra}"


db = SessionLocal()
if not db.query(UserDB).filter(UserDB.email == "sa@wallet.test").first():
    db.add(UserDB(
        email="sa@wallet.test",
        name="Wallet SA",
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


SA, _ = login("sa@wallet.test", "SaPass123!")


def make_center(name, email, password, prepaid=False, balance=0):
    r = c.post("/api/centers", headers=SA, json={
        "centerName": name,
        "email": email,
        "contactNumber": "9000000001",
        "username": email,
        "password": password,
    })
    check(f"create centre {name}", r.status_code == 200, r.text)
    cid = r.json()["id"]
    if prepaid:
        r = c.put(f"/api/wallet/centers/{cid}/mode", headers=SA, json={"billingMode": "prepaid"})
        check(f"mode prepaid {name}", r.status_code == 200, r.text)
        if balance:
            r = c.post(
                f"/api/wallet/centers/{cid}/adjust",
                headers=SA,
                json={"amount": balance, "note": "test seed"},
            )
            check(f"seed balance {name}", r.status_code == 200, r.text)
    return cid


def make_doctor(name, email, password):
    first, last = name.split(" ", 1)
    r = c.post("/api/doctors", headers=SA, json={
        "firstName": first,
        "lastName": last,
        "fullName": name,
        "email": email,
        "contactNumber": "9000000002",
        "username": email,
        "password": password,
    })
    check(f"create doctor {name}", r.status_code == 200, r.text)
    return r.json()["id"]


def upload_case(center_id, full_name, body_part="CHEST PA"):
    r = c.post("/api/reports", headers=SA, json={
        "fullName": full_name,
        "patientNumber": "",
        "age": 40,
        "gender": "Female",
        "phone": "9000000099",
        "radiologyCenterId": center_id,
        "radiologyCenterName": "ignored",
        "referringPhysicianId": "ref-1",
        "referringPhysicianName": "REFERRER TEST",
        "assignedDoctorIds": ["ALL"],
        "status": "Pending",
        "studyDate": "03-12-2026",
        "modality": "X-Ray",
        "bodyParts": [body_part],
        "studyUploads": [{"bodyPart": body_part, "images": [], "views": ["PA"]}],
    })
    return r


def sign_case(case_id, doctor_headers):
    r = c.post(f"/api/reports/{case_id}/claim", headers=doctor_headers, json={
        "doctorId": "ignored",
        "doctorName": "ignored",
    })
    check(f"claim {case_id}", r.status_code == 200, r.text)
    loaded = c.get(f"/api/reports/{case_id}", headers=SA).json()
    study = (loaded.get("studies") or [None])[0]
    if not study:
        return None
    r = c.post(
        f"/api/reports/{case_id}/studies/{study['id']}/sign",
        headers=doctor_headers,
        json={"findings": "Normal.", "impression": "Normal."},
    )
    check(f"sign {case_id}", r.status_code == 200, r.text)
    return r.json() if r.status_code == 200 else None


def test_concurrent_signoff_debits():
    cid = make_center("Conc Centre", "conc@wallet.test", "Pass123!", prepaid=True, balance=10000)
    doc_id = make_doctor("Conc Doc", "concdoc@wallet.test", "Pass123!")
    DH, _ = login("concdoc@wallet.test", "Pass123!")
    case_ids = []
    for i in range(8):
        r = upload_case(cid, f"Conc Patient {i}")
        check(f"upload concurrent {i}", r.status_code == 200, r.text)
        case_ids.append(r.json()["id"])
        # Claim + prepare doctor attribution via claim before concurrent billing
        c.post(f"/api/reports/{case_ids[-1]}/claim", headers=DH, json={
            "doctorId": doc_id,
            "doctorName": "Conc Doc",
        })

    def bill_one(case_id):
        db = SessionLocal()
        try:
            # Mark studies signed so doctor lines exist; billing itself is what we race.
            studies = db.query(StudyDB).filter(StudyDB.case_id == case_id).all()
            for st in studies:
                st.status = "SIGNED"
                st.signed_by = doc_id
                st.signed_by_name = "Conc Doc"
                st.claimed_by = doc_id
            db.commit()
            summary = billing_svc.create_billing_on_sign_off(db, case_id=case_id)
            db.commit()
            return summary
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(bill_one, cid_) for cid_ in case_ids]
        for f in as_completed(futs):
            f.result()

    db = SessionLocal()
    w = db.query(CenterWalletDB).filter(CenterWalletDB.center_id == cid).first()
    txns = db.query(WalletTransactionDB).filter(WalletTransactionDB.center_id == cid).all()
    bal = int(w.balance_inr or 0)
    txn_sum = sum(int(t.amount_inr or 0) for t in txns)
    check("concurrent balance == sum(txns)", bal == txn_sum, {"bal": bal, "sum": txn_sum, "n": len(txns)})
    charges = [t for t in txns if t.kind == "CHARGE"]
    check("concurrent 8 CHARGE txns", len(charges) == 8, len(charges))
    prepaid_lines = (
        db.query(InvoiceLineItemDB)
        .filter(InvoiceLineItemDB.center_id == cid, InvoiceLineItemDB.status == "PREPAID_WALLET")
        .count()
    )
    check("concurrent prepaid wallet lines", prepaid_lines == 8, prepaid_lines)
    db.close()


def test_upload_guard_thirty_rupees():
    cid = make_center("Guard Centre", "guard@wallet.test", "Pass123!", prepaid=True, balance=30)
    # 5 one-view uploads: first should succeed (₹30), rest should 402 once unbilled pending accumulates
    ok = 0
    blocked = 0
    for i in range(5):
        r = upload_case(cid, f"Guard Patient {i}")
        if r.status_code == 200:
            ok += 1
        elif r.status_code == 402:
            blocked += 1
        else:
            check(f"unexpected upload status {i}", False, r.status_code)
    check("₹30 wallet accepts only covered uploads", ok == 1 and blocked == 4, {"ok": ok, "blocked": blocked})


def test_delete_refunds_wallet():
    cid = make_center("Refund Centre", "refund@wallet.test", "Pass123!", prepaid=True, balance=100)
    make_doctor("Refund Doc", "refunddoc@wallet.test", "Pass123!")
    DH, _ = login("refunddoc@wallet.test", "Pass123!")
    r = upload_case(cid, "Refund Patient")
    check("refund upload", r.status_code == 200, r.text)
    case_id = r.json()["id"]
    sign_case(case_id, DH)
    db = SessionLocal()
    before = db.query(CenterWalletDB).filter(CenterWalletDB.center_id == cid).first()
    bal_before = int(before.balance_inr or 0)
    soft_delete_case(db, case_id)
    db.commit()
    after = db.query(CenterWalletDB).filter(CenterWalletDB.center_id == cid).first()
    bal_after = int(after.balance_inr or 0)
    refunds = (
        db.query(WalletTransactionDB)
        .filter(WalletTransactionDB.center_id == cid, WalletTransactionDB.kind == "REFUND")
        .all()
    )
    check("delete refunds wallet", bal_after > bal_before and len(refunds) == 1, {
        "before": bal_before, "after": bal_after, "refunds": len(refunds),
    })
    # Restore re-charges
    soft_restore_case(db, case_id)
    db.commit()
    restored = db.query(CenterWalletDB).filter(CenterWalletDB.center_id == cid).first()
    restore_charges = (
        db.query(WalletTransactionDB)
        .filter(
            WalletTransactionDB.center_id == cid,
            WalletTransactionDB.kind == "CHARGE",
            WalletTransactionDB.ref.like(f"case:{case_id}:restore%"),
        )
        .count()
    )
    check("restore re-charges", int(restored.balance_inr or 0) == bal_before and restore_charges == 1, {
        "bal": restored.balance_inr, "expected": bal_before, "restore_charges": restore_charges,
    })
    db.close()


def test_mode_switch_pending_case():
    cid = make_center("Mode Centre", "mode@wallet.test", "Pass123!", prepaid=True, balance=500)
    make_doctor("Mode Doc", "modedoc@wallet.test", "Pass123!")
    DH, _ = login("modedoc@wallet.test", "Pass123!")
    r = upload_case(cid, "Mode Pending Patient")
    check("mode upload", r.status_code == 200, r.text)
    case_id = r.json()["id"]
    db = SessionLocal()
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    check("billingModeAtUpload stamped prepaid", (case.metadata_ or {}).get("billingModeAtUpload") == "prepaid")
    db.close()

    r = c.put(f"/api/wallet/centers/{cid}/mode", headers=SA, json={"billingMode": "postpaid"})
    check("switch to postpaid", r.status_code == 200, r.text)
    body = r.json()
    check("postpaid residual balance shown", (body.get("residualBalance") or 0) > 0, body)
    check("mode changedAt recorded", bool(body.get("billingModeChangedAt")), body)

    sign_case(case_id, DH)
    db = SessionLocal()
    lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.case_id == case_id).all()
    center_lines = [li for li in lines if (li.id or "").startswith("ili-c-")]
    check(
        "pending prepaid case still PREPAID_WALLET after mode switch",
        center_lines and all(billing_svc.line_item_status(li) == "PREPAID_WALLET" for li in center_lines),
        [billing_svc.line_item_status(li) for li in center_lines],
    )
    db.close()


def test_paid_invoice_not_grown():
    cid = make_center("PaidGrow Centre", "paidgrow@wallet.test", "Pass123!", prepaid=False)
    make_doctor("PaidGrow Doc", "paidgrowdoc@wallet.test", "Pass123!")
    DH, _ = login("paidgrowdoc@wallet.test", "Pass123!")
    r = upload_case(cid, "PaidGrow One")
    case1 = r.json()["id"]
    sign_case(case1, DH)

    listed = c.get("/api/invoices", headers=SA, params={"partyType": "center", "partyId": cid})
    inv_id = listed.json()[0]["id"]
    r = c.patch(f"/api/invoices/{inv_id}/status", headers=SA, json={"status": "paid"})
    check("mark invoice paid", r.status_code == 200, r.text)

    r = upload_case(cid, "PaidGrow Two")
    case2 = r.json()["id"]
    sign_case(case2, DH)

    db = SessionLocal()
    lines_on_paid = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == inv_id).all()
    case2_on_paid = [li for li in lines_on_paid if li.case_id == case2]
    check("paid invoice not grown", len(case2_on_paid) == 0, len(case2_on_paid))
    case2_lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.case_id == case2).all()
    check("supplementary invoice got new lines", len(case2_lines) > 0, len(case2_lines))
    new_inv_ids = {li.invoice_id for li in case2_lines}
    check("new lines not on paid invoice", inv_id not in new_inv_ids, new_inv_ids)
    db.close()


def test_delete_then_mark_paid_excludes_line():
    cid = make_center("DelPay Centre", "delpay@wallet.test", "Pass123!", prepaid=False)
    make_doctor("DelPay Doc", "delpaydoc@wallet.test", "Pass123!")
    DH, _ = login("delpaydoc@wallet.test", "Pass123!")
    r = upload_case(cid, "Keep Patient")
    keep_id = r.json()["id"]
    sign_case(keep_id, DH)
    r = upload_case(cid, "Delete Patient")
    del_id = r.json()["id"]
    sign_case(del_id, DH)

    listed = c.get("/api/invoices", headers=SA, params={"partyType": "center", "partyId": cid})
    inv_id = listed.json()[0]["id"]

    db = SessionLocal()
    soft_delete_case(db, del_id)
    # Immediate mark paid (same session path as API)
    billing_svc.set_invoice_status(db, inv_id, "paid")
    db.commit()
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == inv_id).first()
    lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == inv_id).all()
    del_line = next((li for li in lines if li.case_id == del_id), None)
    check("delete then mark-paid excludes line", del_line is not None and billing_svc.line_item_status(del_line) == "EXCLUDED_DELETED")
    counted = billing_svc.counted_lines(inv, lines)
    check(
        "paid total excludes deleted line",
        int(inv.total_amount or 0) == sum(int(li.amount or 0) for li in counted),
        {"total": inv.total_amount, "counted": sum(int(li.amount or 0) for li in counted)},
    )
    check("deleted line not in counted", all(li.case_id != del_id for li in counted))
    db.close()


def test_adjust_endpoint():
    cid = make_center("Adj Centre", "adj@wallet.test", "Pass123!", prepaid=True, balance=10)
    r = c.post(
        f"/api/wallet/centers/{cid}/adjust",
        headers=SA,
        json={"amount": 50, "note": "manual top-up correction"},
    )
    check("adjust endpoint", r.status_code == 200, r.text)
    check("adjust balance", r.json().get("balance") == 60, r.json())
    detail = c.get(f"/api/wallet/centers/{cid}", headers=SA).json()
    kinds = [t["kind"] for t in (detail.get("transactions") or [])]
    check("adjust txn present", "ADJUST" in kinds, kinds)


if __name__ == "__main__":
    test_concurrent_signoff_debits()
    test_upload_guard_thirty_rupees()
    test_delete_refunds_wallet()
    test_mode_switch_pending_case()
    test_paid_invoice_not_grown()
    test_delete_then_mark_paid_excludes_line()
    test_adjust_endpoint()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)
