# Job parameters

Run-time parameters let you pass values into a single run without editing the
job definition. They reach the job as **environment variables**.

## How to pass them

| Where | Example |
| --- | --- |
| API | `POST /jobs/{id}/run` with `{"params": {"DATE": "2026-07-22"}}` |
| CLI | `hydra-ctl run nightly-report --param DATE=2026-07-22 --param REGION=eu` |
| UI | Job detail -> **Run Now** -> "Run with Parameters", one `KEY=VALUE` per line |
| Scheduler | Scheduled runs, backfills and artifact triggers add the `HYDRA_*` params listed below |

## Naming convention

A param `FOO=bar` becomes the environment variable `FOO=bar`, under exactly that
name, on **both** worker flavors (Python and Go). There is no prefix.

```bash
# job script
echo "report for $DATE in $REGION"
```

- **Key format:** `^[A-Za-z_][A-Za-z0-9_]*$`, at most 128 characters. The API
  rejects anything else with a `422` naming the key; the CLI and the UI modal
  check the same rule before sending.
- **Values are strings.** The CLI never JSON-coerces them (`--param retries=2`
  sends `"2"`), and structured data is just a string your script parses.
- **Case is preserved.** `date` and `DATE` are different variables.

### Precedence

Later wins:

1. the worker's own environment
2. the job's `executor.env`
3. run params
4. values the worker sets itself (for example `KRB5CCNAME` for Kerberos jobs)

So a param overrides a same-named `executor.env` entry, which is how you
override a job's default for one run.

### Which executors see them

Params are environment variables, so they reach executors that start a process:
shell, python, batch, powershell, external and sql. The `http` and `sensor`
executors do not use the process environment.

### Caution: names are not restricted beyond the format

Validation is format-only. A caller who may run a job can set any valid
variable name for that run, including `PATH`, `LD_PRELOAD` or `PYTHONPATH`.
Treat the permission to run a job with params as the permission to control its
environment.

## Names set by the scheduler

These are ordinary params whose keys happen to start with `HYDRA_`:

| Name | Set when | Value |
| --- | --- | --- |
| `HYDRA_SCHEDULED_TS` | a run made by the schedule or a backfill, and its retries | the schedule tick the run is for, ISO 8601 in UTC (`2026-07-22T02:00:00+00:00`) |
| `HYDRA_EXECUTION_DATE` | the same runs | the tick's date, `YYYY-MM-DD` (UTC) |
| `HYDRA_IS_BACKFILL` | a backfill run | `true` |
| `HYDRA_UPSTREAM_ARTIFACT_METADATA` | a job triggered by an artifact | JSON string of the artifact's metadata |
| `HYDRA_PIPELINE`, `HYDRA_PIPELINE_RUN_ID`, `HYDRA_PIPELINE_TASK` | a task run of a [pipeline](../pipelines.md) | the pipeline's name, the pipeline run's id, the task's name |
| `HYDRA_UPSTREAM_OUTPUTS` | a pipeline task whose direct upstream tasks emitted outputs | JSON: `{task: {output name: metadata}}` |

A value you pass yourself under one of these names wins over the scheduler's.
A late run (a catch-up after downtime, or a retry) still gets the tick it was
meant for, not the time it started, so use these instead of `date` in a job
that processes "yesterday's" data.

A backfill walks the job's own schedule: a cron or interval job gets one run
per tick in the range (at most 5000), and any other job one run per day.
Lite sets `HYDRA_SCHEDULED_TS` and `HYDRA_EXECUTION_DATE` on its scheduled runs
the same way. Every task of a scheduled or backfilled pipeline run gets the
pipeline run's tick, so the whole pipeline works on the same day; params given
when a pipeline is triggered override the pipeline's and the task's own.

## Changed in this release

Earlier versions of the **Go** worker also exposed each param as
`HYDRA_PARAM_<KEY>` and did not document the raw name. The prefixed form is
gone: change `$HYDRA_PARAM_DATE` to `$DATE`. The Python worker never used the
prefix, so Python-only deployments are unaffected.

## For maintainers

The mapping is implemented twice and pinned by one shared fixture:
`worker/utils/params.py` (Python) and `executor.buildEnv` in
`go-worker/internal/executor/executor.go` (Go), both checked against
`tests/fixtures/param_env_contract.json`. Change the rule in both workers and
the fixture together. Params survive being re-queued after a worker failure or
detach (`scheduler/utils/requeue.py`), but a run that was already *running* when
its worker died is retried with its defaults, because params are not stored
anywhere durable.
