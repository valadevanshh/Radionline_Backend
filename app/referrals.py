"""Referral people, centre assignments, and the payout due on one signed report."""
from __future__ import annotations

import time
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

try:
    from app.database import Base, engine
    from app.models import (
        CaseDB,
        CenterDB,
        CenterReferralAssignmentDB,
        ReferralPersonDB,
    )
    from app.names import strip_dr
except ImportError:
    from app.database import Base, engine
    from app.models import (
        CaseDB,
        CenterDB,
        CenterReferralAssignmentDB,
        ReferralPersonDB,
    )
    from app.names import strip_dr

_ensured = False


def ensure_referral_tables(bind=None) -> None:
    global _ensured
    if _ensured and bind is None:
        return
    target = bind or engine
    Base.metadata.create_all(
        bind=target,
        tables=[ReferralPersonDB.__table__, CenterReferralAssignmentDB.__table__],
    )
    _ensure_assignment_columns(target)
    _ensured = True


def _ensure_assignment_columns(bind) -> None:
    """Add amount_additional on databases created before first and extra view payouts."""
    from sqlalchemy import inspect as sa_inspect, text as sa_text

    try:
        have = {c["name"] for c in sa_inspect(bind).get_columns("center_referral_assignments")}
    except Exception:
        return
    if "amount_additional" in have:
        return
    ddl = "INTEGER NOT NULL DEFAULT 0"
    with bind.begin() as conn:
        if bind.dialect.name == "postgresql":
            conn.execute(sa_text(f"ALTER TABLE center_referral_assignments ADD COLUMN IF NOT EXISTS amount_additional {ddl}"))
        else:
            conn.execute(sa_text(f"ALTER TABLE center_referral_assignments ADD COLUMN amount_additional {ddl}"))


def now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def name_key(name: Optional[str]) -> str:
    return " ".join((strip_dr(name) or "").split()).upper()


def stored_name(name: Optional[str]) -> str:
    key = name_key(name)
    return f"DR. {key}"[:120] if key else ""


def person_to_dict(p: ReferralPersonDB) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "phone": p.phone,
        "email": p.email,
        "notes": p.notes,
        "createdAt": p.created_at,
        "updatedAt": p.updated_at,
    }


def assignment_to_dict(row: CenterReferralAssignmentDB, person: Optional[ReferralPersonDB] = None) -> dict:
    return {
        "id": row.id,
        "centerId": row.center_id,
        "referralPersonId": row.referral_person_id,
        "name": person.name if person else None,
        "phone": person.phone if person else None,
        "amountType": row.amount_type or "fixed",
        "amountValue": int(row.amount_value or 0),
        "amountAdditional": int(getattr(row, "amount_additional", 0) or 0),
        "updatedAt": row.updated_at,
    }


def round_rupees(value) -> int:
    """Round a rupee amount to the nearest rupee. A half rupee rounds up."""
    return int(Decimal(str(value or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def percent_of_charge(center_charge: int, percent: int) -> int:
    raw = Decimal(int(center_charge or 0)) * Decimal(int(percent or 0)) / Decimal(100)
    return int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


AMOUNT_TYPES = ("fixed", "percent", "rates", "percent_rates")
SPLIT_AMOUNT_TYPES = ("rates", "percent_rates")
PERCENT_AMOUNT_TYPES = ("percent", "percent_rates")


def validate_amount(amount_type: str, amount_value, amount_additional=0) -> tuple[str, int, int]:
    kind = (amount_type or "fixed").strip().lower()
    if kind not in AMOUNT_TYPES:
        raise ValueError("Choose per report, percent of charge, rupees for first and extra view, or percent for first and extra view")
    try:
        value = round_rupees(amount_value or 0)
        extra = round_rupees(amount_additional or 0)
    except (TypeError, ValueError, ArithmeticError):
        raise ValueError("Referral amount must be a whole number")
    if kind not in SPLIT_AMOUNT_TYPES:
        extra = 0
    over_percent = kind in PERCENT_AMOUNT_TYPES and (value > 100 or extra > 100)
    if value < 0 or extra < 0 or value > 1000000 or extra > 1000000 or over_percent:
        raise ValueError("Invalid referral amount")
    return kind, value, extra


def live_person(db: Session, person_id: str) -> Optional[ReferralPersonDB]:
    if not person_id:
        return None
    row = db.query(ReferralPersonDB).filter(ReferralPersonDB.id == person_id).first()
    if not row or row.deleted_at:
        return None
    return row


def assignments_for_center(db: Session, center_id: str) -> list[tuple[CenterReferralAssignmentDB, ReferralPersonDB]]:
    rows = (
        db.query(CenterReferralAssignmentDB, ReferralPersonDB)
        .join(ReferralPersonDB, ReferralPersonDB.id == CenterReferralAssignmentDB.referral_person_id)
        .filter(
            CenterReferralAssignmentDB.center_id == center_id,
            ReferralPersonDB.deleted_at.is_(None),
        )
        .order_by(ReferralPersonDB.name.asc())
        .all()
    )
    return list(rows)


def sync_center_referrer_names(db: Session, center_id: str) -> None:
    """Keep the centre's referring-doctor name list in step with assigned referral people.

    Assigned people are rewritten under their current name. A previous name, or a
    name left behind after the person was removed, is dropped. Referring doctors
    that were saved without a referral person stay on the list.
    """
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if not center:
        return
    meta = dict(center.metadata_ or {})
    existing = [dict(r) for r in (meta.get("referringDoctors") or []) if isinstance(r, dict)]
    assigned = assignments_for_center(db, center_id)
    assigned_names = {name_key(person.name) for _assignment, person in assigned}
    kept = []
    for entry in existing:
        person_id = str(entry.get("referralPersonId") or "").strip()
        if person_id:
            continue
        if name_key(entry.get("name")) in assigned_names:
            continue
        kept.append(entry)
    for assignment, person in assigned:
        kept.append({
            "name": person.name,
            "referralPersonId": person.id,
            "hasCut": _assignment_pays(assignment),
            "cutType": assignment.amount_type if _assignment_pays(assignment) else None,
            "cutValue": int(assignment.amount_value or 0) if _assignment_pays(assignment) else None,
            "cutAdditional": int(getattr(assignment, "amount_additional", 0) or 0) if (assignment.amount_type or "") in SPLIT_AMOUNT_TYPES else None,
        })
    meta["referringDoctors"] = kept
    center.metadata_ = meta
    flag_modified(center, "metadata_")


def replace_center_assignments(db: Session, center_id: str, items: list) -> list[dict]:
    """Replace this centre's referral assignments. items: referralPersonId, amountType, amountValue."""
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if not center:
        raise LookupError("Center not found")
    cleaned = []
    seen = set()
    for raw in items or []:
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump()
        elif hasattr(raw, "dict"):
            raw = raw.dict()
        person_id = str((raw or {}).get("referralPersonId") or "").strip()
        if not person_id or person_id in seen:
            continue
        person = live_person(db, person_id)
        if not person:
            raise ValueError("Referral person not found")
        kind, value, extra = validate_amount(
            (raw or {}).get("amountType"),
            (raw or {}).get("amountValue"),
            (raw or {}).get("amountAdditional"),
        )
        seen.add(person_id)
        cleaned.append((person, kind, value, extra))

    db.query(CenterReferralAssignmentDB).filter(CenterReferralAssignmentDB.center_id == center_id).delete()
    ts = now_iso()
    saved = []
    for person, kind, value, extra in cleaned:
        row = CenterReferralAssignmentDB(
            id=f"cra-{int(time.time() * 1000)}-{person.id}"[:100],
            center_id=center_id,
            referral_person_id=person.id,
            amount_type=kind,
            amount_value=value,
            amount_additional=extra,
            updated_at=ts,
        )
        db.add(row)
        saved.append(assignment_to_dict(row, person))
    db.flush()
    sync_center_referrer_names(db, center_id)
    return saved


def match_assignment(db: Session, center_id: str, person_id: Optional[str], person_name: Optional[str]):
    rows = assignments_for_center(db, center_id)
    if person_id:
        for assignment, person in rows:
            if person.id == person_id:
                return assignment, person
    key = name_key(person_name)
    if key:
        for assignment, person in rows:
            if name_key(person.name) == key:
                return assignment, person
    return None, None


def payout_for_case(db: Session, case: CaseDB, center_charge: int) -> Optional[dict]:
    """Referral payout for one report. A per-report rupee override wins over the centre amount."""
    if case is None:
        return None
    meta = case.metadata_ or {}
    person_id = meta.get("referralPersonId") or case.referring_physician_id
    assignment, person = match_assignment(
        db, case.radiology_center_id, person_id, case.referring_physician_name
    )
    if not assignment or not person:
        return None
    override = meta.get("referralAmountOverride")
    if override is not None and str(override) != "":
        try:
            amount = int(override)
        except (TypeError, ValueError):
            amount = 0
        source = "report"
    elif (assignment.amount_type or "fixed") == "percent":
        amount = percent_of_charge(center_charge, int(assignment.amount_value or 0))
        source = "center-percent"
    elif (assignment.amount_type or "fixed") in SPLIT_AMOUNT_TYPES:
        amount = _priced_assignment_amount(db, case, assignment)
        source = f"center-{assignment.amount_type}"
    else:
        amount = int(assignment.amount_value or 0)
        source = "center-fixed"
    if amount < 0:
        amount = 0
    return {
        "referralPersonId": person.id,
        "name": person.name,
        "amount": amount,
        "amountType": assignment.amount_type,
        "amountValue": int(assignment.amount_value or 0),
        "amountAdditional": int(getattr(assignment, "amount_additional", 0) or 0),
        "source": source,
    }


def _assignment_pays(assignment) -> bool:
    return int(assignment.amount_value or 0) > 0 or int(getattr(assignment, "amount_additional", 0) or 0) > 0


def _priced_assignment_amount(db: Session, case: CaseDB, assignment) -> int:
    """First view plus each extra view. Units match centre billing, including bilateral.

    Each body part starts again at the first view. Rupee mode pays the saved
    amounts. Percent mode pays that percent of the centre's first-view charge
    and of the centre's extra-view charge. A half rupee rounds up on each view.
    """
    try:
        from app.billing import billing_ordered_studies, _study_billing_units, rates_for_center
    except ImportError:
        from app.billing import billing_ordered_studies, _study_billing_units, rates_for_center
    studies = billing_ordered_studies(db, case.id)
    kind = assignment.amount_type or "fixed"
    value = int(assignment.amount_value or 0)
    extra = int(getattr(assignment, "amount_additional", 0) or 0)
    units = [_study_billing_units(study) for study in studies]
    if kind == "percent_rates":
        rates = rates_for_center(db, case.radiology_center_id)
        value = percent_of_charge(rates.center_first, value)
        extra = percent_of_charge(rates.center_additional, extra)
    total = 0
    for count in units:
        if count <= 0:
            continue
        total += value + extra * (count - 1)
    return total


def find_live_person_by_name(db: Session, name: Optional[str]) -> Optional[ReferralPersonDB]:
    key = name_key(name)
    if not key:
        return None
    rows = db.query(ReferralPersonDB).filter(ReferralPersonDB.deleted_at.is_(None)).all()
    for row in rows:
        if name_key(row.name) == key:
            return row
    return None


def ensure_person_for_name(db: Session, name: Optional[str]) -> ReferralPersonDB:
    """Return the live referral person for this name, creating one when needed."""
    existing = find_live_person_by_name(db, name)
    if existing:
        return existing
    stored = stored_name(name)
    if not stored:
        raise ValueError("Referral person name is required")
    row = ReferralPersonDB(
        id=f"ref-{int(time.time() * 1000)}",
        name=stored,
        created_at=now_iso(),
        updated_at=now_iso(),
    )
    db.add(row)
    db.flush()
    return row


def upsert_center_assignment(db: Session, center_id: str, person_id: str, amount_type: str, amount_value, amount_additional=0) -> dict:
    """Set one centre assignment without removing the centre's other referral people."""
    person = live_person(db, person_id)
    if not person:
        raise ValueError("Referral person not found")
    kind, value, extra = validate_amount(amount_type, amount_value, amount_additional)
    row = (
        db.query(CenterReferralAssignmentDB)
        .filter(
            CenterReferralAssignmentDB.center_id == center_id,
            CenterReferralAssignmentDB.referral_person_id == person.id,
        )
        .first()
    )
    ts = now_iso()
    if row:
        row.amount_type = kind
        row.amount_value = value
        row.amount_additional = extra
        row.updated_at = ts
    else:
        row = CenterReferralAssignmentDB(
            id=f"cra-{int(time.time() * 1000)}-{person.id}"[:100],
            center_id=center_id,
            referral_person_id=person.id,
            amount_type=kind,
            amount_value=value,
            amount_additional=extra,
            updated_at=ts,
        )
        db.add(row)
    db.flush()
    sync_center_referrer_names(db, center_id)
    return assignment_to_dict(row, person)


def sync_case_referral_person(db: Session, case: CaseDB) -> None:
    """Point the report at the assigned referral person named on it."""
    if case is None:
        return
    ensure_referral_tables()
    _assignment, person = match_assignment(
        db, case.radiology_center_id, None, case.referring_physician_name
    )
    meta = dict(case.metadata_ or {})
    if person:
        meta["referralPersonId"] = person.id
        case.referring_physician_id = person.id
    else:
        meta.pop("referralPersonId", None)
        case.referring_physician_id = "ref-doc-1"
    case.metadata_ = meta
    flag_modified(case, "metadata_")
    try:
        from app.models import ReportDB
    except ImportError:
        from app.models import ReportDB
    report = db.query(ReportDB).filter(ReportDB.id == case.id).first()
    if not report:
        return
    report_meta = dict(report.metadata_ or {})
    if person:
        report_meta["referralPersonId"] = person.id
        report.referring_physician_id = person.id
    else:
        report_meta.pop("referralPersonId", None)
        report.referring_physician_id = "ref-doc-1"
    report.metadata_ = report_meta
    flag_modified(report, "metadata_")


def redact_referral_amount(payload, role: Optional[str]):
    """Referral payout amounts are visible to the Super Admin only."""
    if not isinstance(payload, dict) or role == "SUPER_ADMIN":
        return payload
    out = dict(payload)
    if "referralAmount" in out:
        out["referralAmount"] = None
    billing = out.get("billing")
    if isinstance(billing, dict) and "referralPayout" in billing:
        billing = dict(billing)
        billing["referralPayout"] = None
        out["billing"] = billing
    return out


def public_referrers(rows, role: Optional[str]) -> list:
    """Centre and manager logins see referring-doctor names without payout cuts."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        if role != "SUPER_ADMIN":
            item["hasCut"] = False
            item["cutType"] = None
            item["cutValue"] = None
            item["cutAdditional"] = None
        out.append(item)
    return out


def stamp_case_referral(case: CaseDB, *, person_id: Optional[str] = None, amount_override: Optional[int] = None, clear_override: bool = False) -> None:
    meta = dict(case.metadata_ or {})
    if person_id:
        meta["referralPersonId"] = person_id
        case.referring_physician_id = person_id
    if clear_override:
        meta.pop("referralAmountOverride", None)
    elif amount_override is not None:
        meta["referralAmountOverride"] = int(amount_override)
    case.metadata_ = meta
    flag_modified(case, "metadata_")
