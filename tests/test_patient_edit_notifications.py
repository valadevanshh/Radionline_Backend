"""Patient-edit history, invoice immutability, and notification filters (isolated SQLite)."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest

TEMP = tempfile.TemporaryDirectory(prefix="patient-edit-notifs-", ignore_cleanup_errors=True)
os.environ.update({
    "DATABASE_URL": "sqlite:///" + (Path(TEMP.name) / "test.db").as_posix(),
    "ALLOW_SQLITE_FALLBACK": "false",
    "ENVIRONMENT": "development",
    "FILE_STORAGE_TRANSPORT": "local",
    "FILE_STORAGE_ROOT": str(Path(TEMP.name) / "files"),
    "JWT_SECRET": "isolated-patient-edit-notifs-secret",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.orm import Session
from app.database import Base, engine
from app.models import (
    CaseDB,
    InvoiceDB,
    InvoiceLineItemDB,
    StudyDB,
    UserDB,
    UserNotificationDB,
)
from app import case_ops
from app.notifications import notify_report_updated, create_for_users
from app.routers.notifications import list_my_notifications

assert engine.dialect.name == "sqlite"
assert str(Path(TEMP.name)).replace("\\", "/") in str(engine.url).replace("\\", "/")
Base.metadata.create_all(engine)


class PatientEditNotificationsTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection)

        self.admin = UserDB(email="sa@edit.test", name="Super Admin", role="SUPER_ADMIN", metadata_={})
        self.center_user = UserDB(
            email="center@edit.test",
            name="Centre User",
            role="CENTER",
            metadata_={"centerId": "center-edit"},
        )
        self.doctor = UserDB(
            email="doc@edit.test",
            name="Doctor Edit",
            role="DOCTOR",
            metadata_={"doctorId": "doctor-edit"},
        )
        self.db.add_all([self.admin, self.center_user, self.doctor])
        self.db.flush()

        self.case = CaseDB(
            id="case-edit",
            patient_number="1000001",
            full_name="ORIGINAL NAME",
            age=40,
            gender="Male",
            phone="",
            radiology_center_id="center-edit",
            radiology_center_name="Edit Centre",
            referring_physician_id="ref-edit",
            referring_physician_name="DR REF",
            status="Completed",
            study_date="22-11-2026",
            created_at="2026-11-22T00:00:00Z",
            metadata_={"centerPatientId": "CTR-OLD", "clinicalNotes": "Old history", "ageUnit": "Years"},
        )
        self.study = StudyDB(
            id="study-edit",
            case_id=self.case.id,
            body_part="CHEST PA",
            modality="X-Ray",
            report_status="SIGNED",
            clinical_notes="Old history",
            created_at="2026-11-22T00:00:00Z",
            signed_at="2026-11-22T01:00:00Z",
            metadata_={},
        )
        self.db.add_all([self.case, self.study])

        unpaid = InvoiceDB(
            id="inv-unpaid",
            party_type="center",
            party_id="center-edit",
            party_name="Edit Centre",
            billing_period="2026-11",
            status="pending",
            locked=False,
            total_amount=100,
            created_at="2026-11-22T00:00:00Z",
            updated_at="2026-11-22T00:00:00Z",
        )
        paid = InvoiceDB(
            id="inv-paid",
            party_type="center",
            party_id="center-edit",
            party_name="Edit Centre",
            billing_period="2026-10",
            status="paid",
            locked=True,
            total_amount=100,
            created_at="2026-10-22T00:00:00Z",
            updated_at="2026-10-22T00:00:00Z",
        )
        self.line_unpaid = InvoiceLineItemDB(
            id="line-unpaid",
            invoice_id=unpaid.id,
            billing_event_id="evt-1",
            case_id=self.case.id,
            study_id=self.study.id,
            study_index=1,
            service_date="22-11-2026",
            description="CHEST PA",
            patient_number="1000001",
            patient_name="ORIGINAL NAME",
            unit_amount=100,
            quantity=1,
            amount=100,
            created_at="2026-11-22T00:00:00Z",
        )
        self.line_paid = InvoiceLineItemDB(
            id="line-paid",
            invoice_id=paid.id,
            billing_event_id="evt-2",
            case_id=self.case.id,
            study_id=self.study.id,
            study_index=1,
            service_date="22-10-2026",
            description="CHEST PA",
            patient_number="1000001",
            patient_name="ORIGINAL NAME",
            unit_amount=100,
            quantity=1,
            amount=100,
            created_at="2026-10-22T00:00:00Z",
        )
        self.db.add_all([unpaid, paid, self.line_unpaid, self.line_paid])
        self.db.flush()

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def test_invoice_lines_unchanged_after_patient_edit(self):
        case_ops.apply_case_details(
            self.db,
            self.case,
            {"fullName": "NEW NAME", "age": 41, "gender": "Female"},
            actor=self.admin,
        )
        self.db.flush()
        unpaid = self.db.query(InvoiceLineItemDB).filter_by(id="line-unpaid").one()
        paid = self.db.query(InvoiceLineItemDB).filter_by(id="line-paid").one()
        self.assertEqual(unpaid.patient_name, "ORIGINAL NAME")
        self.assertEqual(paid.patient_name, "ORIGINAL NAME")
        self.assertEqual(self.case.full_name, "NEW NAME")

    def test_report_history_patient_details_edit(self):
        before_notes = self.study.clinical_notes
        case_ops.apply_case_details(
            self.db,
            self.case,
            {
                "fullName": "AMENDED NAME",
                "age": 45,
                "gender": "Female",
                "centerPatientId": "CTR-NEW",
                "clinicalNotes": "New history",
            },
        )
        # Production path: apply without actor, then add_edit_note stamps `by`
        case_ops.add_edit_note(self.db, self.case, self.admin, "Name: ORIGINAL NAME -> AMENDED NAME")
        self.db.flush()
        self.db.refresh(self.study)
        history = list((self.study.metadata_ or {}).get("reportHistory") or [])
        self.assertTrue(history)
        entry = history[-1]
        self.assertEqual(entry["event"], "PATIENT_DETAILS_EDIT")
        self.assertEqual(entry["by"], "Super Admin")
        self.assertIn("at", entry)
        changes = entry["changes"]
        self.assertEqual(changes["fullName"], ["ORIGINAL NAME", "AMENDED NAME"])
        self.assertEqual(changes["age"], [40, 45])
        self.assertEqual(changes["gender"], ["Male", "Female"])
        self.assertEqual(changes["centerPatientId"], ["CTR-OLD", "CTR-NEW"])
        self.assertEqual(changes["clinicalNotes"], [before_notes, "New history"])
        self.assertEqual(self.study.clinical_notes, "New history")

    def test_report_updated_notifies_centre_once_not_super_admin(self):
        for _ in range(3):
            asyncio.run(
                notify_report_updated(self.db, self.case, self.doctor, "CHEST PA")
            )
        center_rows = (
            self.db.query(UserNotificationDB)
            .filter(
                UserNotificationDB.user_id == self.center_user.id,
                UserNotificationDB.kind == "REPORT_UPDATED",
                UserNotificationDB.case_id == self.case.id,
            )
            .all()
        )
        admin_rows = (
            self.db.query(UserNotificationDB)
            .filter(
                UserNotificationDB.user_id == self.admin.id,
                UserNotificationDB.kind == "REPORT_UPDATED",
            )
            .all()
        )
        self.assertEqual(len(center_rows), 1)
        self.assertEqual(len(admin_rows), 0)
        self.assertIsNone(center_rows[0].read_at)

    def test_notification_list_filters(self):
        create_for_users(
            self.db,
            [self.admin.id],
            kind="APPROVAL_REQUEST",
            title="Approval A",
            body="one",
            case_id="case-a",
            link="/dashboard/approvals",
            actor=self.center_user,
        )
        create_for_users(
            self.db,
            [self.admin.id],
            kind="CASE_MESSAGE",
            title="Message B",
            body="two",
            case_id="case-b",
            link="/dashboard/workspace/case-b",
            actor=self.center_user,
        )
        create_for_users(
            self.db,
            [self.admin.id],
            kind="APPROVAL_RESULT",
            title="Result C",
            body="three",
            case_id="case-c",
            link="/dashboard/approvals",
            actor=None,
        )
        # Mark one read
        msg = (
            self.db.query(UserNotificationDB)
            .filter(UserNotificationDB.kind == "CASE_MESSAGE", UserNotificationDB.user_id == self.admin.id)
            .one()
        )
        msg.read_at = "2026-11-22T12:00:00Z"
        self.db.commit()

        unread = list_my_notifications(
            unread_only=True, kind=None, page=1, limit=50, db=self.db, current_user=self.admin
        )
        self.assertEqual(unread["unread"], 2)
        self.assertEqual(len(unread["items"]), 2)
        self.assertTrue(all(i["readAt"] is None for i in unread["items"]))

        approvals = list_my_notifications(
            unread_only=False,
            kind="APPROVAL_REQUEST,APPROVAL_RESULT",
            page=1,
            limit=50,
            db=self.db,
            current_user=self.admin,
        )
        kinds = {i["kind"] for i in approvals["items"]}
        self.assertEqual(kinds, {"APPROVAL_REQUEST", "APPROVAL_RESULT"})

        page1 = list_my_notifications(
            unread_only=False, kind=None, page=1, limit=2, db=self.db, current_user=self.admin
        )
        page2 = list_my_notifications(
            unread_only=False, kind=None, page=2, limit=2, db=self.db, current_user=self.admin
        )
        self.assertEqual(page1["page"], 1)
        self.assertEqual(page1["limit"], 2)
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(page2["page"], 2)
        self.assertEqual(len(page2["items"]), 1)
        ids = {i["id"] for i in page1["items"]} | {i["id"] for i in page2["items"]}
        self.assertEqual(len(ids), 3)


if __name__ == "__main__":
    unittest.main()
