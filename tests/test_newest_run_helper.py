"""Helpers of the release-gated suite in tests/acceptance, checked on every CI run (that suite only runs on release PRs).

The file name avoids the word "acceptance": tests/acceptance/conftest.py skips every collected test whose path has it.
"""

from acceptance._jobs import newest_run


def test_newest_run_is_the_last_started_not_the_first_listed():
    # GET /jobs/{id}/runs lists runs oldest first, by start_ts.
    runs = [
        {"_id": "cut-off", "status": "failed", "start_ts": "2026-12-20T03:30:05+00:00"},
        {"_id": "retry", "status": "success", "start_ts": "2026-12-20T03:30:17+00:00"},
    ]
    assert newest_run(runs)["_id"] == "retry"


def test_a_run_not_started_yet_is_the_newest():
    runs = [
        {"_id": "queued-retry", "status": "dispatched", "start_ts": None},
        {"_id": "cut-off", "status": "failed", "start_ts": "2026-12-20T03:30:05+00:00"},
    ]
    assert newest_run(runs)["_id"] == "queued-retry"


def test_no_runs():
    assert newest_run([]) is None
