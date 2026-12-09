"""Checks of the slot table's decisions (no server needed).

    python3 tests/test_slot_policy.py   (or: pytest tests/test_slot_policy.py)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from slot_policy import SlotAwareQueue, SlotTable  # noqa: E402


def request(task, at):
    return {"task_id": task, "enqueued_time": at, "body": {}, "status": 200}


def run(table, record, tokens, finish="tool_calls"):
    chosen, index = table.choose([record])
    assert chosen is record
    record.update(policy_slot_tokens=tokens, policy_finish_reason=finish)
    table.finished(record)
    return index


def main():
    now = [0.0]
    table = SlotTable(2, idle_free_s=20, max_wait_s=30, clock=lambda: now[0])

    # two tasks get the two empty slots and keep them
    assert run(table, request("big", 0), 15000) == 0
    assert run(table, request("small", 1), 800) == 1
    assert run(table, request("big", 2), 15600) == 0

    # resident request beats an older request of a task without a slot
    new, big = request("new", 3), request("big", 4)
    chosen, index = table.choose([new, big])
    assert chosen is big and index == 0 and big["policy_slot_resident"]
    big.update(policy_slot_tokens=16000, policy_finish_reason="tool_calls")
    table.finished(big)

    # nothing resident is waiting: the new task takes the slot with the fewest tokens
    chosen, index = table.choose([new])
    assert index == 1 and new["policy_slot_evicted"] == "small" and table.swapped == {"small": 800}
    new.update(policy_slot_tokens=500, policy_finish_reason="stop")       # final answer
    assert table.finished(new) == 1                                        # slot 1 is free again

    # among tasks without a slot, a brand-new one goes before a swapped-out one
    small, fresh = request("small", 5), request("fresh", 6)
    chosen, index = table.choose([small, fresh])
    assert chosen is fresh and index == 1 and fresh["policy_slot_evicted"] is None
    fresh.update(policy_slot_tokens=300, policy_finish_reason="tool_calls")
    table.finished(fresh)

    # a request that waited too long goes first even though another one is resident
    now[0] = 40.0
    chosen, index = table.choose([small, request("big", 39)])
    assert chosen is small and index == 1 and small["policy_slot_evicted"] is None   # "fresh" idle 34 s -> free

    # the queue wrapper sets id_slot and hands out stop signals last
    q = SlotAwareQueue(8, SlotTable(2, clock=lambda: 0.0))
    q.put(None)
    q.put(request("a", 0))
    first = q.get()
    assert first["body"]["id_slot"] == 0 and q.get() is None

    # recompute_below: small contexts are sent with cache_prompt false, larger ones reuse the slot
    q = SlotAwareQueue(8, SlotTable(3, clock=lambda: 0.0, recompute_below=2048))

    def cached_request(task):
        return {"task_id": task, "enqueued_time": 0.0, "body": {"cache_prompt": True}}

    q.put(cached_request("a"))
    r = q.get()
    assert r["body"]["cache_prompt"] is False                      # new task
    r.update(status=200, policy_slot_tokens=309, policy_finish_reason="tool_calls")
    q.request_done(r)
    q.put(cached_request("a"))
    r = q.get()
    assert r["body"]["cache_prompt"] is False                      # 309 tokens so far
    r.update(status=200, policy_slot_tokens=2900, policy_finish_reason="tool_calls")
    q.request_done(r)
    q.put(cached_request("a"))
    assert q.get()["body"]["cache_prompt"] is True                 # 2,900 tokens: reuse
    q = SlotAwareQueue(8, SlotTable(3, clock=lambda: 0.0))
    q.put(cached_request("a"))
    assert q.get()["body"]["cache_prompt"] is True                 # rule off by default
    print("slot policy checks passed")


def test_slot_table_decisions():
    main()


if __name__ == "__main__":
    main()
