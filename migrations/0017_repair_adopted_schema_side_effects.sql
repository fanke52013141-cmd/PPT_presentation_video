-- A pre-ledger schema can have every column without the 0010 indexes or
-- the 0012 seed row. Repair the invariants without changing old checksums.
-- Preserve every legacy submission, moving duplicate attempt numbers above
-- the maximum existing attempt for its key before adding the uniqueness rule.
CREATE TEMP TABLE migration_0017_attempt_repair AS
WITH ranked AS (
    SELECT id, project_id, job_type, submission_key,
           ROW_NUMBER() OVER (
               PARTITION BY project_id, job_type, submission_key, submission_attempt
               ORDER BY created_at, id
           ) AS same_attempt_rank,
           MAX(submission_attempt) OVER (
               PARTITION BY project_id, job_type, submission_key
           ) AS max_attempt
    FROM local_jobs
    WHERE submission_key IS NOT NULL
)
SELECT id, max_attempt + ROW_NUMBER() OVER (
    PARTITION BY project_id, job_type, submission_key ORDER BY id
) AS new_attempt
FROM ranked
WHERE same_attempt_rank > 1;

UPDATE local_jobs
SET submission_attempt = (
    SELECT repair.new_attempt FROM migration_0017_attempt_repair AS repair WHERE repair.id = local_jobs.id
)
WHERE id IN (SELECT id FROM migration_0017_attempt_repair);

DROP TABLE migration_0017_attempt_repair;

CREATE UNIQUE INDEX IF NOT EXISTS ux_local_jobs_render_submission_attempt
ON local_jobs (project_id, job_type, submission_key, submission_attempt)
WHERE submission_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_local_jobs_render_submission_key
ON local_jobs (project_id, job_type, submission_key, created_at DESC)
WHERE submission_key IS NOT NULL;

INSERT INTO accounts (id, name, description, status, created_at, updated_at)
SELECT 'default', '默认创作账号', '初始化本地创作账号', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
WHERE NOT EXISTS (SELECT 1 FROM accounts);
