"""Bounded collection reads with opt-in keyset pagination and legacy list shape."""

import base64
import binascii
import json
from datetime import datetime

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException, Request

DEFAULT_PAGE = 50
MAX_PAGE = 200
MAX_LEGACY = 1000


def _encode(doc: dict, stamp: str) -> str:
    value = doc.get(stamp)
    key = doc["_id"]
    payload = [value.isoformat() if value else None, str(key), isinstance(key, ObjectId)]
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _decode(raw: str) -> tuple[datetime | None, str | ObjectId]:
    try:
        if len(raw) > 512:
            raise ValueError("oversized cursor")
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        # Accept cursors issued by the old /history/ endpoint during upgrades.
        if isinstance(payload, dict):
            stamp, key, oid = payload["start_ts"], payload["run_id"], False
        else:
            stamp, key, oid = payload
        if not isinstance(key, str) or len(key) > 256 or not isinstance(oid, bool):
            raise ValueError("bad cursor payload")
        return datetime.fromisoformat(stamp) if stamp else None, ObjectId(key) if oid else key
    except (TypeError, ValueError, KeyError, InvalidId, binascii.Error) as exc:
        raise HTTPException(400, "invalid cursor") from exc


def window(
    collection,
    request: Request,
    query: dict,
    stamp: str,
    projection: dict | None = None,
    *,
    legacy_limit: int = MAX_LEGACY,
    page_limit: int = MAX_PAGE,
) -> tuple[list[dict], bool, str | None]:
    paged = request.query_params.get("paged", "false").lower() == "true"
    try:
        limit = int(request.query_params.get("limit", str(DEFAULT_PAGE if paged else legacy_limit)))
    except ValueError as exc:
        raise HTTPException(400, "limit must be an integer") from exc
    limit = max(1, min(limit, page_limit if paged else legacy_limit))

    raw = request.query_params.get("cursor")
    if raw:
        if not paged:
            raise HTTPException(400, "cursor requires paged=true")
        value, key = _decode(raw)
        # Mongo's query comparison is type-bracketed; include the null bucket for older
        # pending runs and use BSON comparison for tie-breaks across historical ID types.
        tied = {stamp: value, "$expr": {"$lt": ["$_id", {"$literal": key}]}}
        older = [tied] if value is None else [{stamp: {"$lt": value}}, {stamp: None}, tied]
        query = {"$and": [query, {"$or": older}]}

    mongo = collection.find(query, projection) if projection is not None else collection.find(query)
    docs = list(mongo.sort([(stamp, -1), ("_id", -1)]).limit(limit + int(paged)))
    cursor = _encode(docs[limit - 1], stamp) if paged and len(docs) > limit else None
    return docs[:limit], paged, cursor


def response(items: list, paged: bool, cursor: str | None) -> list | dict:
    if not paged:
        return items
    return {"items": items, "next_cursor": cursor, "has_more": cursor is not None}
