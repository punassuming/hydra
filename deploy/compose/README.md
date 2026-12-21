# Compose deployment: operational tooling

The standard way to run Hydra via Docker Compose is the root
[`docker-compose.yml`](../../docker-compose.yml) (+ `docker-compose.worker.yml`
or one of its variants for a worker) — see the main
[`README.md`](../../README.md#docker-deployment) for that. This directory
holds operational tooling *beyond* what `docker compose` itself provides:
encrypted backup/restore, post-deploy live verification, and a worker
network-boundary check. Every value below is overridable — copy
[`.env.example`](.env.example) to `.env` here to point it at a different
host/checkout without editing the scripts.

## Prerequisites

- Docker Engine with Compose v2 on the deployment host.
- A git checkout at `HYDRA_DEPLOY_REPO_ROOT` (default `/opt/hydra`) that
  is the intended deployed revision.
- Protected secret files under `HYDRA_DEPLOY_SECRETS_DIR` (default
  `/opt/hydra/secrets`), each mode `0600`, readable only by the service
  operator, never committed:
  - `hydra-scheduler.env` — the scheduler's control-plane secrets (admin
    token, etc.), loaded via `docker-compose.yml`'s `env_file: .env` (point
    `.env` at this file, or copy its contents in).
  - `hydra-worker.env` — domain-scoped worker credentials only.
  - `hydra-datastore.env` — only if you've opted into Redis/Mongo auth (see
    the main README's "Hardening, opt-in" section); contains
    `SCHEDULER_REDIS_PASSWORD`, `MONGO_INITDB_ROOT_USERNAME`,
    `MONGO_INITDB_ROOT_PASSWORD`, and (if you maintain a separate scoped
    Mongo application user beyond the root user) `MONGO_APP_USERNAME`/
    `MONGO_APP_PASSWORD`.
  - `hydra-backup.env` — only for `backup-volumes.sh`/`restore-isolated.sh`;
    contains `HYDRA_BACKUP_PASSPHRASE`.

See [`RUNBOOK.md`](RUNBOOK.md) for the deploy/verify/rollback/backup
procedures themselves.

## Scripts

All read their protected secret files directly (mode-600-checked) and never
print credentials. All pick up `HYDRA_DEPLOY_*` overrides from a `.env` in
this directory if present (see `.env.example`).

- `scripts/backup-volumes.sh [DEST]` — stops the stack briefly for a
  consistent raw-volume copy, encrypts Mongo and Redis separately (GPG
  symmetric), restarts the stack. Never uses `down -v`.
- `scripts/restore-isolated.sh BACKUP_DIR` — decrypts a backup into brand-new,
  disposable, internal-only-networked containers/volumes (never touches the
  live deployment), asserts both authenticated access works and
  unauthenticated access is rejected, then tears everything down.
- `scripts/verify-live.sh` — checks the live deployment's running images
  match what's currently checked out, containers are healthy, `/health`
  reports the expected worker count, unauthenticated `/jobs/` is rejected,
  the UI responds, and Redis/Mongo have no host-published ports.
- `scripts/verify-worker-boundary.sh` — checks the worker container's
  hardening (non-root UID/GID, read-only rootfs, no added capabilities, no
  mounts, `no-new-privileges`) and that it can reach Redis/Mongo but not the
  open internet.

## Production exposure and MongoDB upgrade

The base Compose API/UI bind to `127.0.0.1` unless you deliberately choose
`BIND_IP`. Keep remote access behind a TLS reverse proxy and a firewall rule
limited to the intended network. The bundled database ports are not published.
The no-auth datastore defaults are for disposable development, not shared
deployments. Set Redis authentication and use a separate Mongo application
account limited to the Hydra database. Keep the root account out of
`MONGO_URL`. Keep worker domain credentials separate from scheduler credentials.

New stacks use the supported MongoDB `7.0.50` image by default. Before upgrading
an existing MongoDB 6.0 data volume, set `MONGO_IMAGE_TAG` to the version now
running, back up the volume, rehearse restoring it on an isolated deployment,
and verify the server's feature compatibility version before making a
one-major-version upgrade. Take the steps in
[MongoDB's standalone upgrade guide](https://www.mongodb.com/docs/v7.0/release-notes/7.0-upgrade-standalone/).
Do not point an older server at data written by a newer one, or advance feature
compatibility before verifying the rollback plan. For a fresh deployment you
can use a currently supported external MongoDB instead. The compatible CPU
requirement still applies.

Raw-volume backups now record the Compose Mongo and Redis image references.
Old backups require `HYDRA_RESTORE_MONGO_IMAGE` set explicitly to a trusted
version that wrote the backup (for example the specific 6.0 patch in use
then). Don't use a newer default image to prove a backup can be restored.
