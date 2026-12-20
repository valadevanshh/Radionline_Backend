"""Referral people, centre assignments, and the payout due on one signed report."""
from __future__ import annotations

import time
from datetime import datetime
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
    _ensured = True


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
        "updatedAt": row.updated_at,
    }


def validate_amount(amount_type: str, amount_value) -> tuple[str, int]:
    kind = (amount_type or "fixed").strip().lower()
    if kind not in ("fixed", "percent"):
        raise ValueError("Referral amount must be a fixed rupee amount or a percent")
    try:
        value = int(round(float(amount_value or 0)))
    except (TypeError, ValueError):
        raise ValueError("Referral amount must be a whole number")
    if value < 0 or (kind == "percent" and value > 100) or (kind == "fixed" and value > 1000000):
        raise ValueError("Invalid referral amount")
    return kind, value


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
    """Keep the centre's referring-doctor name list in step with assigned referral people."""
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if not center:
        return
    meta = dict(center.metadata_ or {})
    existing = list(meta.get("referringDoctors") or [])
    by_name = {(r.get("name") or "").upper(): dict(r) for r in existing if isinstance(r, dict)}
    for assignment, person in assignments_for_center(db, center_id):
        key = (person.name or "").upper()
        entry = by_name.get(key) or {"name": person.name}
        entry["name"] = person.name
        entry["referralPersonId"] = person.id
        entry["hasCut"] = int(assignment.amount_value or 0) > 0
        entry["cutType"] = assignment.amount_type if entry["hasCut"] else None
        entry["cutValue"] = int(assignment.amount_value or 0) if entry["hasCut"] else None
        by_name[key] = entry
    meta["referringDoctors"] = list(by_name.values())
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
        kind, value = validate_amount((raw or {}).get("amountType"), (raw or {}).get("amountValue"))
        seen.add(person_id)
        cleaned.append((person, kind, value))

    db.query(CenterReferralAssignmentDB).filter(CenterReferralAssignmentDB.center_id == center_id).delete()
    ts = now_iso()
    saved = []
    for person, kind, value in cleaned:
        row = CenterReferralAssignmentDB(
            id=f"cra-{int(time.time() * 1000)}-{person.id}"[:100],
            center_id=center_id,
            referral_person_id=person.id,
            amount_type=kind,
            amount_value=value,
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
        amount = int(round(int(center_charge or 0) * int(assignment.amount_value or 0) / 100.0))
        source = "center-percent"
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
        "source": source,
    }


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
