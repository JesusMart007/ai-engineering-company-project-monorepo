-- Control table of the scheduled jobs (orchestration layer). Additive and repeatable: the job applies it on every start.
-- Not to be confused with reporting.pipeline_runs, which records the inside of the ETL (phases, watermark, rows).
create table if not exists job_runs (
  id bigint generated always as identity primary key,
  job_name text not null,
  target_date date not null,
  status text not null default 'pending' check (status in ('pending', 'processing', 'completed', 'failed')),
  started_at timestamptz,
  finished_at timestamptz,
  error_message text,
  created_at timestamptz not null default now()
);

-- Idempotency lookups: has this job already completed for this day?
create index if not exists ix_job_runs_job_name_target_date on job_runs (job_name, target_date);

-- The lock is the 'processing' status itself. This index only makes it atomic: two instances that start in the same
-- instant cannot both move their row to 'processing'.
create unique index if not exists uq_job_runs_one_processing_per_job on job_runs (job_name) where status = 'processing';
