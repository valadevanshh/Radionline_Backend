"""Bell notifications for the logged-in user (see backend/app/notifications.py)."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

try:
    from app.database import get_db
    from app.models import UserDB, UserNotificationDB
    from app.security import get_current_user
    from app.notifications import to_schema
except ImportError:
    from app.database import get_db
    from app.models import UserDB, UserNotificationDB
    from app.security import get_current_user
    from app.notifications import to_schema

router = APIRouter(prefix="/notifications", tags=["Notifications"])

LIST_LIMIT = 50


def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


@router.get("")
def list_my_notifications(
    unread_only: bool = Query(False),
    kind: Optional[str] = Query(None, description="Comma-separated kinds, e.g. CASE_MESSAGE,APPROVAL_REQUEST"),
    page: int = Query(1, ge=1),
    limit: int = Query(LIST_LIMIT, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    q = db.query(UserNotificationDB).filter(UserNotificationDB.user_id == current_user.id)
    if unread_only:
        q = q.filter(UserNotificationDB.read_at.is_(None))
    kinds = [k.strip() for k in (kind or "").split(",") if k.strip()]
    if kinds:
        q = q.filter(UserNotificationDB.kind.in_(kinds))
    unread_q = db.query(UserNotificationDB).filter(
        UserNotificationDB.user_id == current_user.id,
        UserNotificationDB.read_at.is_(None),
    )
    if kinds:
        unread_q = unread_q.filter(UserNotificationDB.kind.in_(kinds))

    offset = (page - 1) * limit
    if current_user.role == "DOCTOR":
        # Over-fetch so deleted-patient notices don't crowd out other recent items.
        over = max((offset + limit) * 4, LIST_LIMIT * 4)
        rows = q.order_by(UserNotificationDB.id.desc()).limit(over).all()
        try:
            from app.soft_delete import hidden_patient_case_ids
        except ImportError:
            from app.soft_delete import hidden_patient_case_ids
        hidden = hidden_patient_case_ids(db, [r.case_id for r in rows if r.case_id])
        rows = [r for r in rows if not r.case_id or r.case_id not in hidden]
        unread = sum(
            1
            for r in unread_q.order_by(UserNotificationDB.id.desc()).limit(over).all()
            if not r.case_id or r.case_id not in hidden
        )
        rows = rows[offset : offset + limit]
    else:
        rows = q.order_by(UserNotificationDB.id.desc()).offset(offset).limit(limit).all()
        unread = unread_q.count()
    return {
        "items": [to_schema(r) for r in rows],
        "unread": unread,
        "page": page,
        "limit": limit,
    }


@router.post("/read-all")
def mark_all_read(
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    n = (
        db.query(UserNotificationDB)
        .filter(UserNotificationDB.user_id == current_user.id, UserNotificationDB.read_at.is_(None))
        .update({"read_at": _now_iso()}, synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "updated": n}


@router.post("/{notification_id}/read")
def mark_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    row = db.query(UserNotificationDB).filter(UserNotificationDB.id == notification_id).first()
    # Someone else's notification answers 404 too, so ids cannot be probed
    if not row or row.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    if not row.read_at:
        row.read_at = _now_iso()
        db.commit()
        db.refresh(row)
    return to_schema(row)
