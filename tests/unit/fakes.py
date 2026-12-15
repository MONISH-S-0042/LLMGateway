# tests/unit/fakes.py

import fnmatch


class FakeRedis:
    # just enough of the Redis client for the cache and idempotency helpers

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("Redis is down")

    def _remove(self, keys) -> int:
        removed = 0
        for key in keys:
            if self.data.pop(key, None) is not None:
                removed += 1
            self.ttls.pop(key, None)
        return removed

    async def get(self, key):
        self._check()
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        self._check()
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, *keys):
        self._check()
        return self._remove(keys)

    async def unlink(self, *keys):
        self._check()
        return self._remove(keys)

    async def scan_iter(self, match=None, count=None):
        self._check()
        for key in list(self.data):
            if match is None or fnmatch.fnmatchcase(key, match):
                yield key
