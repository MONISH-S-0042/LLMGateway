import asyncio
import time
from dataclasses import dataclass, field


@dataclass
class Slot:
    key: str
    future: asyncio.Future
    created: float = field(default_factory=time.monotonic)


class Inflight:
    # identical cacheable requests that are running right now, by cache key

    def __init__(self, max_age_seconds: float):
        self.max_age = max_age_seconds
        self._slots: dict[str, Slot] = {}

    def join(self, key: str) -> tuple[bool, Slot]:
        # (True, new slot): the caller is the leader. (False, slot): the caller should wait
        slot = self._slots.get(key)
        fresh = slot is not None and time.monotonic() - slot.created < self.max_age
        if slot is not None and fresh and not slot.future.done():
            return False, slot
        slot = Slot(key, asyncio.get_running_loop().create_future())
        self._slots[key] = slot
        return True, slot

    def release(self, slot: Slot, entry: dict | None) -> None:
        # hand the finished entry (or None, if there is nothing to share) to the followers
        if not slot.future.done():
            slot.future.set_result(entry)
        if self._slots.get(slot.key) is slot:
            del self._slots[slot.key]

    async def wait(self, slot: Slot, timeout: float) -> dict | None:
        try:
            return await asyncio.wait_for(asyncio.shield(slot.future), timeout)
        except TimeoutError:
            return None

    def __len__(self) -> int:
        return len(self._slots)
