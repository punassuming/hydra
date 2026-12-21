-- A run's follow-ups (retry, dependents, failure webhooks, pipeline advance) are owed from the moment it ends until
-- they have all been done. finish_run sets followups_pending=1 in the same transaction as the terminal write; the
-- lifecycle sets it back to 0 once the follow-ups ran, and adds 1 for each failed try. A run left above 0 (the
-- daemon stopped in between, or a follow-up failed) is picked up again by the maintenance loop and at start-up,
-- up to Store.FOLLOWUP_MAX_TRIES tries. Runs that ended before this migration count as done.
ALTER TABLE runs ADD COLUMN followups_pending INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_runs_followups_pending ON runs(end_ts) WHERE followups_pending > 0;
