-- Additive and repeatable. Never touches telemetry_events.
create schema if not exists reporting;

create table if not exists reporting.weekly_office_program_performance (
  id uuid primary key default gen_random_uuid(),
  office text not null,
  programme_id text not null,
  week_start date not null,
  total_material_cost numeric not null default 0,
  kits_delivered_count integer not null default 0,
  shortage_events_count integer not null default 0,
  cost_variance_events_count integer not null default 0,
  currency text not null,
  computed_at timestamptz not null default now(),
  unique (office, programme_id, week_start)
);

create table if not exists reporting.pipeline_runs (
  run_id uuid primary key default gen_random_uuid(),
  flow_name text not null,
  trigger_type text not null check (trigger_type in ('scheduled', 'manual', 'backfill')),
  window_start timestamptz not null,
  window_end timestamptz not null,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null check (status in ('pending', 'running', 'completed', 'failed')),
  records_extracted integer not null default 0,
  records_rejected integer not null default 0,
  records_loaded integer not null default 0,
  last_completed_phase text check (
    last_completed_phase in ('started', 'extracted', 'validated', 'transformed', 'loaded', 'verified')
  ),
  error_message text,
  snapshot_max_id bigint,
  min_source_id bigint,
  max_source_id bigint,
  weeks_affected date[] not null default '{}',
  invalidates_run_id uuid references reporting.pipeline_runs (run_id),
  prefect_flow_run_id uuid,
  details jsonb not null default '{}'
);

-- The lock: a single active run per window.
create unique index if not exists pipeline_runs_one_active_per_window
  on reporting.pipeline_runs (flow_name, window_start, window_end)
  where status in ('pending', 'running');

create index if not exists pipeline_runs_latest
  on reporting.pipeline_runs (flow_name, started_at desc);
