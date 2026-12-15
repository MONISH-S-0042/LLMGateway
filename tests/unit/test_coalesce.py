# tests/unit/test_coalesce.py

import asyncio

from app.coalesce import Inflight

ENTRY = {"answer": "hi"}


async def test_the_first_request_leads_and_the_next_one_follows():
    inflight = Inflight(60)
    first_leads, slot = inflight.join("k")
    second_leads, same_slot = inflight.join("k")
    assert (first_leads, second_leads) == (True, False)
    assert same_slot is slot
    assert len(inflight) == 1


async def test_different_keys_are_independent():
    inflight = Inflight(60)
    assert inflight.join("a")[0] is True
    assert inflight.join("b")[0] is True
    assert len(inflight) == 2


async def test_every_follower_gets_the_leaders_entry():
    inflight = Inflight(60)
    _, slot = inflight.join("k")
    waiters = [asyncio.create_task(inflight.wait(slot, 5)) for _ in range(4)]
    await asyncio.sleep(0)  # let them start waiting
    inflight.release(slot, ENTRY)
    assert await asyncio.gather(*waiters) == [ENTRY] * 4
    assert len(inflight) == 0


async def test_followers_of_a_leader_with_nothing_to_share_get_none():
    inflight = Inflight(60)
    _, slot = inflight.join("k")
    waiter = asyncio.create_task(inflight.wait(slot, 5))
    await asyncio.sleep(0)
    inflight.release(slot, None)
    assert await waiter is None


async def test_a_new_arrival_after_the_release_leads_again():
    inflight = Inflight(60)
    _, old = inflight.join("k")
    inflight.release(old, ENTRY)
    leads, new = inflight.join("k")
    assert leads is True
    assert new is not old


async def test_a_follower_that_times_out_does_not_break_the_slot_for_the_others():
    inflight = Inflight(60)
    _, slot = inflight.join("k")
    assert await inflight.wait(slot, 0.05) is None
    assert not slot.future.done()  # the timeout did not cancel the shared future
    waiter = asyncio.create_task(inflight.wait(slot, 5))
    await asyncio.sleep(0)
    inflight.release(slot, ENTRY)
    assert await waiter == ENTRY


async def test_a_stale_slot_is_replaced_and_the_old_leader_cannot_remove_the_new_one():
    inflight = Inflight(0)  # every slot is stale at once
    _, old = inflight.join("k")
    leads, new = inflight.join("k")
    assert leads is True
    assert new is not old
    inflight.release(old, None)
    assert len(inflight) == 1  # the new slot is still registered
    inflight.release(new, None)
    assert len(inflight) == 0


async def test_a_slot_whose_future_is_already_done_is_not_joined():
    inflight = Inflight(60)
    _, slot = inflight.join("k")
    slot.future.set_result(None)
    leads, new = inflight.join("k")
    assert leads is True
    assert new is not slot


async def test_releasing_twice_is_harmless():
    inflight = Inflight(60)
    _, slot = inflight.join("k")
    inflight.release(slot, ENTRY)
    inflight.release(slot, None)
    assert slot.future.result() == ENTRY
    assert len(inflight) == 0
