-- Migration: 002_performance_indexes.sql
-- Optimizing query performance for /api/reports, /api/reports/stats, and dashboard/all-reports worklists.

-- 1. Ensure columns exist on studies and xray_reports for fresh installs
ALTER TABLE studies ADD COLUMN IF NOT EXISTS report_status VARCHAR(50) DEFAULT 'PENDING';
ALTER TABLE studies ADD COLUMN IF NOT EXISTS technique TEXT;
ALTER TABLE studies ADD COLUMN IF NOT EXISTS template_id VARCHAR(100);
ALTER TABLE studies ADD COLUMN IF NOT EXISTS signed_at VARCHAR(50);
ALTER TABLE studies ADD COLUMN IF NOT EXISTS signed_by VARCHAR(100);
ALTER TABLE studies ADD COLUMN IF NOT EXISTS signed_by_name VARCHAR(255);
ALTER TABLE xray_reports ADD COLUMN IF NOT EXISTS is_urgent BOOLEAN DEFAULT FALSE;

-- Ensure soft-delete columns exist so brand-new DB migrates cleanly without needing app startup first
ALTER TABLE cases ADD COLUMN IF NOT EXISTS deleted_at VARCHAR(50);
ALTER TABLE cases ADD COLUMN IF NOT EXISTS is_urgent BOOLEAN DEFAULT FALSE;
ALTER TABLE doctors ADD COLUMN IF NOT EXISTS deleted_at VARCHAR(50);
ALTER TABLE radiology_centers ADD COLUMN IF NOT EXISTS deleted_at VARCHAR(50);
ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at VARCHAR(50);

-- 2. Add maintained columns on cases for high-performance sorting and doctor filtering
ALTER TABLE cases ADD COLUMN IF NOT EXISTS is_partial BOOLEAN DEFAULT FALSE;
ALTER TABLE cases ADD COLUMN IF NOT EXISTS claimed_doctor_id VARCHAR(100);
ALTER TABLE cases ADD COLUMN IF NOT EXISTS assigned_doctor_id VARCHAR(100);

-- 3. Create case assigned doctors join table for multi-doctor assignment lookups
CREATE TABLE IF NOT EXISTS case_assigned_doctors (
    case_id VARCHAR(100) NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    doctor_id VARCHAR(100) NOT NULL,
    PRIMARY KEY (case_id, doctor_id)
);

-- 4. Cases composite index for sorting and filtering active cases by urgency and creation date
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_urgent_created
    ON cases (is_urgent DESC, created_at DESC)
    WHERE deleted_at IS NULL;

-- 5. Cases indexes for partial status and doctor ownership
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_is_partial
    ON cases (is_partial);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_claimed_doctor_id
    ON cases (claimed_doctor_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_assigned_doctor_id
    ON cases (assigned_doctor_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_referring_physician
    ON cases (referring_physician_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_case_assigned_doc
    ON case_assigned_doctors (doctor_id, case_id);

-- 6. Studies index for doctor claiming visibility and join by case_id
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_studies_claimed_case
    ON studies (claimed_by, case_id)
    WHERE claimed_by IS NOT NULL;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_studies_case_body_part
    ON studies (case_id, body_part);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_studies_signed_by_case
    ON studies (signed_by, case_id)
    WHERE signed_by IS NOT NULL;

-- 7. Index on xray_reports by radiology_center_id for center isolation
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_xray_reports_radiology_center_id
    ON xray_reports (radiology_center_id);

-- 8. Trigram GIN indexes for patient name, patient number, phone, and center name ILIKE search
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_full_name_trgm
    ON cases USING gin (full_name gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_patient_number_trgm
    ON cases USING gin (patient_number gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_phone_trgm
    ON cases USING gin (phone gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cases_radiology_center_name_trgm
    ON cases USING gin (radiology_center_name gin_trgm_ops);

-- 9. Backfill existing claimed_doctor_id values by precedence rule
UPDATE cases c
SET claimed_doctor_id = s.claimed_by
FROM studies s
WHERE s.case_id = c.id
  AND s.claimed_by IS NOT NULL
  AND s.claimed_by != ''
  AND c.claimed_doctor_id IS NULL;

UPDATE cases c
SET claimed_doctor_id = c.metadata->>'claimedByDoctorId'
WHERE c.claimed_doctor_id IS NULL
  AND c.metadata->>'claimedByDoctorId' IS NOT NULL
  AND c.metadata->>'claimedByDoctorId' != '';

UPDATE cases c
SET claimed_doctor_id = r.metadata->>'claimedByDoctorId'
FROM xray_reports r
WHERE r.id = c.id
  AND c.claimed_doctor_id IS NULL
  AND r.metadata->>'claimedByDoctorId' IS NOT NULL
  AND r.metadata->>'claimedByDoctorId' != '';

UPDATE cases c
SET claimed_doctor_id = r.assigned_doctor_id
FROM xray_reports r
WHERE r.id = c.id
  AND c.claimed_doctor_id IS NULL
  AND r.assigned_doctor_id IS NOT NULL
  AND r.assigned_doctor_id != ''
  AND r.assigned_doctor_id != 'ALL'
  AND r.status IN ('In Review', 'CLAIMED', 'Completed');

-- 10. Backfill is_partial column
UPDATE cases c
SET is_partial = TRUE
WHERE EXISTS (
    SELECT 1 FROM studies s
    WHERE s.case_id = c.id
      AND (s.report_status = 'SIGNED' OR s.status = 'Completed')
)
AND EXISTS (
    SELECT 1 FROM studies s
    WHERE s.case_id = c.id
      AND NOT (s.report_status = 'SIGNED' OR s.status = 'Completed')
);

-- 11. Backfill assigned_doctor_id
UPDATE cases c
SET assigned_doctor_id = c.metadata->>'assignedDoctorId'
WHERE c.assigned_doctor_id IS NULL
  AND c.metadata->>'assignedDoctorId' IS NOT NULL
  AND c.metadata->>'assignedDoctorId' != '';

UPDATE cases c
SET assigned_doctor_id = r.assigned_doctor_id
FROM xray_reports r
WHERE r.id = c.id
  AND c.assigned_doctor_id IS NULL
  AND r.assigned_doctor_id IS NOT NULL
  AND r.assigned_doctor_id != '';

-- 12. Backfill case_assigned_doctors from cases.metadata->'assignedDoctorIds'
INSERT INTO case_assigned_doctors (case_id, doctor_id)
SELECT c.id, jsonb_array_elements_text(c.metadata->'assignedDoctorIds')
FROM cases c
WHERE jsonb_typeof(c.metadata->'assignedDoctorIds') = 'array'
ON CONFLICT DO NOTHING;

-- 13. Backfill case_assigned_doctors from xray_reports.metadata->'assignedDoctorIds'
INSERT INTO case_assigned_doctors (case_id, doctor_id)
SELECT r.id, jsonb_array_elements_text(r.metadata->'assignedDoctorIds')
FROM xray_reports r
WHERE jsonb_typeof(r.metadata->'assignedDoctorIds') = 'array'
ON CONFLICT DO NOTHING;
