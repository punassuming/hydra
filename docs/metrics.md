# Metrics and autoscaling (full edition)

The scheduler serves Prometheus metrics at `GET /metrics` and the numbers a worker pool scales on at
`GET /metrics/queue?domain=<domain>`. Nothing extra is installed: the text format is written by
`scheduler/metrics.py`.

## Reading them

Both endpoints need one of:

- the metrics token, `HYDRA_METRICS_TOKEN`, as `Authorization: Bearer <token>` (it opens nothing else);
- the admin token;
- nothing, when `HYDRA_METRICS_PUBLIC=true`. Only use that where nothing untrusted can reach the scheduler.

The Helm chart generates the metrics token in its Secret (`metrics.enabled`, on by default) and keeps it across
upgrades. With `metrics.serviceMonitor.enabled` it adds a Prometheus Operator `ServiceMonitor` that scrapes with that
token. With `metrics.public` it adds the `prometheus.io/scrape` annotations to the scheduler Service instead.

```bash
TOKEN=$(kubectl get secret hydra-secrets -o jsonpath='{.data.HYDRA_METRICS_TOKEN}' | base64 -d)
kubectl port-forward svc/hydra-scheduler 8000 &
curl -H "Authorization: Bearer $TOKEN" localhost:8000/metrics
curl -H "Authorization: Bearer $TOKEN" 'localhost:8000/metrics/queue?domain=prod'
```

## What is there

Counters and histograms are added up where run events are handled and kept in one Redis hash
(`hydra:metrics:v1`), so every scheduler replica serves the same totals. If Redis loses them, Prometheus' `rate()` and
`increase()` treat it as a counter reset. Gauges are read from Redis and MongoDB at scrape time.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `hydra_runs_started_total` | counter | domain | Runs a worker started |
| `hydra_runs_finished_total` | counter | domain, status | Runs that ended, by that attempt's status |
| `hydra_run_retries_total` | counter | domain | Retries queued after a failed or timed-out run |
| `hydra_sla_misses_total` | counter | domain | Runs that went past their job's SLA |
| `hydra_run_events_dead_total` | counter | domain | Run events parked after failing every retry |
| `hydra_run_duration_seconds` | histogram | domain | Start to end of each run |
| `hydra_run_queue_wait_seconds` | histogram | domain | Queued to started |
| `hydra_queue_pending` | gauge | domain | Runs waiting for a worker |
| `hydra_queue_delayed` | gauge | domain | Runs waiting out a retry delay or a later start |
| `hydra_runs_active` | gauge | domain, status | Runs `dispatched` to a worker or `running` |
| `hydra_queue_demand` | gauge | domain | pending + dispatched + running: the work that needs a slot |
| `hydra_workers` | gauge | domain, state | Workers `online`, `draining` or `offline` (heartbeat lapsed) |
| `hydra_worker_slots` | gauge | domain | Slots (`max_concurrency`) of online workers |
| `hydra_worker_slots_busy` | gauge | domain | Slots in use on online workers |
| `hydra_pipeline_runs_active` | gauge | domain, status | Pipeline runs `queued` or `running` |
| `hydra_run_events_retrying` | gauge | domain | Run events whose handling failed, waiting to be tried again |
| `hydra_run_events_dead` | gauge | domain | Run events parked in `run_events:<domain>:dead` after `RUN_EVENT_MAX_ATTEMPTS` (default 10) failures |
| `hydra_orchestrator_heartbeat_age_seconds` | gauge | | Seconds since the leader orchestrator's heartbeat |
| `hydra_orchestrator_leader` | gauge | | 1 when an orchestrator holds the lease |
| `hydra_orchestrator_standbys` | gauge | | Orchestrators waiting as hot standbys |
| `hydra_scrape_errors` | gauge | | Groups of gauges that could not be read in this scrape |

Alerts worth starting with:

```yaml
- alert: HydraSchedulingStopped
  expr: max(hydra_orchestrator_heartbeat_age_seconds) > 60 or absent(hydra_orchestrator_heartbeat_age_seconds)
  for: 2m
- alert: HydraRunEventsParked
  expr: sum by (domain) (hydra_run_events_dead) > 0
- alert: HydraQueueBackedUp
  expr: sum by (domain) (hydra_queue_pending) > 0 and sum by (domain) (hydra_worker_slots) == 0
  for: 10m
- alert: HydraRunsFailing
  expr: sum by (domain) (rate(hydra_runs_finished_total{status=~"failed|timed_out"}[15m])) > 0
  for: 15m
```

A sample Grafana dashboard is in [`deploy/grafana/hydra-dashboard.json`](../deploy/grafana/hydra-dashboard.json)
(import it and pick your Prometheus data source).

## Worker pools that scale on the queue (KEDA)

With [KEDA](https://keda.sh) installed in the cluster, a worker pool in the Helm chart can scale on its domain's
queue instead of CPU:

```yaml
workers:
  - name: python-default
    domain: prod
    maxConcurrency: 4
    autoscaling:
      enabled: true
      type: keda
      minReplicas: 0       # sleep when nothing is queued or running
      maxReplicas: 20
      keda:
        targetRunsPerPod: null   # default: maxConcurrency
        pollingInterval: 15
        cooldownPeriod: 300      # seconds idle before scaling to zero
```

The chart adds a `ScaledObject` whose `metrics-api` trigger reads `demand` from `/metrics/queue` with the metrics
token. KEDA aims for `demand / targetRunsPerPod` pods, so with the default each pod's slots are about full. The first
queued run wakes a pool at zero.

Things to know:

- Demand is per domain. Two pools on the same domain each see the whole queue; give them different domains, or scale
  only one of them on the queue.
- Scaling down sends SIGTERM to pods KEDA picks, busy or not. A worker stops taking new runs and lets running ones
  finish within `terminationGracePeriodSeconds`; runs still going after that end failed and follow `max_retries`.
  Give long-running pools a longer grace period or a longer `cooldownPeriod`.
- Runs needing tags or users that only a sleeping pool offers wait as pending until the pool wakes.
- One pod per run (pod-per-task) is not offered; pools of long-lived workers are the model.
