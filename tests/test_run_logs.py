"""Run output: a capped copy on the run document, the full text in run_logs.

Covers scheduler/utils/run_logs.py, its use in run_events._handle_run_end, and
GET /runs/{run_id}/logs (called directly with a fake request).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from scheduler.utils import run_logs


class _Cursor(list):
    def sort(self, key, direction):
        return _Cursor(sorted(self, key=lambda d: d[key], reverse=direction < 0))


def _matches(doc, query):
    for key, cond in query.items():
        value = doc.get(key)
        if isinstance(cond, dict):
            if "$gte" in cond and not value >= cond["$gte"]:
                return False
            if "$lte" in cond and not value <= cond["$lte"]:
                return False
            if "$lt" in cond and not value < cond["$lt"]:
                return False
        elif value != cond:
            return False
    return True


class _FakeCollection:
    def __init__(self):
        self.docs = []

    def insert_many(self, docs, ordered=True):
        self.docs.extend(dict(d) for d in docs)

    def delete_many(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _matches(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    def find(self, query, projection=None):
        return _Cursor(d for d in self.docs if _matches(d, query))

    def find_one(self, query, projection=None):
        return next((d for d in self.docs if _matches(d, query)), None)


def _db():
    return SimpleNamespace(run_logs=_FakeCollection())


def test_clip_head_tail_leaves_short_text_alone():
    assert run_logs.clip_head_tail("hello\n", 64) == ("hello\n", False)


def test_clip_head_tail_keeps_head_and_tail_with_a_marker():
    text = "a" * 100 + "b" * 100
    clipped, truncated = run_logs.clip_head_tail(text, 20)
    assert truncated
    assert clipped.startswith("a" * 10 + "\n")
    assert clipped.endswith("\n" + "b" * 10)
    assert "180 bytes omitted" in clipped


def test_prepare_output_without_truncation_stores_nothing_extra():
    fields, full = run_logs.prepare_output("r1", {"stdout": "ok\n", "stderr": ""}, limit=64)
    assert fields == {"stdout": "ok\n", "stderr": ""}
    assert full == {}


def test_prepare_output_clips_the_document_and_keeps_every_stream_whole():
    payload = {"stdout": "x" * 1000, "stderr": "small"}
    fields, full = run_logs.prepare_output("r1", payload, limit=100)
    assert fields["output_truncated"] is True
    assert fields["stdout_bytes"] == 1000
    assert fields["stderr"] == "small"
    assert len(fields["stdout"].encode()) < 1000
    assert full == {"stdout": "x" * 1000, "stderr": "small"}


def test_prepare_output_records_a_worker_side_clip():
    fields, full = run_logs.prepare_output("r1", {"stdout": "abc", "output_truncated": True}, limit=100)
    assert fields["output_truncated"] is True
    assert fields["worker_output_truncated"] is True
    assert full["stdout"] == "abc"


def test_full_output_round_trips_across_chunks(monkeypatch):
    monkeypatch.setattr(run_logs, "CHUNK_BYTES", 8)
    db = _db()
    text = "".join(f"line {i}\n" for i in range(20))
    run_logs.store_full_output(db, "r1", "prod", {"stdout": text, "stderr": "err"})

    assert run_logs.has_full_output(db, "r1")
    collected, offset = "", 0
    while True:
        piece, offset_next = run_logs.read_full_output(db, "r1", "stdout", offset, limit=5)
        if offset_next == offset:
            break
        collected += piece
        offset = offset_next
    assert collected == text
    assert run_logs.read_full_output(db, "r1", "stderr") == ("err", 3)


def test_storing_again_replaces_the_previous_copy():
    db = _db()
    run_logs.store_full_output(db, "r1", "prod", {"stdout": "first"})
    run_logs.store_full_output(db, "r1", "prod", {"stdout": "second"})
    assert run_logs.read_full_output(db, "r1", "stdout") == ("second", 6)


def test_old_output_is_purged_by_age():
    db = _db()
    run_logs.store_full_output(db, "r1", "prod", {"stdout": "old"})
    deleted = run_logs.delete_output_older_than(db, datetime.now(timezone.utc) + timedelta(seconds=1))
    assert deleted == 1
    assert not run_logs.has_full_output(db, "r1")


def test_run_end_with_long_output_clips_the_document_and_stores_the_full_log(monkeypatch):
    from scheduler import run_events

    monkeypatch.setattr(run_logs, "RUN_DOC_OUTPUT_BYTES", 100)
    db = MagicMock()
    db.job_runs.find_one.return_value = {"_id": "r1", "status": "running", "start_ts": datetime.now(timezone.utc)}
    db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1)
    long_out = "y" * 5000
    payload = {
        "type": "run_end",
        "run_id": "r1",
        "job_id": "j1",
        "domain": "prod",
        "status": "success",
        "returncode": 0,
        "stdout": long_out,
        "stderr": "",
        "end_ts": datetime.now(timezone.utc).timestamp(),
    }
    with patch.object(run_events, "get_db", return_value=db), \
         patch.object(run_events, "store_full_output") as store, \
         patch.object(run_events, "_trigger_dependents"):
        run_events._handle_run_end(payload)

    (_filter, update), _kw = db.job_runs.update_one.call_args_list[0]
    doc = update["$set"]
    assert doc["output_truncated"] is True
    assert doc["stdout_bytes"] == 5000
    assert len(doc["stdout"]) < 5000
    store.assert_called_once_with(db, "r1", "prod", {"stdout": long_out, "stderr": ""})


def test_run_end_with_short_output_stores_nothing_extra():
    from scheduler import run_events

    db = MagicMock()
    db.job_runs.find_one.return_value = {"_id": "r1", "status": "running", "start_ts": datetime.now(timezone.utc)}
    db.job_runs.update_one.return_value = SimpleNamespace(matched_count=1)
    payload = {"type": "run_end", "run_id": "r1", "job_id": "j1", "domain": "prod", "status": "success", "stdout": "ok"}
    with patch.object(run_events, "get_db", return_value=db), \
         patch.object(run_events, "store_full_output") as store, \
         patch.object(run_events, "_trigger_dependents"):
        run_events._handle_run_end(payload)

    store.assert_not_called()
    (_filter, update), _kw = db.job_runs.update_one.call_args_list[0]
    assert "output_truncated" not in update["$set"]


def _request(domain="prod", is_admin=False):
    return SimpleNamespace(state=SimpleNamespace(domain=domain, is_admin=is_admin))


def _logs_db(run_doc):
    db = _db()
    db.job_runs = MagicMock()
    db.job_runs.find_one.return_value = run_doc
    return db


def test_logs_endpoint_reads_the_run_document_when_nothing_was_clipped():
    from scheduler.api.logs import get_run_logs

    db = _logs_db({"_id": "r1", "domain": "prod", "status": "success", "stdout": "hello\n", "stderr": ""})
    with patch("scheduler.api.logs.get_db", return_value=db):
        page = get_run_logs("r1", _request())
        again = get_run_logs("r1", _request(), out_offset=page["out_offset"], err_offset=page["err_offset"])

    assert page == {"stdout": "hello\n", "stderr": "", "out_offset": 6, "err_offset": 0, "done": True}
    assert again["stdout"] == "" and again["out_offset"] == 6


def test_logs_endpoint_reads_the_full_log_when_the_document_was_clipped():
    from scheduler.api.logs import get_run_logs

    db = _logs_db({"_id": "r1", "domain": "prod", "status": "failed", "stdout": "clipped", "output_truncated": True})
    run_logs.store_full_output(db, "r1", "prod", {"stdout": "the whole thing", "stderr": "e"})
    with patch("scheduler.api.logs.get_db", return_value=db):
        page = get_run_logs("r1", _request(), out_offset=4)

    assert page["stdout"] == "whole thing"
    assert page["out_offset"] == len("the whole thing")
    assert page["stderr"] == "e"


def test_logs_endpoint_is_domain_scoped():
    from scheduler.api.logs import get_run_logs

    db = _logs_db({"_id": "r1", "domain": "beta", "status": "success", "stdout": "secret"})
    with patch("scheduler.api.logs.get_db", return_value=db):
        with pytest.raises(HTTPException) as exc:
            get_run_logs("r1", _request(domain="alpha"))
        assert exc.value.status_code == 403
        assert get_run_logs("r1", _request(domain="alpha", is_admin=True))["stdout"] == "secret"


def test_logs_endpoint_404s_for_an_unknown_run():
    from scheduler.api.logs import get_run_logs

    db = _logs_db(None)
    with patch("scheduler.api.logs.get_db", return_value=db):
        with pytest.raises(HTTPException) as exc:
            get_run_logs("nope", _request())
    assert exc.value.status_code == 404
