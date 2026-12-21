# Catalog, history, and live stream bounds

The distributed scheduler supports cursor pagination on `/jobs/`, `/jobs/{id}/runs`,
`/history/`, and `/overview/jobs`. Send `paged=true&limit=50` and copy the
returned `next_cursor` unchanged when `has_more` is true. Sorting is newest
first, with ID as the tie-breaker. Rows that start during a traversal may move
between pages; a cursor is not a read snapshot. Search on the catalog and
overview treats the input as literal text. Use `name` on the catalog for an
exact match.

Without `paged=true`, callers still get the legacy array shape, capped at 1,000
catalog/history rows, 100 rows for one job's runs, or 200 overview rows. The
dashboard uses the paged shapes for operator drill-down and a separate
`/overview/statistics?summary=true` query for global counters, so displayed
totals don't depend on how many jobs fit on one page.

Run lists and history return metadata and bounded text tails by default
(up to 4,096 characters per stream). Use `summary=true` to omit output entirely.
Clients that still need embedded output can request `include_logs=true` on
these two endpoints (at most 20 rows per response); preferred full-log access
is the run-specific `/runs/{id}/logs` endpoint. CLI audit export follows all
pages in the selected domain.

The scheduler admits at most 128 concurrent SSE responses per process, and
32 per Hydra domain, by default. Override those limits with
`HYDRA_SSE_MAX_CONNECTIONS` and `HYDRA_SSE_MAX_PER_DOMAIN`. A full pool returns
429 with `Retry-After`. The event feed uses bounded async subscriber queues
and drops events for slow clients. Log streams use async Redis I/O, with a
separate bounded subscription per admitted client and a 10-second send timeout.
Both close resources when disconnected; the live feed is not a durable audit log.
