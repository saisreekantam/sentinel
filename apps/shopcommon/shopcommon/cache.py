"""Small Redis wrapper with an in-memory fallback for unit tests.

`required=False` (default): a Redis outage is logged and treated as a cache miss,
so the service degrades instead of failing. `required=True`: Redis errors are
raised, for callers whose correctness depends on Redis (payment idempotency).
"""

import time

from .logging import get_logger

log = get_logger("shop.cache")


class CacheUnavailable(Exception):
    pass


class _Memory:
    def __init__(self):
        self._d: dict[str, tuple[str, float | None]] = {}

    def get(self, k):
        v = self._d.get(k)
        if v is None or (v[1] is not None and v[1] < time.monotonic()):
            return None
        return v[0]

    def set(self, k, v, ex=None, nx=False):
        if nx and self.get(k) is not None:
            return None
        self._d[k] = (v, time.monotonic() + ex if ex else None)
        return True

    def delete(self, k):
        self._d.pop(k, None)

    def ping(self):
        return True


class Cache:
    def __init__(self, url: str, namespace: str, required: bool = False):
        self.ns = namespace
        self.required = required
        if url:
            import redis

            self._r = redis.Redis.from_url(url, socket_timeout=1, socket_connect_timeout=1, decode_responses=True)
            self._errors: tuple[type[Exception], ...] = (redis.RedisError,)
        else:
            self._r = _Memory()
            self._errors = ()

    def _key(self, k: str) -> str:
        return f"{self.ns}:{k}"

    def _call(self, op: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except self._errors as exc:
            log.error("redis operation failed", extra={"target_service": "redis", "op": op, "error": str(exc)})
            if self.required:
                raise CacheUnavailable(str(exc)) from exc
            return None

    def get(self, k: str):
        return self._call("get", self._r.get, self._key(k))

    def set(self, k: str, v: str, ttl: int | None = None, only_if_absent: bool = False):
        return self._call("set", self._r.set, self._key(k), v, ex=ttl, nx=only_if_absent)

    def delete(self, k: str):
        return self._call("delete", self._r.delete, self._key(k))

    def ping(self) -> None:
        try:
            self._r.ping()
        except self._errors as exc:
            raise CacheUnavailable(str(exc)) from exc
