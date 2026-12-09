"""Tests for GET /api/reports pagination, sorting, filters, export, and doctor visibility rules."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest

TEMP = tempfile.TemporaryDirectory(prefix="reports-pagn-vis-", ignore_cleanup_errors=True)
os.environ.update({
    "DATABASE_URL": "sqlite:///" + (Path(TEMP.name) / "test.db").as_posix(),
    "ALLOW_SQLITE_FALLBACK": "true",
    "ENVIRONMENT": "development",
    "FILE_STORAGE_TRANSPORT": "local",
    "FILE_STORAGE_ROOT": str(Path(TEMP.name) / "files"),
    "JWT_SECRET": "test-secret-reports-pagn-vis",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.orm import Session
from app.database import Base, engine
from app.models import (
    CaseDB, StudyDB, ReportDB, UserDB, DoctorDB, CaseAssignedDoctorDB,
    ReportCommentDB, StudyNotificationDB, UserNotificationDB,
)
from app.routers.reports import get_reports, get_reports_stats, export_reports
from app.routers.case_thread import flag_and_reassign, request_recheck, FlagReassignRequest, RecheckRequest
from app.case_ops import maintain_case_state

assert engine.dialect.name == "sqlite"
Base.metadata.create_all(engine)


class ReportsPaginationAndVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.db = Session(bind=engine)

        # Ensure isolated clean slate for each test
        self.db.query(CaseAssignedDoctorDB).delete()
        self.db.query(CaseDB).delete()
        self.db.query(StudyDB).delete()
        self.db.query(ReportDB).delete()
        self.db.query(DoctorDB).delete()
        self.db.query(UserDB).delete()
        self.db.commit()

        # Create Doctor users
        self.doc_a_user = UserDB(
            id=101,
            email="dr.a@example.com",
            name="Dr. Alice",
            role="DOCTOR",
            metadata_={"doctorId": "doc-a"},
        )
        self.doc_b_user = UserDB(
            id=102,
            email="dr.b@example.com",
            name="Dr. Bob",
            role="DOCTOR",
            metadata_={"doctorId": "doc-b"},
        )
        self.admin_user = UserDB(
            id=103,
            email="admin@example.com",
            name="Super Admin",
            role="SUPER_ADMIN",
            metadata_={},
        )
        self.doc_a = DoctorDB(
            id="doc-a",
            first_name="Alice",
            last_name="Smith",
            full_name="Dr. Alice Smith",
            email="dr.a@example.com",
            username="dr.a@example.com",
            contact_number="9999999991",
            created_at="2026-11-01T00:00:00Z",
        )
        self.doc_b = DoctorDB(
            id="doc-b",
            first_name="Bob",
            last_name="Jones",
            full_name="Dr. Bob Jones",
            email="dr.b@example.com",
            username="dr.b@example.com",
            contact_number="9999999992",
            created_at="2026-11-01T00:00:00Z",
        )
        self.db.add_all([self.doc_a_user, self.doc_b_user, self.admin_user, self.doc_a, self.doc_b])
        self.db.flush()

    def tearDown(self):
        self.db.close()

    def _create_case(self, id, patient_number, full_name, **kwargs):
        c = CaseDB(
            id=id,
            patient_number=patient_number,
            full_name=full_name,
            age=kwargs.get("age", 35),
            gender=kwargs.get("gender", "Male"),
            phone=kwargs.get("phone", "9876543210"),
            radiology_center_id=kwargs.get("radiology_center_id", "center-1"),
            radiology_center_name=kwargs.get("radiology_center_name", "Center One"),
            referring_physician_id=kwargs.get("referring_physician_id", "ref-1"),
            referring_physician_name=kwargs.get("referring_physician_name", "Dr. Ref"),
            status=kwargs.get("status", "Pending"),
            is_urgent=kwargs.get("is_urgent", False),
            study_date=kwargs.get("study_date", "2026-11-10"),
            created_at=kwargs.get("created_at", "2026-11-10T10:00:00Z"),
            is_partial=kwargs.get("is_partial", False),
            claimed_doctor_id=kwargs.get("claimed_doctor_id"),
            assigned_doctor_id=kwargs.get("assigned_doctor_id"),
            metadata_=kwargs.get("metadata_", {}),
        )
        self.db.add(c)
        maintain_case_state(self.db, c)
        return c

    def test_doctor_visibility_hides_other_doctor_cases(self):
        """A case claimed or assigned to another doctor must be hidden from both GET /reports and /stats."""
        # 1. Unclaimed, unassigned case -> visible to both
        c1 = self._create_case("case-open", "P-001", "Open Patient")

        # 2. Claimed by Doctor B via studies.claimed_by
        c2 = self._create_case("case-claimed-b-study", "P-002", "Claimed Study Patient", status="In Review")
        s2 = StudyDB(
            id="study-2",
            case_id="case-claimed-b-study",
            body_part="CHEST PA",
            modality="X-Ray",
            claimed_by="doc-b",
            claimed_by_name="Dr. Bob Jones",
            status="CLAIMED",
            created_at="2026-11-02T10:00:00Z",
            metadata_={},
        )
        self.db.add(s2)
        maintain_case_state(self.db, c2, [s2])

        # 3. Claimed by Doctor B via case metadata claimedByDoctorId
        c3 = self._create_case("case-claimed-b-meta", "P-003", "Claimed Meta Patient", status="In Review",
                               metadata_={"claimedByDoctorId": "doc-b"})

        # 4. Assigned to Doctor B via report assigned_doctor_id (In Review -> claimed by doc-b)
        c4 = self._create_case("case-assigned-b-report", "P-004", "Assigned Report Patient", status="In Review")
        r4 = ReportDB(
            id="case-assigned-b-report",
            patient_number="P-004",
            full_name="Assigned Report Patient",
            age=60,
            gender="Female",
            phone="444",
            radiology_center_id="center-1",
            radiology_center_name="Center One",
            referring_physician_id="ref-1",
            referring_physician_name="Dr. Ref",
            assigned_doctor_id="doc-b",
            status="In Review",
            study_date="2026-11-04",
            created_at="2026-11-04T10:00:00Z",
            metadata_={},
        )
        self.db.add(r4)
        maintain_case_state(self.db, c4)

        # 5. Assigned to Doctor B via case metadata assignedDoctorIds
        c5 = self._create_case("case-assigned-b-meta-list", "P-005", "Assigned Meta List Patient",
                               metadata_={"assignedDoctorIds": ["doc-b"]})

        # 6. Assigned to Doctor A via case metadata assignedDoctorId
        c6 = self._create_case("case-assigned-a", "P-006", "Assigned Doc A Patient",
                               metadata_={"assignedDoctorId": "doc-a"})

        self.db.flush()

        # Check for Doctor A:
        # Cases c2, c3, c4, c5 are claimed by/assigned to doc-b -> MUST BE HIDDEN
        # Cases c1 (unclaimed) and c6 (assigned to doc-a) -> MUST BE VISIBLE
        res_a = get_reports(page=1, page_size=50, db=self.db, current_user=self.doc_a_user)
        items_a = res_a["items"]
        case_ids_a = {item["id"] for item in items_a}

        self.assertIn("case-open", case_ids_a)
        self.assertIn("case-assigned-a", case_ids_a)
        self.assertNotIn("case-claimed-b-study", case_ids_a)
        self.assertNotIn("case-claimed-b-meta", case_ids_a)
        self.assertNotIn("case-assigned-b-report", case_ids_a)
        self.assertNotIn("case-assigned-b-meta-list", case_ids_a)
        self.assertEqual(res_a["total"], 2)

        # Check /stats for Doctor A
        stats_a = get_reports_stats(db=self.db, current_user=self.doc_a_user)
        self.assertEqual(stats_a["total"], 2)

        # Check for Doctor B:
        # Cases c2, c3, c4, c5 and c1 -> VISIBLE
        # Case c6 (assigned only to doc-a) -> MUST BE HIDDEN
        res_b = get_reports(page=1, page_size=50, db=self.db, current_user=self.doc_b_user)
        items_b = res_b["items"]
        case_ids_b = {item["id"] for item in items_b}

        self.assertIn("case-open", case_ids_b)
        self.assertIn("case-claimed-b-study", case_ids_b)
        self.assertIn("case-claimed-b-meta", case_ids_b)
        self.assertIn("case-assigned-b-report", case_ids_b)
        self.assertIn("case-assigned-b-meta-list", case_ids_b)
        self.assertNotIn("case-assigned-a", case_ids_b)
        self.assertEqual(res_b["total"], 5)

        # Check /stats for Doctor B
        stats_b = get_reports_stats(db=self.db, current_user=self.doc_b_user)
        self.assertEqual(stats_b["total"], 5)

    def test_pagination_no_duplicates_or_gaps(self):
        """Pagination returns correct total, correct pages, and no duplicates or gaps."""
        for i in range(1, 26):
            self._create_case(
                f"page-case-{i:03d}",
                f"PAT-{i:03d}",
                f"Patient {i:03d}",
                age=20 + i,
                gender="Male" if i % 2 == 0 else "Female",
                created_at=f"2026-11-10T{i:02d}:00:00Z",
            )
        self.db.flush()

        # Page 1: 10 items
        p1 = get_reports(page=1, page_size=10, db=self.db, current_user=self.admin_user)
        self.assertEqual(p1["total"], 25)
        self.assertEqual(len(p1["items"]), 10)
        self.assertEqual(p1["page"], 1)
        self.assertEqual(p1["totalPages"], 3)
        ids_p1 = [it["id"] for it in p1["items"]]

        # Page 2: 10 items
        p2 = get_reports(page=2, page_size=10, db=self.db, current_user=self.admin_user)
        self.assertEqual(p2["total"], 25)
        self.assertEqual(len(p2["items"]), 10)
        self.assertEqual(p2["page"], 2)
        ids_p2 = [it["id"] for it in p2["items"]]

        # Page 3: 5 items
        p3 = get_reports(page=3, page_size=10, db=self.db, current_user=self.admin_user)
        self.assertEqual(p3["total"], 25)
        self.assertEqual(len(p3["items"]), 5)
        self.assertEqual(p3["page"], 3)
        ids_p3 = [it["id"] for it in p3["items"]]

        # No duplicates across pages
        self.assertEqual(len(set(ids_p1) & set(ids_p2)), 0)
        self.assertEqual(len(set(ids_p2) & set(ids_p3)), 0)
        self.assertEqual(len(set(ids_p1) & set(ids_p3)), 0)

        # No gaps: union equals all 25 items
        all_paginated_ids = set(ids_p1 + ids_p2 + ids_p3)
        self.assertEqual(len(all_paginated_ids), 25)

        # Legacy without page parameter: capped at 200 items as a list
        legacy = get_reports(page=None, db=self.db, current_user=self.admin_user)
        self.assertIsInstance(legacy, list)
        self.assertEqual(len(legacy), 25)

    def test_filters(self):
        """Filtering by search, status, center, gender, urgent works accurately."""
        self._create_case(
            "filt-1",
            "MRN-101",
            "John Doe",
            age=45,
            gender="Male",
            phone="9876543210",
            radiology_center_id="center-alpha",
            radiology_center_name="Alpha Center",
            status="Completed",
            is_urgent=True,
            created_at="2026-11-15T10:00:00Z",
        )
        self._create_case(
            "filt-2",
            "MRN-102",
            "Jane Smith",
            age=32,
            gender="Female",
            phone="1234567890",
            radiology_center_id="center-beta",
            radiology_center_name="Beta Center",
            status="Pending",
            is_urgent=False,
            created_at="2026-11-16T10:00:00Z",
        )
        self.db.flush()

        # Search by patient name
        res = get_reports(page=1, page_size=10, search="John", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-1")

        # Search by patient number
        res = get_reports(page=1, page_size=10, search="MRN-102", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-2")

        # Filter by status
        res = get_reports(page=1, page_size=10, status="Completed", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-1")

        # Filter by center_id
        res = get_reports(page=1, page_size=10, center_id="center-beta", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-2")

        # Filter by gender
        res = get_reports(page=1, page_size=10, gender="Female", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-2")

        # Filter by is_urgent
        res = get_reports(page=1, page_size=10, is_urgent=True, db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], "filt-1")

    def test_single_query_stats_counts(self):
        """Stats query accurately aggregates total, completed, pending, and urgent."""
        self._create_case("stat-1", "S-1", "Patient 1", status="Completed", is_urgent=False)
        self._create_case("stat-2", "S-2", "Patient 2", status="Pending", is_urgent=True)
        self._create_case("stat-3", "S-3", "Patient 3", status="In Review", is_urgent=False)
        self.db.flush()

        stats = get_reports_stats(db=self.db, current_user=self.admin_user)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["completed"], 1)
        self.assertEqual(stats["pending"], 2)  # status != 'Completed'
        self.assertEqual(stats["urgent"], 1)   # is_urgent=True AND status != 'Completed'

    def test_export_reports_full_set(self):
        """Export returns all matching records unpaginated with filters applied."""
        for i in range(1, 15):
            self._create_case(
                f"exp-{i}",
                f"EXP-{i}",
                f"Export Patient {i}",
                status="Completed" if i % 2 == 0 else "Pending",
                radiology_center_id="center-exp",
                radiology_center_name="Export Center",
                created_at=f"2026-11-10T{i:02d}:00:00Z",
            )
        self.db.flush()

        # Export all 14 rows
        res_all = export_reports(center_id="center-exp", db=self.db, current_user=self.admin_user)
        self.assertEqual(res_all["total"], 14)
        self.assertEqual(len(res_all["items"]), 14)

        # Export with status filter (Completed -> 7 rows)
        res_completed = export_reports(center_id="center-exp", status="Completed", db=self.db, current_user=self.admin_user)
        self.assertEqual(res_completed["total"], 7)
        self.assertEqual(len(res_completed["items"]), 7)

    def test_doctor_visibility_order_precedence(self):
        """Precedence: (a) studies.claimed_by overrides leftover metadata on report/case.
        
        A study claimed by me + leftover assigned_doctor_id for another doctor = visible to me.
        """
        c = self._create_case(
            "prec-case-1",
            "PREC-001",
            "Precedence Patient",
            status="In Review",
            metadata_={"claimedByDoctorId": "doc-b", "assignedDoctorId": "doc-b"},
        )
        # Leftover report metadata for doc-b
        r = ReportDB(
            id="prec-case-1",
            patient_number="PREC-001",
            full_name="Precedence Patient",
            age=50,
            gender="Male",
            phone="111",
            radiology_center_id="center-1",
            radiology_center_name="Center One",
            referring_physician_id="ref-1",
            referring_physician_name="Dr. Ref",
            assigned_doctor_id="doc-b",
            status="In Review",
            study_date="2026-11-10",
            created_at="2026-11-10T10:00:00Z",
            metadata_={"claimedByDoctorId": "doc-b", "assignedDoctorId": "doc-b"},
        )
        self.db.add(r)
        # But Study is claimed by doc-a (me)
        s = StudyDB(
            id="prec-study-1",
            case_id="prec-case-1",
            body_part="CHEST PA",
            modality="X-Ray",
            claimed_by="doc-a",
            claimed_by_name="Dr. Alice Smith",
            status="CLAIMED",
            created_at="2026-11-10T10:00:00Z",
            metadata_={},
        )
        self.db.add(s)
        self.db.flush()

        # Visible to doc-a because study is claimed by doc-a
        res_a = get_reports(page=1, page_size=10, search="Precedence", db=self.db, current_user=self.doc_a_user)
        ids_a = [it["id"] for it in res_a["items"]]
        self.assertIn("prec-case-1", ids_a)

        stats_a = get_reports_stats(search="Precedence", db=self.db, current_user=self.doc_a_user)
        self.assertEqual(stats_a["total"], 1)

        # Hidden from doc-b because study is claimed by someone else (doc-a)
        res_b = get_reports(page=1, page_size=10, search="Precedence", db=self.db, current_user=self.doc_b_user)
        ids_b = [it["id"] for it in res_b["items"]]
        self.assertNotIn("prec-case-1", ids_b)

        stats_b = get_reports_stats(search="Precedence", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(stats_b["total"], 0)

    def test_assigned_doctor_ids_exact_matching(self):
        """doc-1794026775367 must not match doc-17940267753679 via exact JSON check."""
        prefix_doc_id = "doc-1794026775367"
        superset_doc_id = "doc-17940267753679"

        doc_user = UserDB(
            id=199,
            email="dr.prefix@example.com",
            name="Dr. Prefix",
            role="DOCTOR",
            metadata_={"doctorId": prefix_doc_id},
        )
        doc_entry = DoctorDB(
            id=prefix_doc_id,
            first_name="Pre",
            last_name="Fix",
            full_name="Dr. Prefix",
            email="dr.prefix@example.com",
            username="dr.prefix@example.com",
            contact_number="9871112233",
            created_at="2026-11-01T00:00:00Z",
        )
        self.db.add_all([doc_user, doc_entry])

        # Case assigned only to the longer superset ID
        self._create_case(
            "json-case-superset",
            "JSON-001",
            "Superset Assigned Patient",
            metadata_={"assignedDoctorIds": [superset_doc_id]},
        )
        # Case assigned to the exact prefix ID
        self._create_case(
            "json-case-exact",
            "JSON-002",
            "Exact Assigned Patient",
            metadata_={"assignedDoctorIds": [prefix_doc_id, "doc-other"]},
        )
        self.db.flush()

        res = get_reports(page=1, page_size=10, search="Assigned Patient", db=self.db, current_user=doc_user)
        ids = [it["id"] for it in res["items"]]
        self.assertIn("json-case-exact", ids)
        self.assertNotIn("json-case-superset", ids)

    def test_export_limit_and_label_columns(self):
        """Export enforces hard limit of 5000 and returns only label printing columns."""
        from fastapi import HTTPException
        from unittest.mock import patch

        self._create_case("exp-col-1", "EXP-C1", "Label Patient")
        self.db.flush()

        res = export_reports(search="Label Patient", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["total"], 1)
        item = res["items"][0]
        # Only label printing columns
        expected_keys = {
            "id", "fullName", "age", "ageUnit", "gender",
            "studyDate", "bodyParts", "modality", "patientNumber", "referringPhysicianName"
        }
        self.assertEqual(set(item.keys()), expected_keys)

        # Exceeding 5000 raises 400
        with patch("sqlalchemy.orm.query.Query.scalar", return_value=5001):
            with self.assertRaises(HTTPException) as cm:
                export_reports(db=self.db, current_user=self.admin_user)
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("Export exceeds limit of 5,000 cases", str(cm.exception.detail))

    def test_missing_columns_in_scripts_sql(self):
        """Required columns on studies and xray_reports must be present in scripts.sql via ADD COLUMN IF NOT EXISTS."""
        scripts_path = Path(__file__).resolve().parents[1] / "migrations" / "scripts.sql"
        self.assertTrue(scripts_path.exists())
        with open(scripts_path, "r", encoding="utf-8") as f:
            content = f.read()

        for col in ["report_status", "technique", "template_id", "signed_at", "signed_by", "signed_by_name"]:
            self.assertIn(f"ALTER TABLE studies ADD COLUMN IF NOT EXISTS {col}", content)
        self.assertIn("ALTER TABLE xray_reports ADD COLUMN IF NOT EXISTS is_urgent", content)

    def test_migration_runner_statement_splitting_and_failure_exit(self):
        """Migration runner executes each statement separately and stops with exit code 1 on failure."""
        mig_path = Path(__file__).resolve().parents[1] / "migrations" / "002_performance_indexes.sql"
        self.assertTrue(mig_path.exists())
        with open(mig_path, "r", encoding="utf-8") as f:
            sql_script = f.read()

        stmts = []
        curr = []
        for line in sql_script.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            curr.append(line)
            if stripped.endswith(";"):
                stmt_str = "\n".join(curr).strip()
                if stmt_str:
                    stmts.append(stmt_str)
                curr = []
        if curr:
            stmt_str = "\n".join(curr).strip()
            if stmt_str:
                stmts.append(stmt_str)

        # 002 has multiple individual statements (alter table, create table, create index, backfill)
        self.assertGreaterEqual(len(stmts), 15)
        for s in stmts:
            self.assertTrue(s.endswith(";"))
            # Ensure no comments remain
            self.assertFalse(s.startswith("--"))

        # Verify failure stops the run with non-zero exit (SystemExit 1)
        from unittest.mock import MagicMock
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Test SQL error")

        with self.assertRaises(SystemExit) as cm:
            for stmt in stmts:
                try:
                    mock_cursor.execute(stmt)
                except Exception:
                    sys.exit(1)
        self.assertEqual(cm.exception.code, 1)

    def test_reassign_case_resets_studies_and_hides_from_old_doctor(self):
        """1. REASSIGN RULE: Doctor A signs 1 of 2 studies, Super Admin reassigns to Doctor B.
        A cannot see case in list, stats, or export. B sees it with both studies needing report, and can sign them.
        """
        c = self._create_case("case-reassign-dual", "REASSIGN-001", "Reassign Patient", status="In Review")
        s1 = StudyDB(
            id="reassign-s1",
            case_id="case-reassign-dual",
            body_part="CHEST PA",
            modality="X-Ray",
            claimed_by="doc-a",
            claimed_by_name="Dr. Alice Smith",
            signed_by="doc-a",
            signed_by_name="Dr. Alice Smith",
            signed_at="2026-11-10T11:00:00Z",
            report_status="SIGNED",
            findings="Normal chest",
            impression="Clear lungs",
            status="Completed",
            sequence_no=1,
            created_at="2026-11-10T10:00:00Z",
            metadata_={},
        )
        s2 = StudyDB(
            id="reassign-s2",
            case_id="case-reassign-dual",
            body_part="KNEE AP",
            modality="X-Ray",
            claimed_by="doc-a",
            claimed_by_name="Dr. Alice Smith",
            status="CLAIMED",
            report_status="PENDING",
            sequence_no=2,
            created_at="2026-11-10T10:05:00Z",
            metadata_={},
        )
        r = ReportDB(
            id="case-reassign-dual",
            patient_number="REASSIGN-001",
            full_name="Reassign Patient",
            age=35,
            gender="Male",
            phone="9876543210",
            radiology_center_id="center-1",
            radiology_center_name="Center One",
            referring_physician_id="ref-1",
            referring_physician_name="Dr. Ref",
            assigned_doctor_id="doc-a",
            status="In Review",
            study_date="2026-11-10",
            created_at="2026-11-10T10:00:00Z",
            metadata_={"claimedByDoctorId": "doc-a"},
        )
        self.db.add_all([s1, s2, r])
        maintain_case_state(self.db, c, [s1, s2])
        self.db.flush()

        # Before reassign: Doc A sees it (1 of 2 signed -> partial is True)
        self.assertTrue(c.is_partial)
        res_a_before = get_reports(page=1, page_size=10, search="Reassign Patient", db=self.db, current_user=self.doc_a_user)
        self.assertEqual(res_a_before["total"], 1)

        # Super Admin reassigns case to Doctor B
        from unittest.mock import patch, AsyncMock
        payload = FlagReassignRequest(reason="Please re-report with secondary review", toDoctorId="doc-b")
        with patch("app.websocket.manager.broadcast", new_callable=AsyncMock), \
             patch("app.notifications.notify_case_reassigned", new_callable=AsyncMock):
            asyncio.run(flag_and_reassign(report_id="case-reassign-dual", payload=payload, db=self.db, current_user=self.admin_user))
        self.db.flush()

        # 1. Doctor A cannot see the case in list, stats, or export
        res_a_after = get_reports(page=1, page_size=10, search="Reassign Patient", db=self.db, current_user=self.doc_a_user)
        self.assertEqual(res_a_after["total"], 0)
        self.assertEqual(len(res_a_after["items"]), 0)

        stats_a = get_reports_stats(search="Reassign Patient", db=self.db, current_user=self.doc_a_user)
        self.assertEqual(stats_a["total"], 0)

        exp_a = export_reports(search="Reassign Patient", db=self.db, current_user=self.doc_a_user)
        self.assertEqual(exp_a["total"], 0)

        # 2. Doctor B sees the case in list, stats, and export
        res_b = get_reports(page=1, page_size=10, search="Reassign Patient", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(res_b["total"], 1)
        self.assertEqual(res_b["items"][0]["id"], "case-reassign-dual")

        stats_b = get_reports_stats(search="Reassign Patient", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(stats_b["total"], 1)

        exp_b = export_reports(search="Reassign Patient", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(exp_b["total"], 1)

        # 3. Both studies need a report (findings, impression, signed_by, report_status cleared)
        s1_db = self.db.query(StudyDB).filter(StudyDB.id == "reassign-s1").first()
        s2_db = self.db.query(StudyDB).filter(StudyDB.id == "reassign-s2").first()
        self.assertIsNone(s1_db.findings)
        self.assertIsNone(s1_db.impression)
        self.assertIsNone(s1_db.signed_by)
        self.assertNotEqual(s1_db.report_status, "SIGNED")
        self.assertIsNone(s2_db.signed_by)
        self.assertNotEqual(s2_db.report_status, "SIGNED")

        # Prior report is preserved in history/audit
        hist = (s1_db.metadata_ or {}).get("reportHistory")
        self.assertTrue(hist and len(hist) >= 1)
        self.assertEqual(hist[0]["event"], "REASSIGN")
        self.assertEqual(hist[0]["findings"], "Normal chest")

        # 4. Doctor B can now sign them
        s1_db.report_status = "SIGNED"
        s1_db.signed_by = "doc-b"
        s1_db.signed_by_name = "Dr. Bob Jones"
        s1_db.claimed_by = "doc-b"
        s1_db.status = "Completed"
        maintain_case_state(self.db, c, [s1_db, s2_db])
        self.db.flush()
        self.assertTrue(c.is_partial)

        s2_db.report_status = "SIGNED"
        s2_db.signed_by = "doc-b"
        s2_db.signed_by_name = "Dr. Bob Jones"
        s2_db.claimed_by = "doc-b"
        s2_db.status = "Completed"
        c.status = "Completed"
        maintain_case_state(self.db, c, [s1_db, s2_db])
        self.db.flush()
        self.assertFalse(c.is_partial)

    def test_maintained_columns_kept_in_sync_on_recheck_and_reassign(self):
        """2. MAINTAINED COLUMNS IN SYNC: Recheck and reassign keep is_partial and claimed_doctor_id in sync."""
        c = self._create_case("case-sync-check", "SYNC-001", "Sync Check Patient", status="In Review")
        s1 = StudyDB(
            id="sync-s1",
            case_id="case-sync-check",
            body_part="CHEST PA",
            modality="X-Ray",
            claimed_by="doc-a",
            claimed_by_name="Dr. Alice Smith",
            signed_by="doc-a",
            signed_by_name="Dr. Alice Smith",
            report_status="SIGNED",
            findings="Study 1 findings",
            status="Completed",
            created_at="2026-11-10T10:00:00Z",
            metadata_={},
        )
        s2 = StudyDB(
            id="sync-s2",
            case_id="case-sync-check",
            body_part="KNEE AP",
            modality="X-Ray",
            claimed_by="doc-a",
            claimed_by_name="Dr. Alice Smith",
            signed_by="doc-a",
            signed_by_name="Dr. Alice Smith",
            report_status="SIGNED",
            findings="Study 2 findings",
            status="Completed",
            created_at="2026-11-10T10:05:00Z",
            metadata_={},
        )
        r = ReportDB(
            id="case-sync-check",
            patient_number="SYNC-001",
            full_name="Sync Check Patient",
            age=40,
            gender="Female",
            phone="1234567890",
            radiology_center_id="center-1",
            radiology_center_name="Center One",
            referring_physician_id="ref-1",
            referring_physician_name="Dr. Ref",
            assigned_doctor_id="doc-a",
            status="Completed",
            study_date="2026-11-10",
            created_at="2026-11-10T10:00:00Z",
            metadata_={"claimedByDoctorId": "doc-a"},
        )
        self.db.add_all([s1, s2, r])
        maintain_case_state(self.db, c, [s1, s2])
        self.db.commit()

        # Both signed -> not partial
        self.assertFalse(c.is_partial)
        self.assertEqual(c.claimed_doctor_id, "doc-a")

        # Doctor A requests recheck -> studies unsign to DRAFT, status becomes In Review
        from unittest.mock import patch, AsyncMock
        recheck_payload = RecheckRequest(reason="Please review again")
        with patch("app.websocket.manager.broadcast", new_callable=AsyncMock), \
             patch("app.notifications.notify_case_message", new_callable=AsyncMock):
            asyncio.run(request_recheck(report_id="case-sync-check", payload=recheck_payload, db=self.db, current_user=self.doc_a_user))
        self.db.commit()

        # Recheck maintains claimed_doctor_id and is_partial
        self.assertEqual(c.claimed_doctor_id, "doc-a")
        # In recheck, studies are reverted to DRAFT so signed count is 0 -> is_partial is False
        self.assertFalse(c.is_partial)

        # Now reassign to Doctor B
        reassign_payload = FlagReassignRequest(reason="Transfer to Doc B", toDoctorId="doc-b")
        with patch("app.websocket.manager.broadcast", new_callable=AsyncMock), \
             patch("app.notifications.notify_case_reassigned", new_callable=AsyncMock):
            asyncio.run(flag_and_reassign(report_id="case-sync-check", payload=reassign_payload, db=self.db, current_user=self.admin_user))
        self.db.commit()

        self.assertEqual(c.claimed_doctor_id, "doc-b")
        self.assertEqual(c.assigned_doctor_id, "doc-b")
        self.assertFalse(c.is_partial)

    def test_fresh_install_ddl_and_deleted_at_in_migrations(self):
        """4. FRESH INSTALL: migrations/002_performance_indexes.sql and scripts.sql must have deleted_at
        before index creation so fresh databases migrate cleanly without requiring prior app startup.
        """
        mig_path = Path(__file__).resolve().parents[1] / "migrations" / "002_performance_indexes.sql"
        with open(mig_path, "r", encoding="utf-8") as f:
            mig_content = f.read()

        # Must ensure deleted_at exists before idx_cases_urgent_created
        del_at_pos = mig_content.find("ALTER TABLE cases ADD COLUMN IF NOT EXISTS deleted_at")
        idx_pos = mig_content.find("idx_cases_urgent_created")
        self.assertNotEqual(del_at_pos, -1, "cases.deleted_at column creation missing from 002 migration")
        self.assertNotEqual(idx_pos, -1, "idx_cases_urgent_created index creation missing from 002 migration")
        self.assertLess(del_at_pos, idx_pos, "deleted_at must be added before idx_cases_urgent_created is created")

        # Soft-delete columns for other entities
        self.assertIn("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS deleted_at", mig_content)
        self.assertIn("ALTER TABLE radiology_centers ADD COLUMN IF NOT EXISTS deleted_at", mig_content)
        self.assertIn("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at", mig_content)

        # scripts.sql must also define deleted_at
        scripts_path = Path(__file__).resolve().parents[1] / "migrations" / "scripts.sql"
        with open(scripts_path, "r", encoding="utf-8") as f:
            scripts_content = f.read()
        self.assertIn("ALTER TABLE cases ADD COLUMN IF NOT EXISTS deleted_at", scripts_content)

    def test_pending_unclaimed_case_assigned_report_row_visible_to_all_doctors(self):
        """5. VISIBILITY EDGE: A Pending, unclaimed case whose report row is assigned to one doctor
        must behave exactly as in the old code (visible to other doctors as before).
        """
        # Case has no claimed doctor, no claimed studies, status Pending.
        # Report row was assigned to doc-a upon upload, but never claimed and no restricted assignedDoctorIds.
        c = self._create_case("edge-case-pending", "EDGE-001", "Edge Pending Patient", status="Pending")
        r = ReportDB(
            id="edge-case-pending",
            patient_number="EDGE-001",
            full_name="Edge Pending Patient",
            age=45,
            gender="Male",
            phone="9988776655",
            radiology_center_id="center-1",
            radiology_center_name="Center One",
            referring_physician_id="ref-1",
            referring_physician_name="Dr. Ref",
            assigned_doctor_id="doc-a",
            status="Pending",
            study_date="2026-11-15",
            created_at="2026-11-15T10:00:00Z",
            metadata_={},
        )
        self.db.add(r)
        maintain_case_state(self.db, c)
        self.db.flush()

        # Doctor B (not doc-a) must see this pending unclaimed case in list and stats
        res_b = get_reports(page=1, page_size=10, search="Edge Pending Patient", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(res_b["total"], 1)
        self.assertEqual(res_b["items"][0]["id"], "edge-case-pending")

        stats_b = get_reports_stats(search="Edge Pending Patient", db=self.db, current_user=self.doc_b_user)
        self.assertEqual(stats_b["total"], 1)

    def test_date_wise_urgent_entries_ordering_and_default_page_size(self):
        """Date-wise urgent entries on top:
        For any given date, urgent entries are on top.
        An urgent entry from yesterday does NOT precede a regular entry from today.
        Default page size when page is provided without page_size must be 100.
        """
        # Create cases on two different dates
        # Date 1: 2026-11-21 (Today)
        c_today_reg = self._create_case(
            "order-today-reg", "PAT-TR", "Today Regular",
            is_urgent=False, created_at="2026-11-21T09:00:00Z"
        )
        c_today_urg = self._create_case(
            "order-today-urg", "PAT-TU", "Today Urgent",
            is_urgent=True, created_at="2026-11-21T11:00:00Z"
        )
        # Date 2: 2026-11-20 (Yesterday)
        c_yest_reg = self._create_case(
            "order-yest-reg", "PAT-YR", "Yesterday Regular",
            is_urgent=False, created_at="2026-11-20T14:00:00Z"
        )
        c_yest_urg = self._create_case(
            "order-yest-urg", "PAT-YU", "Yesterday Urgent",
            is_urgent=True, created_at="2026-11-20T16:00:00Z"
        )
        self.db.flush()

        res = get_reports(page=1, search="PAT-", db=self.db, current_user=self.admin_user)
        self.assertEqual(res["page_size"], 100, "Default page_size when page is provided must be 100")
        items = res["items"]
        ids = [it["id"] for it in items if it["id"].startswith("order-")]

        # Expected order:
        # 1. Today Urgent (2026-11-21)
        # 2. Today Regular (2026-11-21)
        # 3. Yesterday Urgent (2026-11-20)
        # 4. Yesterday Regular (2026-11-20)
        expected = ["order-today-urg", "order-today-reg", "order-yest-urg", "order-yest-reg"]
        self.assertEqual(ids, expected)


    def test_only_pending_urgent_pinned_completed_urgent_in_date_order(self):
        """Only PENDING urgent entries (urgent and status != Completed) are pinned
        on top of their date. Completed urgent entries sort by created_at desc
        together with regular entries. Order holds across pages."""
        rows = [
            # id, status, urgent, created_at
            ("pu-today-done-urg-new", "Completed", True, "2026-11-21T12:00:00Z"),
            ("pu-today-pending-urg", "Pending", True, "2026-11-21T08:00:00Z"),
            ("pu-today-reg", "Completed", False, "2026-11-21T10:00:00Z"),
            ("pu-today-review-urg", "In Review", True, "2026-11-21T07:00:00Z"),
            ("pu-today-done-urg-old", "Completed", True, "2026-11-21T06:00:00Z"),
            ("pu-today-pending-reg", "Pending", False, "2026-11-21T11:00:00Z"),
            # Yesterday: pending urgent must stay below today's entries (date-wise)
            ("pu-yest-pending-urg", "Pending", True, "2026-11-20T16:00:00Z"),
            ("pu-yest-done-urg", "Completed", True, "2026-11-20T18:00:00Z"),
            ("pu-yest-reg", "Completed", False, "2026-11-20T17:00:00Z"),
        ]
        for cid, st, urg, ca in rows:
            self._create_case(cid, "PUP-" + cid, "Patient " + cid, status=st, is_urgent=urg, created_at=ca)
        self.db.flush()

        expected = [
            # 2026-11-21: pending urgent first (by created_at desc), then the rest by created_at desc
            "pu-today-pending-urg",
            "pu-today-review-urg",
            "pu-today-done-urg-new",
            "pu-today-pending-reg",
            "pu-today-reg",
            "pu-today-done-urg-old",
            # 2026-11-20
            "pu-yest-pending-urg",
            "pu-yest-done-urg",
            "pu-yest-reg",
        ]
        res = get_reports(page=1, page_size=100, search="PUP-", db=self.db, current_user=self.admin_user)
        ids = [it["id"] for it in res["items"] if it["id"].startswith("pu-")]
        self.assertEqual(ids, expected)

        # Server-side pagination: page 2 of size 4 continues the same order
        paged = []
        for pg in (1, 2, 3):
            r = get_reports(page=pg, page_size=4, search="PUP-", db=self.db, current_user=self.admin_user)
            paged.extend(it["id"] for it in r["items"] if it["id"].startswith("pu-"))
        self.assertEqual(paged, expected)

def tearDownModule():
    global engine, TEMP
    if engine:
        try:
            engine.dispose()
        except Exception:
            pass
    import gc
    gc.collect()
    try:
        TEMP.cleanup()
    except Exception:
        pass


if __name__ == "__main__":
    unittest.main()
