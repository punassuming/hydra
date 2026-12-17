"""Full run output kept outside the run document.

A run document stores at most ``RUN_DOC_OUTPUT_BYTES`` of each stream (head and
tail, with a marker for what was left out) so a chatty job can never push the
document towards MongoDB's 16 MB limit. When a stream is longer than that, the
whole text the worker sent is written to the ``run_logs`` collection in
fixed-size byte chunks, and ``GET /runs/{run_id}/logs`` pages through it with
byte offsets, the same shape the lite edition serves from its log files.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

STREAMS = ("stdout", "stderr")
# Each chunk document stays far below MongoDB's 16 MB document limit.
CHUNK_BYTES = 1024 * 1024
# Matches the lite edition's per-request read size.
MAX_READ_BYTES = 2 * 1024 * 1024
DEFAULT_RUN_DOC_OUTPUT_BYTES = 1024 * 1024
COLLECTION = "run_logs"  # accessed as db.run_logs


def _env_bytes(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


RUN_DOC_OUTPUT_BYTES = _env_bytes("HYDRA_RUN_DOC_OUTPUT_BYTES", DEFAULT_RUN_DOC_OUTPUT_BYTES)


def clip_head_tail(text: str, limit: int) -> Tuple[str, bool]:
    """Keep the first and last ``limit // 2`` bytes of ``text`` with a marker between.

    Returns ``(text, truncated)``. Text within ``limit`` bytes is returned unchanged.
    """
    data = (text or "").encode("utf-8", errors="replace")
    if len(data) <= limit:
        return text or "", False
    half = max(1, limit // 2)
    omitted = len(data) - 2 * half
    head = data[:half].decode("utf-8", errors="ignore")
    tail = data[-half:].decode("utf-8", errors="ignore")
    marker = (
        f"\n[hydra] ... {omitted} bytes omitted; run `hydra-ctl logs <run_id>` "
        "(or GET /runs/<run_id>/logs) for the full output ...\n"
    )
    return head + marker + tail, True


def prepare_output(run_id: str, payload: Mapping[str, Any], limit: Optional[int] = None) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Split a run_end payload's output into run-document fields and full streams to keep.

    Returns ``(doc_fields, full_streams)``. ``full_streams`` is empty unless a stream
    was clipped for the document, in which case it holds every stream's full text so
    the stored log is complete.
    """
    limit = limit or RUN_DOC_OUTPUT_BYTES
    fields: Dict[str, Any] = {}
    texts = {stream: str(payload.get(stream) or "") for stream in STREAMS}
    truncated = False
    for stream, text in texts.items():
        fields[stream], clipped = clip_head_tail(text, limit)
        truncated = truncated or clipped
    if payload.get("output_truncated"):
        # The worker already clipped a stream it could not hold in full.
        truncated = True
        fields["worker_output_truncated"] = True
    if not truncated:
        return fields, {}
    fields["output_truncated"] = True
    for stream, text in texts.items():
        fields[f"{stream}_bytes"] = len(text.encode("utf-8", errors="replace"))
    return fields, texts


def store_full_output(db, run_id: str, domain: str, streams: Mapping[str, str]) -> None:
    """Write each stream's full text to ``run_logs`` as ordered byte chunks."""
    if not streams:
        return
    collection = db.run_logs
    collection.delete_many({"run_id": run_id})
    created_at = datetime.now(timezone.utc)
    docs = []
    for stream, text in streams.items():
        data = (text or "").encode("utf-8", errors="replace")
        for seq, start in enumerate(range(0, len(data), CHUNK_BYTES)):
            docs.append(
                {
                    "run_id": run_id,
                    "domain": domain,
                    "stream": stream,
                    "seq": seq,
                    "data": data[start : start + CHUNK_BYTES],
                    "created_at": created_at,
                }
            )
    if docs:
        collection.insert_many(docs, ordered=True)


def has_full_output(db, run_id: str) -> bool:
    return db.run_logs.find_one({"run_id": run_id}, {"_id": 1}) is not None


def read_full_output(db, run_id: str, stream: str, offset: int = 0, limit: int = MAX_READ_BYTES) -> Tuple[str, int]:
    """Read up to ``limit`` bytes of a stored stream from byte ``offset``.

    Returns ``(text, next_offset)``, like the lite edition's log reader.
    """
    offset = max(0, int(offset or 0))
    first = offset // CHUNK_BYTES
    last = (offset + limit - 1) // CHUNK_BYTES
    cursor = db.run_logs.find(
        {"run_id": run_id, "stream": stream, "seq": {"$gte": first, "$lte": last}},
        {"seq": 1, "data": 1},
    ).sort("seq", 1)
    data = b"".join(bytes(doc.get("data") or b"") for doc in cursor)
    start = offset - first * CHUNK_BYTES
    piece = data[start : start + limit]
    return piece.decode("utf-8", errors="replace"), offset + len(piece)


def read_text(text: str, offset: int = 0, limit: int = MAX_READ_BYTES) -> Tuple[str, int]:
    """Byte-offset read of text already held in memory (a run document's output)."""
    offset = max(0, int(offset or 0))
    piece = (text or "").encode("utf-8", errors="replace")[offset : offset + limit]
    return piece.decode("utf-8", errors="replace"), offset + len(piece)


def delete_output_older_than(db, cutoff: datetime) -> int:
    result = db.run_logs.delete_many({"created_at": {"$lt": cutoff}})
    return getattr(result, "deleted_count", 0) or 0


def ensure_indexes(db) -> None:
    db.run_logs.create_index([("run_id", 1), ("stream", 1), ("seq", 1)])
    db.run_logs.create_index([("created_at", 1)])
