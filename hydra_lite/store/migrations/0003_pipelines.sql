-- Pipelines: a separate definition of tasks (each runs an existing job) and the edges between them, plus the
-- runs of a pipeline. Same shapes as the full edition's pipelines / pipeline_runs collections. A task run is an
-- ordinary row in runs that names its pipeline run and task.
CREATE TABLE pipelines (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    definition  TEXT NOT NULL,
    next_run_at TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX idx_pipelines_due ON pipelines (next_run_at);

CREATE TABLE pipeline_runs (
    id             TEXT PRIMARY KEY,
    pipeline_id    TEXT NOT NULL,
    pipeline_name  TEXT NOT NULL,
    status         TEXT NOT NULL,           -- queued|running|success|failed|cancelled
    trigger        TEXT NOT NULL,           -- manual|schedule|backfill
    params         TEXT NOT NULL DEFAULT '{}',
    tick_ts        TEXT,
    execution_date TEXT,
    created_ts     TEXT NOT NULL,
    started_ts     TEXT,
    finished_ts    TEXT,
    rerun_count    INTEGER NOT NULL DEFAULT 0,
    spec           TEXT NOT NULL,           -- the pipeline's tasks and params as they were when the run was made
    tasks          TEXT NOT NULL            -- {task: {state, run_id, reason, outputs, previous_run_ids, ...}}
);
CREATE INDEX idx_pipeline_runs_pipeline ON pipeline_runs (pipeline_id, created_ts);
CREATE INDEX idx_pipeline_runs_status ON pipeline_runs (status, created_ts);

ALTER TABLE runs ADD COLUMN pipeline_id TEXT;
ALTER TABLE runs ADD COLUMN pipeline_run_id TEXT;
ALTER TABLE runs ADD COLUMN pipeline_task TEXT;
ALTER TABLE runs ADD COLUMN retry_of TEXT;
CREATE INDEX idx_runs_pipeline_run ON runs (pipeline_run_id) WHERE pipeline_run_id IS NOT NULL;
CREATE INDEX idx_runs_retry_of ON runs (retry_of) WHERE retry_of IS NOT NULL;
