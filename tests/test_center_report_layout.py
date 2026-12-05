"""Centre report layout: "Add image in report" flag (stored in centers.metadata JSON, no DB column).
Fake data and a temporary SQLite database only."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

TEMP = tempfile.TemporaryDirectory(prefix="center-report-layout-")
os.environ.update({
    "DATABASE_URL": "sqlite:///" + (Path(TEMP.name) / "test.db").as_posix(),
    "ALLOW_SQLITE_FALLBACK": "false",
    "ENVIRONMENT": "development",
    "FILE_STORAGE_TRANSPORT": "local",
    "FILE_STORAGE_ROOT": str(Path(TEMP.name) / "files"),
    "JWT_SECRET": "isolated-center-report-layout-test-secret",
})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.orm import Session
from app.database import Base, engine
from app.models import CenterDB, UserDB
from app.routers.centers import CenterProfileUpdate, db_to_schema, update_center_profile
from app.schemas import CenterReportLayout

assert engine.dialect.name == "sqlite"
assert str(Path(TEMP.name)).replace("\\", "/") in str(engine.url).replace("\\", "/")
Base.metadata.create_all(engine)

LEGACY = {"headerHeightMm": 40, "footerHeightMm": 25, "qrPosition": "right",
          "doctorDetailsPosition": "left", "showStudyIntro": True}


class CenterReportLayoutTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection)
        self.center = CenterDB(id="center-fixture", center_name="Fixture Centre", email="c@example.test",
                               contact_number="000", created_at="2026-12-05T00:00:00Z",
                               metadata_={"reportLayout": dict(LEGACY)})
        self.db.add(self.center)
        self.db.flush()
        self.admin = UserDB(id=1, email="admin@example.test", name="Admin", role="SUPER_ADMIN")

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def test_flag_defaults_to_false_and_legacy_layouts_still_validate(self):
        self.assertFalse(CenterReportLayout(**LEGACY).showImagesInReport)
        self.assertTrue(CenterReportLayout(**LEGACY, showImagesInReport=True).showImagesInReport)
        self.assertEqual(CenterReportLayout(**LEGACY).model_dump()["showImagesInReport"], False)

    def test_saved_legacy_layout_is_returned_untouched(self):
        # no key stored -> the response has no key; the frontend treats a missing key as off
        self.assertNotIn("showImagesInReport", db_to_schema(self.center)["reportLayout"])

    def test_profile_save_persists_and_returns_the_flag(self):
        out = update_center_profile("center-fixture",
                                    CenterProfileUpdate(reportLayout=CenterReportLayout(**LEGACY, showImagesInReport=True)),
                                    self.db, self.admin)
        self.assertTrue(out["reportLayout"]["showImagesInReport"])
        self.db.expire_all()
        self.assertTrue(self.db.get(CenterDB, "center-fixture").metadata_["reportLayout"]["showImagesInReport"])
        self.assertTrue(db_to_schema(self.db.get(CenterDB, "center-fixture"))["reportLayout"]["showImagesInReport"])
        # an unrelated profile save (no reportLayout sent) keeps it
        update_center_profile("center-fixture", CenterProfileUpdate(address="New road"), self.db, self.admin)
        self.assertTrue(self.db.get(CenterDB, "center-fixture").metadata_["reportLayout"]["showImagesInReport"])
        # and it can be switched off again
        out = update_center_profile("center-fixture",
                                    CenterProfileUpdate(reportLayout=CenterReportLayout(**LEGACY, showImagesInReport=False)),
                                    self.db, self.admin)
        self.assertFalse(out["reportLayout"]["showImagesInReport"])


if __name__ == "__main__":
    unittest.main()
