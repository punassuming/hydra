"""In-memory stand-ins for the Redis and Mongo calls the run queue makes (scheduler/utils/run_queue.py).

Just enough of each API for the scheduler's queue paths to run end to end in a unit test: sorted sets, lists,
hashes, sets and keys on the Redis side; documents with the query and update operators the scheduler uses on
the Mongo side. Not a general-purpose fake.
"""

from __future__ import annotations

import copy
import fnmatch
from types import SimpleNamespace


class FakeRedis:
    def __init__(self):
        self.data: dict = {}
        self.published: list = []

    # -- keys -----------------------------------------------------------------
    def exists(self, *keys):
        return sum(1 for k in keys if k in self.data)

    def delete(self, *keys):
        return sum(1 for k in keys if self.data.pop(k, None) is not None)

    def expire(self, key, seconds):
        return key in self.data

    def scan_iter(self, pattern="*"):
        return [k for k in list(self.data) if fnmatch.fnmatchcase(k, pattern)]

    def publish(self, channel, message):
        self.published.append((channel, message))
        return 0

    # -- sorted sets ----------------------------------------------------------
    def _z(self, key):
        return self.data.setdefault(key, {})

    def zadd(self, key, mapping):
        z = self._z(key)
        added = sum(1 for m in mapping if m not in z)
        z.update({m: float(s) for m, s in mapping.items()})
        return added

    def zrem(self, key, *members):
        z = self.data.get(key) or {}
        removed = sum(1 for m in members if z.pop(m, None) is not None)
        if key in self.data and not self.data[key]:
            del self.data[key]
        return removed

    def zscore(self, key, member):
        return (self.data.get(key) or {}).get(member)

    def zcard(self, key):
        return len(self.data.get(key) or {})

    def _sorted(self, key):
        return sorted((self.data.get(key) or {}).items(), key=lambda kv: (kv[1], kv[0]))

    def zrange(self, key, start, end, withscores=False):
        items = self._sorted(key)
        end = len(items) if end == -1 else end + 1
        items = items[start:end]
        return items if withscores else [m for m, _ in items]

    def zrangebyscore(self, key, lo, hi, start=None, num=None):
        lo = float("-inf") if lo == "-inf" else float(lo)
        hi = float("inf") if hi == "+inf" else float(hi)
        items = [m for m, s in self._sorted(key) if lo <= s <= hi]
        if start is not None and num is not None:
            items = items[start : start + num]
        return items

    def bzpopmax(self, keys, timeout=0):
        for key in keys:
            items = self._sorted(key)
            if items:
                member, score = items[-1]
                self.zrem(key, member)
                return key, member, score
        return None

    # -- lists ----------------------------------------------------------------
    def rpush(self, key, *values):
        lst = self.data.setdefault(key, [])
        lst.extend(values)
        return len(lst)

    def lpush(self, key, *values):
        lst = self.data.setdefault(key, [])
        for v in values:
            lst.insert(0, v)
        return len(lst)

    def lpop(self, key):
        lst = self.data.get(key) or []
        if not lst:
            return None
        value = lst.pop(0)
        if not lst:
            self.data.pop(key, None)
        return value

    def lrange(self, key, start, end):
        lst = self.data.get(key) or []
        end = len(lst) if end == -1 else end + 1
        return list(lst[start:end])

    def llen(self, key):
        return len(self.data.get(key) or [])

    def lmove(self, src, dst, wherefrom="LEFT", whereto="RIGHT"):
        lst = self.data.get(src) or []
        if not lst:
            return None
        value = lst.pop(0 if wherefrom == "LEFT" else -1)
        if not lst:
            self.data.pop(src, None)
        target = self.data.setdefault(dst, [])
        target.insert(0, value) if whereto == "LEFT" else target.append(value)
        return value

    def lrem(self, key, count, value):
        lst = self.data.get(key) or []
        removed = 0
        while value in lst and (count == 0 or removed < abs(count)):
            lst.remove(value)
            removed += 1
        if key in self.data and not lst:
            self.data.pop(key, None)
        return removed

    def ltrim(self, key, start, end):
        lst = self.data.get(key) or []
        end = len(lst) if end == -1 else end + 1
        self.data[key] = lst[start:end] if start >= 0 else lst[max(0, len(lst) + start) : end]
        return True

    # -- hashes ---------------------------------------------------------------
    def hset(self, key, field=None, value=None, mapping=None):
        h = self.data.setdefault(key, {})
        if mapping:
            h.update({k: str(v) for k, v in mapping.items()})
        if field is not None:
            h[field] = str(value)
        return 1

    def hget(self, key, field):
        return (self.data.get(key) or {}).get(field)

    def hgetall(self, key):
        return dict(self.data.get(key) or {})

    def hincrbyfloat(self, key, field, amount=1.0):
        h = self.data.setdefault(key, {})
        value = float(h.get(field, 0)) + float(amount)
        h[field] = repr(value)
        return value

    def pipeline(self, transaction=True):
        return _FakePipeline(self)

    # -- sets -----------------------------------------------------------------
    def sadd(self, key, *members):
        s = self.data.setdefault(key, set())
        before = len(s)
        s.update(members)
        return len(s) - before

    def srem(self, key, *members):
        s = self.data.get(key) or set()
        removed = sum(1 for m in members if m in s)
        s.difference_update(members)
        return removed

    def smembers(self, key):
        return set(self.data.get(key) or set())

    # -- strings --------------------------------------------------------------
    def set(self, key, value, nx=False, px=None, ex=None, xx=False):
        if nx and key in self.data:
            return None
        if xx and key not in self.data:
            return None
        self.data[key] = value
        return True

    def get(self, key):
        return self.data.get(key)


class _FakePipeline:
    """Queues calls and runs them on execute(), like redis-py's pipeline."""

    def __init__(self, redis):
        self._redis = redis
        self._calls = []

    def __getattr__(self, name):
        method = getattr(self._redis, name)

        def queue(*args, **kwargs):
            self._calls.append((method, args, kwargs))
            return self

        return queue

    def execute(self):
        results = [method(*args, **kwargs) for method, args, kwargs in self._calls]
        self._calls = []
        return results


_MISSING = object()


def _get(doc, path):
    cur = doc
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _cmp(a, b, op):
    if a is _MISSING or a is None or b is None:
        return False
    try:
        return op(a, b)
    except TypeError:
        return False


def _matches(doc, query):
    for key, cond in query.items():
        value = _get(doc, key)
        if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
            for op, arg in cond.items():
                v = None if value is _MISSING else value
                if op == "$in" and v not in arg:
                    return False
                if op == "$nin" and v in arg:
                    return False
                if op == "$ne" and v == arg:
                    return False
                if op == "$lt" and not _cmp(value, arg, lambda a, b: a < b):
                    return False
                if op == "$lte" and not _cmp(value, arg, lambda a, b: a <= b):
                    return False
                if op == "$gt" and not _cmp(value, arg, lambda a, b: a > b):
                    return False
                if op == "$gte" and not _cmp(value, arg, lambda a, b: a >= b):
                    return False
                if op == "$exists" and (value is not _MISSING) != bool(arg):
                    return False
        else:
            actual = None if value is _MISSING else value
            if isinstance(actual, list) and not isinstance(cond, list):
                if cond not in actual:  # Mongo matches a scalar against an array field by membership
                    return False
            elif actual != cond:
                return False
    return True


def _set_path(doc, path, value):
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def _apply(doc, update):
    for op, fields in update.items():
        if op == "$set":
            for k, v in fields.items():
                _set_path(doc, k, copy.deepcopy(v))
        elif op == "$inc":
            for k, v in fields.items():
                current = _get(doc, k)
                _set_path(doc, k, (0 if current is _MISSING or current is None else current) + v)
        elif op == "$unset":
            for k in fields:
                parts = k.split(".")
                parent = _get(doc, ".".join(parts[:-1])) if len(parts) > 1 else doc
                if isinstance(parent, dict):
                    parent.pop(parts[-1], None)
        elif op == "$push":
            for k, v in fields.items():
                current = _get(doc, k)
                items = list(current) if isinstance(current, list) else []
                if isinstance(v, dict) and "$each" in v:
                    items.extend(copy.deepcopy(v["$each"]))
                    if "$slice" in v:
                        n = v["$slice"]
                        items = items[n:] if n < 0 else items[:n]
                else:
                    items.append(copy.deepcopy(v))
                _set_path(doc, k, items)
        elif op == "$setOnInsert":
            pass
        else:
            raise NotImplementedError(op)


class _Cursor(list):
    def sort(self, key, direction=None):
        keys = key if isinstance(key, list) else [(key, direction if direction is not None else 1)]
        items = list(self)
        for field, d in reversed(keys):
            present = [x for x in items if x.get(field) is not None]
            absent = [x for x in items if x.get(field) is None]
            present.sort(key=lambda x: x.get(field), reverse=d == -1)
            items = present + absent if d != -1 else present + absent
        return _Cursor(items)

    def limit(self, n):
        return _Cursor(self[:n]) if n else self


class FakeCollection:
    def __init__(self, docs=None):
        self.docs: dict = {}
        for d in docs or []:
            self.docs[d["_id"]] = copy.deepcopy(d)

    def _project(self, doc, projection):
        return copy.deepcopy(doc)

    def insert_one(self, doc):
        if doc["_id"] in self.docs:
            from pymongo.errors import DuplicateKeyError

            raise DuplicateKeyError("duplicate _id")
        self.docs[doc["_id"]] = copy.deepcopy(doc)
        return SimpleNamespace(inserted_id=doc["_id"])

    def find(self, query=None, projection=None, sort=None):
        found = [copy.deepcopy(d) for d in self.docs.values() if _matches(d, query or {})]
        cur = _Cursor(found)
        return cur.sort(sort) if sort else cur

    def find_one(self, query=None, projection=None, sort=None):
        cur = self.find(query, projection)
        if sort:
            cur = cur.sort(sort)
        return cur[0] if cur else None

    def count_documents(self, query):
        return len(self.find(query))

    def update_one(self, query, update, upsert=False):
        for d in self.docs.values():
            if _matches(d, query):
                before = copy.deepcopy(d)
                _apply(d, update)
                return SimpleNamespace(matched_count=1, modified_count=int(before != d), upserted_id=None)
        if upsert:
            doc = {k: v for k, v in query.items() if not isinstance(v, dict)}
            doc.update(copy.deepcopy(update.get("$setOnInsert", {})))
            doc.update(copy.deepcopy(update.get("$set", {})))
            doc.setdefault("_id", f"auto-{len(self.docs) + 1}")
            self.docs[doc["_id"]] = doc
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=doc["_id"])
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

    def find_one_and_update(self, query, update, return_document=None, sort=None, projection=None):
        from pymongo import ReturnDocument

        for d in self.docs.values():
            if _matches(d, query):
                before = copy.deepcopy(d)
                _apply(d, update)
                return copy.deepcopy(d) if return_document == ReturnDocument.AFTER else before
        return None

    def delete_one(self, query):
        for k, d in list(self.docs.items()):
            if _matches(d, query):
                del self.docs[k]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def distinct(self, field, query=None):
        out = []
        for d in self.find(query or {}):
            v = _get(d, field)
            if v is not _MISSING and v not in out:
                out.append(v)
        return out

    def delete_many(self, query):
        keys = [k for k, d in self.docs.items() if _matches(d, query)]
        for k in keys:
            del self.docs[k]
        return SimpleNamespace(deleted_count=len(keys))


class FakeMongo:
    def __init__(self, jobs=None, runs=None):
        self.job_definitions = FakeCollection(jobs)
        self.job_runs = FakeCollection(runs)
        self.run_logs = FakeCollection()
        self.artifacts = FakeCollection()
        self.pipelines = FakeCollection()
        self.pipeline_runs = FakeCollection()
