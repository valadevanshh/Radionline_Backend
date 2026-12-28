import hashlib
import logging
import math
import time
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Optional, List, Tuple
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, status, Query
from app.names import clean_dr, strip_dr
from sqlalchemy import update, and_, or_, func, exists, not_, case, text
from sqlalchemy.orm import Session
from app.soft_delete import active_filter, is_deleted

logger = logging.getLogger(__name__)
try:
    from app.database import get_db
    from app.models import (
        ReportDB, CaseDB, StudyDB, StudyImageDB, StudyNotificationDB, DoctorDB, UserDB, CenterDB,
        CaseAssignedDoctorDB,
    )
    from app.schemas import ReportCreate, ReportResponse, RejectReportRequest
    from app.websocket import manager
    from app.security import get_current_user, require_roles
    from app import pricing
    from app import billing as billing_svc
    from app import access as access_svc
    from app import case_ops
    from app import notifications as notif_svc
except ImportError:
    from app.database import get_db
    from app.models import (
        ReportDB, CaseDB, StudyDB, StudyImageDB, StudyNotificationDB, DoctorDB, UserDB, CenterDB,
        CaseAssignedDoctorDB,
    )
    from app.schemas import ReportCreate, ReportResponse, RejectReportRequest
    from app.websocket import manager
    from app.security import get_current_user, require_roles
    from app import pricing
    from app import billing as billing_svc
    from app import access as access_svc
    from app import case_ops
    from app import notifications as notif_svc
try:
    from app import storage as file_storage
except ImportError:
    from app import storage as file_storage

from app.manager_access import require_manager_perm

router = APIRouter(
    prefix="/reports",
    tags=["Reports"],
    dependencies=[Depends(get_current_user)],
)

class ClaimReportRequest(BaseModel):
    doctorId: str
    doctorName: str


def resolve_study_modality(raw) -> str:
    """Accept modality from request; validate against allowed set.
    Last-resort default X-Ray only for legacy callers that omit modality.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        # Legacy callers: default documented fallback
        return pricing.DEFAULT_STUDY_MODALITY
    value = str(raw).strip()
    # Normalize common aliases
    aliases = {
        "xray": "X-Ray",
        "x-ray": "X-Ray",
        "x ray": "X-Ray",
        "ct": "CT",
        "ct scan": "CT",
        "mri": "MRI",
        "sonography": "Sonography",
        "ultrasound": "Sonography",
        "usg": "Sonography",
        "blood report": "Blood Report",
        "blood": "Blood Report",
    }
    key = value.lower()
    if key in aliases:
        value = aliases[key]
    if value not in pricing.ALLOWED_STUDY_MODALITIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid modality '{raw}'. Allowed: {', '.join(pricing.ALLOWED_STUDY_MODALITIES)}",
        )
    return value


def db_to_schema(r: ReportDB) -> dict:
    meta = r.metadata_ or {}
    return {
        "id": r.id,
        "patientNumber": r.patient_number,
        "fullName": r.full_name,
        "age": r.age,
        "ageUnit": meta.get("ageUnit", "Years"),
        "ageYears": meta.get("ageYears"),
        "ageMonths": meta.get("ageMonths"),
        "ageDays": meta.get("ageDays"),
        "reportDate": meta.get("reportDate"),
        "gender": r.gender,
        "phone": r.phone,
        "radiologyCenterId": r.radiology_center_id,
        "radiologyCenterName": r.radiology_center_name,
        "bodyParts": meta.get("bodyParts", []),
        "modality": meta.get("modality", pricing.DEFAULT_STUDY_MODALITY),
        "referringPhysicianId": r.referring_physician_id,
        "referringPhysicianName": clean_dr(r.referring_physician_name),
        "referralPersonId": meta.get("referralPersonId"),
        "referralAmount": meta.get("referralAmountOverride"),
        "assignedDoctorId": r.assigned_doctor_id,
        "assignedDoctorName": clean_dr(r.assigned_doctor_name),
        "assignedDoctorDegree": meta.get("assignedDoctorDegree", "M.D. (Radiodiagnosis)"),
        "assignedDoctorRegNo": meta.get("assignedDoctorRegNo") or None,  # no made-up default
        "assignedDoctorIds": meta.get("assignedDoctorIds", ["ALL"]),
        "claimedByDoctorId": meta.get("claimedByDoctorId"),
        "claimedByDoctorName": clean_dr(meta.get("claimedByDoctorName")),
        "claimStatus": meta.get("claimStatus", "UNCLAIMED"),
        "status": r.status,
        "isUrgent": bool(r.is_urgent) if r.is_urgent is not None else meta.get("isUrgent", False),
        "isPortable": meta.get("isPortable", False),
        "centerPatientId": meta.get("centerPatientId"),
        "studyDate": r.study_date,
        "clinicalNotes": meta.get("clinicalNotes"),
        "findings": meta.get("findings"),
        "impression": meta.get("impression"),
        "reportsByBodyPart": meta.get("reportsByBodyPart"),
        "impressionsByBodyPart": meta.get("impressionsByBodyPart"),
        "dicomFileUrl": file_storage.public_url(meta.get("dicomFileUrl")),
        "dicomMetadata": meta.get("dicomMetadata"),
        "docContent": meta.get("docContent"),
        "dicomSnapshots": file_storage.public_url_list(meta.get("dicomSnapshots")),
        "uploadedImages": file_storage.public_url_list(meta.get("uploadedImages")),
        "clinicalHistoryImages": file_storage.public_url_list(meta.get("clinicalHistoryImages")),
        "hasHeaderUrl": meta.get("hasHeaderUrl", True),
        "hasNoHeaderUrl": meta.get("hasNoHeaderUrl", True),
        "createdAt": r.created_at,
        "signatureApplied": meta.get("signatureApplied", False),
    }

def case_to_schema(case: CaseDB) -> dict:
    meta = case.metadata_ or {}
    is_urg = bool(case.is_urgent) if case.is_urgent is not None else meta.get("isUrgent", False)
    return {
        "id": case.id,
        "patientNumber": case.patient_number,
        "fullName": case.full_name,
        "age": case.age,
        "ageUnit": meta.get("ageUnit", "Years"),
        "ageYears": meta.get("ageYears"),
        "ageMonths": meta.get("ageMonths"),
        "ageDays": meta.get("ageDays"),
        "reportDate": meta.get("reportDate"),
        "gender": case.gender,
        "phone": case.phone,
        "radiologyCenterId": case.radiology_center_id,
        "radiologyCenterName": case.radiology_center_name,
        "bodyParts": meta.get("bodyParts", []),
        "modality": meta.get("modality", pricing.DEFAULT_STUDY_MODALITY),
        "referringPhysicianId": case.referring_physician_id,
        "referringPhysicianName": clean_dr(case.referring_physician_name),
        "referralPersonId": meta.get("referralPersonId"),
        "referralAmount": meta.get("referralAmountOverride"),
        "assignedDoctorId": meta.get("assignedDoctorId"),
        "assignedDoctorName": clean_dr(meta.get("assignedDoctorName")),
        "assignedDoctorDegree": meta.get("assignedDoctorDegree", "M.D. (Radiodiagnosis)"),
        "assignedDoctorRegNo": meta.get("assignedDoctorRegNo") or None,
        "assignedDoctorIds": meta.get("assignedDoctorIds", ["ALL"]),
        "claimedByDoctorId": meta.get("claimedByDoctorId"),
        "claimedByDoctorName": clean_dr(meta.get("claimedByDoctorName")),
        "claimStatus": meta.get("claimStatus", "UNCLAIMED"),
        "status": case.status,
        "isUrgent": is_urg,
        "isPortable": meta.get("isPortable", False),
        "centerPatientId": meta.get("centerPatientId"),
        "studyDate": case.study_date,
        "clinicalNotes": meta.get("clinicalNotes"),
        "findings": meta.get("findings"),
        "impression": meta.get("impression"),
        "reportsByBodyPart": meta.get("reportsByBodyPart"),
        "impressionsByBodyPart": meta.get("impressionsByBodyPart"),
        "dicomFileUrl": file_storage.public_url(meta.get("dicomFileUrl")),
        "dicomMetadata": meta.get("dicomMetadata"),
        "docContent": meta.get("docContent"),
        "dicomSnapshots": file_storage.public_url_list(meta.get("dicomSnapshots")),
        "uploadedImages": file_storage.public_url_list(meta.get("uploadedImages")),
        "clinicalHistoryImages": file_storage.public_url_list(meta.get("clinicalHistoryImages")),
        "hasHeaderUrl": meta.get("hasHeaderUrl", True),
        "hasNoHeaderUrl": meta.get("hasNoHeaderUrl", True),
        "createdAt": case.created_at,
        "signatureApplied": meta.get("signatureApplied", False),
    }

def study_to_schema(study: StudyDB, case: Optional[CaseDB] = None) -> dict:
    meta = (study.metadata_ or {}) if study else {}
    is_urg = False
    if study and study.is_urgent is not None:
        is_urg = bool(study.is_urgent)
    elif case and case.is_urgent is not None:
        is_urg = bool(case.is_urgent)
    else:
        is_urg = meta.get("isUrgent", False)

    return {
        "id": study.id if study else "rep-unknown",
        "patientNumber": case.patient_number if case else "PAT-0000",
        "fullName": case.full_name if case else "Unnamed Patient",
        "age": case.age if case else 30,
        "ageUnit": meta.get("ageUnit", "Years"),
        "ageYears": meta.get("ageYears"),
        "ageMonths": meta.get("ageMonths"),
        "ageDays": meta.get("ageDays"),
        "reportDate": meta.get("reportDate"),
        "gender": case.gender if case else "Male",
        "phone": case.phone if case else "0000000000",
        "radiologyCenterId": case.radiology_center_id if case else "center-1",
        "radiologyCenterName": case.radiology_center_name if case else "CENTER",
        "bodyParts": [study.body_part] if study else [],
        "modality": (study.modality if study else None) or meta.get("modality", pricing.DEFAULT_STUDY_MODALITY),
        "referringPhysicianId": case.referring_physician_id if case else "ref-1",
        "referringPhysicianName": clean_dr(case.referring_physician_name) if case else "DR. REFERRING",
        "assignedDoctorId": study.claimed_by if study else None,
        "assignedDoctorName": clean_dr(study.claimed_by_name) if study else None,
        "assignedDoctorDegree": meta.get("assignedDoctorDegree", "M.D. (Radiodiagnosis)"),
        "assignedDoctorRegNo": meta.get("assignedDoctorRegNo") or None,  # no made-up default
        "assignedDoctorIds": meta.get("assignedDoctorIds", ["ALL"]),
        "claimedByDoctorId": study.claimed_by if study else None,
        "claimedByDoctorName": clean_dr(study.claimed_by_name) if study else None,
        "claimStatus": "CLAIMED" if (study and study.status == "CLAIMED") else "UNCLAIMED",
        "status": study.status if study else "In Review",
        "isUrgent": is_urg,
        "isPortable": meta.get("isPortable", False),
        "centerPatientId": meta.get("centerPatientId") or ((case.metadata_ or {}).get("centerPatientId") if case else None),
        "studyDate": case.study_date if case else "14/09/2026",
        "clinicalNotes": study.clinical_notes if study else None,
        "findings": study.findings if study else None,
        "impression": study.impression if study else None,
        "reportsByBodyPart": meta.get("reportsByBodyPart"),
        "impressionsByBodyPart": meta.get("impressionsByBodyPart"),
        "dicomFileUrl": file_storage.public_url(meta.get("dicomFileUrl")),
        "dicomMetadata": meta.get("dicomMetadata"),
        "docContent": study.doc_content if study else None,
        "dicomSnapshots": file_storage.public_url_list(meta.get("dicomSnapshots")),
        "uploadedImages": file_storage.public_url_list(meta.get("uploadedImages")),
        "clinicalHistoryImages": file_storage.public_url_list(meta.get("clinicalHistoryImages")),
        "hasHeaderUrl": meta.get("hasHeaderUrl", True),
        "hasNoHeaderUrl": meta.get("hasNoHeaderUrl", True),
        "createdAt": case.created_at if case else "2026-09-14T00:00:00Z",
        "signatureApplied": meta.get("signatureApplied", False),
    }

def _doctor_claim_identity_keys(db: Session, user: UserDB) -> set:
    """Map JWT doctor user to claim identity forms used historically.

    StudyDB.claimed_by stores doctor id (preferred); some legacy rows stored
    email/username. Identity never comes from request params.
    """
    meta = user.metadata_ or {}
    doctor_id = meta.get("doctorId")
    if not doctor_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Doctor account missing doctorId",
        )
    keys = {str(doctor_id)}
    if user.email:
        keys.add(user.email)
    doc = db.query(DoctorDB).filter(DoctorDB.id == doctor_id).first()
    if doc:
        if doc.email:
            keys.add(doc.email)
        if doc.username:
            keys.add(doc.username)
    return keys


def _doctor_case_visibility_conditions(db: Session, current_user: UserDB) -> list:
    """Doctor visibility filter using ONLY indexed columns:
    cases.claimed_doctor_id, studies.claimed_by, case_assigned_doctors.
    No JSON extraction at query time!

    Strict precedence order:
    (a) studies.claimed_by: if any study is claimed, study owner(s) decide.
    (b/c) Else claimed_doctor_id: if claimed by me, visible; if claimed by other, hidden.
    (d) Else unclaimed: visible if allowed by assignment (ALL or assigned to me).
    """
    identity_keys = list(_doctor_claim_identity_keys(db, current_user))

    # Precedence (a): Studies claim check
    study_claimed_by_me = exists().where(
        and_(
            StudyDB.case_id == CaseDB.id,
            StudyDB.claimed_by.in_(identity_keys),
        )
    )
    study_claimed_by_other = exists().where(
        and_(
            StudyDB.case_id == CaseDB.id,
            StudyDB.claimed_by.isnot(None),
            StudyDB.claimed_by != "",
            ~StudyDB.claimed_by.in_(identity_keys),
        )
    )

    # When no study is claimed by another doctor:
    # 1. Claimed by me via CaseDB.claimed_doctor_id
    claimed_by_me = CaseDB.claimed_doctor_id.in_(identity_keys)

    # 2. Or completely unclaimed and open to me
    is_unclaimed = CaseDB.claimed_doctor_id.is_(None)
    has_any_assigned = exists().where(CaseAssignedDoctorDB.case_id == CaseDB.id)
    has_all = exists().where(
        and_(
            CaseAssignedDoctorDB.case_id == CaseDB.id,
            CaseAssignedDoctorDB.doctor_id == "ALL",
        )
    )
    is_assigned_to_me = exists().where(
        and_(
            CaseAssignedDoctorDB.case_id == CaseDB.id,
            CaseAssignedDoctorDB.doctor_id.in_(identity_keys),
        )
    )
    allowed_by_assignment = or_(~has_any_assigned, has_all, is_assigned_to_me)

    open_to_me = and_(is_unclaimed, allowed_by_assignment)

    case_ok_when_no_other_study = or_(claimed_by_me, open_to_me)

    # If study_claimed_by_other is true, only visible if study_claimed_by_me is true.
    # Otherwise visible if case_ok_when_no_other_study is true.
    visible_cond = or_(study_claimed_by_me, and_(~study_claimed_by_other, case_ok_when_no_other_study))

    return [visible_cond]


def _parse_work_date(raw: Optional[str]):
    """Parse case.study_date (DD/MM/YYYY or DD-MM-YYYY) or ISO date/datetime."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if "T" in s:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            piece = s[:10] if len(s) >= 10 else s
            return datetime.strptime(piece, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_my_work_status_filter(raw: Optional[str]) -> Optional[str]:
    """Map filter to completed | in_progress using existing status values only."""
    if raw is None or str(raw).strip() == "":
        return None
    v = str(raw).strip()
    low = v.lower().replace("_", " ").replace("-", " ")
    if v == "Completed" or low == "completed":
        return "completed"
    # Existing in-progress values: CLAIMED (StudyDB) and In Review (Case/Report)
    if v in ("CLAIMED", "In Review") or low in ("claimed", "in review", "in progress"):
        return "in_progress"
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid status filter. Use CLAIMED, In Review, or Completed.",
    )


def _case_work_item(db: Session, case: CaseDB, studies: list) -> dict:
    """Build My Work list item (case-level; workspace opens by case/report id).

    Built from CaseDB + StudyDB only. Avoids ReportDB ORM here because the live
    Postgres xray_reports table is missing columns present on the model (e.g.
    is_urgent), which would 500 the list ? same drift already affects GET /reports.
    """
    _ = db  # reserved if future safe legacy merge is added
    primary = studies[0] if studies else None
    if primary:
        item = study_to_schema(primary, case)
        item["bodyParts"] = [s.body_part for s in studies if s.body_part]
        item["claimedByDoctorId"] = primary.claimed_by
        item["claimedByDoctorName"] = primary.claimed_by_name
        item["assignedDoctorId"] = primary.claimed_by
        item["assignedDoctorName"] = primary.claimed_by_name
        item["claimStatus"] = "CLAIMED"
    else:
        item = {
            "id": case.id,
            "patientNumber": case.patient_number,
            "fullName": case.full_name,
            "age": case.age,
            "ageUnit": "Years",
            "gender": case.gender,
            "phone": case.phone,
            "radiologyCenterId": case.radiology_center_id,
            "radiologyCenterName": case.radiology_center_name,
            "bodyParts": [],
            "modality": pricing.DEFAULT_STUDY_MODALITY,
            "referringPhysicianId": case.referring_physician_id,
            "referringPhysicianName": clean_dr(case.referring_physician_name),
            "assignedDoctorId": None,
            "assignedDoctorName": None,
            "claimedByDoctorId": None,
            "claimedByDoctorName": None,
            "claimStatus": "CLAIMED",
            "status": case.status,
            "isUrgent": bool(case.is_urgent) if case.is_urgent is not None else False,
            "studyDate": case.study_date,
            "createdAt": case.created_at,
        }
    # Prefer case status: StudyDB often remains CLAIMED after sign-off
    if case.status:
        item["status"] = case.status
    # Workspace / list identity is the case id (not per-study id)
    item["id"] = case.id
    item["studyCount"] = len(studies)
    item["workDate"] = case.study_date
    try:
        from app.routers.study_reports import enrich_case_item
    except ImportError:
        from app.routers.study_reports import enrich_case_item
    item = enrich_case_item(item, case, studies)
    # Surface partial progress for My Work UI
    signed = item.get("signedStudyCount", 0)
    total = item.get("studyCount", len(studies))
    if item.get("isPartial"):
        item["progressLabel"] = f"{signed} of {total} reported"
    return item


@router.get("/my-work")
def get_my_work(
    status_filter: Optional[str] = Query(None, alias="status"),
    date_from: Optional[str] = Query(None, alias="from"),
    date_to: Optional[str] = Query(None, alias="to"),
    center_id: Optional[str] = Query(None, alias="center"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    # Intentionally unused: doctor scope comes ONLY from JWT
    doctor_id: Optional[str] = Query(None, alias="doctorId"),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(require_roles("DOCTOR")),
):
    """Paginated cases this doctor claimed (in progress) or completed.

    Date filter uses CaseDB.study_date (no claim/completion timestamp exists).
    Query param doctorId is ignored and cannot widen scope.
    """
    _ = doctor_id  # discarded — never used for scoping
    identity_keys = _doctor_claim_identity_keys(db, current_user)
    status_mode = _normalize_my_work_status_filter(status_filter)
    from_d = _parse_work_date(date_from) if date_from else None
    to_d = _parse_work_date(date_to) if date_to else None
    if date_from and from_d is None:
        raise HTTPException(status_code=400, detail="Invalid 'from' date; use YYYY-MM-DD")
    if date_to and to_d is None:
        raise HTTPException(status_code=400, detail="Invalid 'to' date; use YYYY-MM-DD")

    studies = (
        db.query(StudyDB)
        .filter(StudyDB.claimed_by.in_(list(identity_keys)))
        .all()
    )
    by_case = {}
    for s in studies:
        by_case.setdefault(s.case_id, []).append(s)

    empty = {
        "items": [],
        "total": 0,
        "page": page,
        "page_size": page_size,
        "dateField": "cases.study_date",
        "centers": [],
    }
    if not by_case:
        return empty

    cases = db.query(CaseDB).filter(CaseDB.id.in_(list(by_case.keys()))).all()
    case_map = {c.id: c for c in cases}
    try:
        from app.soft_delete import is_deleted
    except ImportError:
        from app.soft_delete import is_deleted

    items_meta = []
    for case_id, study_list in by_case.items():
        case = case_map.get(case_id)
        if not case or is_deleted(case):
            continue
        if center_id and case.radiology_center_id != center_id:
            continue
        is_completed = (case.status or "") == "Completed"
        if status_mode == "completed" and not is_completed:
            continue
        if status_mode == "in_progress" and is_completed:
            continue
        work_d = _parse_work_date(case.study_date)
        if work_d is None:
            work_d = _parse_work_date(case.created_at)
        if from_d and work_d and work_d < from_d:
            continue
        if to_d and work_d and work_d > to_d:
            continue
        if (from_d or to_d) and work_d is None:
            continue
        items_meta.append((case, study_list, work_d, case.created_at or ""))

    def _meta_sort_key(t):
        case, st_list, _wd, ca = t
        try:
            from app.routers.study_reports import is_partial_case
        except ImportError:
            from app.routers.study_reports import is_partial_case
        urgent = 0 if bool(case.is_urgent) else 1
        partial = 0 if is_partial_case(st_list) else 1
        # created_at desc within group via inverse string works poorly; bucket below
        return (urgent, partial)

    buckets = {}
    for t in items_meta:
        key = _meta_sort_key(t)
        buckets.setdefault(key, []).append(t)
    items_meta = []
    for key in sorted(buckets.keys()):
        group = buckets[key]
        group.sort(key=lambda t: t[3] or "", reverse=True)
        items_meta.extend(group)

    total = len(items_meta)
    start = (page - 1) * page_size
    page_rows = items_meta[start : start + page_size]
    items = [_case_work_item(db, case, st_list) for case, st_list, _wd, _ca in page_rows]
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    items = [redact_referral_amount(item, current_user.role) for item in items]

    centers_in_work = sorted(
        {
            (c.radiology_center_id, c.radiology_center_name)
            for c, _s, _wd, _ca in items_meta
            if c.radiology_center_id
        },
        key=lambda x: (x[1] or x[0]),
    )

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "dateField": "cases.study_date",
        "centers": [{"id": cid, "name": cname} for cid, cname in centers_in_work],
    }


IST_OFFSET_MINUTES = 330


def _iso_study_date_expr():
    """cases.study_date as YYYY-MM-DD text (stored as DD-MM-YYYY, DD/MM/YYYY or ISO), portable SQL."""
    sd = func.trim(CaseDB.study_date)
    dmy = (
        func.substr(sd, 7, 4).op("||")("-").op("||")(func.substr(sd, 4, 2)).op("||")("-").op("||")(func.substr(sd, 1, 2))
    )
    return case((func.substr(sd, 5, 1) == "-", func.substr(sd, 1, 10)), else_=dmy)


def _parse_iso_day(value: Optional[str]):
    """YYYY-MM-DD or DD-MM-YYYY / DD/MM/YYYY -> date (None when empty or invalid)."""
    from datetime import date as _date
    s = str(value or "").strip()
    if not s:
        return None
    try:
        dmy = case_ops.normalize_study_date(s)  # DD-MM-YYYY, validated
        return _date(int(dmy[6:10]), int(dmy[3:5]), int(dmy[0:2]))
    except Exception:
        return None


def _ist_today():
    from datetime import timezone, timedelta
    return datetime.now(timezone(timedelta(minutes=IST_OFFSET_MINUTES))).date()


def _dashboard_buckets(day_from, day_to, bucket: str):
    """[(key, label, start, end)] covering day_from..day_to; week buckets start on Monday."""
    from datetime import timedelta
    out = []
    if bucket == "day":
        d = day_from
        while d <= day_to:
            out.append((d.isoformat(), d.strftime("%d-%m"), d, d))
            d += timedelta(days=1)
    elif bucket == "week":
        d = day_from - timedelta(days=day_from.weekday())
        while d <= day_to:
            s, e = max(d, day_from), min(d + timedelta(days=6), day_to)
            out.append((s.isoformat(), s.strftime("%d-%m"), s, e))
            d += timedelta(days=7)
    else:
        y, m = day_from.year, day_from.month
        while (y, m) <= (day_to.year, day_to.month):
            first = day_from.replace(year=y, month=m, day=1)
            nxt = first.replace(year=y + (m == 12), month=1 if m == 12 else m + 1)
            s, e = max(first, day_from), min(nxt - timedelta(days=1), day_to)
            out.append((f"{y:04d}-{m:02d}", first.strftime("%b %Y"), s, e))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


@router.get("/dashboard")
def get_reports_dashboard(
    from_date: Optional[str] = Query(None, description="YYYY-MM-DD (IST study date), default today-6"),
    to_date: Optional[str] = Query(None, description="YYYY-MM-DD (IST study date), default today"),
    bucket: Optional[str] = Query("auto", description="auto | day | week | month"),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """Dashboard aggregates for one IST date range (by cases.study_date), scoped like /reports.
    One SQL aggregate per widget; no rows are loaded into Python except the per-day counts."""
    from datetime import timedelta
    require_manager_perm(current_user, "reports", "read")
    today = _ist_today()
    day_to = _parse_iso_day(to_date) or today
    day_from = _parse_iso_day(from_date) or (day_to - timedelta(days=6))
    if day_from > day_to:
        day_from, day_to = day_to, day_from
    if (day_to - day_from).days > 3660:
        raise HTTPException(status_code=400, detail="Date range is limited to 10 years")
    span = (day_to - day_from).days + 1
    b = (bucket or "auto").lower()
    if b not in ("day", "week", "month"):
        b = "day" if span <= 31 else "week" if span <= 186 else "month"

    doc_query = active_filter(db.query(DoctorDB), DoctorDB)
    doctor_count = doc_query.with_entities(func.count(DoctorDB.id)).scalar() or 0
    iso = _iso_study_date_expr()
    empty = {
        "range": {"from": day_from.isoformat(), "to": day_to.isoformat(), "days": span, "bucket": b, "today": today.isoformat()},
        "totals": {"total": 0, "completed": 0, "pending": 0, "in_review": 0, "unclaimed": 0,
                   "urgent_open": 0, "urgent": 0, "portable": 0, "today": 0},
        "series": [{"key": k, "label": lab, "from": s.isoformat(), "to": e.isoformat(), "n": 0}
                   for k, lab, s, e in _dashboard_buckets(day_from, day_to, b)],
        "centres": [], "centreCount": 0, "bodyParts": [], "doctorCount": doctor_count, "revenue": None,
    }
    base = _build_reports_query(db=db, current_user=current_user)
    if base is None:
        return empty
    in_range = base.filter(iso >= day_from.isoformat(), iso <= day_to.isoformat())

    row = in_range.with_entities(
        func.count(CaseDB.id).label("total"),
        func.count(CaseDB.id).filter(CaseDB.status == "Completed").label("completed"),
        func.count(CaseDB.id).filter(CaseDB.status != "Completed").label("pending"),
        func.count(CaseDB.id).filter(CaseDB.status == "In Review").label("in_review"),
        func.count(CaseDB.id).filter(and_(CaseDB.is_urgent == True, CaseDB.status != "Completed")).label("urgent_open"),
        func.count(CaseDB.id).filter(CaseDB.is_urgent == True).label("urgent"),
    ).first()
    total = int(row.total or 0) if row else 0
    completed = int(row.completed or 0) if row else 0
    pending = int(row.pending or 0) if row else 0
    in_review = int(row.in_review or 0) if row else 0
    totals = {
        "total": total,
        "completed": completed,
        "pending": pending,
        "in_review": in_review,
        # Pending = everything not signed; "unclaimed" here is the rest of it (not In Review),
        # so Pending card == unclaimed + in_review exactly.
        "unclaimed": max(0, pending - in_review),
        "urgent_open": int(row.urgent_open or 0) if row else 0,
        "urgent": int(row.urgent or 0) if row else 0,
        "portable": 0,
        "today": base.filter(iso == today.isoformat()).with_entities(func.count(CaseDB.id)).scalar() or 0,
    }
    # Portable lives in the case metadata JSON: count it in Python over the ids only when needed.
    try:
        totals["portable"] = sum(
            1 for (m,) in in_range.with_entities(CaseDB.metadata_).all() if isinstance(m, dict) and m.get("isPortable")
        )
    except Exception:
        totals["portable"] = 0

    per_day = dict(
        in_range.with_entities(iso.label("d"), func.count(CaseDB.id)).group_by(iso).all()
    )
    series = []
    for k, lab, s, e in _dashboard_buckets(day_from, day_to, b):
        n = 0
        d = s
        while d <= e:
            n += int(per_day.get(d.isoformat(), 0) or 0)
            d += timedelta(days=1)
        series.append({"key": k, "label": lab, "from": s.isoformat(), "to": e.isoformat(), "n": n})

    centre_rows = (
        in_range.with_entities(
            CaseDB.radiology_center_id,
            func.max(CaseDB.radiology_center_name),
            func.count(CaseDB.id).filter(CaseDB.status != "Completed"),
            func.count(CaseDB.id).filter(CaseDB.status == "Completed"),
        )
        .group_by(CaseDB.radiology_center_id)
        .all()
    )
    centres = sorted(
        ({"id": cid, "name": name or "\u2014", "pending": int(p or 0), "signed": int(s or 0), "total": int(p or 0) + int(s or 0)}
         for cid, name, p, s in centre_rows),
        key=lambda c: (-c["total"], c["name"]),
    )

    case_ids = in_range.with_entities(CaseDB.id).subquery()
    part_rows = (
        db.query(func.upper(func.trim(StudyDB.body_part)), func.count(StudyDB.id))
        .filter(StudyDB.case_id.in_(db.query(case_ids.c.id)))
        .group_by(func.upper(func.trim(StudyDB.body_part)))
        .order_by(func.count(StudyDB.id).desc())
        .limit(5)
        .all()
    )

    revenue = None
    if current_user.role == "SUPER_ADMIN":
        from app.models import InvoiceDB
        p_from, p_to = day_from.strftime("%Y-%m"), day_to.strftime("%Y-%m")
        sums = dict(
            db.query(InvoiceDB.party_type, func.coalesce(func.sum(InvoiceDB.total_amount), 0))
            .filter(InvoiceDB.billing_period >= p_from, InvoiceDB.billing_period <= p_to)
            .group_by(InvoiceDB.party_type)
            .all()
        )
        cb, dp = int(sums.get("center", 0) or 0), int(sums.get("doctor", 0) or 0)
        rp = int(sums.get("referrer", 0) or 0)
        revenue = {"fromPeriod": p_from, "toPeriod": p_to, "centerBilling": cb, "doctorPayouts": dp,
                   "referralPayouts": rp, "net": cb - dp - rp, "currency": pricing.CURRENCY}

    return {
        **empty,
        "totals": totals,
        "series": series,
        "centres": centres[:8],
        "centreCount": len(centres),
        "bodyParts": [{"name": n or "\u2014", "n": int(c or 0)} for n, c in part_rows],
        "revenue": revenue,
    }


@router.get("/stats")
def get_reports_stats(
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    center_id: Optional[str] = Query(None),
    doctor_id: Optional[str] = Query(None),
    body_part: Optional[str] = Query(None),
    gender: Optional[str] = Query(None),
    is_urgent: Optional[bool] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    require_manager_perm(current_user, "reports", "read")
    q_search = search.strip() if isinstance(search, str) and search.strip() else None
    q_status = status.strip() if isinstance(status, str) and status.strip() else None
    q_center_id = center_id.strip() if isinstance(center_id, str) and center_id.strip() else None
    q_doctor_id = doctor_id.strip() if isinstance(doctor_id, str) and doctor_id.strip() else None
    q_body_part = body_part.strip() if isinstance(body_part, str) and body_part.strip() else None
    q_gender = gender.strip() if isinstance(gender, str) and gender.strip() else None
    q_is_urgent = is_urgent if isinstance(is_urgent, bool) else None
    q_from_date = from_date.strip() if isinstance(from_date, str) and from_date.strip() else None
    q_to_date = to_date.strip() if isinstance(to_date, str) and to_date.strip() else None

    query = _build_reports_query(
        db=db,
        current_user=current_user,
        search=q_search,
        status=q_status,
        center_id=q_center_id,
        doctor_id=q_doctor_id,
        body_part=q_body_part,
        gender=q_gender,
        is_urgent=q_is_urgent,
        from_date=q_from_date,
        to_date=q_to_date,
    )
    if query is None:
        return {
            "total": 0, "completed": 0, "pending": 0, "urgent": 0,
            "in_review": 0, "unclaimed": 0, "today": 0, "doctorCount": 0
        }

    from datetime import datetime, timezone, timedelta
    today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    today_dmy_slash = today_ist.strftime("%d/%m/%Y")
    today_dmy_dash = today_ist.strftime("%d-%m-%Y")
    today_iso = today_ist.strftime("%Y-%m-%d")

    stats_row = query.with_entities(
        func.count(CaseDB.id).label("total"),
        func.count(CaseDB.id).filter(CaseDB.status == "Completed").label("completed"),
        func.count(CaseDB.id).filter(CaseDB.status != "Completed").label("pending"),
        func.count(CaseDB.id).filter(and_(CaseDB.is_urgent == True, CaseDB.status != "Completed")).label("urgent"),
        func.count(CaseDB.id).filter(CaseDB.status == "In Review").label("in_review"),
        func.count(CaseDB.id).filter(
            and_(
                CaseDB.status == "Pending",
                or_(CaseDB.claimed_doctor_id == None, CaseDB.claimed_doctor_id == "")
            )
        ).label("unclaimed"),
        func.count(CaseDB.id).filter(
            or_(
                CaseDB.study_date.in_([today_dmy_slash, today_dmy_dash, today_iso]),
                CaseDB.created_at.like(f"{today_iso}%")
            )
        ).label("today"),
    ).first()

    total = stats_row.total if stats_row and stats_row.total is not None else 0
    completed = stats_row.completed if stats_row and stats_row.completed is not None else 0
    pending = stats_row.pending if stats_row and stats_row.pending is not None else 0
    urgent = stats_row.urgent if stats_row and stats_row.urgent is not None else 0
    in_review = stats_row.in_review if stats_row and stats_row.in_review is not None else 0
    unclaimed = stats_row.unclaimed if stats_row and stats_row.unclaimed is not None else 0
    today = stats_row.today if stats_row and stats_row.today is not None else 0

    doc_query = active_filter(db.query(DoctorDB), DoctorDB)
    doctor_count = doc_query.with_entities(func.count(DoctorDB.id)).scalar() or 0

    return {
        "total": total,
        "completed": completed,
        "pending": pending,
        "urgent": urgent,
        "in_review": in_review,
        "unclaimed": unclaimed,
        "today": today,
        "doctorCount": doctor_count,
    }


def _build_reports_query(
    db: Session,
    current_user: UserDB,
    search: Optional[str] = None,
    status: Optional[str] = None,
    center_id: Optional[str] = None,
    doctor_id: Optional[str] = None,
    body_part: Optional[str] = None,
    gender: Optional[str] = None,
    is_urgent: Optional[bool] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
):
    query = active_filter(db.query(CaseDB), CaseDB)

    if current_user.role == "CENTER":
        center_ids = access_svc.center_ids_with(db, current_user, "reports", "read") or []
        if not center_ids:
            return None
        query = query.filter(CaseDB.radiology_center_id.in_(center_ids))
    elif current_user.role == "DOCTOR":
        for cond in _doctor_case_visibility_conditions(db, current_user):
            query = query.filter(cond)

    if search:
        term = f"%{search}%"
        query = query.filter(
            or_(
                CaseDB.full_name.ilike(term),
                CaseDB.patient_number.ilike(term),
                CaseDB.phone.ilike(term),
                CaseDB.radiology_center_name.ilike(term),
            )
        )
    if status and status.upper() == "OPEN":
        # Dashboard "Pending" card: everything not signed yet (Pending + In Review)
        query = query.filter(CaseDB.status != "Completed")
    elif status and status.upper() != "ALL":
        query = query.filter(CaseDB.status == status)
    if center_id and center_id.upper() != "ALL":
        query = query.filter(CaseDB.radiology_center_id == center_id)
    if gender and gender.upper() != "ALL":
        query = query.filter(CaseDB.gender == gender)
    if is_urgent is not None:
        query = query.filter(CaseDB.is_urgent == is_urgent)
    if body_part and body_part.upper() != "ALL":
        bp_term = f"%{body_part}%"
        query = query.filter(
            exists().where(and_(StudyDB.case_id == CaseDB.id, StudyDB.body_part.ilike(bp_term)))
        )
    if doctor_id and doctor_id.upper() != "ALL":
        query = query.filter(
            or_(
                CaseDB.claimed_doctor_id == doctor_id,
                CaseDB.assigned_doctor_id == doctor_id,
                CaseDB.referring_physician_id == doctor_id,
                exists().where(
                    and_(
                        StudyDB.case_id == CaseDB.id,
                        or_(StudyDB.claimed_by == doctor_id, StudyDB.signed_by == doctor_id),
                    )
                ),
                exists().where(
                    and_(
                        CaseAssignedDoctorDB.case_id == CaseDB.id,
                        CaseAssignedDoctorDB.doctor_id == doctor_id,
                    )
                ),
            )
        )
    # study_date is stored as DD-MM-YYYY: compare as YYYY-MM-DD (plain text compare was wrong).
    day_from = _parse_iso_day(from_date) if from_date else None
    day_to = _parse_iso_day(to_date) if to_date else None
    if day_from or day_to:
        iso = _iso_study_date_expr()
        if day_from:
            query = query.filter(iso >= day_from.isoformat())
        if day_to:
            query = query.filter(iso <= day_to.isoformat())

    return query


def _order_reports_query(query, db: Session):
    # Date-wise descending, with only PENDING urgent entries (urgent and not
    # yet Completed; same definition as the Pending count) on top for each date.
    # Completed urgent entries sort in their normal place by created_at desc.
    # Then partial cases, created_at desc, and id desc.
    pending_urgent = case(
        (and_(CaseDB.is_urgent.is_(True), CaseDB.status != "Completed"), 1),
        else_=0,
    )
    return query.order_by(
        func.substr(CaseDB.created_at, 1, 10).desc().nullslast(),
        pending_urgent.desc(),
        CaseDB.is_partial.desc().nullslast(),
        CaseDB.created_at.desc().nullslast(),
        CaseDB.id.desc(),
    )


def _load_case_items(cases: list, db: Session) -> list:
    if not cases:
        return []

    case_ids = [c.id for c in cases]

    # Batch Query 1: Studies for all fetched cases (ordered by created_at, id)
    all_studies = (
        db.query(StudyDB)
        .filter(StudyDB.case_id.in_(case_ids))
        .order_by(StudyDB.case_id, StudyDB.created_at.asc(), StudyDB.id.asc())
        .all()
    )
    studies_by_case = defaultdict(list)
    for s in all_studies:
        studies_by_case[s.case_id].append(s)

    # Batch Query 2: Images for all studies of these cases (timestamp + id tiebreaker)
    study_ids = [s.id for s in all_studies]
    images_by_study = defaultdict(list)
    if study_ids:
        try:
            img_rows = (
                db.query(StudyImageDB.study_id, StudyImageDB.image_url)
                .filter(StudyImageDB.study_id.in_(study_ids))
                .order_by(StudyImageDB.created_at.asc(), StudyImageDB.id.asc())
                .all()
            )
            for sid, url in img_rows:
                images_by_study[sid].append(url)
        except Exception as e:
            logger.warning("Batch study images lookup skipped: %s", e)

    # Batch Query 3: Pending edits for these cases
    pending_edits = set()
    try:
        from app.models import PendingApprovalDB
        p_rows = (
            db.query(PendingApprovalDB.entity_id)
            .filter(
                PendingApprovalDB.entity_id.in_(case_ids),
                PendingApprovalDB.status == "PENDING",
                PendingApprovalDB.action_type == "UPDATE_CASE",
            )
            .all()
        )
        pending_edits = {r[0] for r in p_rows}
    except Exception as e:
        logger.warning("Batch pending edit lookup skipped: %s", e)

    # Batch Query 4: Check if any legacy ReportDB exists for these cases
    existing_reports = {}
    try:
        rep_rows = db.query(ReportDB).filter(ReportDB.id.in_(case_ids)).all()
        existing_reports = {r.id: r for r in rep_rows}
    except Exception:
        pass

    try:
        from app.routers.study_reports import enrich_case_item
    except ImportError:
        from app.routers.study_reports import enrich_case_item

    res = []
    for c in cases:
        r = existing_reports.get(c.id)
        item = db_to_schema(r) if r else case_to_schema(c)
        studies = studies_by_case.get(c.id, [])
        item = enrich_case_item(
            item,
            c,
            studies,
            images_by_study=images_by_study,
            pending_edit=(c.id in pending_edits),
        )
        res.append(item)

    # Ordering is fully handled in SQL, preserving order across pages
    return res


@router.get("/export")
def export_reports(
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    center_id: Optional[str] = Query(None),
    doctor_id: Optional[str] = Query(None),
    body_part: Optional[str] = Query(None),
    gender: Optional[str] = Query(None),
    is_urgent: Optional[bool] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    q_search = search.strip() if isinstance(search, str) and search.strip() else None
    q_status = status.strip() if isinstance(status, str) and status.strip() else None
    q_center_id = center_id.strip() if isinstance(center_id, str) and center_id.strip() else None
    q_doctor_id = doctor_id.strip() if isinstance(doctor_id, str) and doctor_id.strip() else None
    q_body_part = body_part.strip() if isinstance(body_part, str) and body_part.strip() else None
    q_gender = gender.strip() if isinstance(gender, str) and gender.strip() else None
    q_is_urgent = is_urgent if isinstance(is_urgent, bool) else None
    q_from_date = from_date.strip() if isinstance(from_date, str) and from_date.strip() else None
    q_to_date = to_date.strip() if isinstance(to_date, str) and to_date.strip() else None

    require_manager_perm(current_user, "reports", "read")
    query = _build_reports_query(
        db=db,
        current_user=current_user,
        search=q_search,
        status=q_status,
        center_id=q_center_id,
        doctor_id=q_doctor_id,
        body_part=q_body_part,
        gender=q_gender,
        is_urgent=q_is_urgent,
        from_date=q_from_date,
        to_date=q_to_date,
    )
    if query is None:
        return {"items": [], "total": 0}

    total_matches = query.with_entities(func.count(CaseDB.id)).scalar() or 0
    if total_matches > 5000:
        raise HTTPException(
            status_code=400,
            detail=f"Export exceeds limit of 5,000 cases ({total_matches:,} matches). Please refine your search or date filters.",
        )

    # Chunk in batches of 500 cases, returning only fields needed by label printing
    CHUNK_SIZE = 500
    items = []
    query = _order_reports_query(query, db)
    offset = 0
    while offset < total_matches:
        chunk_cases = query.offset(offset).limit(CHUNK_SIZE).all()
        if not chunk_cases:
            break
        chunk_case_ids = [c.id for c in chunk_cases]
        chunk_studies = (
            db.query(StudyDB.case_id, StudyDB.body_part, StudyDB.modality)
            .filter(StudyDB.case_id.in_(chunk_case_ids))
            .order_by(StudyDB.created_at.asc(), StudyDB.id.asc())
            .all()
        )
        studies_by_case = defaultdict(list)
        for s in chunk_studies:
            studies_by_case[s.case_id].append(s)

        for c in chunk_cases:
            c_studies = studies_by_case.get(c.id, [])
            modality = "X-Ray"
            for st in c_studies:
                if st.modality:
                    modality = st.modality
                    break
            cmeta = c.metadata_ or {}
            items.append({
                "id": c.id,
                "fullName": c.full_name,
                "age": c.age,
                "ageUnit": cmeta.get("ageUnit", "Years"),
                "gender": c.gender,
                "studyDate": c.study_date,
                "bodyParts": [s.body_part for s in c_studies if s.body_part],
                "modality": modality,
                "patientNumber": c.patient_number,
                "referringPhysicianName": c.referring_physician_name or cmeta.get("referringPhysicianName", ""),
            })
        offset += CHUNK_SIZE

    return {"items": items, "total": len(items)}


@router.get("")
def get_reports(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=200),
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    center_id: Optional[str] = Query(None),
    doctor_id: Optional[str] = Query(None),
    body_part: Optional[str] = Query(None),
    gender: Optional[str] = Query(None),
    is_urgent: Optional[bool] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    # Sanitize query parameters (handles both FastAPI request parsing and direct Python calls)
    q_page = page if isinstance(page, int) else None
    q_page_size = page_size if isinstance(page_size, int) else None
    q_search = search.strip() if isinstance(search, str) and search.strip() else None
    q_status = status.strip() if isinstance(status, str) and status.strip() else None
    q_center_id = center_id.strip() if isinstance(center_id, str) and center_id.strip() else None
    q_doctor_id = doctor_id.strip() if isinstance(doctor_id, str) and doctor_id.strip() else None
    q_body_part = body_part.strip() if isinstance(body_part, str) and body_part.strip() else None
    q_gender = gender.strip() if isinstance(gender, str) and gender.strip() else None
    q_is_urgent = is_urgent if isinstance(is_urgent, bool) else None
    q_from_date = from_date.strip() if isinstance(from_date, str) and from_date.strip() else None
    q_to_date = to_date.strip() if isinstance(to_date, str) and to_date.strip() else None

    # MGRPERM:get_reports
    require_manager_perm(current_user, "reports", "read")
    query = _build_reports_query(
        db=db,
        current_user=current_user,
        search=q_search,
        status=q_status,
        center_id=q_center_id,
        doctor_id=q_doctor_id,
        body_part=q_body_part,
        gender=q_gender,
        is_urgent=q_is_urgent,
        from_date=q_from_date,
        to_date=q_to_date,
    )
    if query is None:
        if q_page is not None:
            return {"items": [], "total": 0, "page": q_page, "page_size": q_page_size or 100, "total_pages": 0}
        return []

    # Use query.with_entities(func.count(CaseDB.id)) for efficient total counting
    total = query.with_entities(func.count(CaseDB.id)).scalar() or 0

    # SQL order including urgent and partial grouping
    query = _order_reports_query(query, db)

    if q_page is not None:
        eff_page_size = q_page_size or 100
        cases = query.offset((q_page - 1) * eff_page_size).limit(eff_page_size).all()
    else:
        eff_page_size = q_page_size or 200
        cases = query.limit(eff_page_size).all()

    items = _load_case_items(cases, db)
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    items = [redact_referral_amount(item, current_user.role) for item in items]

    # Frozen centre list: strip report content so findings never leave the API.
    centre_frozen = False
    if getattr(current_user, "role", None) == "CENTER":
        try:
            from app.postpaid import center_is_frozen, ensure_postpaid_columns
        except ImportError:
            from app.postpaid import center_is_frozen, ensure_postpaid_columns
        try:
            ensure_postpaid_columns()
            cid = getattr(current_user, "center_id", None) or (current_user.metadata_ or {}).get("centerId")
            if not cid:
                try:
                    cid = access_svc.session_dict(db, current_user).get("centerId")
                except Exception:
                    cid = None
            if cid:
                center = db.query(CenterDB).filter(CenterDB.id == cid).first()
                if center is not None and center_is_frozen(center):
                    centre_frozen = True
                    for it in items:
                        it["findings"] = None
                        it["impression"] = None
                        it["reportsByBodyPart"] = None
                        it["impressionsByBodyPart"] = None
                        it["docContent"] = None
                        it["centreFrozen"] = True
                        for st in (it.get("studies") or []):
                            if not isinstance(st, dict):
                                continue
                            st["findings"] = None
                            st["impression"] = None
                            st["technique"] = None
                            st["docContent"] = None
                            if isinstance(st.get("metadata"), dict):
                                st["metadata"] = {
                                    **st["metadata"],
                                    "findings": None,
                                    "impression": None,
                                    "docContent": None,
                                }
        except Exception:
            logger.exception("frozen centre list blanking failed")

    if q_page is not None:
        out = {
            "items": items,
            "total": total,
            "page": q_page,
            "page_size": eff_page_size,
            "totalPages": math.ceil(total / eff_page_size) if eff_page_size else 1,
            "total_pages": math.ceil(total / eff_page_size) if eff_page_size else 1,
        }
        if centre_frozen:
            out["centreFrozen"] = True
        return out
    return items

@router.get("/{report_id}")
def get_report(
    report_id: str,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    try:
        from app.routers.study_reports import case_studies_ordered, enrich_case_item
        from app.routers.case_thread import _can_access_case
    except ImportError:
        from app.routers.study_reports import case_studies_ordered, enrich_case_item
        from app.routers.case_thread import _can_access_case

    try:
        from app.soft_delete import is_deleted
    except ImportError:
        from app.soft_delete import is_deleted

    case = db.query(CaseDB).filter(CaseDB.id == report_id).first()
    if not case:
        study = db.query(StudyDB).filter(StudyDB.id == report_id).first()
        if study:
            case = db.query(CaseDB).filter(CaseDB.id == study.case_id).first()

    if case and is_deleted(case):
        raise HTTPException(status_code=404, detail="Report not found")

    if case:
        if not _can_access_case(db, current_user, case):
            raise HTTPException(status_code=403, detail="Access denied to patient report")
        if current_user.role == "CENTER":
            try:
                from app.postpaid import assert_center_user_may_view_reports
            except ImportError:
                from app.postpaid import assert_center_user_may_view_reports
            assert_center_user_may_view_reports(db, current_user, case.radiology_center_id)
    else:
        # Check ReportDB directly if no CaseDB row exists
        rep = db.query(ReportDB).filter(ReportDB.id == report_id).first()
        if not rep:
            raise HTTPException(status_code=404, detail="Report not found")
        if current_user.role == "CENTER":
            if not access_svc.has_center_perm(db, current_user, rep.radiology_center_id, "reports", "read"):
                raise HTTPException(status_code=403, detail="Access denied to patient report")
            try:
                from app.postpaid import assert_center_user_may_view_reports
            except ImportError:
                from app.postpaid import assert_center_user_may_view_reports
            assert_center_user_may_view_reports(db, current_user, rep.radiology_center_id)
        elif current_user.role == "DOCTOR":
            identity_keys = _doctor_claim_identity_keys(db, current_user)
            rmeta = rep.metadata_ or {}
            claimed_by = rmeta.get("claimedByDoctorId") or rep.assigned_doctor_id
            if claimed_by and str(claimed_by) not in identity_keys:
                raise HTTPException(status_code=403, detail="Access denied: study accepted by another doctor")

    report = db.query(ReportDB).filter(ReportDB.id == report_id).first()
    if not report:
        study = db.query(StudyDB).filter(StudyDB.id == report_id).first()
        if not study:
            raise HTTPException(status_code=404, detail="Report not found")
        c = db.query(CaseDB).filter(CaseDB.id == study.case_id).first()
        item = study_to_schema(study, c)
        if c:
            studies = case_studies_ordered(db, c.id)
            item = enrich_case_item(item, c, studies)
        try:
            from app.referrals import redact_referral_amount
        except ImportError:
            from app.referrals import redact_referral_amount
        return redact_referral_amount(item, current_user.role)
    c = db.query(CaseDB).filter(CaseDB.id == report.id).first()
    item = db_to_schema(report)
    if c:
        studies = case_studies_ordered(db, c.id)
        item = enrich_case_item(item, c, studies)
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    return redact_referral_amount(item, current_user.role)

COMPLETED_LOCK_DETAIL = "This report is completed. Patient and report details can no longer be edited (only Super Admin can)."


def _is_completed_locked(case, report=None) -> bool:
    """Completed case (or legacy report row) is read-only for doctor logins.
    Centre edits on Completed cases are allowed via PATCH and go to Super Admin approval."""
    if case is not None and (case.status or "") == "Completed":
        return True
    if report is not None and (getattr(report, "status", None) or "") == "Completed":
        return True
    return False


@router.post("", response_model=ReportResponse)
async def save_report(
    report_in: ReportCreate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """Create a case (upload) or save the legacy whole-report payload.
    * Super Admin: anything.
    * Centre login: Reports = write on the target centre (and on the existing case's centre).
    * Doctor: only cases they can already open (legacy review/sign); cannot create cases.
    * Manager: a new case is staged for Super Admin approval (202); editing goes through
      PATCH /reports/{id} (also approval-gated)."""
    # MGRPERM:save_report
    require_manager_perm(current_user, "reports", "write")
    existing_case = db.query(CaseDB).filter(CaseDB.id == report_in.id).first() if report_in.id else None
    existing_report = None
    if report_in.id and existing_case is None:
        existing_report = db.query(ReportDB).filter(ReportDB.id == report_in.id).first()
    is_new = existing_case is None and existing_report is None
    role = current_user.role
    if not is_new and role == "DOCTOR" and _is_completed_locked(existing_case, existing_report):
        raise HTTPException(status_code=403, detail=COMPLETED_LOCK_DETAIL)
    if role == "CENTER":
        access_svc.require_center_perm(db, current_user, report_in.radiologyCenterId, "reports", "write")
        old_center = existing_case.radiology_center_id if existing_case else (
            existing_report.radiology_center_id if existing_report else None)
        if old_center and old_center != report_in.radiologyCenterId:
            access_svc.require_center_perm(db, current_user, old_center, "reports", "write")
    elif role == "DOCTOR":
        if is_new:
            raise HTTPException(status_code=403, detail="Doctors cannot create patient records")
        try:
            from app.routers.case_thread import _can_access_case
        except ImportError:
            from app.routers.case_thread import _can_access_case
        if existing_case is not None and not _can_access_case(db, current_user, existing_case):
            raise HTTPException(status_code=403, detail="Access denied to patient report")
    elif role == "MANAGER":
        if not is_new:
            raise HTTPException(status_code=403, detail="Managers edit patient records with the Edit action (Super Admin approval)")
        # Wallet check before staging (approval path re-checks on apply).
        try:
            from app.routers.wallet import assert_can_upload
        except ImportError:
            from app.routers.wallet import assert_can_upload
        study_list = []
        for su in (getattr(report_in, "studyUploads", None) or []):
            study_list.append((
                (getattr(su, "bodyPart", None) or "").strip(),
                None,
                getattr(su, "views", None),
            ))
        if not study_list:
            study_list = [(bp, None, None) for bp in (report_in.bodyParts or ["CHEST PA/AP"])]
        try:
            from app.postpaid import assert_center_not_frozen_for_upload
        except ImportError:
            from app.postpaid import assert_center_not_frozen_for_upload
        assert_center_not_frozen_for_upload(db, report_in.radiologyCenterId)
        assert_can_upload(db, report_in.radiologyCenterId, studies=study_list)
        try:
            from app.routers.approvals import create_pending_approval, announce_pending_approval, pending_response
        except ImportError:
            from app.routers.approvals import create_pending_approval, announce_pending_approval, pending_response
        payload = report_in.model_dump() if hasattr(report_in, "model_dump") else report_in.dict()
        payload["referralAmount"] = None
        appr = create_pending_approval(
            db, current_user, action_type="CREATE_CASE", entity_type="case", entity_id=None, payload=payload,
        )
        data = await announce_pending_approval(db, appr, current_user)
        return pending_response(data, "New patient record sent to the Super Admin for approval.")
    elif role != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    if role != "SUPER_ADMIN":
        report_in.referralAmount = None
    result = await save_report_core(report_in, db)
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    return redact_referral_amount(result, current_user.role)


async def save_report_core(report_in: ReportCreate, db: Session):
    # The centre's name comes from the centres table, not from the client (it is printed on invoices).
    if report_in.radiologyCenterId:
        _center = db.query(CenterDB).filter(CenterDB.id == report_in.radiologyCenterId).first()
        if _center is not None and _center.center_name:
            report_in.radiologyCenterName = _center.center_name
    rep_id = report_in.id or str(uuid.uuid4())
    created_at = datetime.utcnow().isoformat() + "Z"
    
    is_urg = bool(report_in.isUrgent) if report_in.isUrgent is not None else False
    study_modality = resolve_study_modality(getattr(report_in, "modality", None))

    # Capture prior completion state for idempotent billing trigger
    prior_report = db.query(ReportDB).filter(ReportDB.id == rep_id).first()
    prior_case = db.query(CaseDB).filter(CaseDB.id == rep_id).first()
    was_completed = False
    if prior_report and prior_report.status == "Completed":
        was_completed = True
    if prior_case and prior_case.status == "Completed":
        was_completed = True

    # Patient ID: auto 7-digit for a new case; an existing case keeps its stored value.
    try:
        from app.case_ops import resolve_patient_number
    except ImportError:
        from app.case_ops import resolve_patient_number
    report_in.patientNumber = resolve_patient_number(
        db,
        report_in.patientNumber,
        existing=(prior_case.patient_number if prior_case else (prior_report.patient_number if prior_report else None)),
        is_new=prior_case is None and prior_report is None,
    )

    # Prefer per-study uploads (body part + its views). Fall back to flat uploadedImages.
    raw_study_uploads = getattr(report_in, "studyUploads", None) or []
    study_image_map: List[Tuple[str, List, Optional[List[str]]]] = []
    study_date_map: dict = {}
    study_time_map: dict = {}

    def _clean_view_labels(raw) -> Optional[List[str]]:
        if not raw:
            return None
        out: List[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append(item.strip()[:80])
            if len(out) >= 30:
                break
        return out or None

    if raw_study_uploads:
        for su in raw_study_uploads:
            bp = (getattr(su, "bodyPart", None) or "").strip()
            if not bp:
                continue
            imgs = file_storage.materialize_media_list(
                list(getattr(su, "images", None) or []),
                category="cases",
                entity_id=rep_id,
                subfolder="uploads",
            )
            study_image_map.append((bp, imgs, _clean_view_labels(getattr(su, "views", None))))
            st_raw = (getattr(su, "studyTime", None) or "").strip()
            if st_raw:
                import re as _re
                if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", st_raw[:5]):
                    raise HTTPException(status_code=400, detail=f"Invalid study time for {bp}")
                study_time_map[bp] = st_raw[:5]
            sd = (getattr(su, "studyDate", None) or "").strip()
            if sd:
                try:
                    from app.case_ops import normalize_study_date
                except ImportError:
                    from app.case_ops import normalize_study_date
                try:
                    study_date_map[bp] = normalize_study_date(sd)
                except ValueError:
                    raise HTTPException(status_code=400, detail=f"Invalid study date for {bp}")
        # cases.study_date = first study's date (back-compat for lists, billing, filters)
        if study_image_map and study_date_map.get(study_image_map[0][0]):
            report_in.studyDate = study_date_map[study_image_map[0][0]]
        body_parts_resolved = [bp for bp, _imgs, _views in study_image_map] or (report_in.bodyParts or ["CHEST PA/AP"])
        uploaded_images = []
        for _bp, imgs, _views in study_image_map:
            for u in imgs:
                if u not in uploaded_images:
                    uploaded_images.append(u)
        report_in.bodyParts = body_parts_resolved
    else:
        body_parts_resolved = report_in.bodyParts if report_in.bodyParts else ["CHEST PA/AP"]
        uploaded_images = file_storage.materialize_media_list(
            report_in.uploadedImages,
            category="cases",
            entity_id=rep_id,
            subfolder="uploads",
        )
        study_image_map = [(bp, list(uploaded_images), None) for bp in body_parts_resolved]

    is_new_upload = prior_case is None and prior_report is None
    if is_new_upload:
        # Prepaid wallet guard: every role including SUPER_ADMIN. Balance must cover
        # this upload's estimated charge + already-uploaded unbilled cases.
        try:
            from app.routers.wallet import assert_can_upload
        except ImportError:
            from app.routers.wallet import assert_can_upload
        try:
            from app.postpaid import assert_center_not_frozen_for_upload
        except ImportError:
            from app.postpaid import assert_center_not_frozen_for_upload
        assert_center_not_frozen_for_upload(db, report_in.radiologyCenterId)
        assert_can_upload(db, report_in.radiologyCenterId, studies=study_image_map or [("CHEST", None, None)])

    clinical_history_images = file_storage.materialize_media_list(
        getattr(report_in, "clinicalHistoryImages", None),
        category="cases",
        entity_id=rep_id,
        subfolder="clinical",
    )
    dicom_snapshots = file_storage.materialize_media_list(
        report_in.dicomSnapshots,
        category="cases",
        entity_id=rep_id,
        subfolder="snapshots",
    )
    dicom_file_url = file_storage.materialize_media_reference(
        report_in.dicomFileUrl,
        category="cases",
        entity_id=rep_id,
        subfolder="dicom",
        filename_hint="study.dcm",
    )

    meta_payload = {
        "bodyParts": body_parts_resolved,
        "ageUnit": report_in.ageUnit or "Years",
        "ageYears": getattr(report_in, "ageYears", None),
        "ageMonths": getattr(report_in, "ageMonths", None),
        "ageDays": getattr(report_in, "ageDays", None),
        "reportDate": getattr(report_in, "reportDate", None),
        "clinicalNotes": report_in.clinicalNotes,
        "findings": report_in.findings,
        "impression": report_in.impression,
        "reportsByBodyPart": report_in.reportsByBodyPart,
        "impressionsByBodyPart": report_in.impressionsByBodyPart,
        "dicomFileUrl": dicom_file_url,
        "dicomMetadata": report_in.dicomMetadata,
        "docContent": report_in.docContent,
        "dicomSnapshots": dicom_snapshots,
        "uploadedImages": uploaded_images,
        "clinicalHistoryImages": clinical_history_images,
        "assignedDoctorIds": report_in.assignedDoctorIds or ["ALL"],
        "assignedDoctorDegree": report_in.assignedDoctorDegree or "M.D. (Radiodiagnosis)",
        "assignedDoctorRegNo": report_in.assignedDoctorRegNo or None,
        "claimedByDoctorId": report_in.claimedByDoctorId,
        "claimedByDoctorName": report_in.claimedByDoctorName,
        "claimStatus": report_in.claimStatus or "UNCLAIMED",
        "hasHeaderUrl": report_in.hasHeaderUrl if report_in.hasHeaderUrl is not None else True,
        "hasNoHeaderUrl": report_in.hasNoHeaderUrl if report_in.hasNoHeaderUrl is not None else True,
        "signatureApplied": report_in.signatureApplied if report_in.signatureApplied is not None else False,
        "isUrgent": is_urg,
        "isPortable": bool(report_in.isPortable) if report_in.isPortable is not None else False,
        "modality": study_modality,
    }
    _cpid = (getattr(report_in, "centerPatientId", None) or "").strip()[:40]
    if _cpid:
        meta_payload["centerPatientId"] = _cpid
    # Referral payout choice for this report. A later save (sign-off) keeps the stored choice
    # unless a new one is sent.
    prior_case_row = db.query(CaseDB).filter(CaseDB.id == rep_id).first()
    prev_meta = (prior_case_row.metadata_ or {}) if prior_case_row else {}
    person_id = (getattr(report_in, "referralPersonId", None) or "").strip() or prev_meta.get("referralPersonId")
    if not person_id:
        try:
            from app import referrals as referral_svc
        except ImportError:
            from app import referrals as referral_svc
        try:
            referral_svc.ensure_referral_tables()
            _assignment, _person = referral_svc.match_assignment(
                db, report_in.radiologyCenterId, report_in.referringPhysicianId, report_in.referringPhysicianName
            )
            if _person:
                person_id = _person.id
        except Exception:
            person_id = None
    if person_id:
        meta_payload["referralPersonId"] = person_id
        report_in.referringPhysicianId = person_id
    if getattr(report_in, "referralAmount", None) is not None:
        try:
            amount = int(report_in.referralAmount)
        except (TypeError, ValueError):
            amount = None
        if amount is not None and amount >= 0:
            meta_payload["referralAmountOverride"] = amount
    elif prev_meta.get("referralAmountOverride") is not None:
        meta_payload["referralAmountOverride"] = prev_meta.get("referralAmountOverride")

    # 1. Save or update Cases table
    case_obj = db.query(CaseDB).filter(CaseDB.id == rep_id).first()
    if not case_obj:
        case_obj = CaseDB(
            id=rep_id,
            patient_number=report_in.patientNumber,
            full_name=report_in.fullName,
            age=report_in.age,
            gender=report_in.gender,
            phone=report_in.phone,
            radiology_center_id=report_in.radiologyCenterId,
            radiology_center_name=report_in.radiologyCenterName,
            referring_physician_id=report_in.referringPhysicianId,
            referring_physician_name=clean_dr(report_in.referringPhysicianName),
            status=report_in.status,
            is_urgent=is_urg,
            study_date=report_in.studyDate,
            created_at=created_at,
            metadata_=meta_payload,
            assigned_doctor_id=report_in.assignedDoctorId,
            claimed_doctor_id=report_in.claimedByDoctorId,
        )
        db.add(case_obj)
        try:
            from app.routers.wallet import stamp_billing_mode_at_upload
        except ImportError:
            from app.routers.wallet import stamp_billing_mode_at_upload
        stamp_billing_mode_at_upload(db, case_obj)
    else:
        case_obj.patient_number = report_in.patientNumber
        case_obj.full_name = report_in.fullName
        case_obj.age = report_in.age
        case_obj.gender = report_in.gender
        case_obj.phone = report_in.phone
        case_obj.radiology_center_id = report_in.radiologyCenterId
        case_obj.radiology_center_name = report_in.radiologyCenterName
        case_obj.referring_physician_id = report_in.referringPhysicianId
        case_obj.referring_physician_name = report_in.referringPhysicianName
        case_obj.assigned_doctor_id = report_in.assignedDoctorId
        if report_in.claimedByDoctorId:
            case_obj.claimed_doctor_id = report_in.claimedByDoctorId
        case_obj.status = report_in.status
        case_obj.is_urgent = is_urg
        case_obj.study_date = report_in.studyDate
        if not _cpid and (case_obj.metadata_ or {}).get("centerPatientId"):
            meta_payload["centerPatientId"] = case_obj.metadata_["centerPatientId"]
        # Preserve billingModeAtUpload stamped at original create.
        prev_mode = (case_obj.metadata_ or {}).get("billingModeAtUpload")
        if prev_mode:
            meta_payload["billingModeAtUpload"] = prev_mode
        case_obj.metadata_ = meta_payload

    db.commit()

    # 2. One study per body part; attach only that study's view images
    all_doctors = db.query(DoctorDB).all()
    notified_doc_ids = [d.id for d in all_doctors] if "ALL" in (report_in.assignedDoctorIds or ["ALL"]) else (report_in.assignedDoctorIds or [])

    # Study sequence (billing position): a brand-new case numbers its studies by
    # their 1-based position in this request. A study added later to an existing
    # case gets max(existing sequence_no)+1. Existing studies are never renumbered.
    existing_seqs = [
        r[0] for r in db.query(StudyDB.sequence_no).filter(StudyDB.case_id == rep_id).all()
    ]
    is_new_case = not existing_seqs
    next_seq = (
        max(existing_seqs) + 1
        if existing_seqs and all(v is not None for v in existing_seqs)
        else None
    )

    for position, (bp, study_imgs, view_labels) in enumerate(study_image_map, start=1):
        sanitized_bp = bp.replace('/', '-').replace(' ', '-').lower()
        study_id = f"{rep_id}-{sanitized_bp}"
        if len(study_id) > 100:
            # studies.id is VARCHAR(100): keep the case prefix, hash an over-long body-part name
            study_id = f"{rep_id}-{hashlib.sha1(sanitized_bp.encode('utf-8')).hexdigest()[:16]}"
        study_obj = db.query(StudyDB).filter(StudyDB.id == study_id).first()
        if not study_obj:
            if is_new_case:
                seq_no = position
            elif next_seq is not None:
                seq_no = next_seq
                next_seq += 1
            else:
                seq_no = None
            study_obj = StudyDB(
                id=study_id,
                case_id=rep_id,
                modality=study_modality,
                body_part=bp,
                status="UNCLAIMED",
                is_urgent=is_urg,
                clinical_notes=report_in.clinicalNotes,
                findings=report_in.findings,
                impression=report_in.impression,
                doc_content=report_in.docContent,
                claimed_by=report_in.claimedByDoctorId,
                claimed_by_name=report_in.claimedByDoctorName,
                sequence_no=seq_no,
                created_at=created_at,
                metadata_={
                    **meta_payload,
                    **({"views": view_labels} if view_labels else {}),
                    **({"studyDate": study_date_map[bp]} if study_date_map.get(bp) else {}),
                    **({"studyTime": study_time_map[bp]} if study_time_map.get(bp) else {}),
                },
            )
            db.add(study_obj)
            db.commit()

            if study_imgs:
                for idx, img_url in enumerate(study_imgs):
                    img_id = billing_svc._bounded_id(f"{study_id}-img-{idx}", "img")
                    image_obj = StudyImageDB(
                        id=img_id,
                        study_id=study_id,
                        image_url=img_url,
                        image_type="uploaded",
                        created_at=created_at,
                    )
                    db.add(image_obj)
                db.commit()

            for doc_id in notified_doc_ids:
                notif_obj = StudyNotificationDB(
                    study_id=study_id,
                    doctor_id=doc_id,
                    notified_at=created_at,
                    dismissed_reason=None
                )
                db.add(notif_obj)
            db.commit()
        else:
            study_obj.is_urgent = is_urg
            study_obj.modality = study_modality
            if study_date_map.get(bp) or study_time_map.get(bp) or view_labels:
                smeta = dict(study_obj.metadata_ or {})
                if study_date_map.get(bp):
                    smeta["studyDate"] = study_date_map[bp]
                if study_time_map.get(bp):
                    smeta["studyTime"] = study_time_map[bp]
                if view_labels:
                    smeta["views"] = view_labels
                study_obj.metadata_ = smeta
            db.commit()

    # 3. Save to legacy ReportDB table for backward compatibility
    existing_report = db.query(ReportDB).filter(ReportDB.id == rep_id).first()
    if existing_report:
        existing_report.patient_number = report_in.patientNumber
        existing_report.full_name = report_in.fullName
        existing_report.age = report_in.age
        existing_report.gender = report_in.gender
        existing_report.phone = report_in.phone
        existing_report.radiology_center_id = report_in.radiologyCenterId
        existing_report.radiology_center_name = report_in.radiologyCenterName
        existing_report.referring_physician_id = report_in.referringPhysicianId
        existing_report.referring_physician_name = report_in.referringPhysicianName
        existing_report.assigned_doctor_id = report_in.assignedDoctorId
        existing_report.assigned_doctor_name = report_in.assignedDoctorName
        existing_report.status = report_in.status
        existing_report.is_urgent = is_urg
        existing_report.study_date = report_in.studyDate
        existing_report.metadata_ = meta_payload
        db.commit()
        db.refresh(existing_report)
        result = db_to_schema(existing_report)
    else:
        new_report = ReportDB(
            id=rep_id,
            patient_number=report_in.patientNumber,
            full_name=report_in.fullName,
            age=report_in.age,
            gender=report_in.gender,
            phone=report_in.phone,
            radiology_center_id=report_in.radiologyCenterId,
            radiology_center_name=report_in.radiologyCenterName,
            referring_physician_id=report_in.referringPhysicianId,
            referring_physician_name=clean_dr(report_in.referringPhysicianName),
            assigned_doctor_id=report_in.assignedDoctorId,
            assigned_doctor_name=report_in.assignedDoctorName,
            status=report_in.status,
            is_urgent=is_urg,
            study_date=report_in.studyDate,
            created_at=created_at,
            metadata_=meta_payload,
        )
        db.add(new_report)
        db.commit()
        db.refresh(new_report)
        result = db_to_schema(new_report)

    # Per-study rule: never mark case Completed / notify center / bill until ALL studies SIGNED.
    try:
        from app.routers.study_reports import (
            case_studies_ordered, enrich_case_item, signed_count, finalize_case_if_complete,
            notify_case_completed,
        )
    except ImportError:
        from app.routers.study_reports import (
            case_studies_ordered, enrich_case_item, signed_count, finalize_case_if_complete,
            notify_case_completed,
        )

    case_obj = db.query(CaseDB).filter(CaseDB.id == rep_id).first()
    studies = case_studies_ordered(db, rep_id) if case_obj else []
    if case_obj:
        case_ops.maintain_case_state(db, case_obj, studies, assigned_doctor_ids=report_in.assignedDoctorIds)
        db.commit()
    if case_obj and studies:
        result = enrich_case_item(result, case_obj, studies)

    if report_in.status == "Completed" and case_obj and studies:
        signed, total = signed_count(studies)
        if signed < total:
            # Mid-case: keep In Review, no center notification, no billing
            case_obj.status = "In Review"
            report_row = db.query(ReportDB).filter(ReportDB.id == rep_id).first()
            if report_row:
                report_row.status = "In Review"
            db.commit()
            if report_row:
                result = enrich_case_item(db_to_schema(report_row), case_obj, studies)
            try:
                from app.referrals import redact_referral_amount
            except ImportError:
                from app.referrals import redact_referral_amount
            await manager.broadcast({"type": "NEW_REPORT", "report": redact_referral_amount(result, None)})
            return result
        # All studies signed (or single-study legacy complete) → finalize once
        finalize = await finalize_case_if_complete(db, case_obj, studies)
        db.commit()
        # Completion is announced only after billing succeeded and the commit went through.
        await notify_case_completed(finalize)
        report_row = db.query(ReportDB).filter(ReportDB.id == rep_id).first()
        if report_row:
            result = enrich_case_item(db_to_schema(report_row), case_obj, studies)
        if finalize.get("billing"):
            result = dict(result)
            result["billing"] = finalize["billing"]
        return result

    # Legacy Completed with no studies row: keep prior billing path for safety.
    # The broadcast below now runs AFTER this billing attempt, so a failed
    # billing (409 raised, or a logged error) never announces REPORT_COMPLETED.
    legacy_billing_failed = False
    if report_in.status == "Completed" and not studies and not billing_svc.case_already_billed(db, rep_id):
        try:
            billing_summary = billing_svc.create_billing_on_sign_off(db, case_id=rep_id)
            db.commit()
            if billing_summary:
                result = dict(result)
                result["billing"] = billing_summary
        except ValueError as be:
            db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(be))
        except Exception as be:
            db.rollback()
            import logging
            logging.getLogger(__name__).exception("Billing on sign-off failed for %s: %s", rep_id, be)
            legacy_billing_failed = True

    if not (report_in.status == "Completed" and legacy_billing_failed):
        try:
            from app.referrals import redact_referral_amount
        except ImportError:
            from app.referrals import redact_referral_amount
        await manager.broadcast({
            "type": "NEW_REPORT" if report_in.status != "Completed" else "REPORT_COMPLETED",
            "report": redact_referral_amount(result, None)
        })
    return result

@router.post("/{report_id}/claim", response_model=ReportResponse)
async def claim_report(
    report_id: str,
    claim_req: ClaimReportRequest,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(require_roles("DOCTOR")),
):
    doc_id = (current_user.metadata_ or {}).get("doctorId")
    if not doc_id:
        raise HTTPException(status_code=403, detail="Doctor account missing doctorId profile")
    doctor_row = db.query(DoctorDB).filter(DoctorDB.id == doc_id).first()
    doctor_name = doctor_row.full_name if doctor_row else current_user.name

    # Override request payload identity with authenticated doctor user
    claim_req.doctorId = str(doc_id)
    claim_req.doctorName = doctor_name

    target_case_id = case_ops.resolve_case_id(db, report_id) or report_id

    # ATOMIC CONDITIONAL UPDATE: UPDATE studies SET claimed_by = :doctor_id, status = 'CLAIMED' WHERE (id = :id OR case_id = :target_case_id) AND status = 'UNCLAIMED'
    stmt = (
        update(StudyDB)
        .where(
            and_(
                (StudyDB.id == report_id) | (StudyDB.case_id == report_id) | (StudyDB.case_id == target_case_id),
                StudyDB.status == "UNCLAIMED"
            )
        )
        .values(
            claimed_by=claim_req.doctorId,
            claimed_by_name=claim_req.doctorName,
            status="CLAIMED"
        )
    )
    result = db.execute(stmt)
    db.commit()

    if result.rowcount == 0:
        # Atomic conditional update affected 0 rows because study is already claimed or legacy ID
        current_study = db.query(StudyDB).filter(
            (StudyDB.id == report_id) | (StudyDB.case_id == report_id) | (StudyDB.case_id == target_case_id)
        ).first()
        if current_study and current_study.status == "CLAIMED":
            if current_study.claimed_by != claim_req.doctorId:
                claimant = current_study.claimed_by_name or "another doctor"
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Study already claimed by {claimant}."
                )

        # Legacy ReportDB check if report_id was a legacy case ID.
        legacy_report = db.query(ReportDB).filter((ReportDB.id == target_case_id) | (ReportDB.id == report_id)).with_for_update().first()
        if not legacy_report and not current_study:
            raise HTTPException(status_code=404, detail="Study not found")

        if legacy_report:
            meta = legacy_report.metadata_ or {}
            if meta.get("claimStatus") == "CLAIMED" and meta.get("claimedByDoctorId") != claim_req.doctorId:
                claimant = meta.get("claimedByDoctorName", "another doctor")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Study already claimed by {claimant}."
                )

            legacy_stmt = (
                update(ReportDB)
                .where(and_((ReportDB.id == target_case_id) | (ReportDB.id == report_id), ReportDB.status != "Completed"))
                .values(
                    assigned_doctor_id=claim_req.doctorId,
                    assigned_doctor_name=claim_req.doctorName,
                    status="In Review"
                )
            )
            legacy_res = db.execute(legacy_stmt)
            if legacy_res.rowcount:
                legacy_meta = dict(legacy_report.metadata_ or {})
                legacy_meta["claimedByDoctorId"] = claim_req.doctorId
                legacy_meta["claimedByDoctorName"] = claim_req.doctorName
                legacy_meta["claimStatus"] = "CLAIMED"
                legacy_report.metadata_ = legacy_meta
            db.commit()

    # Update CaseDB metadata and status
    case_row = db.query(CaseDB).filter((CaseDB.id == target_case_id) | (CaseDB.id == report_id)).first()
    if case_row:
        if case_row.status == "Pending":
            case_row.status = "In Review"
        case_row.claimed_doctor_id = claim_req.doctorId
        case_row.assigned_doctor_id = claim_req.doctorId
        cmeta = dict(case_row.metadata_ or {})
        cmeta["claimedByDoctorId"] = claim_req.doctorId
        cmeta["claimedByDoctorName"] = claim_req.doctorName
        cmeta["claimStatus"] = "CLAIMED"
        cmeta["assignedDoctorId"] = claim_req.doctorId
        cmeta["assignedDoctorName"] = claim_req.doctorName
        case_row.metadata_ = cmeta
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(case_row, "metadata_")
        case_ops.maintain_case_state(db, case_row)
        db.commit()

    # Sync legacy ReportDB metadata for UI compatibility
    report = db.query(ReportDB).filter((ReportDB.id == target_case_id) | (ReportDB.id == report_id)).first()
    if report:
        report.assigned_doctor_id = claim_req.doctorId
        report.assigned_doctor_name = claim_req.doctorName
        if report.status == "Pending":
            report.status = "In Review"
        meta = dict(report.metadata_ or {})
        meta["claimedByDoctorId"] = claim_req.doctorId
        meta["claimedByDoctorName"] = claim_req.doctorName
        meta["claimStatus"] = "CLAIMED"
        report.metadata_ = meta
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(report, "metadata_")

    # Update study_notifications join table: dismiss for other doctors
    all_studies = db.query(StudyDB).filter((StudyDB.case_id == target_case_id) | (StudyDB.id == report_id)).all()
    study_ids = [s.id for s in all_studies] or [report_id, target_case_id]
    db.query(StudyNotificationDB).filter(
        and_(StudyNotificationDB.study_id.in_(study_ids), StudyNotificationDB.doctor_id == claim_req.doctorId)
    ).update({"dismissed_reason": "accepted_self"}, synchronize_session=False)

    db.query(StudyNotificationDB).filter(
        and_(StudyNotificationDB.study_id.in_(study_ids), StudyNotificationDB.doctor_id != claim_req.doctorId)
    ).update({"dismissed_reason": "accepted_other"}, synchronize_session=False)

    db.commit()

    from app.routers.study_reports import case_studies_ordered, enrich_case_item

    if report:
        db.refresh(report)
        updated_result = db_to_schema(report)
        if case_row:
            studies = case_studies_ordered(db, target_case_id)
            updated_result = enrich_case_item(updated_result, case_row, studies)
    else:
        study = db.query(StudyDB).filter((StudyDB.id == report_id) | (StudyDB.case_id == target_case_id)).first()
        case = db.query(CaseDB).filter(CaseDB.id == study.case_id).first() if study else None
        updated_result = study_to_schema(study, case)
        if case:
            studies = case_studies_ordered(db, case.id)
            updated_result = enrich_case_item(updated_result, case, studies)

    # Broadcast real-time REPORT_CLAIMED event via WebSocket
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    broadcast_report = redact_referral_amount(updated_result, None)
    await manager.broadcast({
        "type": "REPORT_CLAIMED",
        "reportId": target_case_id,
        "claimedByDoctorId": claim_req.doctorId,
        "claimedByDoctorName": claim_req.doctorName,
        "report": broadcast_report
    })

    return redact_referral_amount(updated_result, current_user.role)

@router.post("/{report_id}/reject")
async def reject_report(report_id: str, req: RejectReportRequest, db: Session = Depends(get_db)):
    # Update study_notifications join table setting dismissed_reason = 'rejected' for doctor
    db.query(StudyNotificationDB).filter(
        and_((StudyNotificationDB.study_id == report_id), StudyNotificationDB.doctor_id == req.doctorId)
    ).update({"dismissed_reason": req.reason or "rejected"})
    db.commit()

    # Broadcast notification rejection event so frontend components sync state if needed
    await manager.broadcast({
        "type": "REPORT_REJECTED",
        "reportId": report_id,
        "doctorId": req.doctorId,
    })

    return {"status": "success", "message": f"Report {report_id} notification rejected by doctor {req.doctorId}"}

class CaseDetailsUpdate(BaseModel):
    fullName: Optional[str] = None
    centerPatientId: Optional[str] = None
    age: Optional[int] = None
    ageUnit: Optional[str] = None
    gender: Optional[str] = None
    phone: Optional[str] = None
    referringPhysicianName: Optional[str] = None
    referralAmount: Optional[int] = None
    referralAmountClear: Optional[bool] = None
    clinicalNotes: Optional[str] = None
    isUrgent: Optional[bool] = None
    isPortable: Optional[bool] = None
    # Study date (DD-MM-YYYY or YYYY-MM-DD), stored in cases.study_date
    studyDate: Optional[str] = None
    # Per-study dates {studyId: date}, stored in studies.metadata.studyDate
    studyDates: Optional[dict] = None
    # Extra scan images (stored file paths from /files/upload, or data: URLs)
    addImages: Optional[List[str]] = None


def _report_item(db: Session, case_id: str) -> Optional[dict]:
    try:
        from app.routers.study_reports import case_studies_ordered, enrich_case_item
    except ImportError:
        from app.routers.study_reports import case_studies_ordered, enrich_case_item
    rep = db.query(ReportDB).filter(ReportDB.id == case_id).first()
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first()
    if not case and not rep:
        return None
    if rep:
        item = db_to_schema(rep)
    else:
        item = case_to_schema(case)
    if case:
        item = enrich_case_item(item, case, case_studies_ordered(db, case_id))
    return item


@router.patch("/{report_id}")
async def update_case_details(
    report_id: str,
    body: CaseDetailsUpdate,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(get_current_user),
):
    """Edit a patient record's details (row Edit action).
    * Super Admin: applied at once.
    * Centre login (Reports = write for the case's centre) and Manager: staged as
      UPDATE_CASE for Super Admin approval (202); nothing changes until it is approved.
    * Doctor / others: 403.
    Centre, modality and body parts are not editable (they drive studies and billing).
    Every applied edit is written to the case's activity thread (Chat)."""
    # MGRPERM:update_case_details
    require_manager_perm(current_user, "reports", "write")
    case_id = case_ops.resolve_case_id(db, report_id)
    case = db.query(CaseDB).filter(CaseDB.id == case_id).first() if case_id else None
    if not case:
        raise HTTPException(status_code=404, detail="Patient record not found")
    role = current_user.role
    # Doctors cannot edit Completed cases; centre can (staged for Super Admin approval).
    if role == "DOCTOR" and _is_completed_locked(case):
        raise HTTPException(status_code=403, detail=COMPLETED_LOCK_DETAIL)
    if role == "CENTER":
        access_svc.require_center_perm(db, current_user, case.radiology_center_id, "reports", "write")
    elif role not in ("SUPER_ADMIN", "MANAGER"):
        raise HTTPException(status_code=403, detail="You are not allowed to edit patient records")

    raw = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    if role != "SUPER_ADMIN":
        raw.pop("referralAmount", None)
        raw.pop("referralAmountClear", None)
    try:
        details = case_ops.clean_case_details(raw)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    add_images = [i for i in (body.addImages or []) if isinstance(i, str) and i.strip()]
    before = case_ops.case_details_snapshot(case)
    changes = case_ops.changed_fields(before, details)
    if not changes and not add_images:
        try:
            from app.referrals import redact_referral_amount
        except ImportError:
            from app.referrals import redact_referral_amount
        return {"updated": False, "message": "No changes", "report": redact_referral_amount(_report_item(db, case.id), current_user.role)}

    if role in ("MANAGER", "CENTER"):
        try:
            from app.routers.approvals import create_pending_approval, announce_pending_approval, pending_response
        except ImportError:
            from app.routers.approvals import create_pending_approval, announce_pending_approval, pending_response
        staged_images = case_ops.store_added_images(case.id, add_images)
        payload = {**before, **details, "patientNumber": case.patient_number, "id": case.id}
        payload.pop("referralAmount", None)
        payload.pop("referralAmountClear", None)
        new_date = details.get("studyDate")
        if not new_date and isinstance(details.get("studyDates"), dict) and details.get("studyDates"):
            dated = set(details["studyDates"].values())
            if len(dated) == 1:
                new_date = next(iter(dated))
        if new_date and ("studyDate" in changes or "studyDates" in changes):
            payload["studyDate"] = case_ops.normalize_study_date(new_date)
            payload["uploadedAt"] = case_ops.shift_timestamp_to_study_date(before.get("uploadedAt"), new_date)
            payload["completedAt"] = (
                case_ops.shift_timestamp_to_study_date(before.get("completedAt"), new_date)
                if before.get("completedAt") else None
            )
            payload["reportDate"] = case_ops.study_date_iso(new_date)
        if staged_images:
            payload["addImages"] = staged_images
        appr = create_pending_approval(
            db, current_user, action_type="UPDATE_CASE", entity_type="case", entity_id=case.id, payload=payload,
        )
        data = await announce_pending_approval(db, appr, current_user)
        return pending_response(data, "Edit sent to the Super Admin for review. It will show once approved (In Review).")

    before, applied, added = case_ops.apply_case_details(db, case, details, add_images)
    if any(key in applied for key in ("referralAmount", "referralAmountClear", "referringPhysicianName")):
        try:
            from app import billing as billing_svc
        except ImportError:
            from app import billing as billing_svc
        try:
            billing_svc.refresh_referral_payout_for_case(db, case.id)
        except ValueError as be:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(be))
    case_ops.add_edit_note(db, case, current_user, case_ops.describe_changes(before, applied, added))
    db.commit()
    item = _report_item(db, case.id)
    try:
        from app.referrals import redact_referral_amount
    except ImportError:
        from app.referrals import redact_referral_amount
    await manager.broadcast({"type": "CASE_UPDATED", "reportId": case.id, "caseId": case.id, "report": redact_referral_amount(item, None)})
    return {"updated": True, "changes": applied, "addedImages": added, "report": redact_referral_amount(item, current_user.role)}


@router.delete("/{report_id}", status_code=204)
async def delete_report(
    report_id: str,
    db: Session = Depends(get_db),
    current_user: UserDB = Depends(require_roles("SUPER_ADMIN", "MANAGER")),
):
    """Only Super Admin and Manager may delete.
    * Super Admin: the case and all its dependent rows are removed at once
      (billing lines and files on disk are kept).
    * Manager: staged as DELETE_CASE for Super Admin approval (202)."""
    # MGRPERM:delete_report
    require_manager_perm(current_user, "reports", "delete")
    case_id = case_ops.resolve_case_id(db, report_id)
    if not case_id:
        raise HTTPException(status_code=404, detail="Patient record not found")
    if current_user.role == "MANAGER":
        try:
            from app.routers.approvals import (
                create_pending_approval, announce_pending_approval, pending_response, _snapshot_case,
            )
        except ImportError:
            from app.routers.approvals import (
                create_pending_approval, announce_pending_approval, pending_response, _snapshot_case,
            )
        appr = create_pending_approval(
            db, current_user, action_type="DELETE_CASE", entity_type="case", entity_id=case_id,
            payload=_snapshot_case(case_id, db) or {"id": case_id},
        )
        data = await announce_pending_approval(db, appr, current_user)
        return pending_response(data, "Delete request sent to the Super Admin for approval.")
    case_ops.delete_case_cascade(db, case_id)
    db.commit()
    await manager.broadcast({"type": "CASE_DELETED", "reportId": case_id, "caseId": case_id})
    return None
