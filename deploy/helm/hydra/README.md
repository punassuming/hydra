# Hydra Helm chart

Deploys the full Hydra stack for a home-lab / small-cluster Kubernetes
environment: Redis, MongoDB, the scheduler (FastAPI control plane), one or
more worker "pools" (Python and/or Go workers, each independently scaled and
placed), and the React UI.

This chart does **not** assume you push images to a registry — the default
workflow is build locally, load the images directly onto your cluster's
nodes, then `helm install`. See [Building and loading images](#building-and-loading-images)
below. The default values reference bare `hydra-*` image names tagged with
the project version (e.g. `0.3.0`) — the same version release-please tracks for the whole project
(`pyproject.toml`, `ui/package.json`, this chart's `Chart.yaml`, and these
image tags all move together on release).

## What gets deployed

| Component | Kind | Notes |
|---|---|---|
| Redis | StatefulSet + headless Service | single instance, PVC-backed, password and append-only file on by default, no Sentinel/cluster; optional PodDisruptionBudget; can be swapped for an external Redis |
| MongoDB | StatefulSet + headless Service | single instance, PVC-backed, root user on by default, no `--replSet`; optional PodDisruptionBudget; can be swapped for an external MongoDB |
| Scheduler | Deployment + Service | `scheduler.mode: separated` splits API and orchestrator into two Deployments; optional PodDisruptionBudget |
| UI | Deployment + Service | nginx serving the built React app, runtime-configurable API URL |
| Worker pool(s) | one Deployment (+ optional HPA, or KEDA ScaledObject) per `workers[]` entry | mix Python and Go workers freely; KEDA scales a pool on its domain's queue, down to zero |
| Metrics | `HYDRA_METRICS_TOKEN` in the Secret, optional ServiceMonitor | `GET /metrics` on the scheduler; see [docs/metrics.md](../../../docs/metrics.md) |
| Login proxy | Deployment + Service + ConfigMap (only if `authProxy.enabled`) | oauth2-proxy in front of the UI and API; see [docs/login-proxy.md](../../../docs/login-proxy.md) |
| Domain seed Secret | Secret | ADMIN_TOKEN, CREDENTIAL_ENCRYPTION_KEY, default-domain token/password, Redis and MongoDB passwords, MONGO_URL and HYDRA_METRICS_TOKEN — generated once, preserved across upgrades |
| Domain seed Job | Job + RBAC (only if `domainSeed.extraDomains` set) | provisions additional domains beyond the default one |
| Ingress | Ingress ×2 (only if `ingress.enabled`) | one for the UI, one for the scheduler API |

Not included: Postgres or any other job-*target* database — Hydra's own
datastore is Redis + MongoDB only. If you want a Postgres instance to point
`sql` executor jobs at for testing, deploy one separately (it's not part of
Hydra's own stack).

## Prerequisites

- A Kubernetes cluster (k3s, k0s, kind, minikube, or a "real" cluster all work)
- Helm 3
- `kubectl` configured against that cluster
- Docker (or another OCI builder) to build the four images

## Building and loading images

Build all four images from the repo root — tagged to match the version
release-please tracks, so the chart's default image `tag` values need no
override:

```bash
VERSION=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
docker build -f scheduler/Dockerfile  -t hydra-scheduler:$VERSION  .
docker build -f worker/Dockerfile     -t hydra-worker:$VERSION     .
docker build -f go-worker/Dockerfile  -t hydra-go-worker:$VERSION  go-worker
docker build -f ui/Dockerfile         -t hydra-ui:$VERSION         ui
```

Then load them onto your cluster — the exact command depends on what you're
running:

**k3s** (a very common home-lab choice):
```bash
for img in hydra-scheduler hydra-worker hydra-go-worker hydra-ui; do
  docker save "${img}:${VERSION}" | sudo k3s ctr images import -
done
```

**kind:**
```bash
for img in hydra-scheduler hydra-worker hydra-go-worker hydra-ui; do
  kind load docker-image "${img}:${VERSION}"
done
```

**minikube:**
```bash
for img in hydra-scheduler hydra-worker hydra-go-worker hydra-ui; do
  minikube image load "${img}:${VERSION}"
done
```

**Any containerd node reachable over SSH** (generic fallback):
```bash
docker save "hydra-scheduler:${VERSION}" | ssh <node> sudo ctr -n k8s.io images import -
# repeat per image/node
```

With images loaded, `imagePullPolicy: IfNotPresent` (the chart default) means
Kubernetes uses the locally-loaded image instead of trying to pull from a
registry. If you *do* push to a registry (GHCR, a private registry, etc.),
set `imagePullPolicy: Always` and each component's `image.repository`/`tag`
to your registry path, plus `imagePullSecrets` if it's private.

If you'd rather not build locally at all: `.github/workflows/push-images.yml`
builds and pushes all four images to `ghcr.io/<owner>/<image>` automatically
on every release-please tag (`v*`), tagged with that release's version (no
`latest` — every push is tied to a specific release). Point
`image.repository` at `ghcr.io/<owner>/hydra-scheduler` (etc.) and set
`imagePullPolicy: Always` to use it.

## Installing

```bash
helm install hydra deploy/helm/hydra -n hydra --create-namespace \
  --set ui.apiBaseUrl=http://localhost:8000   # see IMPORTANT note below
```

After install, run `helm get notes hydra -n hydra` any time to see the
connection/credential instructions again (they're also printed on install).

### `ui.apiBaseUrl` — read this

The UI image is deployable once and pointed at different scheduler endpoints
per environment via a small runtime-config.js the container regenerates from
`HYDRA_API_BASE_URL` at startup — no rebuild needed. But you must set it
explicitly to whatever URL **your browser** can reach:

- Port-forwarding both services: `http://localhost:8000`
- NodePort: `http://<any-node-ip>:<scheduler-nodeport>`
- Ingress enabled: `http://<ingress.scheduler.host value>`
- Login proxy on (`authProxy.enabled`): leave it empty; it defaults to `/api` on the UI host

Leaving it empty means the UI falls back to its build-time default
(`http://localhost:8000`), which only works if you're port-forwarding the
scheduler to that exact address.

### Upgrading

```bash
helm upgrade hydra deploy/helm/hydra -n hydra -f my-values.yaml
```

`ADMIN_TOKEN`, `CREDENTIAL_ENCRYPTION_KEY`, and the default domain's
token/Redis password are generated once on install and **preserved** across
upgrades (the chart reads back the existing Secret rather than regenerating
it) — an upgrade never invalidates your worker credentials or encrypted
stored credentials.

### Datastore passwords and persistence

By default the in-cluster Redis requires a password and MongoDB creates a
root user, both generated once and kept in the chart Secret (`REDIS_PASSWORD`,
`MONGO_ROOT_PASSWORD`, and a `MONGO_URL` that carries the MongoDB login).
Workers never see either: they sign in to Redis as their domain's ACL user
and never connect to MongoDB. Redis also runs with an append-only file
(`redis.appendOnly`), so queued jobs, running markers and run events survive a
Redis restart.

MongoDB only creates its root user on an **empty** data volume. Turning
`mongodb.auth.enabled` on for a release whose volume already holds data needs
that user created by hand first (or a fresh volume). Turn either off with
`redis.auth.enabled: false` / `mongodb.auth.enabled: false`.

### External Redis or MongoDB

Set `redis.enabled: false` or `mongodb.enabled: false` to use a datastore you
run yourself:

```yaml
redis:
  enabled: false
externalRedis:
  url: redis://redis.example:6379/0     # no password in the URL
  existingSecret: hydra-redis           # Secret with the password
  existingSecretPasswordKey: redis-password
mongodb:
  enabled: false
externalMongodb:
  existingSecret: hydra-mongo           # Secret with the full MONGO_URL
  existingSecretUrlKey: mongo-url
```

`externalRedis.password` and `externalMongodb.url` also work, but put the
credentials in the chart Secret instead of one you manage. The scheduler's
Redis user must be allowed to manage ACL users (`ACL SETUSER`), because it
creates one per domain for the workers, and worker pods must be able to reach
the Redis URL too.

### Security settings

Hydra's own pods (scheduler, orchestrator, workers, domain seed job) run as UID/GID 10001, not root, with
`seccompProfile: RuntimeDefault`, no privilege escalation and every capability dropped (`podSecurityContext`,
`containerSecurityContext`). Jobs run as that user too, so a job that needs root, or a worker using
`impersonate_user`, needs its pool run with other settings. The images set the same non-root `USER`.

The chart makes a `ServiceAccount` and mounts no token in any pod but the domain seed job's (it has its own
account, to create the per-domain worker Secrets): nothing else in Hydra calls the Kubernetes API. `readOnlyRootFilesystem` is off by
default because jobs may write outside `/tmp`; turn it on in `containerSecurityContext` where your jobs allow it.
The bundled Redis and MongoDB keep their images' own users.

### Worker shutdown

On a pod stop (rollout, scale-down, node drain) both worker flavors stop
taking jobs, give running jobs `terminationGracePeriodSeconds - 10` seconds to
finish, then cancel what is left. A cancelled run ends `failed`, and so does
a run whose worker died outright, so the job's `max_retries` decides whether
it runs again. Raise a pool's `terminationGracePeriodSeconds` if its jobs need
longer to finish. `extraEnv` on a pool adds env entries to its workers (for
example `HYDRA_MAX_LOG_BYTES`).

### Worker pools

Edit `workers:` in a values file (list `--set` on nested lists is unreliable
in Helm — prefer a values file for anything beyond a single scalar override).
Each entry is an independent Deployment:

```yaml
workers:
  - name: python-default
    flavor: python        # or "go"
    replicas: 3
    domain: prod
    tags: "batch,data"
    maxConcurrency: 4
    image: { repository: hydra-worker, tag: latest }
    resources: { requests: {cpu: 100m, memory: 128Mi}, limits: {cpu: "1", memory: 1Gi} }
    nodeSelector: { "kubernetes.io/hostname": "gpu-node-1" }   # example placement
    autoscaling: { enabled: true, minReplicas: 1, maxReplicas: 10, targetCPUUtilizationPercentage: 70 }
```

- `flavor: python` gets the full feature set (SQL executor, Kerberos/impersonation).
- `flavor: go` is a lighter footprint per pod and supports the same executor
  types (the SQL executor bridges through the image's Python interpreter) plus
  impersonation/Kerberos on Linux — good for scaling many cheap replicas. The
  Windows bootstrap/watchdog is Python-only (irrelevant to Kubernetes pods).
- All pools targeting `domainSeed.defaultDomain` (default: `prod`) share the
  auto-seeded credentials automatically — no extra setup.
- A pool targeting a domain **other than** `defaultDomain` needs that domain
  listed in `domainSeed.extraDomains` so the seed Job provisions it (see below).
- `autoscaling.type: keda` (KEDA must be installed) scales the pool on its
  domain's queued and running runs instead of CPU, and `minReplicas: 0` lets it
  sleep when idle. See [docs/metrics.md](../../../docs/metrics.md#worker-pools-that-scale-on-the-queue-keda).
  With autoscaling on, the chart leaves the pod count to the autoscaler.

### Metrics

`metrics.enabled` (on by default) generates a scrape token; Prometheus reads
`GET /metrics` on the scheduler Service with it. Set
`metrics.serviceMonitor.enabled` if you run the Prometheus Operator, or
`metrics.public: true` to drop the token and use `prometheus.io/scrape`
annotations (only where nothing untrusted reaches the scheduler). Metric names,
alerts and a sample Grafana dashboard: [docs/metrics.md](../../../docs/metrics.md).

### Login proxy (stopgap)

`authProxy.enabled` puts oauth2-proxy in front of the UI host: people sign in
with your OpenID Connect provider, the UI and API are served from that one
host (API at `/api`), and Hydra records the signed-in user on job edits and
manual runs. Tokens are still needed inside the UI. Setup and limits:
[docs/login-proxy.md](../../../docs/login-proxy.md).

### Multiple domains

The scheduler seeds exactly one domain automatically on its very first boot.
If every worker pool shares that domain (the default), that's all you need.
If you want workers split across multiple domains, add the extra ones here:

```yaml
domainSeed:
  defaultDomain: prod
  extraDomains: ["ml", "integrations"]
```

This runs a post-install/post-upgrade Job that calls the scheduler's admin
API to create each domain and stores its token + Redis ACL password in a
`<release>-domain-<domain>` Secret, which pools targeting that domain read
from automatically. It's idempotent — already-provisioned domains are
skipped on subsequent upgrades, never re-rotated.

### Persistence / storage class

`redis.persistence.storageClassName` and `mongodb.persistence.storageClassName`
default to empty, which uses your cluster's default StorageClass. Common
home-lab provisioners: k3s ships `local-path` by default; if you run
Longhorn, NFS-subdir-external-provisioner, or something else, set the class
name explicitly. Check what's available with:

```bash
kubectl get storageclass
```

### Control-plane separation (advanced)

`scheduler.mode: separated` splits the API (`scheduler.replicas` pods,
`HYDRA_MODE=api`, no background loops) from the orchestrator (a separate
`orchestrator.replicas`-sized Deployment running the scheduling/failover/SLA
loops). Useful if you want to restart or scale the API independently of the
control plane. Default is `combined` (one Deployment does both) — simplest,
and what most home-lab setups want.

The orchestrators (and, in `combined` mode, the scheduler pods) elect one
leader through a Redis lease; only the leader runs the control-plane loops
and the rest are hot standbys. `orchestrator.replicas` defaults to `2` so a
standby takes over within seconds when the leader is restarted or its node
drains (within `HYDRA_ORCHESTRATOR_LEASE_TTL_SECONDS`, default 15, when it
dies outright). `GET /health/orchestration` names the leader and the
standbys.

### Demo mode

Off by default. Set `demoMode.enabled: true` to unlock demo/test UI
elements — an executor smoke test and a `depends_on` dependency-graph demo
(Home's "Demo Tools" button), plus a "Create Demo Domain" and credential
round-trip check (Admin's "Demo Quick Actions" card):

```yaml
demoMode:
  enabled: true
```

This is a UI-declutter switch, not an authorization boundary — every action
those elements trigger goes through the same endpoints (`POST /jobs/`,
`POST /admin/domains`, ...) that already work identically either way, so
turning it on doesn't grant any capability a valid token didn't already
have. Leave it off for a production release.

### Ingress

Off by default (assumes nothing beyond ClusterIP Services). Turn on if you
run an ingress controller (nginx-ingress, Traefik, etc.):

```yaml
ingress:
  enabled: true
  className: nginx
  ui:
    host: hydra.home.lab
  scheduler:
    host: hydra-api.home.lab
```

With the login proxy on, set `ingress.scheduler.enabled: false` unless
clients outside the cluster (such as `hydra-ctl`) need the API host directly.

### High availability (PodDisruptionBudgets)

Off by default for `redis`, `mongodb`, `scheduler`, and `orchestrator` —
each defaults to a single pod, and a `PodDisruptionBudget` at
`minAvailable: 1` for a single-pod component blocks *voluntary* disruption
(`kubectl drain`, node cordon/eviction) entirely until you scale up or
explicitly override it. That's the right call for a production overlay
that wants a human to think twice before draining the node MongoDB
happens to be on, but it can surprise routine node maintenance on a
home-lab cluster, so it's opt-in:

```yaml
redis:
  podDisruptionBudget:
    enabled: true
    minAvailable: 1
mongodb:
  podDisruptionBudget:
    enabled: true
    minAvailable: 1
scheduler:
  podDisruptionBudget:
    enabled: true
    minAvailable: 1
# Only takes effect when scheduler.mode: separated — that's the only
# configuration where the orchestrator (background loops) runs as its own
# Deployment distinct from the API-only scheduler Deployment above.
orchestrator:
  podDisruptionBudget:
    enabled: true
    minAvailable: 1
```

`minAvailable` accepts either an absolute pod count or a Kubernetes
percentage string (e.g. `"50%"`).

## Uninstalling

```bash
helm uninstall hydra -n hydra
```

Helm does **not** delete the Redis/MongoDB PersistentVolumeClaims (this is
intentional — StatefulSet PVCs survive by default so an accidental
`helm uninstall` doesn't destroy your job history). To actually wipe data:

```bash
kubectl delete pvc -n hydra -l app.kubernetes.io/instance=hydra
```

## Shared-cluster deployment checklist

The chart enables inbound NetworkPolicies on bundled Redis and MongoDB. Redis
accepts this release's scheduler, orchestrator and worker pools; MongoDB
accepts only the scheduler and orchestrator. With `authProxy.enabled: true`,
direct scheduler ingress is suppressed even if `ingress.scheduler.enabled` is
true, and the API Service must be ClusterIP. The scheduler accepts the same
release's proxy and domain seed by default. If Prometheus or KEDA needs direct
access in proxy mode, list only your trusted monitoring pod/namespace selectors
in `networkPolicy.schedulerExtraIngress`. NetworkPolicy needs a CNI that
enforces it, rules are additive, and users who can create privileged pods or
port-forward are outside this protection. Test from both allowed and
disallowed peer pods before trusting proxy audit attribution.

For production worker pools and outbound webhooks, use deployment egress
policy. `networkPolicy.workerEgress` accepts standard egress rules
(`null` leaves existing policy alone; an empty list denies all worker egress).
Allow the selected Redis endpoint, cluster DNS and the specific job
destinations only. Set separate policy for scheduler/provider/notification
egress as appropriate. Do not mistake per-run working directories or
non-root containers for an untrusted-job sandbox.

### Stable credentials for Helm template/GitOps

Helm's default generated credentials are suitable only where the chart can
`lookup` the live Secret every upgrade. Template-only GitOps must set a stable,
externally managed Secret name:

```yaml
secrets:
  requireExisting: true
  existingSecret: hydra-managed
```

Provision that Secret in the release namespace first. Include `ADMIN_TOKEN`,
`CREDENTIAL_ENCRYPTION_KEY`, `SEED_DOMAIN` (matching the configured default),
`SEED_DOMAIN_TOKEN`, `SEED_DOMAIN_REDIS_PASSWORD`, and, when enabled,
`HYDRA_METRICS_TOKEN`. Include `REDIS_PASSWORD` for the bundled authenticated
Redis. Use `MONGO_URL` where a separate application URI reference is not
configured. For other layouts, use the same required connection keys shown by
the chart's Secret or the external datastore Secret references. An externally
managed Secret is never created or deleted by this chart. Keep its keys
stable during deployments and back it up securely, especially before moving
a running installation to this mode. Credentials do not rotate safely just
because a new ciphertext or Secret version was applied.

### Least-privilege MongoDB and supported image

The short demo install configures one root Mongo account. **Do not use that
account as the scheduler identity in a shared or production cluster.** Use a
supported external MongoDB and a database-scoped application URI Secret, or
provision and test a separate application user for the bundled instance:

```yaml
mongodb:
  auth:
    enabled: true
    rootExistingSecret: hydra-mongo-root
    appUriSecret: hydra-mongo-app
    appUriSecretKey: mongo-url
```

The root Secret has `MONGO_ROOT_USERNAME` and `MONGO_ROOT_PASSWORD`; never
share it with the scheduler. The application Secret stores a `mongodb` URI
authenticating as an account limited to the configured Hydra database with
permissions to read, write and build its indexes. Provision that account
before the scheduler rollout (bootstrap the database first if using a new
volume). On an existing volume the bootstrap root Secret must match the
already-initialized user. Use your normal secured database provisioning process.

The default new image is MongoDB `7.0.50`. Before an upgrade from the previous
6.0 default, leave `mongodb.image.tag` pinned to the currently running
version until you have a tested backup, migration and rollback plan. Upgrade
one major version at a time and verify the feature compatibility version
using [MongoDB's standalone upgrade guide](https://www.mongodb.com/docs/v7.0/release-notes/7.0-upgrade-standalone/).
The chart does not edit feature compatibility or perform data migration.
