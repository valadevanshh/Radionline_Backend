"""Billing & invoicing service — sign-off accrual, period lock, status (IST)."""
from __future__ import annotations

import calendar as _calendar
import hashlib
import logging
import time
import uuid
from datetime import datetime
from typing import Optional, List, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

try:
    from app.models import (
        CaseDB,
        StudyDB,
        InvoiceDB,
        InvoiceLineItemDB,
        BillingPeriodLockDB,
        DoctorDB,
        CenterDB,
        CenterPricingDB,
        ReportDB,
    )
    from app import pricing
except ImportError:
    from app.models import (
        CaseDB,
        StudyDB,
        InvoiceDB,
        InvoiceLineItemDB,
        BillingPeriodLockDB,
        DoctorDB,
        CenterDB,
        CenterPricingDB,
        ReportDB,
    )
    from app import pricing

logger = logging.getLogger(__name__)
try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    try:
        IST = ZoneInfo("Asia/Calcutta")
    except Exception:
        from datetime import timezone, timedelta
        IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


def now_ist_iso() -> str:
    return now_ist().isoformat()


def current_billing_period() -> str:
    """YYYY-MM in Asia/Calcutta."""
    return now_ist().strftime("%Y-%m")


def period_from_datetime(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    else:
        dt = dt.astimezone(IST)
    return dt.strftime("%Y-%m")


def is_period_locked(db: Session, period: str) -> bool:
    row = db.query(BillingPeriodLockDB).filter(BillingPeriodLockDB.period == period).first()
    return bool(row and row.locked)


def compute_effective_status(stored_status: str, billing_period: str, as_of: Optional[datetime] = None) -> str:
    """
    paid: when Super Admin marks paid (stored).
    pending: unpaid and current calendar month (IST) <= billing month.
    overdue: unpaid and current calendar month (IST) > billing month.
    """
    if (stored_status or "").lower() == "paid":
        return "paid"
    as_of = as_of or now_ist()
    current = as_of.strftime("%Y-%m")
    if current > billing_period:
        return "overdue"
    return "pending"


def _invoice_id(party_type: str, party_id: str, period: str) -> str:
    safe_party = (party_id or "unknown").replace(" ", "-")
    # invoices.id is VARCHAR(100): ids that fit are unchanged; longer ones get a stable hashed id.
    return _bounded_id(f"inv-{party_type}-{safe_party}-{period}", f"inv-{party_type}")


def _supplementary_invoice_id(party_type: str, party_id: str, period: str, seq: int) -> str:
    safe_party = (party_id or "unknown").replace(" ", "-")
    return _bounded_id(f"inv-{party_type}-{safe_party}-{period}-s{seq}", f"inv-{party_type}")


def _get_or_create_open_invoice(
    db: Session,
    *,
    party_type: str,
    party_id: str,
    party_name: str,
    period: str,
) -> InvoiceDB:
    """Return an open (unpaid, unlocked) invoice for this party+period.

    If the canonical period invoice is already paid, never grow it — create or
    reuse a supplementary open invoice instead (forward-only).
    """
    inv_id = _invoice_id(party_type, party_id, period)
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == inv_id).first()
    ts = now_ist_iso()
    if inv:
        if inv.locked or is_period_locked(db, period):
            raise ValueError(f"Billing period {period} is locked; cannot modify invoice {inv_id}")
        if (inv.status or "").lower() != "paid":
            return inv
        # Paid canonical invoice: find an open supplementary, or create one.
        open_sup = (
            db.query(InvoiceDB)
            .filter(
                InvoiceDB.party_type == party_type,
                InvoiceDB.party_id == party_id,
                InvoiceDB.billing_period == period,
                InvoiceDB.id != inv.id,
            )
            .order_by(InvoiceDB.created_at.asc())
            .all()
        )
        for cand in open_sup:
            if cand.locked or is_period_locked(db, period):
                continue
            if (cand.status or "").lower() == "paid":
                continue
            return cand
        seq = 2 + sum(1 for c in open_sup if "-s" in (c.id or ""))
        # Count all extras so ids stay unique even if naming differs.
        seq = max(seq, len(open_sup) + 2)
        while True:
            new_id = _supplementary_invoice_id(party_type, party_id, period, seq)
            if not db.query(InvoiceDB).filter(InvoiceDB.id == new_id).first():
                break
            seq += 1
        if is_period_locked(db, period):
            raise ValueError(
                f"Billing period {period} is locked; cannot create supplementary invoice "
                f"for {party_type}/{party_id}"
            )
        meta = {"supplementaryOf": inv.id, "supplementarySeq": seq}
        new_inv = InvoiceDB(
            id=new_id,
            party_type=party_type,
            party_id=party_id,
            party_name=party_name or party_id or inv.party_name,
            billing_period=period,
            status="pending",
            locked=False,
            total_amount=0,
            currency=pricing.CURRENCY,
            linked_invoice_id=inv.linked_invoice_id,
            created_at=ts,
            updated_at=ts,
            metadata_=meta,
        )
        try:
            with db.begin_nested():
                db.add(new_inv)
                db.flush()
        except IntegrityError:
            existing = db.query(InvoiceDB).filter(InvoiceDB.id == new_id).first()
            if existing is not None:
                logger.info("Supplementary invoice %s already created concurrently", new_id)
                return existing
            raise
        logger.info("Created supplementary invoice %s (period invoice %s is paid)", new_id, inv.id)
        return new_inv
    if is_period_locked(db, period):
        raise ValueError(f"Billing period {period} is locked; cannot create invoice for {party_type}/{party_id}")
    inv = InvoiceDB(
        id=inv_id,
        party_type=party_type,
        party_id=party_id,
        party_name=party_name or party_id,
        billing_period=period,
        status="pending",
        locked=False,
        total_amount=0,
        currency=pricing.CURRENCY,
        linked_invoice_id=None,
        created_at=ts,
        updated_at=ts,
        metadata_={},
    )
    try:
        with db.begin_nested():
            db.add(inv)
            db.flush()
    except IntegrityError:
        existing = db.query(InvoiceDB).filter(InvoiceDB.id == inv_id).first()
        if existing is not None:
            if existing.locked or is_period_locked(db, period):
                raise ValueError(f"Billing period {period} is locked; cannot modify invoice {inv_id}")
            logger.info("Open invoice %s already created concurrently", inv_id)
            return existing
        raise
    return inv


def invoice_includes_recheck(inv: Optional[InvoiceDB]) -> bool:
    """t83: Super Admin chose to still pay the doctor for reports that were reassigned away
    ("Add Recheck amount"): the CLAWBACK offset lines on this invoice are then not counted."""
    return bool(inv is not None and (inv.metadata_ or {}).get("includeRecheck"))


# Open-invoice lines whose patient case was deleted. Amounts stay on the row.
# Paid or locked invoices never use this status; their lines remain the settlement record.
EXCLUDED_DELETED = "EXCLUDED_DELETED"
# Centre prepaid at sign-off: line kept for audit, wallet already settled — not due.
PREPAID_WALLET = "PREPAID_WALLET"


def counted_lines(inv: Optional[InvoiceDB], lines: List[InvoiceLineItemDB]) -> List[InvoiceLineItemDB]:
    live = [
        li for li in lines
        if line_item_status(li) not in (EXCLUDED_DELETED, PREPAID_WALLET)
    ]
    if not invoice_includes_recheck(inv):
        return live
    return [li for li in live if line_item_status(li) != CLAWBACK]


def visible_invoice_lines(inv: Optional[InvoiceDB], lines: List[InvoiceLineItemDB]) -> List[InvoiceLineItemDB]:
    """Lines shown on invoice UI: counted (due) plus prepaid-wallet (paid, listed)."""
    shown = list(counted_lines(inv, lines))
    seen = {li.id for li in shown}
    for li in lines:
        if line_item_status(li) == PREPAID_WALLET and li.id not in seen:
            shown.append(li)
            seen.add(li.id)
    return sorted(
        shown,
        key=lambda li: (li.service_date or "", int(li.study_index or 0), li.id or ""),
    )


def recheck_lines(lines: List[InvoiceLineItemDB]) -> List[InvoiceLineItemDB]:
    return [li for li in lines if line_item_status(li) == CLAWBACK]


def _recompute_invoice_total(db: Session, invoice_id: str) -> None:
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == invoice_id).first()
    if not inv or inv.locked:
        return
    lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == invoice_id).all()
    inv.total_amount = sum(int(li.amount or 0) for li in counted_lines(inv, lines))
    inv.updated_at = now_ist_iso()


def case_already_billed(db: Session, case_id: str) -> bool:
    existing = (
        db.query(InvoiceLineItemDB)
        .filter(InvoiceLineItemDB.case_id == case_id)
        .first()
    )
    return existing is not None


def billing_ordered_studies(db: Session, case_id: str) -> List[StudyDB]:
    """
    Study order used ONLY for billing (study_index -> index price, center and
    doctor lines, re-issued payouts). If every study of the case has a
    sequence_no (upload order of bodyParts), order by sequence_no, then id.
    Otherwise (legacy cases, never backfilled) keep the original
    ORDER BY created_at, id so existing cases price exactly as before.
    Display ordering (study_reports.case_studies_ordered) is not affected.
    """
    studies = (
        db.query(StudyDB)
        .filter(StudyDB.case_id == case_id)
        .order_by(StudyDB.created_at.asc(), StudyDB.id.asc())
        .all()
    )
    if studies and all(getattr(s, "sequence_no", None) is not None for s in studies):
        studies = sorted(studies, key=lambda s: (int(s.sequence_no), s.id))
    return studies


def _study_view_labels(study) -> List[str]:
    """Explicit views for one study. Image rows are intentionally not read."""
    try:
        from app.view_billing import billable_view_labels
    except ImportError:
        from app.view_billing import billable_view_labels
    meta = getattr(study, "metadata_", None) or {}
    explicit = meta.get("views") if isinstance(meta, dict) else None
    return billable_view_labels(
        body_part=getattr(study, "body_part", "") or "",
        explicit_views=explicit,
    )


def _study_billing_units(study) -> int:
    """Pricing units for one study (bilateral doubles the raw view count). Forward-only."""
    try:
        from app.view_billing import billing_unit_count
    except ImportError:
        from app.view_billing import billing_unit_count
    meta = getattr(study, "metadata_", None) or {}
    explicit = meta.get("views") if isinstance(meta, dict) else None
    return billing_unit_count(
        body_part=getattr(study, "body_part", "") or "",
        explicit_views=explicit,
    )


def _priced_description(prefix: str, idx: int, n_studies: int, study, n_views: int) -> str:
    text = f"{prefix} {idx}/{n_studies}: {study.body_part} ({study.modality or 'X-Ray'})"
    if n_views > 1:
        text += f" · {n_views} views"
    return text


def create_billing_on_sign_off(
    db: Session,
    *,
    case_id: str,
    period: Optional[str] = None,
) -> Optional[dict]:
    """
    On report sign-off: accrue line items onto open monthly center + doctor invoices.
    Idempotent per case_id. Totals on locked invoices never change.
    Returns summary dict or None if skipped.
    """
    if case_already_billed(db, case_id):
        logger.info("Billing skipped — case %s already has invoice line items", case_id)
        return {"skipped": True, "reason": "already_billed", "caseId": case_id}

    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    if not case:
        logger.warning("Billing skipped — case %s not found", case_id)
        return None
    try:
        from app.soft_delete import is_deleted
    except ImportError:
        from app.soft_delete import is_deleted
    if is_deleted(case):
        logger.info("Billing skipped — case %s is deleted", case_id)
        return {"skipped": True, "reason": "case_deleted", "caseId": case_id}

    studies = billing_ordered_studies(db, case_id)
    if not studies:
        logger.warning("Billing skipped — case %s has no studies", case_id)
        return None

    period = period or current_billing_period()
    if is_period_locked(db, period):
        raise ValueError(
            f"Billing for {period_label(period)} is locked, so this case can't be completed yet. "
            f"Ask the Super Admin to unlock {period_label(period)}, then sign again."
        )

    center_id = case.radiology_center_id
    center_name = case.radiology_center_name or center_id
    # This centre's rate card at sign-off time (defaults when it has none).
    # Centre charge uses the centre card. Doctor payout uses that doctor's tariff
    # when one is saved, otherwise the centre card's doctor rates, otherwise 30/15.
    rates = rates_for_center(db, center_id)
    payout_cache = {}

    def _payout_for(doctor_id):
        key = doctor_id or ""
        pair = payout_cache.get(key)
        if pair is None:
            pair = doctor_payout_pair(db, doctor_id, center_id)
            payout_cache[key] = pair
        return pair

    # Doctor payout attribution is PER STUDY: each study's line goes to the doctor
    # who signed that study (signed_by, else claimed_by). Pricing also starts
    # again at the first-unit rate for every study. Case-level metadata is only
    # a fallback for legacy studies with no claim/sign info.
    meta = case.metadata_ or {}
    fallback_id = meta.get("claimedByDoctorId") or meta.get("assignedDoctorId")
    fallback_name = meta.get("claimedByDoctorName") or meta.get("assignedDoctorName")

    def _study_doctor(study):
        ref = getattr(study, "signed_by", None) or study.claimed_by
        name = getattr(study, "signed_by_name", None) or study.claimed_by_name or ref
        if not ref:
            ref, name = fallback_id, fallback_name
        if ref in (None, "", "ALL"):
            # Still create center charge; doctor payout needs a real doctor
            return None, None
        doc = db.query(DoctorDB).filter(DoctorDB.id == ref).first()
        return ref, (doc.full_name if doc else (name or ref))

    center_inv = _get_or_create_open_invoice(
        db,
        party_type="center",
        party_id=center_id,
        party_name=center_name,
        period=period,
    )

    doctor_invs = {}  # doctor_id -> InvoiceDB

    def _doctor_inv(doctor_id, doctor_name):
        inv = doctor_invs.get(doctor_id)
        if inv is None:
            inv = _get_or_create_open_invoice(
                db,
                party_type="doctor",
                party_id=doctor_id,
                party_name=doctor_name or doctor_id,
                period=period,
            )
            # Soft link monthly invoices for this center<->doctor pair within the period
            if not center_inv.linked_invoice_id:
                center_inv.linked_invoice_id = inv.id
            if not inv.linked_invoice_id:
                inv.linked_invoice_id = center_inv.id
            doctor_invs[doctor_id] = inv
        return inv

    billing_event_id = f"be-{case_id}-{int(time.time() * 1000)}"
    ts = now_ist_iso()
    # Prefer study_date on case for per-day breakdown; normalize to DD-MM-YYYY if possible
    service_date = case.study_date or now_ist().strftime("%d-%m-%Y")

    # Bill centre by mode stamped at upload (missing = current centre mode).
    try:
        from app.routers.wallet import case_billing_mode, debit_for_case
    except ImportError:
        from app.routers.wallet import case_billing_mode, debit_for_case
    center_row = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    prepaid_centre = case_billing_mode(db, case, center_row) == "prepaid"

    center_lines_created = []
    doctor_lines_created = []
    doctor_attribution = []
    doctor_total = 0
    center_total_added = 0
    n = len(studies)
    # Price each study independently. The first view of a study uses the
    # first-unit rate; every later view in that study uses the additional rate.
    # Every study in a case starts again at the first-unit rate. One line is
    # still written per study so reassign/recheck stay one payout per study.
    priced = [(study, _study_view_labels(study)) for study in studies]
    total_views = sum(len(labels) for _study, labels in priced)

    pending_center_lines: List[InvoiceLineItemDB] = []

    for idx, (study, labels) in enumerate(priced, start=1):
        # Raw labels stay for viewCount; pricing uses bilateral-aware units (forward-only).
        n_units = _study_billing_units(study)
        doctor_id, doctor_name = _study_doctor(study)
        pay_first, pay_additional = _payout_for(doctor_id)
        c_amt = sum(rates.center_amount(1 + offset) for offset in range(n_units))
        d_amt = sum(_unit_amount(1 + offset, pay_first, pay_additional) for offset in range(n_units))
        center_total_added += c_amt
        doctor_inv = _doctor_inv(doctor_id, doctor_name) if doctor_id else None
        # Line ids are VARCHAR(100). study.id already contains case_id, so long body-part
        # names overflowed (500 on sign, report not saved). Ids that fit stay byte-identical.
        c_line_id = _bounded_id(f"ili-c-{case_id}-{study.id}-{idx}", "ili-c")
        d_line_id = _bounded_id(f"ili-d-{case_id}-{study.id}-{idx}", "ili-d") if doctor_inv else None

        c_line = InvoiceLineItemDB(
            id=c_line_id,
            invoice_id=center_inv.id,
            paired_line_item_id=d_line_id,
            billing_event_id=billing_event_id,
            case_id=case_id,
            study_id=study.id,
            study_index=idx,
            service_date=service_date,
            description=_priced_description("Study", idx, n, study, n_units),
            modality=study.modality,
            body_part=study.body_part,
            patient_number=case.patient_number,
            patient_name=case.full_name,
            center_id=center_id,
            center_name=center_name,
            doctor_id=doctor_id,
            doctor_name=doctor_name,
            unit_amount=c_amt,
            quantity=n_units,
            amount=c_amt,
            currency=pricing.CURRENCY,
            created_at=ts,
            status=ACTIVE,
        )
        db.add(c_line)
        pending_center_lines.append(c_line)
        center_lines_created.append(c_line_id)

        if doctor_inv and d_line_id:
            d_line = InvoiceLineItemDB(
                id=d_line_id,
                invoice_id=doctor_inv.id,
                paired_line_item_id=c_line_id,
                billing_event_id=billing_event_id,
                case_id=case_id,
                study_id=study.id,
                study_index=idx,
                service_date=service_date,
                description=_priced_description("Payout study", idx, n, study, n_units),
                modality=study.modality,
                body_part=study.body_part,
                patient_number=case.patient_number,
                patient_name=case.full_name,
                center_id=center_id,
                center_name=center_name,
                doctor_id=doctor_id,
                doctor_name=doctor_name,
                unit_amount=d_amt,
                quantity=n_units,
                amount=d_amt,
                currency=pricing.CURRENCY,
                created_at=ts,
                status=ACTIVE,
            )
            db.add(d_line)
            doctor_lines_created.append(d_line_id)
            doctor_total += d_amt
            doctor_attribution.append(
                {"studyId": study.id, "studyIndex": idx, "doctorId": doctor_id,
                 "doctorName": doctor_name, "amount": d_amt, "lineId": d_line_id}
            )

    db.flush()

    wallet_result = None
    if prepaid_centre and center_total_added:
        wallet_result = debit_for_case(
            db, case_id, center_id, int(center_total_added), case=case
        )
        txn_id = (wallet_result or {}).get("txnId")
        reason = f"wallet:{txn_id}" if txn_id else "wallet:prepaid"
        for c_line in pending_center_lines:
            c_line.status = PREPAID_WALLET
            c_line.status_reason = reason
        db.flush()

    _recompute_invoice_total(db, center_inv.id)
    for inv in doctor_invs.values():
        _recompute_invoice_total(db, inv.id)

    referral_summary = _accrue_referral_payout(
        db,
        case=case,
        studies=studies,
        center_charge=center_total_added,
        period=period,
        billing_event_id=billing_event_id,
        service_date=service_date,
        ts=ts,
        center_id=center_id,
        center_name=center_name,
    )

    first_doctor_inv = next(iter(doctor_invs.values()), None)
    summary = {
        "billingEventId": billing_event_id,
        "caseId": case_id,
        "period": period,
        "studyCount": n,
        "viewCount": total_views,
        "centerInvoiceId": center_inv.id,
        "doctorInvoiceId": first_doctor_inv.id if first_doctor_inv else None,
        "doctorInvoiceIds": [inv.id for inv in doctor_invs.values()],
        "centerTotalAdded": center_total_added,
        "centerDueAdded": 0 if prepaid_centre else center_total_added,
        "prepaidWallet": bool(prepaid_centre),
        "wallet": wallet_result,
        "rates": rates.as_dict(),
        "doctorTotalAdded": doctor_total,
        "referralPayout": referral_summary,
        "centerLineIds": center_lines_created,
        "doctorLineIds": doctor_lines_created,
        "doctorAttribution": doctor_attribution,
    }
    logger.info("Billing created on sign-off: %s", summary)
    return summary


def _accrue_referral_payout(
    db: Session,
    *,
    case: CaseDB,
    studies: List[StudyDB],
    center_charge: int,
    period: str,
    billing_event_id: str,
    service_date: str,
    ts: str,
    center_id: str,
    center_name: str,
) -> Optional[dict]:
    """One referral payout line for the signed report, on that person's monthly invoice."""
    try:
        from app import referrals as referral_svc
    except ImportError:
        from app import referrals as referral_svc
    try:
        referral_svc.ensure_referral_tables()
        payout = referral_svc.payout_for_case(db, case, center_charge)
    except Exception:
        logger.exception("Referral payout lookup failed for case %s", case.id)
        return None
    if not payout or int(payout.get("amount") or 0) <= 0 or not studies:
        return payout
    study = studies[0]
    inv = _get_or_create_open_invoice(
        db,
        party_type="referrer",
        party_id=payout["referralPersonId"],
        party_name=payout["name"],
        period=period,
    )
    line_id = _bounded_id(f"ili-r-{case.id}-{study.id}", "ili-r")
    db.add(InvoiceLineItemDB(
        id=line_id,
        invoice_id=inv.id,
        paired_line_item_id=None,
        billing_event_id=billing_event_id,
        case_id=case.id,
        study_id=study.id,
        study_index=1,
        service_date=service_date,
        description=f"Referral report: {case.full_name} ({len(studies)} stud{'y' if len(studies) == 1 else 'ies'})",
        modality=study.modality,
        body_part=study.body_part,
        patient_number=case.patient_number,
        patient_name=case.full_name,
        center_id=center_id,
        center_name=center_name,
        doctor_id=None,
        doctor_name=payout["name"],
        unit_amount=int(payout["amount"]),
        quantity=1,
        amount=int(payout["amount"]),
        currency=pricing.CURRENCY,
        created_at=ts,
        status=ACTIVE,
    ))
    db.flush()
    _recompute_invoice_total(db, inv.id)
    payout = dict(payout)
    payout["invoiceId"] = inv.id
    payout["lineId"] = line_id
    return payout


def billed_center_charge_for_case(db: Session, case_id: str) -> int:
    """Centre charge already written for this report, including prepaid wallet lines."""
    rows = (
        db.query(InvoiceLineItemDB, InvoiceDB)
        .join(InvoiceDB, InvoiceDB.id == InvoiceLineItemDB.invoice_id)
        .filter(InvoiceLineItemDB.case_id == case_id, InvoiceDB.party_type == "center")
        .all()
    )
    total = 0
    for line, _inv in rows:
        if line_item_status(line) == EXCLUDED_DELETED:
            continue
        total += int(line.amount or 0)
    return total


def _case_billing_period(db: Session, case_id: str) -> Optional[str]:
    row = (
        db.query(InvoiceDB.billing_period)
        .join(InvoiceLineItemDB, InvoiceLineItemDB.invoice_id == InvoiceDB.id)
        .filter(InvoiceLineItemDB.case_id == case_id)
        .first()
    )
    return row[0] if row else None


def _referral_lines_for_case(db: Session, case_id: str) -> list:
    return (
        db.query(InvoiceLineItemDB, InvoiceDB)
        .join(InvoiceDB, InvoiceDB.id == InvoiceLineItemDB.invoice_id)
        .filter(InvoiceLineItemDB.case_id == case_id, InvoiceDB.party_type == "referrer")
        .all()
    )


def refresh_referral_payout_for_case(db: Session, case_id: str) -> Optional[dict]:
    """Rewrite the referral invoice line after a signed report's referral choice changes.

    The billing month stays the month the report was signed. A locked or paid
    referral invoice is left unchanged, and the edit is refused.
    """
    if not case_already_billed(db, case_id):
        return None
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    if not case:
        return None
    period = _case_billing_period(db, case_id)
    if not period:
        return None
    existing = _referral_lines_for_case(db, case_id)
    center_charge = billed_center_charge_for_case(db, case_id)
    try:
        from app import referrals as referral_svc
    except ImportError:
        from app import referrals as referral_svc
    referral_svc.ensure_referral_tables()
    payout = referral_svc.payout_for_case(db, case, center_charge)
    amount = int((payout or {}).get("amount") or 0)
    # Nothing to rewrite: an ordinary patient edit must still save in a locked month.
    if not existing and (not payout or amount <= 0):
        return payout
    if (
        payout and amount > 0 and len(existing) == 1
        and existing[0][1].party_id == payout["referralPersonId"]
        and int(existing[0][0].amount or 0) == amount
    ):
        line, inv = existing[0]
        payout = dict(payout)
        payout["invoiceId"] = inv.id
        payout["lineId"] = line.id
        return payout

    if is_period_locked(db, period):
        raise ValueError(
            f"Billing for {period_label(period)} is locked, so this referral amount can't be changed."
        )
    for line, inv in existing:
        if inv.locked or (inv.status or "").lower() == "paid" or is_period_locked(db, inv.billing_period):
            raise ValueError("This referral invoice is already paid or locked, so the amount can't be changed.")
    touched = set()

    if not payout or amount <= 0:
        for line, inv in existing:
            db.delete(line)
            touched.add(inv.id)
        db.flush()
        for invoice_id in touched:
            _recompute_invoice_total(db, invoice_id)
        return payout

    studies = billing_ordered_studies(db, case_id)
    study = studies[0] if studies else None
    same = [
        (line, inv) for line, inv in existing
        if inv.party_id == payout["referralPersonId"]
    ]
    if same and len(existing) == 1:
        line, inv = same[0]
        line.amount = amount
        line.unit_amount = amount
        line.doctor_name = payout["name"]
        line.description = f"Referral report: {case.full_name} ({len(studies)} stud{'y' if len(studies) == 1 else 'ies'})"
        db.flush()
        _recompute_invoice_total(db, inv.id)
        payout = dict(payout)
        payout["invoiceId"] = inv.id
        payout["lineId"] = line.id
        return payout

    for line, inv in existing:
        db.delete(line)
        touched.add(inv.id)
    db.flush()
    for invoice_id in touched:
        _recompute_invoice_total(db, invoice_id)

    inv = _get_or_create_open_invoice(
        db,
        party_type="referrer",
        party_id=payout["referralPersonId"],
        party_name=payout["name"],
        period=period,
    )
    study_id = study.id if study else case_id
    line_id = _bounded_id(f"ili-r-{case.id}-{study_id}", "ili-r")
    # A previous line for this report may have used the same id before the flush removed it.
    if db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.id == line_id).first():
        line_id = _bounded_id(f"ili-r-{case.id}-{study_id}-{int(time.time() * 1000)}", "ili-r")
    service_date = case.study_date or now_ist().strftime("%d-%m-%Y")
    db.add(InvoiceLineItemDB(
        id=line_id,
        invoice_id=inv.id,
        paired_line_item_id=None,
        billing_event_id=f"be-ref-{case.id}-{int(time.time() * 1000)}",
        case_id=case.id,
        study_id=study_id,
        study_index=1,
        service_date=service_date,
        description=f"Referral report: {case.full_name} ({len(studies)} stud{'y' if len(studies) == 1 else 'ies'})",
        modality=study.modality if study else None,
        body_part=study.body_part if study else None,
        patient_number=case.patient_number,
        patient_name=case.full_name,
        center_id=case.radiology_center_id,
        center_name=case.radiology_center_name,
        doctor_id=None,
        doctor_name=payout["name"],
        unit_amount=amount,
        quantity=1,
        amount=amount,
        currency=pricing.CURRENCY,
        created_at=now_ist_iso(),
        status=ACTIVE,
    ))
    db.flush()
    _recompute_invoice_total(db, inv.id)
    payout = dict(payout)
    payout["invoiceId"] = inv.id
    payout["lineId"] = line_id
    return payout


def lock_billing_period(db: Session, period: str, locked_by: str) -> dict:
    """Finalize all invoices for YYYY-MM so totals cannot change."""
    if not period or len(period) != 7 or period[4] != "-":
        raise ValueError("period must be YYYY-MM")

    ts = now_ist_iso()
    invoices = db.query(InvoiceDB).filter(InvoiceDB.billing_period == period).all()
    # Drop deleted-patient lines while the period is still open, then freeze.
    for inv in invoices:
        if not inv.locked and (inv.status or "").lower() != "paid":
            sync_open_invoice_deletions(db, inv)

    lock = db.query(BillingPeriodLockDB).filter(BillingPeriodLockDB.period == period).first()
    if not lock:
        lock = BillingPeriodLockDB(period=period, locked=True, locked_at=ts, locked_by=locked_by)
        db.add(lock)
    else:
        lock.locked = True
        lock.locked_at = ts
        lock.locked_by = locked_by

    invoices = db.query(InvoiceDB).filter(InvoiceDB.billing_period == period).all()
    for inv in invoices:
        # Finalize snapshot total from line items once, then lock
        lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == inv.id).all()
        inv.total_amount = sum(int(li.amount or 0) for li in counted_lines(inv, lines))
        inv.locked = True
        inv.updated_at = ts
        # Refresh overdue/pending at lock time (do not change paid)
        if (inv.status or "").lower() != "paid":
            inv.status = "pending"  # effective overdue computed on read

    db.flush()
    return {
        "period": period,
        "locked": True,
        "lockedAt": ts,
        "lockedBy": locked_by,
        "invoicesFinalized": len(invoices),
    }


def unlock_billing_period(db: Session, period: str, unlocked_by: str) -> dict:
    """Optional unlock for Super Admin corrections — totals remain as stored until new lines added."""
    lock = db.query(BillingPeriodLockDB).filter(BillingPeriodLockDB.period == period).first()
    ts = now_ist_iso()
    if lock:
        lock.locked = False
        lock.locked_at = ts
        lock.locked_by = unlocked_by
    invoices = db.query(InvoiceDB).filter(InvoiceDB.billing_period == period).all()
    for inv in invoices:
        inv.locked = False
        inv.updated_at = ts
    db.flush()
    return {"period": period, "locked": False, "unlockedBy": unlocked_by, "invoicesUnlocked": len(invoices)}


def _maybe_unfreeze_center_after_paid(db: Session, inv: InvoiceDB) -> None:
    """If a centre invoice was just paid and no past-month dues remain, lift AUTO_UNPAID."""
    if inv is None or (inv.party_type or "") != "center" or not inv.party_id:
        return
    try:
        from app.postpaid import (
            unpaid_center_invoices, invoice_due_amount, maybe_unfreeze_after_payment, center_is_frozen,
        )
        from app.models import CenterDB
    except ImportError:
        from app.postpaid import (
            unpaid_center_invoices, invoice_due_amount, maybe_unfreeze_after_payment, center_is_frozen,
        )
        from app.models import CenterDB
    remaining = 0
    for other in unpaid_center_invoices(db, inv.party_id):
        remaining += invoice_due_amount(db, other)
    if remaining > 0:
        return
    center = db.query(CenterDB).filter(CenterDB.id == inv.party_id).first()
    if center is not None and center_is_frozen(center):
        maybe_unfreeze_after_payment(db, center)


def set_invoice_status(db: Session, invoice_id: str, status: str) -> InvoiceDB:
    status = (status or "").lower().strip()
    if status not in ("paid", "pending"):
        raise ValueError("status must be paid or pending")
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == invoice_id).first()
    if not inv:
        raise KeyError("invoice not found")
    # Drop deleted-patient lines before freezing as paid (autoflush=False).
    if status == "paid":
        sync_open_invoice_deletions(db, inv)
    inv.status = status
    inv.updated_at = now_ist_iso()
    db.flush()
    if status == "paid":
        _maybe_unfreeze_center_after_paid(db, inv)
    return inv


def mark_period_paid(
    db: Session,
    period: str,
    party_type: Optional[str] = None,
) -> dict:
    """Mark all invoices for a billing period as paid (monthly settlement)."""
    if not period or len(period) != 7 or period[4] != "-":
        raise ValueError("period must be YYYY-MM")
    q = db.query(InvoiceDB).filter(InvoiceDB.billing_period == period)
    if party_type in ("center", "doctor", "referrer"):
        q = q.filter(InvoiceDB.party_type == party_type)
    invoices = q.all()
    ts = now_ist_iso()
    updated = 0
    paid_centers = []
    for inv in invoices:
        if (inv.status or "").lower() != "paid":
            sync_open_invoice_deletions(db, inv)
            inv.status = "paid"
            inv.updated_at = ts
            updated += 1
            if (inv.party_type or "") == "center":
                paid_centers.append(inv)
    db.flush()
    for inv in paid_centers:
        _maybe_unfreeze_center_after_paid(db, inv)
    return {
        "period": period,
        "partyType": party_type,
        "matched": len(invoices),
        "updated": updated,
    }


def invoice_to_dict(inv: InvoiceDB, include_effective_status: bool = True) -> dict:
    eff = compute_effective_status(inv.status, inv.billing_period) if include_effective_status else inv.status
    return {
        "id": inv.id,
        "partyType": inv.party_type,
        "partyId": inv.party_id,
        "partyName": inv.party_name,
        "billingPeriod": inv.billing_period,
        "status": eff,
        "storedStatus": inv.status,
        "locked": bool(inv.locked),
        "totalAmount": int(inv.total_amount or 0),
        "currency": inv.currency or "INR",
        "linkedInvoiceId": inv.linked_invoice_id,
        "includeRecheck": invoice_includes_recheck(inv),
        "createdAt": inv.created_at,
        "updatedAt": inv.updated_at,
    }


def referring_physician_names_by_case(db: Session, case_ids: List[str]) -> dict:
    """Referring doctor stored on each patient case, for invoice display.

    Falls back to the report row when the case row has no name.
    """
    ids = [cid for cid in dict.fromkeys(case_ids or []) if cid]
    if not ids:
        return {}
    names = {}
    for case_id, name in (
        db.query(CaseDB.id, CaseDB.referring_physician_name)
        .filter(CaseDB.id.in_(ids))
        .all()
    ):
        names[case_id] = (name or "").strip()
    missing = [cid for cid in ids if not names.get(cid)]
    if missing:
        for case_id, name in (
            db.query(ReportDB.id, ReportDB.referring_physician_name)
            .filter(ReportDB.id.in_(missing))
            .all()
        ):
            text = (name or "").strip()
            if text and not names.get(case_id):
                names[case_id] = text
    return names


def attach_referring_physician_names(db: Session, items: List[dict]) -> List[dict]:
    """Add referringPhysicianName to invoice line dicts. Missing names stay blank."""
    names = referring_physician_names_by_case(db, [item.get("caseId") for item in items or []])
    for item in items or []:
        item["referringPhysicianName"] = names.get(item.get("caseId") or "", "") or ""
    return items


def line_item_to_dict(li: InvoiceLineItemDB) -> dict:
    st = line_item_status(li)
    return {
        "id": li.id,
        "invoiceId": li.invoice_id,
        "pairedLineItemId": li.paired_line_item_id,
        "billingEventId": li.billing_event_id,
        "caseId": li.case_id,
        "studyId": li.study_id,
        "studyIndex": li.study_index,
        "serviceDate": li.service_date,
        "description": li.description,
        "modality": li.modality,
        "bodyPart": li.body_part,
        "patientNumber": li.patient_number,
        "patientName": li.patient_name,
        "centerId": li.center_id,
        "centerName": li.center_name,
        "doctorId": li.doctor_id,
        "doctorName": li.doctor_name,
        "unitAmount": int(li.unit_amount or 0),
        "quantity": int(li.quantity or 1),
        "amount": int(li.amount or 0),
        "currency": li.currency or "INR",
        "createdAt": li.created_at,
        "status": st,
        "statusReason": getattr(li, "status_reason", None),
        "offsetsLineItemId": getattr(li, "offsets_line_item_id", None),
        "paidFromWallet": st == PREPAID_WALLET,
        "paymentLabel": "Paid from wallet" if st == PREPAID_WALLET else None,
    }


def group_lines_by_day(lines: List[InvoiceLineItemDB]) -> List[dict]:
    by_day: dict = {}
    for li in lines:
        day = li.service_date or "unknown"
        if day not in by_day:
            by_day[day] = {"serviceDate": day, "studies": [], "dayTotal": 0}
        by_day[day]["studies"].append(line_item_to_dict(li))
        # Prepaid wallet lines are shown but do not add to due totals.
        if line_item_status(li) != PREPAID_WALLET:
            by_day[day]["dayTotal"] += int(li.amount or 0)
    # stable sort by date string
    return [by_day[k] for k in sorted(by_day.keys())]


def group_lines_by_center(lines: List[InvoiceLineItemDB]) -> List[dict]:
    by_center: dict = {}
    for li in lines:
        cid = li.center_id or "unknown"
        if cid not in by_center:
            by_center[cid] = {
                "centerId": cid,
                "centerName": li.center_name or cid,
                "studies": [],
                "centerTotal": 0,
            }
        by_center[cid]["studies"].append(line_item_to_dict(li))
        if line_item_status(li) != PREPAID_WALLET:
            by_center[cid]["centerTotal"] += int(li.amount or 0)
    return list(by_center.values())


def ensure_billing_tables(engine) -> None:
    """Create billing tables if missing (Postgres + SQLite)."""
    try:
        from app.models import Base
    except ImportError:
        from app.models import Base
    tables = [
        BillingPeriodLockDB.__table__,
        InvoiceDB.__table__,
        InvoiceLineItemDB.__table__,
        CenterPricingDB.__table__,
    ]
    Base.metadata.create_all(bind=engine, tables=tables)
    logger.info("Ensured billing tables exist: %s", [t.name for t in tables])
    ensure_line_item_clawback_columns(engine)


# P6 reassign fix: additive, nullable columns for doctor payout clawback tracking.
LINE_ITEM_CLAWBACK_COLUMNS = {
    "status": "VARCHAR(20) DEFAULT 'ACTIVE'",
    "status_reason": "TEXT",
    "offsets_line_item_id": "VARCHAR(100)",
}


def ensure_line_item_clawback_columns(engine) -> None:
    """ALTER TABLE invoice_line_items ADD COLUMN ... (Postgres + SQLite), additive only."""
    from sqlalchemy import text as sa_text, inspect as sa_inspect

    dialect = engine.dialect.name
    try:
        have = {c["name"] for c in sa_inspect(engine).get_columns("invoice_line_items")}
    except Exception:
        have = set()
    with engine.begin() as conn:
        for col, ddl in LINE_ITEM_CLAWBACK_COLUMNS.items():
            if col in have:
                continue
            if dialect == "postgresql":
                conn.execute(sa_text(f"ALTER TABLE invoice_line_items ADD COLUMN IF NOT EXISTS {col} {ddl}"))
            else:
                conn.execute(sa_text(f"ALTER TABLE invoice_line_items ADD COLUMN {col} {ddl}"))
            logger.info("Added invoice_line_items.%s", col)


# ---------------------------------------------------------------------------
# Doctor payout clawback (case reassigned after sign-off) + re-issue to signer
# ---------------------------------------------------------------------------
ACTIVE = "ACTIVE"
CLAWED_BACK = "CLAWED_BACK"
CLAWBACK = "CLAWBACK"


def line_item_status(li: InvoiceLineItemDB) -> str:
    raw = (getattr(li, "status", None) or "").strip().upper()
    return raw or ACTIVE


def invoice_amounts_immutable(db: Session, inv: Optional[InvoiceDB]) -> bool:
    """Paid or locked money is a settlement record and is not rewritten."""
    if inv is None:
        return True
    if bool(inv.locked) or is_period_locked(db, inv.billing_period):
        return True
    return (inv.status or "").lower() == "paid"


def _invoice_lines(db: Session, invoice_id: str) -> List[InvoiceLineItemDB]:
    return db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == invoice_id).all()


def sync_open_invoice_deletions(db: Session, inv: Optional[InvoiceDB]) -> bool:
    """On an open invoice, stop counting lines for deleted or missing patient cases.

    Rows and their original amounts are kept (status EXCLUDED_DELETED). Paid and
    locked invoices are left unchanged. Idempotent.
    """
    if inv is None or invoice_amounts_immutable(db, inv):
        return False
    try:
        from app.soft_delete import hidden_patient_case_ids
    except ImportError:
        from app.soft_delete import hidden_patient_case_ids
    lines = _invoice_lines(db, inv.id)
    hidden = hidden_patient_case_ids(db, [li.case_id for li in lines if li.case_id])
    changed = False
    note = "Excluded from this open invoice because the patient case was deleted"
    for li in lines:
        if not li.case_id or li.case_id not in hidden:
            continue
        if line_item_status(li) == EXCLUDED_DELETED:
            continue
        prev = (getattr(li, "status_reason", None) or "").strip()
        li.status = EXCLUDED_DELETED
        li.status_reason = f"{prev} | {note}" if prev else note
        changed = True
    counted = sum(int(li.amount or 0) for li in counted_lines(inv, lines))
    if int(inv.total_amount or 0) != counted:
        inv.total_amount = counted
        inv.updated_at = now_ist_iso()
        changed = True
    if changed:
        db.flush()
    return changed


def exclude_case_from_open_invoices(db: Session, case_id: str) -> List[str]:
    """Apply deletion exclusion to every open invoice that mentions this case."""
    if not case_id:
        return []
    inv_ids = {
        row[0]
        for row in db.query(InvoiceLineItemDB.invoice_id)
        .filter(InvoiceLineItemDB.case_id == case_id)
        .all()
    }
    changed = []
    for inv_id in inv_ids:
        inv = db.query(InvoiceDB).filter(InvoiceDB.id == inv_id).first()
        if inv and sync_open_invoice_deletions(db, inv):
            changed.append(inv.id)
    return changed


def preview_open_invoice_deletion_adjustments(db: Session) -> List[dict]:
    """Read-only. What an open-invoice read would exclude, and what paid/locked rows keep.

    Does not mark lines or change totals. Does not reprice stored amounts.
    """
    try:
        from app.soft_delete import hidden_patient_case_ids
    except ImportError:
        from app.soft_delete import hidden_patient_case_ids
    preview = []
    for inv in db.query(InvoiceDB).order_by(InvoiceDB.billing_period.asc(), InvoiceDB.id.asc()).all():
        lines = _invoice_lines(db, inv.id)
        hidden = hidden_patient_case_ids(db, [li.case_id for li in lines if li.case_id])
        affected = [
            li for li in lines
            if li.case_id in hidden and line_item_status(li) != EXCLUDED_DELETED
        ]
        if not affected:
            continue
        immutable = invoice_amounts_immutable(db, inv)
        drop_amount = sum(int(li.amount or 0) for li in affected)
        if immutable:
            action = "preserve"
            resulting = int(inv.total_amount or 0)
        else:
            action = "exclude_on_read"
            pretend = [
                li for li in lines
                if li not in affected and line_item_status(li) != EXCLUDED_DELETED
            ]
            resulting = sum(int(li.amount or 0) for li in counted_lines(inv, pretend))
        preview.append({
            "invoiceId": inv.id,
            "partyType": inv.party_type,
            "partyId": inv.party_id,
            "billingPeriod": inv.billing_period,
            "storedStatus": inv.status,
            "locked": bool(inv.locked),
            "action": action,
            "storedTotal": int(inv.total_amount or 0),
            "resultingTotal": resulting,
            "excludedAmount": 0 if immutable else drop_amount,
            "lines": [
                {
                    "lineId": li.id,
                    "caseId": li.case_id,
                    "amount": int(li.amount or 0),
                    "status": line_item_status(li),
                    "bodyPart": li.body_part,
                }
                for li in affected
            ],
        })
    return preview


def preview_view_count_deltas(db: Session) -> List[dict]:
    """Read-only comparison of stored line amounts with today's view-count pricing.

    Nothing is written. Already billed lines keep the amount they were signed at.
    """
    out = []
    for inv in db.query(InvoiceDB).order_by(InvoiceDB.id.asc()).all():
        if invoice_amounts_immutable(db, inv):
            continue
        if inv.party_type == "referrer":
            continue
        lines = [
            li for li in _invoice_lines(db, inv.id)
            if line_item_status(li) == ACTIVE and int(li.amount or 0) > 0 and li.case_id
        ]
        by_case = {}
        for li in lines:
            by_case.setdefault(li.case_id, []).append(li)
        for case_id, case_lines in by_case.items():
            case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
            if case is None or getattr(case, "deleted_at", None):
                continue
            studies = billing_ordered_studies(db, case_id)
            rates = rates_for_center(db, case.radiology_center_id)
            doctor_by_study = {li.study_id: li.doctor_id for li in case_lines}
            expected = {}
            for study in studies:
                n_views = len(_study_view_labels(study))
                if inv.party_type == "center":
                    expected[study.id] = rates.center_total(n_views)
                else:
                    pay_first, pay_additional = doctor_payout_pair(
                        db, doctor_by_study.get(study.id), case.radiology_center_id
                    )
                    expected[study.id] = sum(
                        _unit_amount(1 + offset, pay_first, pay_additional)
                        for offset in range(n_views)
                    )
            for li in case_lines:
                exp = expected.get(li.study_id)
                if exp is None or int(li.amount or 0) == int(exp):
                    continue
                out.append({
                    "invoiceId": inv.id,
                    "partyType": inv.party_type,
                    "lineId": li.id,
                    "caseId": case_id,
                    "bodyPart": li.body_part,
                    "storedAmount": int(li.amount or 0),
                    "hypotheticalAmount": int(exp),
                    "applied": False,
                })
    return out


def _doctor_lines_for_case(db: Session, case_id: str) -> List[InvoiceLineItemDB]:
    return (
        db.query(InvoiceLineItemDB)
        .join(InvoiceDB, InvoiceDB.id == InvoiceLineItemDB.invoice_id)
        .filter(InvoiceLineItemDB.case_id == case_id, InvoiceDB.party_type == "doctor")
        .order_by(InvoiceLineItemDB.created_at.asc(), InvoiceLineItemDB.study_index.asc())
        .all()
    )


def active_doctor_payout_lines(db: Session, case_id: str) -> List[InvoiceLineItemDB]:
    """Positive, non-offset, non-clawed-back doctor payout lines for a case."""
    return [
        li
        for li in _doctor_lines_for_case(db, case_id)
        if line_item_status(li) == ACTIVE
        and int(li.amount or 0) > 0
        and not getattr(li, "offsets_line_item_id", None)
    ]


def _doctor_keys(db: Session, doctor_ref: Optional[str]) -> Tuple[Optional[DoctorDB], set]:
    """Resolve a doctor id/email/username to the DoctorDB row + all identity keys."""
    if not doctor_ref:
        return None, set()
    doc = db.query(DoctorDB).filter(DoctorDB.id == doctor_ref).first()
    if not doc:
        doc = (
            db.query(DoctorDB)
            .filter((DoctorDB.email == doctor_ref) | (DoctorDB.username == doctor_ref))
            .first()
        )
    keys = {str(doctor_ref)}
    if doc:
        keys |= {k for k in (doc.id, doc.email, doc.username) if k}
    return doc, keys


def _bounded_id(raw: str, prefix: str) -> str:
    """Line item ids are VARCHAR(100); fall back to a hashed id if too long."""
    if len(raw) <= 100:
        return raw
    return f"{prefix}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:32]}"


def clawback_doctor_payouts_for_case(
    db: Session,
    *,
    case_id: str,
    keep_doctor_keys: Optional[set],
    reason: str,
    period: Optional[str] = None,
    study_ids: Optional[set] = None,
) -> List[dict]:
    """
    For every ACTIVE doctor payout line on the case (optionally only for
    study_ids) whose doctor is NOT in keep_doctor_keys: mark it CLAWED_BACK (+reason) and add one offsetting
    negative line (status CLAWBACK, offsets_line_item_id=<original id>) to that
    doctor's open invoice for the current period. Originals are never deleted
    or changed in amount. Idempotent: a line is only clawed back once.
    Raises ValueError if the target billing period is locked.
    """
    keep = {str(k) for k in (keep_doctor_keys or set()) if k}
    period = period or current_billing_period()
    ts = now_ist_iso()
    event_id = f"cb-{case_id}-{int(time.time() * 1000)}"
    touched_invoices = set()
    results = []
    for li in active_doctor_payout_lines(db, case_id):
        if study_ids is not None and li.study_id not in study_ids:
            continue
        if li.doctor_id and str(li.doctor_id) in keep:
            continue
        already = (
            db.query(InvoiceLineItemDB)
            .filter(InvoiceLineItemDB.offsets_line_item_id == li.id)
            .first()
        )
        if already is None:
            inv = _get_or_create_open_invoice(
                db,
                party_type="doctor",
                party_id=li.doctor_id or "unknown",
                party_name=li.doctor_name or li.doctor_id or "unknown",
                period=period,
            )
            offset = InvoiceLineItemDB(
                id=_bounded_id(f"{li.id}-clawback", "ili-cb"),
                invoice_id=inv.id,
                paired_line_item_id=None,
                billing_event_id=event_id,
                case_id=li.case_id,
                study_id=li.study_id,
                study_index=li.study_index,
                service_date=li.service_date,
                description=f"CLAWBACK of {li.id}: {reason}"[:500],
                modality=li.modality,
                body_part=li.body_part,
                patient_number=li.patient_number,
                patient_name=li.patient_name,
                center_id=li.center_id,
                center_name=li.center_name,
                doctor_id=li.doctor_id,
                doctor_name=li.doctor_name,
                unit_amount=-int(li.unit_amount or 0),
                quantity=int(li.quantity or 1),
                amount=-int(li.amount or 0),
                currency=li.currency or pricing.CURRENCY,
                created_at=ts,
                status=CLAWBACK,
                status_reason=reason,
                offsets_line_item_id=li.id,
            )
            db.add(offset)
            touched_invoices.add(inv.id)
            offset_id = offset.id
        else:
            offset_id = already.id
        li.status = CLAWED_BACK
        li.status_reason = reason
        touched_invoices.add(li.invoice_id)
        results.append(
            {
                "originalLineItemId": li.id,
                "offsetLineItemId": offset_id,
                "doctorId": li.doctor_id,
                "amount": -int(li.amount or 0),
                "reason": reason,
            }
        )
    if results:
        db.flush()
        for inv_id in touched_invoices:
            _recompute_invoice_total(db, inv_id)
        logger.info("Doctor payout clawback for case %s: %s", case_id, results)
    return results


def period_label(period: str) -> str:
    """'2026-09' -> 'September 2026' (falls back to the raw value)."""
    try:
        y, m = str(period).split("-", 1)
        return f"{_calendar.month_name[int(m)]} {int(y)}"
    except Exception:
        return str(period)


def _invoice_period_locked(db: Session, invoice_id: Optional[str]) -> Optional[str]:
    """Return the invoice's billing period if that invoice/period is locked, else None."""
    if not invoice_id:
        return None
    inv = db.query(InvoiceDB).filter(InvoiceDB.id == invoice_id).first()
    if not inv:
        return None
    if inv.locked or is_period_locked(db, inv.billing_period):
        return inv.billing_period
    return None


def locked_periods_blocking_reassign(db: Session, *, case_id: str, target_doctor_ref: str) -> List[str]:
    """
    Read-only pre-check for flag_and_reassign. For an already-billed case, the
    ACTIVE doctor payout lines held by anyone other than the target doctor will
    have to be clawed back when the target re-signs. If any of those lines sit
    on a locked invoice/period, return the (sorted) locked periods; else [].
    Cases not yet billed, or where the target already holds every ACTIVE line
    (A->B->A), return [].
    """
    if not case_already_billed(db, case_id):
        return []
    _doc, target_keys = _doctor_keys(db, target_doctor_ref)
    periods = set()
    for li in active_doctor_payout_lines(db, case_id):
        if li.doctor_id and str(li.doctor_id) in target_keys:
            continue
        locked = _invoice_period_locked(db, li.invoice_id)
        if locked:
            periods.add(locked)
    return sorted(periods)


def payout_locked_message(period: str) -> str:
    return (
        f"Billing for {period_label(period)} is locked, so this case can't be completed yet: "
        f"the previous doctor's payout would have to be reversed in a locked period. "
        f"Ask the Super Admin to unlock {period_label(period)}, then sign again."
    )


def rates_for_center(db: Session, center_id: Optional[str]) -> "pricing.Rates":
    """The centre's rate card (center_pricing row), or the default rates."""
    if not center_id:
        return pricing.DEFAULT_RATES
    row = db.query(CenterPricingDB).filter(CenterPricingDB.center_id == center_id).first()
    if not row:
        return pricing.DEFAULT_RATES
    return pricing.Rates(
        center_first=int(row.center_first_inr),
        center_additional=int(row.center_additional_inr),
        doctor_first=int(row.doctor_first_inr),
        doctor_additional=int(row.doctor_additional_inr),
    )


def explicit_doctor_payout(db: Session, doctor_id: Optional[str]) -> Optional[Tuple[int, int]]:
    """Saved per-doctor tariff, or None when this doctor follows the default / centre card.

    Stored on the doctor row (metadata.payoutRates). Missing or invalid means no override.
    """
    if not doctor_id:
        return None
    doc = db.query(DoctorDB).filter(DoctorDB.id == str(doctor_id)).first()
    raw = (doc.metadata_ or {}).get("payoutRates") if doc is not None else None
    if not isinstance(raw, dict):
        return None
    if "firstView" not in raw or "additionalView" not in raw:
        return None
    try:
        first = int(raw["firstView"])
        additional = int(raw["additionalView"])
    except (TypeError, ValueError):
        return None
    if first < 0 or additional < 0 or first > pricing.MAX_RATE_INR or additional > pricing.MAX_RATE_INR:
        return None
    return first, additional


def doctor_payout_pair(db: Session, doctor_id: Optional[str], center_id: Optional[str]) -> Tuple[int, int]:
    """Rupees for (first view, each additional view) on a new sign-off.

    A saved doctor tariff wins, including 30/15 and 0. Otherwise a centre rate
    card's stored doctor payout wins. Otherwise the code fallback (30 / 15).
    Does not read image counts.
    """
    personal = explicit_doctor_payout(db, doctor_id)
    if personal:
        return personal
    if center_id:
        row = db.query(CenterPricingDB).filter(CenterPricingDB.center_id == center_id).first()
        if row is not None:
            return int(row.doctor_first_inr), int(row.doctor_additional_inr)
    return pricing.DOCTOR_FIRST_STUDY_INR, pricing.DOCTOR_ADDITIONAL_STUDY_INR


def _unit_amount(index_one_based: int, first: int, additional: int) -> int:
    return first if index_one_based <= 1 else additional


def _reissue_amount(db: Session, case, study_lines, study, doctor_id: Optional[str] = None) -> int:
    """Payout for a re-signed (reassigned) study: the amount the study's original
    payout was billed at, so a case billed before a rate change stays on the old
    rate. Falls back to per-study pricing (first + additional * (n_views - 1))
    from doctor_payout_pair when no original line exists."""
    originals = sorted(
        (li for li in study_lines
         if int(li.amount or 0) > 0 and not getattr(li, "offsets_line_item_id", None)),
        key=lambda li: li.created_at or "",
    )
    if originals:
        return int(originals[0].unit_amount or originals[0].amount or 0)
    n_views = len(_study_view_labels(study)) if study is not None else 1
    first, additional = doctor_payout_pair(
        db, doctor_id, case.radiology_center_id if case else None,
    )
    if n_views <= 1:
        return int(first)
    return int(first) + int(additional) * (n_views - 1)


def ensure_doctor_payout_for_signer(
    db: Session,
    *,
    case_id: str,
    period: Optional[str] = None,
) -> Optional[dict]:
    """
    Called when an already-billed case is fully signed again (the center is never
    re-billed). Works PER STUDY. The clawback of a reassigned case happens here,
    at the new doctor's sign-off, not at reassignment:
      - study's final signer already holds the ACTIVE payout line -> untouched
        (same doctor re-sign, recheck, or A->B->A with B never signing)
      - another doctor holds the ACTIVE line -> claw that line back
        (CLAWED_BACK original + CLAWBACK offset) and issue the signer's line at
        the amount the original payout was billed at (see _reissue_amount)
      - study has no doctor payout history at all (legacy center-only billing)
        -> nothing is issued
    Idempotent: a repeat call finds the signer's ACTIVE line and does nothing.
    Invariant: exactly one ACTIVE doctor payout line per study.
    """
    studies = billing_ordered_studies(db, case_id)
    if not studies:
        return None

    all_lines = _doctor_lines_for_case(db, case_id)
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    center_lines = {
        li.study_id: li
        for li in db.query(InvoiceLineItemDB)
        .join(InvoiceDB, InvoiceDB.id == InvoiceLineItemDB.invoice_id)
        .filter(InvoiceLineItemDB.case_id == case_id, InvoiceDB.party_type == "center")
        .all()
    }
    period = period or current_billing_period()
    date_label = now_ist().strftime("%Y-%m-%d %H:%M IST")
    stamp = int(time.time() * 1000)
    event_id = f"be-{case_id}-{stamp}-reissue"
    ts = now_ist_iso()
    n = len(studies)

    # Safety net (reassign is normally blocked up front under a lock): if any
    # study needs a clawback + re-issue and the target period is locked, fail
    # with a message naming the period instead of another doctor's invoice id.
    # Read-only pre-pass; nothing has been written yet.
    if is_period_locked(db, period):
        for study in studies:
            signer_ref = getattr(study, "signed_by", None) or study.claimed_by
            if signer_ref in (None, "", "ALL"):
                continue
            _d, _keys = _doctor_keys(db, signer_ref)
            s_lines = [li for li in all_lines if li.study_id == study.id]
            if not s_lines:
                continue
            s_active = [
                li for li in s_lines
                if line_item_status(li) == ACTIVE and int(li.amount or 0) > 0
                and not getattr(li, "offsets_line_item_id", None)
            ]
            if not any(li.doctor_id and str(li.doctor_id) in _keys for li in s_active):
                raise ValueError(payout_locked_message(period))

    created, clawed, kept, skipped = [], [], [], []
    touched_invoices = set()
    for idx, study in enumerate(studies, start=1):
        signer_ref = getattr(study, "signed_by", None) or study.claimed_by
        if signer_ref in (None, "", "ALL"):
            skipped.append({"studyId": study.id, "reason": "no_signer"})
            continue
        doc, keys = _doctor_keys(db, signer_ref)
        doctor_id = doc.id if doc else str(signer_ref)
        doctor_name = (doc.full_name if doc else None) or getattr(study, "signed_by_name", None) or study.claimed_by_name or doctor_id

        study_lines = [li for li in all_lines if li.study_id == study.id]
        active = [
            li for li in study_lines
            if line_item_status(li) == ACTIVE and int(li.amount or 0) > 0
            and not getattr(li, "offsets_line_item_id", None)
        ]
        if any(li.doctor_id and str(li.doctor_id) in keys for li in active):
            kept.append({"studyId": study.id, "studyIndex": idx, "doctorId": doctor_id,
                         "reason": "payout_already_active"})
            continue
        if not study_lines:
            skipped.append({"studyId": study.id, "reason": "no_prior_doctor_payout"})
            continue

        # Another doctor holds this study's payout (or it was already reversed):
        # reverse it now that the signer has re-signed this study, then pay the signer.
        clawed += clawback_doctor_payouts_for_case(
            db,
            case_id=case_id,
            keep_doctor_keys=keys,
            reason=f"Case reassigned to {doctor_name}; study re-signed by {doctor_name} on {date_label}",
            period=period,
            study_ids={study.id},
        )
        doctor_inv = _get_or_create_open_invoice(
            db, party_type="doctor", party_id=doctor_id, party_name=doctor_name, period=period
        )
        c_line = center_lines.get(study.id)
        if c_line and not doctor_inv.linked_invoice_id:
            doctor_inv.linked_invoice_id = c_line.invoice_id
        amt = _reissue_amount(db, case, study_lines, study, doctor_id=doctor_id)
        prior = sorted(
            (li for li in study_lines
             if int(li.amount or 0) > 0 and not getattr(li, "offsets_line_item_id", None)),
            key=lambda li: li.created_at or "",
        )
        # Keep the original view quantity. The rupee amount is still the amount
        # that original payout was billed at (_reissue_amount).
        qty = int(prior[0].quantity or 1) if prior else 1
        line_id = _bounded_id(f"ili-d-{case_id}-{idx}-r{stamp}", "ili-d")
        db.add(
            InvoiceLineItemDB(
                id=line_id,
                invoice_id=doctor_inv.id,
                paired_line_item_id=c_line.id if c_line else None,
                billing_event_id=event_id,
                case_id=case_id,
                study_id=study.id,
                study_index=idx,
                service_date=(c_line.service_date if c_line else None)
                or (case.study_date if case else None)
                or now_ist().strftime("%d-%m-%Y"),
                description=_priced_description("Payout study", idx, n, study, qty),
                modality=study.modality,
                body_part=study.body_part,
                patient_number=case.patient_number if case else None,
                patient_name=case.full_name if case else None,
                center_id=case.radiology_center_id if case else None,
                center_name=case.radiology_center_name if case else None,
                doctor_id=doctor_id,
                doctor_name=doctor_name,
                unit_amount=amt,
                quantity=qty,
                amount=amt,
                currency=pricing.CURRENCY,
                created_at=ts,
                status=ACTIVE,
                status_reason=None,
                offsets_line_item_id=None,
            )
        )
        touched_invoices.add(doctor_inv.id)
        created.append({"lineId": line_id, "studyId": study.id, "studyIndex": idx,
                        "doctorId": doctor_id, "doctorName": doctor_name, "amount": amt})

    if not created:
        reason = "payout_already_active" if kept else "no_prior_doctor_payout"
        return {"skipped": True, "reason": reason, "kept": kept, "skippedStudies": skipped}

    db.flush()
    for inv_id in touched_invoices:
        _recompute_invoice_total(db, inv_id)
    summary = {
        "doctorLines": created,
        "doctorLineIds": [c["lineId"] for c in created],
        "doctorTotalAdded": sum(c["amount"] for c in created),
        "clawedBack": clawed,
        "kept": kept,
        "skippedStudies": skipped,
    }
    logger.info("Doctor payout issued at sign-off for case %s: %s", case_id, summary)
    return summary


def revenue_summary(db: Session, months: int = 6) -> dict:
    """
    Super Admin revenue overview from invoice tables (real DB totals only).

    Assumption: "net" = sum of center invoice totals minus sum of doctor invoice
    totals for the period (center billing - doctor payouts). Status buckets use
    effective status (paid / pending / overdue).
    """
    months = max(1, min(int(months or 6), 24))
    current = current_billing_period()

    # Distinct periods present, plus ensure current month is included
    periods_q = [
        r[0]
        for r in db.query(InvoiceDB.billing_period).distinct().all()
        if r[0]
    ]
    periods = sorted(set(periods_q) | {current}, reverse=True)

    def summarize_period(period: str) -> dict:
        invoices = db.query(InvoiceDB).filter(InvoiceDB.billing_period == period).all()
        for inv in invoices:
            sync_open_invoice_deletions(db, inv)
        center_billing = 0
        doctor_payouts = 0
        referral_payouts = 0
        center_paid = 0
        center_unpaid = 0
        doctor_paid = 0
        doctor_unpaid = 0
        center_count = 0
        doctor_count = 0
        for inv in invoices:
            amt = int(inv.total_amount or 0)
            eff = compute_effective_status(inv.status, inv.billing_period)
            is_paid = eff == "paid"
            if inv.party_type == "center":
                center_count += 1
                center_billing += amt
                if is_paid:
                    center_paid += amt
                else:
                    center_unpaid += amt
            elif inv.party_type == "doctor":
                doctor_count += 1
                doctor_payouts += amt
                if is_paid:
                    doctor_paid += amt
                else:
                    doctor_unpaid += amt
            elif inv.party_type == "referrer":
                referral_payouts += amt
        return {
            "period": period,
            "centerBilling": center_billing,
            "doctorPayouts": doctor_payouts,
            "referralPayouts": referral_payouts,
            "net": center_billing - doctor_payouts - referral_payouts,
            "centerPaid": center_paid,
            "centerPending": center_unpaid,
            "doctorPaid": doctor_paid,
            "doctorPending": doctor_unpaid,
            "centerInvoiceCount": center_count,
            "doctorInvoiceCount": doctor_count,
            "currency": pricing.CURRENCY,
        }

    trend = [summarize_period(p) for p in periods[:months]]
    current_month = next((t for t in trend if t["period"] == current), summarize_period(current))

    return {
        "currency": pricing.CURRENCY,
        "currentPeriod": current,
        "currentMonth": current_month,
        "trend": trend,
        "assumption": (
            "Net = center billing total minus doctor payouts and referral payouts for the period. "
            "Paid/pending use effective invoice status (overdue counted with pending unpaid)."
        ),
    }
