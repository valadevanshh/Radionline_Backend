"""Postpaid monthly invoice payment window + centre auto/manual freeze.

Forward-only. Uses wallet_topups with purpose=INVOICE_PAYMENT for the same
QR → Payment done → SA approve flow as prepaid top-ups.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

PURPOSE_TOPUP = "TOPUP"
PURPOSE_INVOICE_PAYMENT = "INVOICE_PAYMENT"

FROZEN_AUTO_UNPAID = "AUTO_UNPAID"
FROZEN_MANUAL = "MANUAL"

KIND_INVOICE_DUE = "INVOICE_DUE"
KIND_INVOICE_DUE_REMINDER = "INVOICE_DUE_REMINDER"
KIND_CENTRE_FROZEN = "CENTRE_FROZEN"
KIND_CENTRE_UNFROZEN = "CENTRE_UNFROZEN"
KIND_PAYMENT_APPROVED = "PAYMENT_APPROVED"
KIND_PAYMENT_REJECTED = "PAYMENT_REJECTED"

CENTRE_FROZEN_CODE = "CENTRE_FROZEN"

_ensured = False
_scheduler_started = False


def _ist_now() -> datetime:
    try:
        from app.billing import now_ist
        return now_ist()
    except Exception:
        from datetime import timezone, timedelta
        return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def payment_window_day(as_of: Optional[datetime] = None) -> int:
    return int((as_of or _ist_now()).day)


def in_payment_window(as_of: Optional[datetime] = None) -> bool:
    """Days 1–5 IST: postpaid centres with past-month unpaid invoices must pay."""
    return 1 <= payment_window_day(as_of) <= 5


def past_auto_freeze_deadline(as_of: Optional[datetime] = None) -> bool:
    """From day 6 00:00 IST onward, unpaid postpaid centres are frozen."""
    return payment_window_day(as_of) >= 6


def ensure_postpaid_columns(bind=None) -> None:
    """Additive columns on radiology_centers + wallet_topups."""
    global _ensured
    if _ensured and bind is None:
        return
    try:
        from app.database import engine
    except ImportError:
        from app.database import engine
    target = bind or engine
    center_cols = [
        ("is_frozen", "BOOLEAN DEFAULT FALSE"),
        ("frozen_reason", "TEXT"),
        ("frozen_type", "VARCHAR(20)"),
        ("frozen_by", "VARCHAR(255)"),
    ]
    topup_cols = [
        ("purpose", "VARCHAR(30) DEFAULT 'TOPUP'"),
        ("invoice_ids", "TEXT"),
    ]
    try:
        with target.begin() as conn:
            for col, ddl in center_cols:
                try:
                    conn.execute(sa_text(
                        f"ALTER TABLE radiology_centers ADD COLUMN IF NOT EXISTS {col} {ddl}"
                    ))
                except Exception:
                    try:
                        conn.execute(sa_text(f"ALTER TABLE radiology_centers ADD COLUMN {col} {ddl}"))
                    except Exception as e:
                        logger.debug("ensure postpaid center col %s: %s", col, e)
            for col, ddl in topup_cols:
                try:
                    conn.execute(sa_text(
                        f"ALTER TABLE wallet_topups ADD COLUMN IF NOT EXISTS {col} {ddl}"
                    ))
                except Exception:
                    try:
                        conn.execute(sa_text(f"ALTER TABLE wallet_topups ADD COLUMN {col} {ddl}"))
                    except Exception as e:
                        logger.debug("ensure postpaid topup col %s: %s", col, e)
        if bind is None:
            _ensured = True
        logger.info("Ensured postpaid freeze/payment columns")
    except Exception as e:
        logger.warning("ensure_postpaid_columns skipped: %s", e)


def center_is_frozen(center) -> bool:
    if center is None:
        return False
    if getattr(center, "is_frozen", None) is True:
        return True
    return bool(getattr(center, "frozen_at", None))


def unpaid_center_invoices(db: Session, center_id: str, *, as_of: Optional[datetime] = None) -> List[Any]:
    """Past-month centre invoices that are not paid (postpaid due)."""
    try:
        from app.models import InvoiceDB
        from app.billing import current_billing_period
    except ImportError:
        from app.models import InvoiceDB
        from app.billing import current_billing_period
    ensure_postpaid_columns()
    now = as_of or _ist_now()
    current = now.strftime("%Y-%m") if as_of else current_billing_period()
    rows = (
        db.query(InvoiceDB)
        .filter(
            InvoiceDB.party_type == "center",
            InvoiceDB.party_id == center_id,
            InvoiceDB.billing_period < current,
        )
        .order_by(InvoiceDB.billing_period.asc())
        .all()
    )
    return [inv for inv in rows if (inv.status or "").lower() != "paid"]


def invoice_due_amount(db: Session, inv) -> int:
    """Unpaid amount on one invoice: counted lines only (excludes PREPAID_WALLET / deleted)."""
    try:
        from app.models import InvoiceLineItemDB
        from app.billing import counted_lines, sync_open_invoice_deletions
    except ImportError:
        from app.models import InvoiceLineItemDB
        from app.billing import counted_lines, sync_open_invoice_deletions
    if (inv.status or "").lower() != "paid":
        sync_open_invoice_deletions(db, inv)
    lines = db.query(InvoiceLineItemDB).filter(InvoiceLineItemDB.invoice_id == inv.id).all()
    return int(sum(int(li.amount or 0) for li in counted_lines(inv, lines)))


def postpaid_due_summary(db: Session, center_id: str, *, as_of: Optional[datetime] = None) -> Dict[str, Any]:
    """Pending past-month amount for a centre (0 when nothing due)."""
    try:
        from app.models import CenterDB
        from app.billing import period_label
        from app.routers.wallet import billing_mode, active_collection_upi
    except ImportError:
        from app.models import CenterDB
        from app.billing import period_label
        from app.routers.wallet import billing_mode, active_collection_upi

    ensure_postpaid_columns()
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if center is None or billing_mode(center) != "postpaid":
        return {
            "centerId": center_id,
            "billingMode": "prepaid" if center else None,
            "amount": 0,
            "invoiceIds": [],
            "periods": [],
            "periodLabels": [],
            "inPaymentWindow": False,
            "shouldAutoFreeze": False,
            "frozen": False,
            "frozenReason": None,
            "frozenType": None,
            "pendingPaymentRequest": False,
            "message": None,
        }

    invoices = unpaid_center_invoices(db, center_id, as_of=as_of)
    amounts = []
    periods = []
    labels = []
    ids = []
    total = 0
    for inv in invoices:
        amt = invoice_due_amount(db, inv)
        if amt <= 0:
            continue
        ids.append(inv.id)
        periods.append(inv.billing_period)
        labels.append(period_label(inv.billing_period))
        amounts.append(amt)
        total += amt

    pending_req = has_pending_invoice_payment(db, center_id)
    window = in_payment_window(as_of)
    freeze_due = past_auto_freeze_deadline(as_of)
    frozen = center_is_frozen(center)
    msg = None
    if total > 0 and (window or frozen):
        msg = format_due_reminder_message(total, labels, as_of=as_of)

    upi_id, upi_name, collection_id, collection_label = active_collection_upi(db)
    return {
        "centerId": center_id,
        "centerName": center.center_name,
        "billingMode": "postpaid",
        "amount": total,
        "invoiceIds": ids,
        "periods": periods,
        "periodLabels": labels,
        "amounts": amounts,
        "inPaymentWindow": window and total > 0,
        "shouldAutoFreeze": freeze_due and total > 0 and not pending_req,
        "frozen": frozen,
        "frozenReason": getattr(center, "frozen_reason", None),
        "frozenType": getattr(center, "frozen_type", None),
        "frozenAt": getattr(center, "frozen_at", None),
        "frozenBy": getattr(center, "frozen_by", None),
        "pendingPaymentRequest": pending_req,
        "message": msg,
        "upiId": upi_id,
        "upiName": upi_name,
        "collectionAccountId": collection_id,
        "collectionLabel": collection_label,
    }


def has_pending_invoice_payment(db: Session, center_id: str) -> bool:
    try:
        from app.models import WalletTopupDB
    except ImportError:
        from app.models import WalletTopupDB
    ensure_postpaid_columns()
    q = db.query(WalletTopupDB).filter(
        WalletTopupDB.center_id == center_id,
        WalletTopupDB.status == "PENDING",
    )
    # purpose column may be missing on very old rows — treat null as TOPUP
    rows = q.all()
    for r in rows:
        purpose = (getattr(r, "purpose", None) or PURPOSE_TOPUP).upper()
        if purpose == PURPOSE_INVOICE_PAYMENT:
            return True
    return False


def apply_center_freeze(
    db: Session,
    center,
    *,
    reason: str,
    frozen_type: str,
    frozen_by: str,
    actor=None,
    approval_id: Optional[str] = None,
    commit: bool = False,
) -> None:
    ensure_postpaid_columns()
    try:
        from app.entity_lifecycle import mark_frozen, write_audit, snapshot_center_row, now_iso
    except ImportError:
        from app.entity_lifecycle import mark_frozen, write_audit, snapshot_center_row, now_iso
    before = snapshot_center_row(center)
    mark_frozen(center)
    center.is_frozen = True
    center.frozen_reason = (reason or "")[:2000]
    center.frozen_type = frozen_type
    center.frozen_by = (frozen_by or "system")[:255]
    after = {
        **(snapshot_center_row(center) or {}),
        "isFrozen": True,
        "frozenReason": center.frozen_reason,
        "frozenType": center.frozen_type,
        "frozenBy": center.frozen_by,
    }
    write_audit(
        db,
        actor=actor,
        entity_type="center",
        entity_id=center.id,
        action="FREEZE",
        before=before,
        after=after,
        approval_id=approval_id,
        note=reason,
    )
    if commit:
        db.commit()


def apply_center_unfreeze(
    db: Session,
    center,
    *,
    note: Optional[str] = None,
    actor=None,
    approval_id: Optional[str] = None,
    commit: bool = False,
    exempt_rest_of_month: bool = True,
) -> None:
    ensure_postpaid_columns()
    try:
        from app.entity_lifecycle import clear_frozen, write_audit, snapshot_center_row
        from app.billing import current_billing_period
    except ImportError:
        from app.entity_lifecycle import clear_frozen, write_audit, snapshot_center_row
        from app.billing import current_billing_period
    before = {
        **(snapshot_center_row(center) or {}),
        "isFrozen": center_is_frozen(center),
        "frozenReason": getattr(center, "frozen_reason", None),
        "frozenType": getattr(center, "frozen_type", None),
        "frozenBy": getattr(center, "frozen_by", None),
    }
    clear_frozen(center)
    center.is_frozen = False
    center.frozen_reason = None
    center.frozen_type = None
    center.frozen_by = None
    # SA activate without payment: stay active until next month's day-6 check
    # (any activate path, not only AUTO_UNPAID).
    if exempt_rest_of_month:
        meta = dict(center.metadata_ or {})
        meta["postpaidFreezeExemptPeriod"] = current_billing_period()
        center.metadata_ = meta
        try:
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(center, "metadata_")
        except Exception:
            pass
    after = snapshot_center_row(center) or {}
    after.update({"isFrozen": False, "frozenReason": None, "frozenType": None, "frozenBy": None})
    write_audit(
        db,
        actor=actor,
        entity_type="center",
        entity_id=center.id,
        action="ACTIVATE",
        before=before,
        after=after,
        approval_id=approval_id,
        note=note,
    )
    if commit:
        db.commit()


def format_due_reminder_message(
    amount: int,
    period_labels: Optional[List[str]] = None,
    *,
    as_of: Optional[datetime] = None,
) -> str:
    """Banner + notification copy for the days 1–5 payment window."""
    month_txt = ", ".join(period_labels or []) if period_labels else "prior months"
    return (
        f"\u20b9{int(amount)} due for {month_txt}. "
        f"Pay by 5 {month_txt} to avoid account freeze — "
        f"uploads and reports will be blocked from the 6th."
    )


def notify_center(
    db: Session,
    center_id: str,
    *,
    kind: str,
    title: str,
    body: str,
    actor=None,
    as_of: Optional[datetime] = None,
) -> None:
    try:
        from app.notifications import create_for_users, center_user_ids
        from app.models import UserNotificationDB
    except ImportError:
        from app.notifications import create_for_users, center_user_ids
        from app.models import UserNotificationDB
    try:
        recipients = center_user_ids(db, center_id)
        if not recipients:
            return
        # Synthetic case id: one notification per centre/kind/day (read or unread).
        day = (as_of or _ist_now()).strftime("%Y-%m-%d")
        case_id = f"{kind}:{center_id}:{day}"
        already = {
            r[0]
            for r in db.query(UserNotificationDB.user_id)
            .filter(
                UserNotificationDB.kind == kind,
                UserNotificationDB.case_id == case_id,
                UserNotificationDB.user_id.in_(recipients),
            )
            .all()
        }
        recipients = [uid for uid in recipients if uid not in already]
        if not recipients:
            return
        create_for_users(
            db,
            recipients,
            kind=kind,
            title=title,
            body=body,
            case_id=case_id,
            link="/dashboard/center-invoices",
            actor=actor,
        )
    except Exception:
        logger.exception("postpaid notify failed centre=%s kind=%s", center_id, kind)


def run_due_notifications(db: Session, *, as_of: Optional[datetime] = None) -> Dict[str, int]:
    """Once-daily due reminder on days 1–5 IST for postpaid centres with unpaid past invoices."""
    try:
        from app.models import CenterDB
        from app.routers.wallet import billing_mode
        from app.soft_delete import active_filter
    except ImportError:
        from app.models import CenterDB
        from app.routers.wallet import billing_mode
        from app.soft_delete import active_filter

    day = payment_window_day(as_of)
    sent_due = 0
    sent_rem = 0
    if day < 1 or day > 5:
        return {"due": 0, "reminder": 0}
    centers = active_filter(db.query(CenterDB), CenterDB).all()
    for c in centers:
        if billing_mode(c) != "postpaid":
            continue
        summary = postpaid_due_summary(db, c.id, as_of=as_of)
        if summary["amount"] <= 0:
            continue
        msg = summary.get("message") or format_due_reminder_message(
            summary["amount"], summary.get("periodLabels") or [], as_of=as_of,
        )
        if day == 1:
            notify_center(
                db, c.id,
                kind=KIND_INVOICE_DUE,
                title="Monthly invoice due",
                body=msg,
                as_of=as_of,
            )
            sent_due += 1
        else:
            notify_center(
                db, c.id,
                kind=KIND_INVOICE_DUE_REMINDER,
                title="Payment reminder",
                body=msg,
                as_of=as_of,
            )
            sent_rem += 1
    return {"due": sent_due, "reminder": sent_rem}


def run_auto_freeze(db: Session, *, as_of: Optional[datetime] = None) -> Dict[str, int]:
    """Freeze postpaid centres with unpaid past-month invoices from day 6 IST."""
    if not past_auto_freeze_deadline(as_of):
        return {"frozen": 0, "skipped_pending": 0}
    try:
        from app.models import CenterDB
        from app.routers.wallet import billing_mode
        from app.soft_delete import active_filter
    except ImportError:
        from app.models import CenterDB
        from app.routers.wallet import billing_mode
        from app.soft_delete import active_filter

    try:
        from app.billing import current_billing_period
    except ImportError:
        from app.billing import current_billing_period
    period_now = (as_of.strftime("%Y-%m") if as_of else current_billing_period())
    frozen_n = 0
    skipped = 0
    centers = active_filter(db.query(CenterDB), CenterDB).all()
    for c in centers:
        if billing_mode(c) != "postpaid":
            continue
        if center_is_frozen(c):
            continue
        exempt = ((c.metadata_ or {}).get("postpaidFreezeExemptPeriod") or "")
        if exempt == period_now:
            skipped += 1
            continue
        summary = postpaid_due_summary(db, c.id, as_of=as_of)
        if summary["amount"] <= 0:
            continue
        if has_pending_invoice_payment(db, c.id):
            skipped += 1
            continue
        reason = (
            f"Auto-frozen: unpaid invoice(s) of \u20b9{summary['amount']} "
            f"for {', '.join(summary['periodLabels']) or 'prior months'} not paid by the 5th"
        )
        # Clear prior-month exemption when freezing anew
        meta = dict(c.metadata_ or {})
        meta.pop("postpaidFreezeExemptPeriod", None)
        c.metadata_ = meta
        try:
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(c, "metadata_")
        except Exception:
            pass
        apply_center_freeze(
            db, c,
            reason=reason,
            frozen_type=FROZEN_AUTO_UNPAID,
            frozen_by="system",
            actor=None,
            commit=False,
        )
        notify_center(
            db, c.id,
            kind=KIND_CENTRE_FROZEN,
            title="Centre frozen — payment overdue",
            body=reason,
        )
        frozen_n += 1
    if frozen_n or skipped:
        db.commit()
    return {"frozen": frozen_n, "skipped_pending": skipped}


def enforce_postpaid_rules(db: Session, *, as_of: Optional[datetime] = None) -> Dict[str, Any]:
    """Called from login/upload and the daily job."""
    ensure_postpaid_columns()
    notes = run_due_notifications(db, as_of=as_of)
    freeze = run_auto_freeze(db, as_of=as_of)
    return {**notes, **freeze}


def raise_centre_frozen(center, *, action: str = "upload") -> None:
    reason = getattr(center, "frozen_reason", None) or "This centre account is frozen."
    raise HTTPException(
        status_code=403,
        detail={
            "code": CENTRE_FROZEN_CODE,
            "reason": reason,
            "frozenType": getattr(center, "frozen_type", None),
            "action": action,
            "message": reason,
        },
    )


def assert_center_not_frozen_for_upload(db: Session, center_id: Optional[str]) -> None:
    if not center_id:
        return
    ensure_postpaid_columns()
    enforce_postpaid_rules(db)
    try:
        from app.models import CenterDB
    except ImportError:
        from app.models import CenterDB
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if center is not None and center_is_frozen(center):
        raise_centre_frozen(center, action="upload")


def assert_center_user_may_view_reports(db: Session, user, center_id: Optional[str]) -> None:
    """Centre-side users cannot view/print reports while their centre is frozen. Doctors OK."""
    if not center_id or user is None:
        return
    if getattr(user, "role", None) not in ("CENTER",):
        return
    ensure_postpaid_columns()
    try:
        from app.models import CenterDB
    except ImportError:
        from app.models import CenterDB
    center = db.query(CenterDB).filter(CenterDB.id == center_id).first()
    if center is not None and center_is_frozen(center):
        raise_centre_frozen(center, action="view_report")


def mark_invoices_paid(db: Session, invoice_ids: List[str], actor=None) -> int:
    try:
        from app.billing import set_invoice_status
    except ImportError:
        from app.billing import set_invoice_status
    n = 0
    for iid in invoice_ids or []:
        try:
            set_invoice_status(db, iid, "paid")
            n += 1
        except KeyError:
            logger.warning("invoice payment: invoice %s not found", iid)
        except Exception:
            logger.exception("invoice payment: failed to mark %s paid", iid)
    return n


def maybe_unfreeze_after_payment(db: Session, center, actor=None) -> bool:
    """Auto-unfreeze only AUTO_UNPAID freezes after invoice payment is approved."""
    if not center_is_frozen(center):
        return False
    if (getattr(center, "frozen_type", None) or "") != FROZEN_AUTO_UNPAID:
        return False
    apply_center_unfreeze(
        db, center,
        note="Auto-unfrozen after invoice payment approved",
        actor=actor,
        exempt_rest_of_month=False,  # dues cleared; no need for month exemption
    )
    # Clear any leftover exemption
    meta = dict(center.metadata_ or {})
    meta.pop("postpaidFreezeExemptPeriod", None)
    center.metadata_ = meta
    notify_center(
        db, center.id,
        kind=KIND_CENTRE_UNFROZEN,
        title="Centre activated",
        body="Your centre is active again after payment was approved.",
        actor=actor,
    )
    return True


def parse_invoice_ids(raw) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            import json
            try:
                data = json.loads(s)
                if isinstance(data, list):
                    return [str(x) for x in data if x]
            except Exception:
                pass
        return [p.strip() for p in s.split(",") if p.strip()]
    return []


def dump_invoice_ids(ids: List[str]) -> str:
    import json
    return json.dumps(list(ids or []))


def start_daily_scheduler() -> None:
    """Lightweight background loop: enforce rules about once an hour."""
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def _loop():
        while True:
            try:
                from app.database import SessionLocal
                db = SessionLocal()
                try:
                    ensure_postpaid_columns()
                    result = enforce_postpaid_rules(db)
                    logger.info("postpaid daily check: %s", result)
                finally:
                    db.close()
            except Exception:
                logger.exception("postpaid daily check failed")
            time.sleep(3600)

    t = threading.Thread(target=_loop, name="postpaid-daily", daemon=True)
    t.start()
    logger.info("Started postpaid daily freeze/due scheduler")
