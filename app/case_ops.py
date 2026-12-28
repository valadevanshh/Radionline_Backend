"""Case-level operations shared by the reports router and the approvals flow:
proper delete (every dependent row) and the patient-details edit."""
import logging
from app.names import clean_dr
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.attributes import flag_modified

try:
    from app.models import (
        CaseDB, StudyDB, StudyImageDB, StudyNotificationDB, ReportDB, ReportCommentDB,
        ReportPublicLinkDB, ImageAnnotationDB, UserNotificationDB, UserDB, CaseAssignedDoctorDB,
    )
    from app import storage as file_storage
except ImportError:
    from app.models import (
        CaseDB, StudyDB, StudyImageDB, StudyNotificationDB, ReportDB, ReportCommentDB,
        ReportPublicLinkDB, ImageAnnotationDB, UserNotificationDB, UserDB, CaseAssignedDoctorDB,
    )
    from app import storage as file_storage

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def generate_patient_number(db: Session, attempts: int = 25) -> str:
    """Random 7-digit Patient ID (1000000-9999999) not used by any case / legacy report.
    No unique constraint on patient_number, so this is check-then-insert (9M values; a
    clash needs two uploads drawing the same number in the same instant)."""
    for _ in range(attempts):
        candidate = str(secrets.randbelow(9_000_000) + 1_000_000)
        taken = (
            db.query(CaseDB.id).filter(CaseDB.patient_number == candidate).first()
            or db.query(ReportDB.id).filter(ReportDB.patient_number == candidate).first()
        )
        if not taken:
            return candidate
    raise RuntimeError("Could not allocate a unique Patient ID")


def resolve_patient_number(db: Session, supplied: Optional[str], existing: Optional[str] = None,
                           is_new: bool = True) -> str:
    """Patient IDs are server-assigned: a new case always gets a fresh 7-digit Patient ID
    (any client-supplied value is ignored); an existing case keeps its stored value."""
    if not is_new:
        if existing:
            return existing
        val = (supplied or "").strip()
        return val[:100] if val and not _UUID_RE.match(val) else generate_patient_number(db)
    return generate_patient_number(db)

# Patient details a centre / admin may correct after upload. Centre, modality and
# body parts are NOT editable here: they drive the per-study rows and billing.
EDITABLE_CASE_FIELDS = (
    "fullName", "centerPatientId", "age", "ageUnit", "gender", "phone",
    "referringPhysicianName", "referralAmount", "referralAmountClear", "clinicalNotes", "isUrgent", "isPortable", "studyDate",
)
FIELD_LABELS = {
    "fullName": "Name", "centerPatientId": "Centre patient ID", "age": "Age", "ageUnit": "Age unit",
    "gender": "Gender", "phone": "Phone",
    "referringPhysicianName": "Referring doctor", "referralAmount": "Referral amount",
    "referralAmountClear": "Referral amount", "clinicalNotes": "Clinical notes",
    "isUrgent": "Urgent", "isPortable": "Portable", "studyDate": "Study date",
}
GENDERS = ("Male", "Female", "Other")
AGE_UNITS = ("Years", "Months", "Days")


def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"


def resolve_case_id(db: Session, any_id: str) -> Optional[str]:
    """Case id for a case id, a legacy report id or a study id."""
    if db.query(CaseDB.id).filter(CaseDB.id == any_id).first():
        return any_id
    st = db.query(StudyDB).filter(StudyDB.id == any_id).first()
    if st:
        return st.case_id
    if db.query(ReportDB.id).filter(ReportDB.id == any_id).first():
        return any_id
    return None


def delete_case_cascade(db: Session, case_id: str) -> dict:
    """Soft-delete a patient case. Does NOT commit.

    The case is marked deleted_at so it disappears from live lists. Studies,
    images, annotations, invoice lines and files on disk are kept for history.
    """
    try:
        from app.soft_delete import soft_delete_case
    except ImportError:
        from app.soft_delete import soft_delete_case
    return soft_delete_case(db, case_id)


def case_details_snapshot(case: CaseDB) -> dict:
    meta = case.metadata_ or {}
    return {
        "fullName": case.full_name,
        "centerPatientId": meta.get("centerPatientId") or "",
        "age": case.age,
        "ageUnit": meta.get("ageUnit") or "Years",
        "gender": case.gender,
        "phone": case.phone,
        "referringPhysicianName": clean_dr(case.referring_physician_name),
        "referralAmount": meta.get("referralAmountOverride"),
        "clinicalNotes": meta.get("clinicalNotes"),
        "isUrgent": bool(case.is_urgent) if case.is_urgent is not None else bool(meta.get("isUrgent")),
        "isPortable": bool(meta.get("isPortable")),
        "studyDate": case.study_date,
        "studyDates": _study_dates_snapshot(case),
        "studyLabels": _study_labels(case),
        "uploadedAt": case.created_at,
        "completedAt": _case_completed_at(case),
        "reportDate": _case_report_date(case),
    }


def _study_labels(case: CaseDB) -> dict:
    sess = object_session(case)
    if sess is None:
        return {}
    return {st.id: st.body_part for st in sess.query(StudyDB).filter(StudyDB.case_id == case.id).all()}


def _study_dates_snapshot(case: CaseDB) -> dict:
    """{studyId: date} using each study's own date, else the case date."""
    sess = object_session(case)
    if sess is None:
        return {}
    rows = sess.query(StudyDB).filter(StudyDB.case_id == case.id).all()
    return {st.id: (st.metadata_ or {}).get("studyDate") or case.study_date for st in rows}


def study_date_iso(dmy: str) -> str:
    """DD-MM-YYYY -> YYYY-MM-DD."""
    d, m, y = normalize_study_date(dmy).split("-")
    return f"{y}-{m}-{d}"


_IST = timezone(timedelta(hours=5, minutes=30))


def shift_timestamp_to_study_date(value, dmy: str):
    """Move a stored timestamp onto the study date in IST and keep the clock time."""
    if value is None or str(value).strip() == "":
        return value
    raw = str(value).strip()
    core = raw[:-1] if raw.endswith("Z") or raw.endswith("z") else raw
    try:
        dt = datetime.fromisoformat(core)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(_IST)
    day, month, year = [int(part) for part in normalize_study_date(dmy).split("-")]
    shifted = local.replace(year=year, month=month, day=day).astimezone(timezone.utc)
    out = shifted.replace(tzinfo=None).isoformat()
    if shifted.microsecond == 0 and out.endswith(".000000"):
        out = out[:-7]
    return out + "Z"


def _studies_for(case: CaseDB):
    sess = object_session(case)
    if sess is None:
        return []
    return sess.query(StudyDB).filter(StudyDB.case_id == case.id).all()


def _case_completed_at(case: CaseDB):
    signed = [st.signed_at for st in _studies_for(case) if st.signed_at]
    return max(signed) if signed else None


def _study_report_date_value(study) -> Optional[str]:
    meta = study.metadata_ or {}
    if meta.get("reportDate"):
        return str(meta.get("reportDate"))[:10]
    signed = getattr(study, "signed_at", None)
    if not signed:
        return None
    raw = str(signed).replace("Z", "")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return str(signed)[:10]
    return dt.strftime("%Y-%m-%d")


def _case_report_date(case: CaseDB):
    for st in _studies_for(case):
        value = _study_report_date_value(st)
        if value:
            return value
    return None


def normalize_study_date(value) -> str:
    """Study date as DD-MM-YYYY (the format uploads already use). Accepts YYYY-MM-DD, DD-MM-YYYY or DD/MM/YYYY."""
    import re
    from datetime import date
    s = str(value or "").strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", s)
        if not m:
            raise ValueError("Study date must be a valid date")
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        date(y, mo, d)
    except ValueError:
        raise ValueError("Study date must be a valid date")
    return f"{d:02d}-{mo:02d}-{y:04d}"


def clean_case_details(raw: dict) -> dict:
    """Validate / normalise an edit request. Only EDITABLE_CASE_FIELDS that were sent."""
    out = {}
    for k in EDITABLE_CASE_FIELDS:
        if k not in raw or raw[k] is None:
            continue
        v = raw[k]
        if k == "fullName":
            v = " ".join(str(v).split()).upper()
            if not v:
                raise ValueError("Patient name is required")
            v = v[:255]
        elif k == "centerPatientId":
            v = str(v).strip()[:40]
        elif k == "age":
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError("Age must be a whole number")
            if v < 0 or v > 150:
                raise ValueError("Age must be between 0 and 150")
        elif k == "ageUnit":
            v = str(v).strip().title()
            if v not in AGE_UNITS:
                raise ValueError("Age unit must be Years, Months or Days")
        elif k == "gender":
            v = str(v).strip().title()
            if v not in GENDERS:
                raise ValueError("Gender must be Male, Female or Other")
        elif k == "phone":
            v = str(v).strip()[:50]
        elif k == "referringPhysicianName":
            v = " ".join(str(v).split()).upper()[:255]
        elif k == "referralAmount":
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValueError("Referral amount must be a whole number")
            if v < 0 or v > 1000000:
                raise ValueError("Referral amount must be between 0 and 1000000")
        elif k == "referralAmountClear":
            v = bool(v)
            if not v:
                continue
        elif k == "clinicalNotes":
            v = str(v)
        elif k in ("isUrgent", "isPortable"):
            v = bool(v)
        elif k == "studyDate":
            v = normalize_study_date(v)
        out[k] = v
    sd = raw.get("studyDates")
    if isinstance(sd, dict) and sd:
        out["studyDates"] = {str(sid)[:100]: normalize_study_date(v) for sid, v in sd.items() if v}
    return out


def changed_fields(before: dict, details: dict) -> dict:
    out = {}
    for k, v in details.items():
        if k == "studyDates":
            prev = before.get("studyDates") or {}
            diff = {sid: d for sid, d in (v or {}).items() if sid in prev and prev.get(sid) != d}
            if diff:
                out[k] = diff
        elif k == "referralAmountClear":
            if v and before.get("referralAmount") is not None:
                out[k] = v
        elif before.get(k) != v:
            out[k] = v
    return out


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if v is None or v == "":
        return "-"
    s = " ".join(str(v).split())
    return s if len(s) <= 60 else s[:57] + "..."


def describe_changes(before: dict, changes: dict, added_images: int = 0) -> str:
    parts = []
    for k, v in changes.items():
        if k == "studyDates":
            prev = before.get("studyDates") or {}
            for sid, d in v.items():
                parts.append(f"Study date ({(before.get('studyLabels') or {}).get(sid, sid)}): {_fmt(prev.get(sid))} -> {_fmt(d)}")
            continue
        if k in ("referralAmount", "referralAmountClear"):
            # The case chat is visible to the centre and the doctor. The amount stays Super Admin only.
            parts.append("Referral amount updated")
            continue
        parts.append(f"{FIELD_LABELS.get(k, k)}: {_fmt(before.get(k))} -> {_fmt(v)}")
    if "studyDate" in changes or "studyDates" in changes:
        parts.append("Uploaded date, completed date and report date follow the new date")
    if added_images:
        parts.append(f"{added_images} image(s) added")
    return "; ".join(parts)


def store_added_images(case_id: str, images: Optional[list]) -> list:
    """Store extra scan images for an existing case. Every data: URL gets a unique file
    name (the upload-time names uploads-1, uploads-2 ... must never be overwritten);
    already-stored paths are kept as they are."""
    out = []
    for img in images or []:
        if not isinstance(img, str) or not img.strip():
            continue
        stored = file_storage.materialize_media_reference(
            img.strip(), category="cases", entity_id=case_id, subfolder="uploads",
            filename_hint=f"added-{uuid.uuid4().hex[:16]}",
        )
        if stored and stored not in out:
            out.append(stored)
    return out


# Patient fields that, when changed on a SIGNED study, append to metadata.reportHistory.
_HISTORY_FIELDS = ("fullName", "age", "gender", "centerPatientId", "clinicalNotes")


def apply_case_details(
    db: Session,
    case: CaseDB,
    details: dict,
    add_images: Optional[list] = None,
    actor: Optional[UserDB] = None,
) -> Tuple[dict, dict, int]:
    """Write the patient-details edit onto the case, its studies and the legacy report row.
    Returns (before, changes, number_of_images_added). Does NOT commit.
    Invoice line snapshots are never modified."""
    before = case_details_snapshot(case)
    changes = changed_fields(before, details)
    stored_images = store_added_images(case.id, add_images)

    report = db.query(ReportDB).filter(ReportDB.id == case.id).first()
    studies = db.query(StudyDB).filter(StudyDB.case_id == case.id).all()

    def _apply_meta(meta: dict) -> dict:
        meta = dict(meta or {})
        if "ageUnit" in changes:
            meta["ageUnit"] = changes["ageUnit"]
        if "clinicalNotes" in changes:
            meta["clinicalNotes"] = changes["clinicalNotes"]
        if "isUrgent" in changes:
            meta["isUrgent"] = changes["isUrgent"]
        if "isPortable" in changes:
            meta["isPortable"] = changes["isPortable"]
        if "centerPatientId" in changes:
            meta["centerPatientId"] = changes["centerPatientId"]
        if stored_images:
            ups = list(meta.get("uploadedImages") or [])
            snaps = list(meta.get("dicomSnapshots") or [])
            for img in stored_images:
                if img not in ups:
                    ups.append(img)
                if img not in snaps:
                    snaps.append(img)
            meta["uploadedImages"] = ups
            meta["dicomSnapshots"] = snaps
        return meta

    for row in [case] + ([report] if report else []):
        if "fullName" in changes:
            row.full_name = changes["fullName"]
        if "age" in changes:
            row.age = changes["age"]
        if "gender" in changes:
            row.gender = changes["gender"]
        if "phone" in changes:
            row.phone = changes["phone"]
        if "referringPhysicianName" in changes:
            row.referring_physician_name = changes["referringPhysicianName"]
        if "referralAmountClear" in changes or "referralAmount" in changes:
            meta = dict(row.metadata_ or {})
            if changes.get("referralAmountClear"):
                meta.pop("referralAmountOverride", None)
            elif "referralAmount" in changes:
                meta["referralAmountOverride"] = changes["referralAmount"]
            row.metadata_ = meta
        if "isUrgent" in changes:
            row.is_urgent = changes["isUrgent"]
        if "studyDate" in changes:
            row.study_date = changes["studyDate"]
            row.created_at = shift_timestamp_to_study_date(row.created_at, changes["studyDate"])
            meta = dict(row.metadata_ or {})
            meta["reportDate"] = study_date_iso(changes["studyDate"])
            row.metadata_ = meta
        row.metadata_ = _apply_meta(row.metadata_)
        flag_modified(row, "metadata_")

    study_date_changes = dict(changes.get("studyDates") or {})
    if "studyDate" in changes:
        for st in studies:
            study_date_changes.setdefault(st.id, changes["studyDate"])
    elif study_date_changes and len(set(study_date_changes.values())) == 1 and len(study_date_changes) == len(studies):
        only = next(iter(study_date_changes.values()))
        case.study_date = only
        case.created_at = shift_timestamp_to_study_date(case.created_at, only)
        if report:
            report.study_date = only
            report.created_at = shift_timestamp_to_study_date(report.created_at, only)
    if "referringPhysicianName" in changes:
        try:
            from app import referrals as referral_svc
        except ImportError:
            from app import referrals as referral_svc
        referral_svc.sync_case_referral_person(db, case)

    now = _now_iso()
    history_field_changes = {k: changes[k] for k in _HISTORY_FIELDS if k in changes}
    for st in studies:
        new_study_date = study_date_changes.get(st.id)
        if new_study_date:
            smeta = dict(st.metadata_ or {})
            smeta["studyDate"] = new_study_date
            # Report date follows the patient date, including a date the doctor had edited.
            smeta["reportDate"] = study_date_iso(new_study_date)
            st.metadata_ = smeta
            flag_modified(st, "metadata_")
            st.created_at = shift_timestamp_to_study_date(st.created_at, new_study_date)
            if st.signed_at:
                st.signed_at = shift_timestamp_to_study_date(st.signed_at, new_study_date)
            for img in db.query(StudyImageDB).filter(StudyImageDB.study_id == st.id).all():
                img.created_at = shift_timestamp_to_study_date(img.created_at, new_study_date)
        if "isUrgent" in changes:
            st.is_urgent = changes["isUrgent"]

        # Before overwriting clinical notes on a signed study, record PATIENT_DETAILS_EDIT
        if history_field_changes and (st.report_status or "PENDING") == "SIGNED":
            hist_changes = {}
            for field, new_val in history_field_changes.items():
                if field == "clinicalNotes":
                    old_val = st.clinical_notes if st.clinical_notes is not None else before.get("clinicalNotes")
                else:
                    old_val = before.get(field)
                if old_val != new_val:
                    hist_changes[field] = [old_val, new_val]
            if hist_changes:
                smeta = dict(st.metadata_ or {})
                history = list(smeta.get("reportHistory") or [])
                history.append({
                    "event": "PATIENT_DETAILS_EDIT",
                    "at": now,
                    "by": (actor.name if actor is not None else None) or (actor.email if actor is not None else None),
                    "changes": hist_changes,
                })
                smeta["reportHistory"] = history
                st.metadata_ = smeta
                flag_modified(st, "metadata_")

        if "clinicalNotes" in changes:
            st.clinical_notes = changes["clinicalNotes"]
        if stored_images:
            existing = {r[0] for r in db.query(StudyImageDB.image_url).filter(StudyImageDB.study_id == st.id).all()}
            for img in stored_images:
                if img in existing:
                    continue
                db.add(StudyImageDB(
                    id=f"img-{uuid.uuid4().hex}",
                    study_id=st.id, image_url=img, image_type="uploaded", created_at=now,
                ))
    return before, changes, len(stored_images)


def add_edit_note(db: Session, case: CaseDB, user: Optional[UserDB], text: str) -> None:
    """Audit line in the case's activity thread (shown in Chat). Does NOT commit."""
    if not text:
        return
    # Stamp `by` onto any PATIENT_DETAILS_EDIT history rows that were just appended
    # without an actor (apply_case_details callers may omit the optional actor arg).
    if user is not None:
        by_name = user.name or user.email
        for st in db.query(StudyDB).filter(StudyDB.case_id == case.id).all():
            smeta = dict(st.metadata_ or {})
            history = list(smeta.get("reportHistory") or [])
            changed = False
            for entry in history:
                if (
                    isinstance(entry, dict)
                    and entry.get("event") == "PATIENT_DETAILS_EDIT"
                    and not entry.get("by")
                ):
                    entry["by"] = by_name
                    changed = True
            if changed:
                smeta["reportHistory"] = history
                st.metadata_ = smeta
                flag_modified(st, "metadata_")
    studies = db.query(StudyDB.id).filter(StudyDB.case_id == case.id).first()
    db.add(ReportCommentDB(
        case_id=case.id,
        study_id=studies[0] if studies else None,
        author_user_id=user.id if user is not None else None,
        author_role=(user.role if user is not None else "SYSTEM") or "SYSTEM",
        author_name=(user.name if user is not None else "System") or "System",
        kind="EDIT",
        body=f"Patient details updated. {text}"[:4000],
        created_at=_now_iso(),
    ))


def maintain_case_state(
    db: Session,
    case: CaseDB,
    studies: Optional[list] = None,
    assigned_doctor_ids: Optional[list] = None,
) -> None:
    """Keep maintained columns (is_partial, claimed_doctor_id, assigned_doctor_id)
    and case_assigned_doctors in sync across every code path.
    """
    if studies is None:
        studies = db.query(StudyDB).filter(StudyDB.case_id == case.id).all()

    # 1. Update is_partial
    # Count a study as signed the same way the row flag does (report_status='SIGNED' or status='Completed')
    signed = sum(
        1 for s in studies
        if (getattr(s, "report_status", None) or "").strip().upper() == "SIGNED"
        or (s.status or "") == "Completed"
    )
    total = len(studies)
    case.is_partial = bool(total > 0 and 0 < signed < total and (case.status or "") != "Completed")

    # 2. Update claimed_doctor_id with strict precedence
    claimed_doc = None
    # (a) If any study is claimed, study owner decides
    for s in studies:
        if s.claimed_by and str(s.claimed_by).strip():
            claimed_doc = str(s.claimed_by).strip()
            break

    # (b) Else if case metadata claimedByDoctorId is set
    cmeta = dict(case.metadata_ or {})
    if not claimed_doc and cmeta.get("claimedByDoctorId"):
        claimed_doc = str(cmeta["claimedByDoctorId"]).strip()

    # (c) Else if report metadata claimedByDoctorId / assigned_doctor_id is claimed
    report = db.query(ReportDB).filter(ReportDB.id == case.id).first()
    if not claimed_doc and report:
        rmeta = dict(report.metadata_ or {})
        if rmeta.get("claimedByDoctorId"):
            claimed_doc = str(rmeta["claimedByDoctorId"]).strip()
        elif (
            report.assigned_doctor_id
            and str(report.assigned_doctor_id).strip()
            and report.assigned_doctor_id != "ALL"
            and report.status in ("In Review", "CLAIMED", "Completed")
        ):
            claimed_doc = str(report.assigned_doctor_id).strip()

    case.claimed_doctor_id = claimed_doc

    # 3. Update assigned_doctor_id
    if cmeta.get("assignedDoctorId"):
        case.assigned_doctor_id = str(cmeta["assignedDoctorId"]).strip()
    elif report and report.assigned_doctor_id:
        case.assigned_doctor_id = str(report.assigned_doctor_id).strip()

    # 4. Sync case_assigned_doctors
    assigned_list = []
    if assigned_doctor_ids is None:
        assigned_doctor_ids = cmeta.get("assignedDoctorIds")
        if assigned_doctor_ids is None and report:
            assigned_doctor_ids = (report.metadata_ or {}).get("assignedDoctorIds")

    if isinstance(assigned_doctor_ids, list):
        assigned_list.extend(str(d).strip() for d in assigned_doctor_ids if d and str(d).strip())
    elif isinstance(assigned_doctor_ids, str) and assigned_doctor_ids.strip():
        assigned_list.append(assigned_doctor_ids.strip())

    # If case has an explicit assignedDoctorId in cmeta (and not "ALL"), ensure it is in assigned_list
    case_assigned_doc = cmeta.get("assignedDoctorId")
    if case_assigned_doc and str(case_assigned_doc).strip() and str(case_assigned_doc).strip() != "ALL":
        doc_str = str(case_assigned_doc).strip()
        if doc_str not in assigned_list:
            assigned_list.append(doc_str)

    try:
        db.query(CaseAssignedDoctorDB).filter(CaseAssignedDoctorDB.case_id == case.id).delete()
        for doc_id in assigned_list:
            db.add(CaseAssignedDoctorDB(case_id=case.id, doctor_id=doc_id))
    except Exception as e:
        logger.warning("Could not sync case_assigned_doctors for %s: %s", case.id, e)
