# Pipelines

A pipeline runs several existing jobs as one unit: each trigger (a schedule tick,
a manual run, a backfill date) creates one **pipeline run**, and a task in that
run starts only once its upstream tasks *in the same run* have finished,
according to the task's trigger rule. Every task gets the run's date and params,
and can hand small values to the tasks after it.

Pipelines are a separate definition. A job's own `depends_on` and
`triggers_on_artifacts` are unchanged and unrelated: `depends_on` still starts a
job after *any* successful run of an upstream job, with no grouping and no
fan-in. Use a pipeline when a step must wait for several others, when a whole
chain shares one run date, or when you want to rerun just the failed part.

Both editions (full and lite) support pipelines with the same file format, API
and `hydra-ctl` commands.

## The file

```yaml
pipeline: nightly-orders          # or `name:`; `kind: pipeline` is accepted and ignored
description: Orders ETL and report
schedule:                         # leave out for manual runs and backfills only
  mode: cron
  cron: "0 2 * * *"
  timezone: Europe/London
params:                           # given to every task
  REGION: eu
max_active_runs: 1                # pipeline runs in progress at once; later ones wait as `queued`
tasks:
  - name: extract
    job: extract-orders           # a job name or id in the same domain
  - name: clean-eu
    job: clean-orders
    depends_on: [extract]
    params: {SHARD: eu}           # task params override pipeline params
  - name: clean-us
    job: clean-orders
    depends_on: [extract]
    params: {SHARD: us}
  - name: load
    job: load-warehouse
    depends_on: [clean-eu, clean-us]   # waits for both
  - name: notify
    job: send-report
    depends_on: [load]
    trigger_rule: all_done        # runs whether `load` succeeded or not
```

A full example is in [`examples/pipeline-nightly.yaml`](../examples/pipeline-nightly.yaml).

Rules checked when the pipeline is saved (and by `hydra-ctl validate`):

- Task names are unique, 1 to 64 letters, digits, `_` or `-`.
- Every `depends_on` entry names another task of the pipeline, and there is no cycle.
- Every `job` names an existing job in the pipeline's domain. The job's id is
  stored, so renaming the job later does not break the pipeline. Deleting a job
  that a pipeline uses is refused (409) until the pipeline stops using it.
- At most 200 tasks. A schedule must be `cron` or `interval`; `enabled: false`
  pauses it (manual runs and backfills still work).

A task runs its job whether or not the job's own schedule is enabled, so a job
that should run only inside the pipeline can have its schedule disabled. Note
that a job created with `mode: immediate` still runs once when it is created,
as it always has; give such jobs a disabled cron schedule instead (the example
file does).

The same job may appear in several tasks (as `clean-orders` does above). Each
task run is an ordinary run of its job: it shows in the job's history, uses the
job's executor, timeout, retries and affinity, and its logs are read the usual
way.

## Trigger rules

A task's rule looks at the final states of its **direct** upstream tasks.

| Rule | The task starts when | If that can no longer happen |
| --- | --- | --- |
| `all_success` (default) | every upstream succeeded | `upstream_failed` (or `skipped` if an upstream was skipped and none failed) |
| `all_done` | every upstream finished, however it ended | (never) |
| `one_success` | at least one upstream succeeded, without waiting for the rest | `upstream_failed` (or `skipped` if none failed) |
| `one_failed` | at least one upstream failed, without waiting for the rest | `skipped` |
| `none_failed` | every upstream finished and none failed (succeeded or skipped) | `upstream_failed` |

`failed` covers a run that ended `failed` or `timed_out` after its retries.
`upstream_failed` and `skipped` tasks never start, and they count as finished for
the tasks after them, so failure flows down the graph and an `all_done` cleanup
task at the end still runs.

Task states: `none` (waiting), `queued`, `running`, `success`, `failed`,
`upstream_failed`, `skipped`. A pipeline run is `queued` (waiting for a free
`max_active_runs` slot), `running`, then `success` when every task succeeded or
was skipped, `failed` when any task failed or was `upstream_failed`, or
`cancelled`.

## Retries

A task's retries are its job's `max_retries` and `retry_delay_seconds`. A retry
is a new run of the same task in the same pipeline run; the task stays `queued`
or `running` through it and only becomes `failed` when the job's retries are
used up. Runs cut off by a worker shutdown or a lost worker follow the same
setting.

## Run date and params

Every task run in a pipeline run gets the same:

| Name | Value |
| --- | --- |
| `HYDRA_PIPELINE` | the pipeline's name |
| `HYDRA_PIPELINE_RUN_ID` | the pipeline run's id |
| `HYDRA_PIPELINE_TASK` | this task's name |
| `HYDRA_SCHEDULED_TS` | the schedule tick the pipeline run is for (scheduled and backfill runs) |
| `HYDRA_EXECUTION_DATE` | that tick's date, `YYYY-MM-DD` (UTC), or the backfill day for a pipeline with no schedule |
| `HYDRA_IS_BACKFILL` | `true` on backfill runs |
| `HYDRA_UPSTREAM_OUTPUTS` | JSON of the direct upstream tasks' outputs, when any emitted one (below) |

A manual run (`hydra-ctl pipeline run`, the Run now button) has no tick, so it
gets no `HYDRA_SCHEDULED_TS` or `HYDRA_EXECUTION_DATE` unless you pass them as
params; to rerun a past day, use a backfill for that one day.

Params are merged in this order, later wins: the pipeline's `params`, the
task's `params`, then params given when the run was triggered
(`hydra-ctl pipeline run --param KEY=VALUE`). A task's retry gets the same
params and run date as the first try, so a task that processes "the run date's
data" processes the same day however late it runs. See
[job parameters](reference/job-parameters.md) for how params reach a job.

## Passing small values between tasks

A task publishes an output the same way a job publishes an artifact, by printing
one line to stdout:

```sh
echo '__HYDRA_ARTIFACT__: {"name": "orders", "metadata": {"rows": 1520, "path": "s3://bucket/orders/2026-12-15.parquet"}}'
```

Inside a pipeline run the `metadata` is also recorded as that task's output
under `name`, and every **direct** downstream task receives the outputs of its
upstream tasks in `HYDRA_UPSTREAM_OUTPUTS`:

```json
{"clean-eu": {"orders": {"rows": 1520, "path": "s3://..."}}, "clean-us": {"orders": {"rows": 980, "path": "s3://..."}}}
```

The variable is only set when at least one direct upstream emitted something, so
read it with a default (`os.environ.get("HYDRA_UPSTREAM_OUTPUTS", "{}")`).

Outputs are for small values: a row count, a file path, a version. Each is at
most 16 KiB as JSON and a task keeps at most 32; a bigger or extra one is
dropped and noted on the task as a warning. Put data itself in files or object
storage and pass its path. Outputs are also published as ordinary artifacts, so
jobs with a matching `triggers_on_artifacts` are still started by them.

## Pipeline runs do not fire `depends_on`

A task run finishing does **not** start the jobs that list its job in
`depends_on`; inside a pipeline the pipeline decides what runs next. Failure
alerts (webhooks, email) still fire for task runs as for any run.

## Reruns, cancels and backfills

- **Rerun** a failed pipeline run: the failed and `upstream_failed` tasks and
  everything downstream of them run again in the same pipeline run, with the
  same run date and params. Tasks that succeeded keep their state and outputs.
  `--from TASK` reruns that task and everything after it instead, even if they
  succeeded. A pipeline run that is still in progress cannot be rerun (409).
- **Cancel** stops a pipeline run: tasks that have not started are skipped and
  task runs still waiting for a worker are dropped. Task runs already executing
  are left to finish; stop one with `hydra-ctl kill <run-id>` (or
  `POST /runs/{id}/kill`) if you need to.
- **Backfill** creates one pipeline run per tick of the pipeline's schedule in a
  date range (one per day if it has no schedule), each with its own run date and
  `HYDRA_IS_BACKFILL=true`. They queue behind `max_active_runs` like any other
  run. A range covers at most 366 days.

## hydra-ctl

```sh
hydra-ctl validate -f pipeline.yaml         # checks the file and the jobs it names; exit 1 if invalid
hydra-ctl apply -f pipeline.yaml            # creates or updates by name
hydra-ctl get pipelines
hydra-ctl describe pipeline nightly-orders
hydra-ctl pipeline run nightly-orders --param REGION=us --wait   # exit 5 if it does not succeed
hydra-ctl get pipelineruns nightly-orders
hydra-ctl describe pipelinerun <pipeline-run-id>
hydra-ctl pipeline rerun <pipeline-run-id> [--from load]
hydra-ctl pipeline cancel <pipeline-run-id>
hydra-ctl pipeline backfill nightly-orders --from 2026-12-01 --to 2026-12-07
hydra-ctl delete pipeline nightly-orders
```

`apply` and `validate` recognise a pipeline file by its `pipeline:` key (or
`kind: pipeline`); other files are still treated as jobs.

## API

| Method and path | Does |
| --- | --- |
| `GET /pipelines/` | list, each with its latest run |
| `POST /pipelines/validate` | 200 with `{valid, errors, order}` |
| `POST /pipelines/` | create (422 on errors, 409 on a duplicate name) |
| `POST /pipelines/apply` | create or update by name; adds `created: true/false` |
| `GET /pipelines/{name or id}` | read |
| `PUT /pipelines/{name or id}` | replace |
| `DELETE /pipelines/{name or id}` | delete (409 while a run is in progress) |
| `GET /pipelines/{ref}/graph` | `{nodes, edges}` |
| `POST /pipelines/{ref}/run` | body `{params}`; returns `pipeline_run_id` |
| `POST /pipelines/{ref}/backfill` | body `{start_date, end_date, params}` |
| `GET /pipelines/{ref}/runs` | that pipeline's runs, newest first |
| `GET /pipeline-runs/` | all pipeline runs (`?status=`) |
| `GET /pipeline-runs/{id}` | one run with every task's state, reason, outputs and run |
| `POST /pipeline-runs/{id}/rerun` | body `{from_task}` optional |
| `POST /pipeline-runs/{id}/cancel` | |

Task runs carry `pipeline_id`, `pipeline_run_id` and `pipeline_task`, and a
retry carries `retry_of` (the run it retries), in `GET /runs/{id}` and the
history endpoints.

## UI

**Pipelines** in the navigation lists pipelines with their last run and a Run
now button. A pipeline's page draws the graph in columns (each task one column
to the right of its deepest upstream), coloured by the selected run's task
states, with the run history underneath. Clicking a task opens its run (logs
included); a failed run has a "Rerun failed tasks" button and a run in progress
a "Cancel run" button.

## How it works

The spec is frozen into each pipeline run when it is created, so editing the
pipeline does not change runs already in progress. When a task run starts,
ends or emits an output, the scheduler re-evaluates that pipeline run and
queues every task that became ready; a maintenance pass does the same every
loop to catch anything missed (a lost event, a restart) and requeues a task
whose run has disappeared. In the full edition each change to a pipeline run is
a compare-and-set on a version number, so two schedulers never start the same
task twice; lite holds its store lock instead. A scheduled pipeline advances its
`next_run_at` with the same compare-and-set the job trigger loop uses.
