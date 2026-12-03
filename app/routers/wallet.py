"""Centre prepaid wallet (t83).

A centre is postpaid (monthly invoices, the default) or prepaid (metadata.billingMode).
Prepaid centres keep a wallet balance in INR:
  * the centre adds money by paying the platform UPI ID and marking "Payment done"
    -> a PENDING top-up request;
  * the Super Admin checks the payment and approves (balance credited) or rejects;
  * each completed case debits the centre charge billed at sign-off (once per case);
  * a new upload is refused while the balance cannot cover this upload + unbilled cases.
Cases stamp billingModeAtUpload and are billed by that mode (missing = current mode).

Tables center_wallets / wallet_topups / wallet_transactions are additive and are
created on first use (only when a wallet endpoint is called or a centre is prepaid).

GET  /api/wallet/centers                       SA: every centre with mode + balance
GET  /api/wallet/centers/{id}                  SA / centre login linked to that centre
PUT  /api/wallet/centers/{id}/mode             SA: {"billingMode": "prepaid"|"postpaid"}
POST /api/wallet/centers/{id}/topups           centre admin (or SA): {"amount", "reference"}
POST /api/wallet/centers/{id}/adjust           SA: {"amount": +/-, "note"}
GET  /api/wallet/topups?status=PENDING         SA
POST /api/wallet/topups/{id}/approve           SA
POST /api/wallet/topups/{id}/reject            SA: {"note"}
"""
import logging
import os
import uuid
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import text as sa_text

import re

from app.database import get_db, engine, Base
from app.models import (
    CenterDB,
    CaseDB,
    UserDB,
    CenterWalletDB,
    WalletTopupDB,
    WalletTransactionDB,
    PaymentCollectionAccountDB,
    InvoiceLineItemDB,
)
from app.security import get_current_user, require_roles
from app import access as access_svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/wallet", tags=["Wallet"])

# Env fallback only when no collection account has been selected in the UI yet.
WALLET_UPI_ID = os.getenv("WALLET_UPI_ID", "devanshvala786@okicici")
WALLET_UPI_NAME = os.getenv("WALLET_UPI_NAME", "Radionline")
DEFAULT_TOPUP_INR = 1000
MAX_TOPUP_INR = 500000
MAX_ADJUST_INR = 500000
LOW_BALANCE_REPORTS = 3  # "running low" warning below this many report charges
UPI_RE = re.compile(r"^[\w.\-]{2,}@[A-Za-z][\w.\-]{1,}$")

KIND_CHARGE = "CHARGE"
KIND_REFUND = "REFUND"
KIND_TOPUP = "TOPUP"
KIND_ADJUST = "ADJUST"

_ensured = False


def ensure_wallet_tables(bind=None) -> None:
    global _ensured
    target = bind or engine
    if _ensured and bind is None:
        return
    Base.metadata.create_all(
        bind=target,
        tables=[
            CenterWalletDB.__table__,
            WalletTopupDB.__table__,
            WalletTransactionDB.__table__,
            PaymentCollectionAccountDB.__table__,
        ],
    )
    # Partial unique index: one CHARGE/REFUND per ref. Additive; must not fail on existing rows.
    try:
        with target.begin() as conn:
            conn.execute(sa_text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_txn_charge_refund_ref "
                "ON wallet_transactions (ref) WHERE kind IN ('CHARGE', 'REFUND')"
            ))
    except Exception as e:
        logger.warning("wallet unique index ensure skipped: %s", e)
    if bind is None:
        _ensured = True


def _now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def billing_mode(center: Optional[CenterDB]) -> str:
    mode = ((center.metadata_ or {}).get("billingMode") if center is not None else None) or "postpaid"
    return "prepaid" if str(mode).lower() == "prepaid" else "postpaid"


def case_billing_mode(db: Session, case: Optional[CaseDB], center: Optional[CenterDB] = None) -> str:
    """Bill each case by the mode stamped at upload; missing stamp = current centre mode."""
    if case is not None:
        stamped = ((case.metadata_ or {}).get("billingModeAtUpload") or "").strip().lower()
        if stamped in ("prepaid", "postpaid"):
            return stamped
    if center is None and case is not None:
        center = db.query(CenterDB).filter(CenterDB.id == case.radiology_center_id).first()
    return billing_mode(center)


def stamp_billing_mode_at_upload(db: Session, case: CaseDB) -> None:
    """Persist the centre's billing mode on the case at upload (forward-only)."""
    if case is None:
        return
    meta = dict(case.metadata_ or {})
    if meta.get("billingModeAtUpload") in ("prepaid", "postpaid"):
        return
    center = db.query(CenterDB).filter(CenterDB.id == case.radiology_center_id).first()
    meta["billingModeAtUpload"] = billing_mode(center)
    case.metadata_ = meta


def report_charge(db: Session, center_id: str) -> int:
    """One report = the centre's first-study charge (what the cheapest case costs)."""
    try:
        from app import billing as billing_svc
        return int(billing_svc.rates_for_center(db, center_id).center_first_inr)
    except Exception:  # pragma: no cover - fall back to the default rate card
        from app import pricing
        return int(pricing.CENTER_FIRST_STUDY_INR)


def estimate_views_charge(db: Session, center_id: str, n_views: int) -> int:
    """Estimated centre charge for n_views on a single study (first + additional)."""
    n = max(1, int(n_views or 1))
    try:
        from app import billing as billing_svc
        rates = billing_svc.rates_for_center(db, center_id)
        return int(sum(rates.center_amount(1 + offset) for offset in range(n)))
    except Exception:
        return int(report_charge(db, center_id) * n)


def estimate_upload_charge(
    db: Session,
    center_id: str,
    studies: Optional[List] = None,
    *,
    upload_views: Optional[int] = None,
) -> int:
    """Estimate charge for an upload: each study restarts at the first-unit rate.

    ``studies`` may be study_image_map tuples ``(body_part, images, views)`` or
    dicts with ``bodyPart`` / ``views``.
    """
    try:
        from app.view_billing import billable_view_count
        from app import billing as billing_svc
        rates = billing_svc.rates_for_center(db, center_id)
    except Exception:
        if upload_views is not None:
            return estimate_views_charge(db, center_id, upload_views)
        return report_charge(db, center_id)
    if studies:
        total = 0
        for item in studies:
            if isinstance(item, dict):
                bp = item.get("bodyPart") or ""
                views = item.get("views")
            elif isinstance(item, (list, tuple)):
                bp = (item[0] if item else "") or ""
                views = item[2] if len(item) >= 3 else None
            else:
                bp, views = "", None
            n = billable_view_count(body_part=bp or "", explicit_views=views)
            total += sum(rates.center_amount(1 + offset) for offset in range(max(1, n)))
        return int(total)
    if upload_views is not None:
        return estimate_views_charge(db, center_id, upload_views)
    return report_charge(db, center_id)


def estimate_case_charge(db: Session, case: CaseDB) -> int:
    """Estimated centre charge for an existing case from its studies/views."""
    try:
        from app import billing as billing_svc
        studies = billing_svc.billing_ordered_studies(db, case.id)
        if not studies:
            return report_charge(db, case.radiology_center_id)
        total = 0
        rates = billing_svc.rates_for_center(db, case.radiology_center_id)
        for study in studies:
            n_views = len(billing_svc._study_view_labels(study))
            total += sum(rates.center_amount(1 + offset) for offset in range(max(1, n_views)))
        return int(total)
    except Exception:
        return report_charge(db, case.radiology_center_id)


def estimate_unbilled_charges(db: Session, center_id: str) -> int:
    """Sum estimated charges of this centre's non-deleted cases that have no invoice line yet."""
    try:
        from app.soft_delete import active_filter
    except ImportError:
        from app.soft_delete import active_filter
    try:
        from app import billing as billing_svc
    except ImportError:
        from app import billing as billing_svc
    cases = (
        active_filter(db.query(CaseDB), CaseDB)
        .filter(CaseDB.radiology_center_id == center_id)
        .all()
    )
    total = 0
    for case in cases:
        if billing_svc.case_already_billed(db, case.id):
            continue
        total += estimate_case_charge(db, case)
    return int(total)


def _wallet(db: Session, center_id: str, create: bool = True, lock: bool = False) -> Optional[CenterWalletDB]:
    """Load the centre wallet. lock=True takes FOR UPDATE before any balance change."""
    ensure_wallet_tables()
    q = db.query(CenterWalletDB).filter(CenterWalletDB.center_id == center_id)
    if lock:
        q = q.with_for_update()
    w = q.first()
    if w is None and create:
        w = CenterWalletDB(center_id=center_id, balance_inr=0, updated_at=_now())
        db.add(w)
        db.flush()
        if lock:
            w = (
                db.query(CenterWalletDB)
                .filter(CenterWalletDB.center_id == center_id)
                .with_for_update()
                .first()
            )
    return w


def _add_txn(db: Session, w: CenterWalletDB, amount: int, kind: str, ref: str, note: str = "") -> WalletTransactionDB:
    w.balance_inr = int(w.balance_inr or 0) + int(amount)
    w.updated_at = _now()
    t = WalletTransactionDB(
        id=f"wtx-{uuid.uuid4().hex[:20]}",
        center_id=w.center_id,
        amount_inr=int(amount),
        kind=kind,
        ref=ref[:150],
        note=(note or "")[:500],
        balance_after=int(w.balance_inr),
        created_at=_now(),
    )
    db.add(t)
    db.flush()
    return t


# ---------------------------------------------------------------- hooks used by billing / upload

def assert_can_upload(
    db: Session,
    center_id: Optional[str],
    *,
    upload_views: int = 1,
    studies: Optional[List] = None,
    estimated_charge: Optional[int] = None,
) -> None:
    """Prepaid centre: refuse upload when wallet cannot cover this upload + unbilled cases.

    Locks the wallet row. Applies to every role that creates a case (including SUPER_ADMIN).
    """
    if not center_id:
        return
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if billing_mode(center) != "prepaid":
        return
    ensure_wallet_tables()
    w = _wallet(db, center_id, create=True, lock=True)
    bal = int(w.balance_inr or 0) if w else 0
    if estimated_charge is not None:
        this_charge = int(estimated_charge)
    elif studies:
        this_charge = estimate_upload_charge(db, center_id, studies)
    else:
        this_charge = estimate_views_charge(db, center_id, upload_views)
    pending = estimate_unbilled_charges(db, center_id)
    need = this_charge + pending
    if bal < need:
        pending_msg = f" plus \u20b9{pending} already uploaded unbilled" if pending else ""
        raise HTTPException(
            status_code=402,
            detail=(
                f"Wallet balance is too low (\u20b9{bal}; this upload needs \u20b9{this_charge}"
                f"{pending_msg}). "
                f"Add money to the wallet to upload new cases."
            ),
        )


def debit_for_case(db: Session, case_id: str, center_id: Optional[str], amount: int,
                   case: Optional[CaseDB] = None) -> Optional[dict]:
    """Prepaid case: debit the centre charge once per case (ref case:<id>).

    Uses billingModeAtUpload when present. Concurrent duplicates hit the unique index
    and are treated as already charged. Balance may go slightly negative after upload.
    """
    if not center_id or not amount:
        return None
    if case is None:
        case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if case_billing_mode(db, case, center) != "prepaid":
        return None
    ensure_wallet_tables()
    ref = f"case:{case_id}"
    if db.query(WalletTransactionDB).filter(
        WalletTransactionDB.ref == ref, WalletTransactionDB.kind == KIND_CHARGE
    ).first():
        existing = db.query(WalletTransactionDB).filter(
            WalletTransactionDB.ref == ref, WalletTransactionDB.kind == KIND_CHARGE
        ).first()
        return {"skipped": True, "reason": "already_debited", "txnId": existing.id if existing else None}
    w = _wallet(db, center_id, create=True, lock=True)
    try:
        with db.begin_nested():
            t = _add_txn(db, w, -abs(int(amount)), KIND_CHARGE, ref, "Report charge")
    except IntegrityError:
        existing = db.query(WalletTransactionDB).filter(
            WalletTransactionDB.ref == ref, WalletTransactionDB.kind == KIND_CHARGE
        ).first()
        return {"skipped": True, "reason": "already_debited", "txnId": existing.id if existing else None}
    logger.info("Wallet debit centre=%s case=%s amount=%s balance=%s", center_id, case_id, amount, w.balance_inr)
    return {"debited": abs(int(amount)), "balance": int(w.balance_inr), "txnId": t.id}


def refund_for_case(db: Session, case_id: str, center_id: Optional[str]) -> Optional[dict]:
    """If the case was charged and not yet refunded, credit a REFUND (ref refund:case:<id>).

    Prefers an unreimbursed restore CHARGE (case:<id>:restore) when present.
    """
    if not center_id or not case_id:
        return None
    ensure_wallet_tables()
    candidates = [
        (f"case:{case_id}:restore", f"refund:case:{case_id}:restore"),
        (f"case:{case_id}", f"refund:case:{case_id}"),
    ]
    charge = None
    refund_ref = None
    for charge_ref, rref in candidates:
        c = (
            db.query(WalletTransactionDB)
            .filter(WalletTransactionDB.ref == charge_ref, WalletTransactionDB.kind == KIND_CHARGE)
            .first()
        )
        if not c:
            continue
        if db.query(WalletTransactionDB).filter(
            WalletTransactionDB.ref == rref, WalletTransactionDB.kind == KIND_REFUND
        ).first():
            continue
        charge = c
        refund_ref = rref
        break
    if not charge or not refund_ref:
        # Distinguish already-refunded original vs never charged
        had_charge = (
            db.query(WalletTransactionDB)
            .filter(
                WalletTransactionDB.kind == KIND_CHARGE,
                WalletTransactionDB.ref.in_([f"case:{case_id}", f"case:{case_id}:restore"]),
            )
            .first()
        )
        if had_charge:
            return {"skipped": True, "reason": "already_refunded"}
        return {"skipped": True, "reason": "no_charge"}
    amount = abs(int(charge.amount_inr or 0))
    if amount <= 0:
        return {"skipped": True, "reason": "zero_charge"}
    w = _wallet(db, center_id, create=True, lock=True)
    try:
        with db.begin_nested():
            t = _add_txn(db, w, amount, KIND_REFUND, refund_ref, "Case deleted — wallet refund")
    except IntegrityError:
        return {"skipped": True, "reason": "already_refunded"}
    logger.info("Wallet refund centre=%s case=%s amount=%s balance=%s", center_id, case_id, amount, w.balance_inr)
    return {"refunded": amount, "balance": int(w.balance_inr), "txnId": t.id}


def recharge_restored_case(db: Session, case_id: str, center_id: Optional[str]) -> Optional[dict]:
    """After restoring a deleted case that was refunded, charge the wallet again."""
    if not center_id or not case_id:
        return None
    ensure_wallet_tables()
    charge_ref = f"case:{case_id}"
    refund_ref = f"refund:case:{case_id}"
    charge = (
        db.query(WalletTransactionDB)
        .filter(WalletTransactionDB.ref == charge_ref, WalletTransactionDB.kind == KIND_CHARGE)
        .first()
    )
    refund = (
        db.query(WalletTransactionDB)
        .filter(WalletTransactionDB.ref == refund_ref, WalletTransactionDB.kind == KIND_REFUND)
        .first()
    )
    if not charge or not refund:
        return {"skipped": True, "reason": "no_refund_to_reverse"}
    # A restored case needs a fresh CHARGE; unique index blocks reusing case:<id>,
    # so use restore:case:<id>:<n> and keep semantics via note + case id in ref prefix.
    # Requirement: Restore re-charges — use a new CHARGE with distinct ref tied to case.
    # Prefer: if original CHARGE exists and REFUND exists, add CHARGE with ref case:<id>:restore:<ts>
    # Actually unique is on ref only for CHARGE/REFUND. Original case:id still held by first CHARGE.
    # So restore charge uses ref `case:{id}:restore` — but WHERE kind IN CHARGE,REFUND unique on ref.
    restore_ref = f"case:{case_id}:restore"
    if db.query(WalletTransactionDB).filter(
        WalletTransactionDB.ref == restore_ref, WalletTransactionDB.kind == KIND_CHARGE
    ).first():
        return {"skipped": True, "reason": "already_recharged"}
    amount = abs(int(charge.amount_inr or 0))
    if amount <= 0:
        return None
    w = _wallet(db, center_id, create=True, lock=True)
    try:
        with db.begin_nested():
            t = _add_txn(db, w, -amount, KIND_CHARGE, restore_ref, "Case restored — wallet re-charge")
    except IntegrityError:
        return {"skipped": True, "reason": "already_recharged"}
    return {"debited": amount, "balance": int(w.balance_inr), "txnId": t.id}


# ---------------------------------------------------------------- collection UPI (QR shown to centres)

def _collection_dict(a: PaymentCollectionAccountDB) -> dict:
    return {
        "id": a.id,
        "label": a.label,
        "upiId": a.upi_id,
        "upiName": a.upi_name,
        "isActive": bool(a.is_active),
        "isSelected": bool(a.is_selected),
        "createdAt": a.created_at,
        "updatedAt": a.updated_at,
    }


def active_collection_upi(db: Session) -> tuple[str, str, Optional[int], Optional[str]]:
    """Return (upiId, upiName, accountId, label) for the Super Admin–selected receive account."""
    ensure_wallet_tables()
    row = (
        db.query(PaymentCollectionAccountDB)
        .filter(PaymentCollectionAccountDB.is_selected == True, PaymentCollectionAccountDB.is_active == True)  # noqa: E712
        .first()
    )
    if row:
        return row.upi_id, row.upi_name or "Radionline", row.id, row.label
    # Fall back to any active account, then env defaults
    any_active = (
        db.query(PaymentCollectionAccountDB)
        .filter(PaymentCollectionAccountDB.is_active == True)  # noqa: E712
        .order_by(PaymentCollectionAccountDB.id.asc())
        .first()
    )
    if any_active:
        return any_active.upi_id, any_active.upi_name or "Radionline", any_active.id, any_active.label
    return WALLET_UPI_ID, WALLET_UPI_NAME, None, None


def _deselect_all(db: Session) -> None:
    for row in db.query(PaymentCollectionAccountDB).filter(PaymentCollectionAccountDB.is_selected == True).all():  # noqa: E712
        row.is_selected = False


# ---------------------------------------------------------------- serialisers

def _topup_dict(t: WalletTopupDB, center_name: Optional[str] = None) -> dict:
    try:
        from app.postpaid import parse_invoice_ids, PURPOSE_TOPUP
    except ImportError:
        from app.postpaid import parse_invoice_ids, PURPOSE_TOPUP
    purpose = (getattr(t, "purpose", None) or PURPOSE_TOPUP).upper()
    return {
        "id": t.id,
        "centerId": t.center_id,
        "centerName": center_name,
        "amount": int(t.amount_inr or 0),
        "reference": t.reference,
        "status": t.status,
        "requestedBy": t.requested_by,
        "requestedAt": t.requested_at,
        "decidedBy": t.decided_by,
        "decidedAt": t.decided_at,
        "note": t.note,
        "purpose": purpose,
        "type": purpose,  # alias for SA UI
        "invoiceIds": parse_invoice_ids(getattr(t, "invoice_ids", None)),
    }


def _case_id_from_ref(ref: str) -> Optional[str]:
    raw = (ref or "").strip()
    if raw.startswith("case:"):
        rest = raw[5:]
        # case:<id> or case:<id>:restore
        return rest.split(":", 1)[0] or None
    if raw.startswith("refund:case:"):
        return raw[len("refund:case:"):].split(":", 1)[0] or None
    return None


def _txn_dict(db: Session, t: WalletTransactionDB) -> dict:
    case_id = _case_id_from_ref(t.ref or "")
    patient_name = None
    patient_number = None
    if case_id:
        case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
        if case:
            patient_name = case.full_name
            patient_number = case.patient_number
    return {
        "id": t.id,
        "amount": int(t.amount_inr or 0),
        "kind": t.kind,
        "ref": t.ref,
        "note": t.note,
        "balanceAfter": int(t.balance_after or 0),
        "createdAt": t.created_at,
        "caseId": case_id,
        "patientName": patient_name,
        "patientNumber": patient_number,
    }


def _summary(db: Session, center: CenterDB, detail: bool = True) -> dict:
    ensure_wallet_tables()
    w = _wallet(db, center.id, create=False)
    bal = int(w.balance_inr or 0) if w else 0
    charge = report_charge(db, center.id)
    mode = billing_mode(center)
    meta = center.metadata_ or {}
    out = {
        "centerId": center.id,
        "centerName": center.center_name,
        "billingMode": mode,
        "balance": bal,
        "reportCharge": charge,
        "insufficient": mode == "prepaid" and bal < charge,
        "lowBalance": mode == "prepaid" and bal < charge * LOW_BALANCE_REPORTS,
        "reportsLeft": (bal // charge) if charge > 0 and bal > 0 else 0,
        "defaultTopup": DEFAULT_TOPUP_INR,
        "billingModeChangedAt": meta.get("billingModeChangedAt"),
        # Postpaid with leftover prepaid balance — surface to SA for settlement awareness.
        "residualBalance": bal if mode == "postpaid" and bal > 0 else 0,
    }
    upi_id, upi_name, collection_id, collection_label = active_collection_upi(db)
    out["upiId"] = upi_id
    out["upiName"] = upi_name
    out["collectionAccountId"] = collection_id
    out["collectionLabel"] = collection_label
    if detail:
        tops = (
            db.query(WalletTopupDB).filter(WalletTopupDB.center_id == center.id)
            .order_by(WalletTopupDB.requested_at.desc()).limit(10).all()
        )
        txns = (
            db.query(WalletTransactionDB).filter(WalletTransactionDB.center_id == center.id)
            .order_by(WalletTransactionDB.created_at.desc()).limit(50).all()
        )
        out["topups"] = [_topup_dict(t, center.center_name) for t in tops]
        out["transactions"] = [_txn_dict(db, t) for t in txns]
    return out


def _center_or_404(db: Session, center_id: str) -> CenterDB:
    c = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Centre not found")
    return c


def _require_center_view(db: Session, user: UserDB, center_id: str) -> None:
    if user.role in ("SUPER_ADMIN", "MANAGER"):
        return
    if user.role == "CENTER" and center_id in (access_svc.linked_center_ids(db, user) or []):
        return
    raise HTTPException(status_code=403, detail="Not allowed to view this centre's wallet")


# ---------------------------------------------------------------- endpoints

class ModeIn(BaseModel):
    billingMode: str


class TopupIn(BaseModel):
    amount: int = DEFAULT_TOPUP_INR
    reference: Optional[str] = None
    # TOPUP (prepaid wallet, default) or INVOICE_PAYMENT (postpaid monthly invoices)
    purpose: Optional[str] = None
    type: Optional[str] = None  # alias of purpose
    invoiceIds: Optional[List[str]] = None


class DecisionIn(BaseModel):
    note: Optional[str] = None


class AdjustIn(BaseModel):
    amount: int
    note: Optional[str] = None


@router.get("/centers")
def list_center_wallets(db: Session = Depends(get_db), _u: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    try:
        from app.soft_delete import active_filter
    except ImportError:
        from app.soft_delete import active_filter
    centers = active_filter(db.query(CenterDB), CenterDB).order_by(CenterDB.center_name.asc()).all()
    return [_summary(db, c, detail=False) for c in centers]


@router.get("/centers/{center_id}")
def get_center_wallet(center_id: str, db: Session = Depends(get_db), user: UserDB = Depends(get_current_user)):
    _require_center_view(db, user, center_id)
    return _summary(db, _center_or_404(db, center_id))


@router.put("/centers/{center_id}/mode")
def set_billing_mode(center_id: str, body: ModeIn, db: Session = Depends(get_db),
                     user: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    mode = (body.billingMode or "").lower()
    if mode not in ("prepaid", "postpaid"):
        raise HTTPException(status_code=400, detail="billingMode must be prepaid or postpaid")
    c = _center_or_404(db, center_id)
    meta = dict(c.metadata_ or {})
    prev = billing_mode(c)
    meta["billingMode"] = mode
    meta["billingModeChangedAt"] = _now()
    meta["billingModeChangedBy"] = (user.name or user.email or str(user.id))[:255]
    c.metadata_ = meta
    if mode == "prepaid":
        _wallet(db, center_id, create=True)
    db.commit()
    summary = _summary(db, c)
    if mode == "postpaid" and summary.get("residualBalance"):
        summary["notice"] = (
            f"Switched to postpaid. Wallet still holds \u20b9{summary['residualBalance']} "
            f"from prepaid use — settle or adjust as needed."
        )
    elif prev != mode:
        summary["notice"] = f"Billing mode changed from {prev} to {mode}."
    return summary


@router.post("/centers/{center_id}/adjust")
def adjust_wallet(
    center_id: str,
    body: AdjustIn,
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    """SA manual ADJUST (+/-). Audited. Does not modify historical CHARGE/REFUND rows."""
    amount = int(body.amount or 0)
    if amount == 0 or abs(amount) > MAX_ADJUST_INR:
        raise HTTPException(status_code=400, detail=f"amount must be non-zero and within \u00b1{MAX_ADJUST_INR}")
    note = (body.note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="note is required for wallet adjustments")
    c = _center_or_404(db, center_id)
    ensure_wallet_tables()
    w = _wallet(db, center_id, create=True, lock=True)
    ref = f"adjust:{uuid.uuid4().hex[:16]}"
    t = _add_txn(db, w, amount, KIND_ADJUST, ref, note)
    try:
        from app.entity_lifecycle import write_audit
    except ImportError:
        from app.entity_lifecycle import write_audit
    write_audit(
        db,
        actor=user,
        action="WALLET_ADJUST",
        entity_type="center_wallet",
        entity_id=center_id,
        before={"balance": int(w.balance_inr or 0) - amount},
        after={"balance": int(w.balance_inr or 0), "amount": amount, "note": note, "txnId": t.id},
    )
    db.commit()
    return {**_summary(db, c), "adjusted": amount, "txnId": t.id}


@router.get("/centers/{center_id}/invoice-due")
def get_invoice_due(center_id: str, db: Session = Depends(get_db), user: UserDB = Depends(get_current_user)):
    """Postpaid due summary for payment window banner / Pay now."""
    _require_center_view(db, user, center_id)
    try:
        from app.postpaid import postpaid_due_summary, enforce_postpaid_rules
    except ImportError:
        from app.postpaid import postpaid_due_summary, enforce_postpaid_rules
    enforce_postpaid_rules(db)
    return postpaid_due_summary(db, center_id)


@router.post("/centers/{center_id}/topups")
async def request_topup(center_id: str, body: TopupIn, db: Session = Depends(get_db),
                        user: UserDB = Depends(get_current_user)):
    if user.role == "CENTER":
        if center_id not in (access_svc.admin_center_ids(db, user) or []):
            raise HTTPException(status_code=403, detail="Only the centre admin can add money / mark invoice payment")
    elif user.role != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Not allowed")
    c = _center_or_404(db, center_id)
    amount = int(body.amount or 0)
    if amount <= 0 or amount > MAX_TOPUP_INR:
        raise HTTPException(status_code=400, detail=f"Amount must be between 1 and {MAX_TOPUP_INR}")
    try:
        from app.postpaid import (
            PURPOSE_TOPUP, PURPOSE_INVOICE_PAYMENT, dump_invoice_ids,
            postpaid_due_summary, has_pending_invoice_payment,
        )
    except ImportError:
        from app.postpaid import (
            PURPOSE_TOPUP, PURPOSE_INVOICE_PAYMENT, dump_invoice_ids,
            postpaid_due_summary, has_pending_invoice_payment,
        )
    purpose = ((body.purpose or body.type or PURPOSE_TOPUP) or PURPOSE_TOPUP).strip().upper()
    if purpose not in (PURPOSE_TOPUP, PURPOSE_INVOICE_PAYMENT):
        raise HTTPException(status_code=400, detail="purpose must be TOPUP or INVOICE_PAYMENT")
    invoice_ids = list(body.invoiceIds or [])
    if purpose == PURPOSE_INVOICE_PAYMENT:
        due = postpaid_due_summary(db, center_id)
        if due["amount"] <= 0:
            raise HTTPException(status_code=400, detail="No unpaid past-month invoices for this centre")
        if has_pending_invoice_payment(db, center_id):
            raise HTTPException(status_code=400, detail="A payment request is already awaiting Super Admin approval")
        invoice_ids = invoice_ids or list(due["invoiceIds"])
        if sorted(invoice_ids) != sorted(due["invoiceIds"]):
            # Allow exact due set only (forward-only, no partial cherry-pick in v1)
            invoice_ids = list(due["invoiceIds"])
        if amount != int(due["amount"]):
            raise HTTPException(
                status_code=400,
                detail=f"Amount must match the pending due (\u20b9{due['amount']})",
            )
    ensure_wallet_tables()
    t = WalletTopupDB(
        id=f"wtp-{uuid.uuid4().hex[:20]}",
        center_id=center_id,
        amount_inr=amount,
        reference=((body.reference or "").strip() or None),
        status="PENDING",
        requested_by=(user.name or user.email or str(user.id))[:255],
        requested_at=_now(),
        purpose=purpose,
        invoice_ids=dump_invoice_ids(invoice_ids) if purpose == PURPOSE_INVOICE_PAYMENT else None,
    )
    db.add(t)
    db.commit()
    data = _topup_dict(t, c.center_name)
    # Bell badge for every Super Admin (separate from the Payments-to-verify popup).
    try:
        from app.notifications import notify, super_admin_user_ids
        purpose_label = (
            "invoice payment" if purpose == PURPOSE_INVOICE_PAYMENT else "wallet top-up"
        )
        await notify(
            db,
            super_admin_user_ids(db),
            kind="PAYMENT_REQUESTED",
            title=f"Payment requested: {c.center_name}",
            body=(
                f"{c.center_name} submitted \u20b9{amount} ({purpose_label}) "
                f"for verification."
            ),
            case_id=t.id,
            link="/dashboard?verifyPayments=1",
            actor=user,
        )
    except Exception:
        logger.exception("wallet payment SA bell notification failed")
    try:
        from app.websocket import manager
        await manager.broadcast({"type": "WALLET_TOPUP_REQUESTED", "topup": data})
    except Exception:  # notification is best-effort; SA also polls
        logger.exception("wallet top-up broadcast failed")
    return data


@router.get("/topups")
def list_topups(status: Optional[str] = Query(None), db: Session = Depends(get_db),
                _u: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    ensure_wallet_tables()
    q = db.query(WalletTopupDB)
    if status:
        q = q.filter(WalletTopupDB.status == status.upper())
    rows = q.order_by(WalletTopupDB.requested_at.desc()).limit(200).all()
    names = {c.id: c.center_name for c in db.query(CenterDB).filter(CenterDB.id.in_({r.center_id for r in rows} or {""})).all()}
    return [_topup_dict(r, names.get(r.center_id)) for r in rows]


def _pending_or_400(db: Session, topup_id: str) -> WalletTopupDB:
    ensure_wallet_tables()
    t = db.query(WalletTopupDB).filter(WalletTopupDB.id == topup_id).with_for_update().first()
    if not t:
        raise HTTPException(status_code=404, detail="Top-up request not found")
    if t.status != "PENDING":
        raise HTTPException(status_code=400, detail=f"Top-up request is already {t.status}")
    return t


@router.post("/topups/{topup_id}/approve")
async def approve_topup(topup_id: str, body: Optional[DecisionIn] = None, db: Session = Depends(get_db),
                        user: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    t = _pending_or_400(db, topup_id)
    try:
        from app.postpaid import (
            PURPOSE_INVOICE_PAYMENT, parse_invoice_ids, mark_invoices_paid,
            maybe_unfreeze_after_payment, notify_center, KIND_PAYMENT_APPROVED,
        )
    except ImportError:
        from app.postpaid import (
            PURPOSE_INVOICE_PAYMENT, parse_invoice_ids, mark_invoices_paid,
            maybe_unfreeze_after_payment, notify_center, KIND_PAYMENT_APPROVED,
        )
    purpose = (getattr(t, "purpose", None) or "TOPUP").upper()
    balance = None
    if purpose == PURPOSE_INVOICE_PAYMENT:
        ids = parse_invoice_ids(getattr(t, "invoice_ids", None))
        mark_invoices_paid(db, ids, actor=user)
        c = db.query(CenterDB).filter(CenterDB.id == t.center_id).first()
        if c is not None:
            maybe_unfreeze_after_payment(db, c, actor=user)
        notify_center(
            db, t.center_id,
            kind=KIND_PAYMENT_APPROVED,
            title="Invoice payment approved",
            body=f"Your payment of \u20b9{int(t.amount_inr or 0)} was approved. Invoices are marked paid.",
            actor=user,
        )
    else:
        w = _wallet(db, t.center_id, create=True, lock=True)
        _add_txn(db, w, int(t.amount_inr), "TOPUP", f"topup:{t.id}", (body.note if body else None) or "Top-up approved")
        balance = int(w.balance_inr)
    t.status = "APPROVED"
    t.decided_by = (user.name or "Super Admin")[:255]
    t.decided_at = _now()
    t.note = (body.note if body else None)
    db.commit()
    c = db.query(CenterDB).filter(CenterDB.id == t.center_id).first()
    data = _topup_dict(t, c.center_name if c else None)
    if balance is not None:
        data["balance"] = balance
    try:
        from app.websocket import manager
        await manager.broadcast({"type": "WALLET_TOPUP_RESOLVED", "topup": data})
    except Exception:
        logger.exception("wallet top-up broadcast failed")
    return data


@router.post("/topups/{topup_id}/reject")
async def reject_topup(topup_id: str, body: Optional[DecisionIn] = None, db: Session = Depends(get_db),
                       user: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    t = _pending_or_400(db, topup_id)
    try:
        from app.postpaid import PURPOSE_INVOICE_PAYMENT, notify_center, KIND_PAYMENT_REJECTED
    except ImportError:
        from app.postpaid import PURPOSE_INVOICE_PAYMENT, notify_center, KIND_PAYMENT_REJECTED
    purpose = (getattr(t, "purpose", None) or "TOPUP").upper()
    t.status = "REJECTED"
    t.decided_by = (user.name or "Super Admin")[:255]
    t.decided_at = _now()
    t.note = (body.note if body else None) or "Payment not received"
    if purpose == PURPOSE_INVOICE_PAYMENT:
        notify_center(
            db, t.center_id,
            kind=KIND_PAYMENT_REJECTED,
            title="Invoice payment rejected",
            body=t.note or "Payment not received. Please try again.",
            actor=user,
        )
    db.commit()
    c = db.query(CenterDB).filter(CenterDB.id == t.center_id).first()
    data = _topup_dict(t, c.center_name if c else None)
    try:
        from app.websocket import manager
        await manager.broadcast({"type": "WALLET_TOPUP_RESOLVED", "topup": data})
    except Exception:
        logger.exception("wallet top-up broadcast failed")
    return data


# ---------------------------------------------------------------- receive-payment accounts (centre QR)

class CollectionAccountIn(BaseModel):
    label: str
    upiId: str
    upiName: Optional[str] = "Radionline"
    isActive: bool = True
    select: bool = False  # if true, make this the account centres pay to


def _apply_collection(row: PaymentCollectionAccountDB, body: CollectionAccountIn) -> None:
    label = " ".join((body.label or "").split())[:120]
    upi = (body.upiId or "").strip()
    name = " ".join((body.upiName or "Radionline").split())[:120] or "Radionline"
    if not label:
        raise HTTPException(status_code=400, detail="Label is required (e.g. Business ICICI)")
    if not UPI_RE.fullmatch(upi):
        raise HTTPException(status_code=400, detail="Invalid UPI ID (e.g. name@okaxis)")
    row.label = label
    row.upi_id = upi
    row.upi_name = name
    row.is_active = bool(body.isActive)
    row.updated_at = _now()


@router.get("/collection-accounts")
def list_collection_accounts(db: Session = Depends(get_db), _u: UserDB = Depends(require_roles("SUPER_ADMIN"))):
    ensure_wallet_tables()
    rows = (
        db.query(PaymentCollectionAccountDB)
        .order_by(PaymentCollectionAccountDB.is_selected.desc(), PaymentCollectionAccountDB.is_active.desc(), PaymentCollectionAccountDB.id.asc())
        .all()
    )
    # Seed env default once so the UI is never empty on a fresh install
    if not rows and WALLET_UPI_ID:
        seed = PaymentCollectionAccountDB(
            label="Default",
            upi_id=WALLET_UPI_ID,
            upi_name=WALLET_UPI_NAME or "Radionline",
            is_active=True,
            is_selected=True,
            created_at=_now(),
        )
        db.add(seed)
        db.commit()
        db.refresh(seed)
        rows = [seed]
    active = active_collection_upi(db)
    return {
        "accounts": [_collection_dict(r) for r in rows],
        "active": {
            "upiId": active[0],
            "upiName": active[1],
            "id": active[2],
            "label": active[3],
        },
    }


@router.post("/collection-accounts")
def create_collection_account(
    body: CollectionAccountIn,
    db: Session = Depends(get_db),
    _u: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    ensure_wallet_tables()
    row = PaymentCollectionAccountDB(created_at=_now(), is_selected=False)
    _apply_collection(row, body)
    # First account, or explicit select → become the live QR destination
    existing = db.query(PaymentCollectionAccountDB).count()
    if body.select or existing == 0:
        _deselect_all(db)
        row.is_selected = True
        row.is_active = True
    db.add(row)
    db.commit()
    db.refresh(row)
    return _collection_dict(row)


@router.put("/collection-accounts/{account_id}")
def update_collection_account(
    account_id: int,
    body: CollectionAccountIn,
    db: Session = Depends(get_db),
    _u: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    ensure_wallet_tables()
    row = db.query(PaymentCollectionAccountDB).filter(PaymentCollectionAccountDB.id == account_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Collection account not found")
    _apply_collection(row, body)
    if body.select:
        if not row.is_active:
            raise HTTPException(status_code=400, detail="Activate the account before selecting it for the QR")
        _deselect_all(db)
        row.is_selected = True
    elif not body.isActive and row.is_selected:
        row.is_selected = False
    db.commit()
    db.refresh(row)
    return _collection_dict(row)


@router.post("/collection-accounts/{account_id}/select")
def select_collection_account(
    account_id: int,
    db: Session = Depends(get_db),
    _u: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    """Mark this UPI as the one centres see on the Add money QR."""
    ensure_wallet_tables()
    row = db.query(PaymentCollectionAccountDB).filter(PaymentCollectionAccountDB.id == account_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Collection account not found")
    if not row.is_active:
        raise HTTPException(status_code=400, detail="Activate the account before selecting it")
    _deselect_all(db)
    row.is_selected = True
    row.updated_at = _now()
    db.commit()
    db.refresh(row)
    return _collection_dict(row)
