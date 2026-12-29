"""Referral people and centre assignments (Super Admin payout setup)."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import CenterDB, CenterReferralAssignmentDB, InvoiceDB, ReferralPersonDB, UserDB
from app.security import get_current_user, require_roles
from app import access as access_svc
from app import referrals as referral_svc

router = APIRouter(tags=["Referrals"], dependencies=[Depends(get_current_user)])


class ReferralPersonIn(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    notes: Optional[str] = None


class ReferralAssignmentIn(BaseModel):
    referralPersonId: str
    amountType: str = "fixed"
    amountValue: int = 0
    amountAdditional: int = 0


def _clean_optional(value: Optional[str], n: int) -> Optional[str]:
    text = " ".join((value or "").split())[:n]
    return text or None


@router.get("/referral-persons")
def list_referral_persons(
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    referral_svc.ensure_referral_tables()
    rows = (
        db.query(ReferralPersonDB)
        .filter(ReferralPersonDB.deleted_at.is_(None))
        .order_by(ReferralPersonDB.name.asc())
        .all()
    )
    return [referral_svc.person_to_dict(p) for p in rows]


@router.post("/referral-persons")
def create_referral_person(
    body: ReferralPersonIn,
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    referral_svc.ensure_referral_tables()
    name = referral_svc.stored_name(body.name)
    if not name:
        raise HTTPException(status_code=400, detail="Referral person name is required")
    existing = (
        db.query(ReferralPersonDB)
        .filter(ReferralPersonDB.deleted_at.is_(None))
        .all()
    )
    if any(referral_svc.name_key(p.name) == referral_svc.name_key(name) for p in existing):
        raise HTTPException(status_code=400, detail="A referral person with this name already exists")
    import time
    row = ReferralPersonDB(
        id=f"ref-{int(time.time() * 1000)}",
        name=name,
        phone=_clean_optional(body.phone, 50),
        email=_clean_optional(body.email, 255),
        notes=_clean_optional(body.notes, 500),
        created_at=referral_svc.now_iso(),
        updated_at=referral_svc.now_iso(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return referral_svc.person_to_dict(row)


@router.put("/referral-persons/{person_id}")
def update_referral_person(
    person_id: str,
    body: ReferralPersonIn,
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    referral_svc.ensure_referral_tables()
    row = referral_svc.live_person(db, person_id)
    if not row:
        raise HTTPException(status_code=404, detail="Referral person not found")
    name = referral_svc.stored_name(body.name)
    if not name:
        raise HTTPException(status_code=400, detail="Referral person name is required")
    others = (
        db.query(ReferralPersonDB)
        .filter(ReferralPersonDB.deleted_at.is_(None), ReferralPersonDB.id != person_id)
        .all()
    )
    if any(referral_svc.name_key(p.name) == referral_svc.name_key(name) for p in others):
        raise HTTPException(status_code=400, detail="A referral person with this name already exists")
    row.name = name
    row.phone = _clean_optional(body.phone, 50)
    row.email = _clean_optional(body.email, 255)
    row.notes = _clean_optional(body.notes, 500)
    row.updated_at = referral_svc.now_iso()
    # Keep assigned centre name lists current.
    center_ids = [
        r.center_id
        for r in db.query(CenterReferralAssignmentDB).filter(
            CenterReferralAssignmentDB.referral_person_id == person_id
        ).all()
    ]
    for center_id in center_ids:
        referral_svc.sync_center_referrer_names(db, center_id)
    open_invoices = (
        db.query(InvoiceDB)
        .filter(
            InvoiceDB.party_type == "referrer",
            InvoiceDB.party_id == person_id,
            InvoiceDB.locked.is_(False),
        )
        .all()
    )
    for inv in open_invoices:
        if (inv.status or "").lower() != "paid":
            inv.party_name = name
    db.commit()
    db.refresh(row)
    return referral_svc.person_to_dict(row)


@router.delete("/referral-persons/{person_id}", status_code=204)
def delete_referral_person(
    person_id: str,
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    referral_svc.ensure_referral_tables()
    row = referral_svc.live_person(db, person_id)
    if not row:
        raise HTTPException(status_code=404, detail="Referral person not found")
    row.deleted_at = referral_svc.now_iso()
    center_ids = [
        r.center_id
        for r in db.query(CenterReferralAssignmentDB).filter(
            CenterReferralAssignmentDB.referral_person_id == person_id
        ).all()
    ]
    db.query(CenterReferralAssignmentDB).filter(
        CenterReferralAssignmentDB.referral_person_id == person_id
    ).delete()
    db.flush()
    for center_id in center_ids:
        referral_svc.sync_center_referrer_names(db, center_id)
    db.commit()
    return None


@router.get("/centers/{center_id}/referral-assignments")
def list_center_assignments(
    center_id: str,
    db: Session = Depends(get_db),
    user: UserDB = Depends(get_current_user),
):
    """Assigned referral people. Super Admin sees payout amounts. Centre staff see names only."""
    referral_svc.ensure_referral_tables()
    if user.role == "CENTER":
        access_svc.require_center_perm(db, user, center_id, "reports", "read")
    elif user.role not in ("SUPER_ADMIN", "MANAGER"):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if not center:
        raise HTTPException(status_code=404, detail="Center not found")
    out = []
    for assignment, person in referral_svc.assignments_for_center(db, center_id):
        item = referral_svc.assignment_to_dict(assignment, person)
        if user.role != "SUPER_ADMIN":
            item.pop("amountType", None)
            item.pop("amountValue", None)
            item.pop("amountAdditional", None)
        out.append(item)
    return out


@router.put("/centers/{center_id}/referral-assignments")
def save_center_assignments(
    center_id: str,
    body: list[ReferralAssignmentIn],
    db: Session = Depends(get_db),
    user: UserDB = Depends(require_roles("SUPER_ADMIN")),
):
    referral_svc.ensure_referral_tables()
    try:
        saved = referral_svc.replace_center_assignments(db, center_id, body)
    except LookupError:
        raise HTTPException(status_code=404, detail="Center not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return saved
