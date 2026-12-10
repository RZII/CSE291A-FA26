"""Slot-aware request ordering for a llama.cpp server with one KV pool per slot.

Server side (llama-server flags): -no-kvu -np N --no-cache-idle-slots
    Each of the N slots has its own KV pool and keeps its context after a
    request. A request sent to the slot that already holds its task's context
    only pays for its new tokens. A request sent to a slot holding a different
    context first makes the server copy that context out to host RAM (about
    73 ms per 1,000 tokens on the L4) and copy the incoming one back in (22 ms
    per 1,000 tokens) -- measured in explore/pilot/stage0.py.

Scheduler side (this file): decide, each time the server is free, which
waiting request runs next and in which slot (sent as `id_slot`).

    1. A request that has waited longer than `max_wait_s` goes first (no starvation).
    2. Otherwise a request whose task is already in a slot goes first, oldest first.
       These cost nothing extra.
    3. Otherwise (the server would idle) take the waiting request that is
       cheapest to bring in: a brand-new task (nothing to copy back) before a
       task that was swapped out earlier, smaller swapped-out context first.
    A task without a slot gets a free slot if there is one, else the slot
    holding the fewest tokens (cheapest to copy out).

Optional (`recompute_below`): while a task's context is still smaller than that
many tokens, its requests are sent with `cache_prompt: false`, so the server
computes the whole prompt again instead of continuing from the slot's cached
tokens. This costs a fraction of a second for small prompts and makes the
model's early "call a tool or answer now" decisions independent of what the
slot happened to hold (see explore/pilot/probe_sweep.py: the cached layout
shifts that decision on a few tasks).

A slot is "free" when it is empty, when its task's last reply was a final
answer (finish_reason other than "tool_calls"), or when nothing has used it
for `idle_free_s` (covers tasks that ended some other way).

The table only reads what a scheduler sees online: task id, arrival order,
and the token counts llama.cpp reports back after each request.
"""

import queue
import time


class SlotTable:
    def __init__(self, n_slots, idle_free_s=20.0, max_wait_s=30.0, clock=time.monotonic, recompute_below=0):
        self.recompute_below = recompute_below
        self.slots = [{"task": None, "tokens": 0, "busy": False, "done": True, "last": 0.0}
                      for _ in range(n_slots)]
        self.swapped = {}             # task id -> tokens of its context when it lost its slot
        self.idle_free_s, self.max_wait_s, self.clock = idle_free_s, max_wait_s, clock

    def slot_of(self, task_id):
        for index, slot in enumerate(self.slots):
            if slot["task"] == task_id:
                return index
        return None

    def is_free(self, slot, now):
        return slot["task"] is None or slot["done"] or now - slot["last"] > self.idle_free_s

    def choose(self, pending):
        """Pick the next request and its slot. Returns (record, slot index), or None if every slot is busy."""
        now = self.clock()
        idle = [i for i, slot in enumerate(self.slots) if not slot["busy"]]
        if not idle:
            return None
        usable = [r for r in pending if self.slot_of(r["task_id"]) in (None, *idle)]
        if not usable:
            return None
        overdue = [r for r in usable if now - r["enqueued_time"] > self.max_wait_s]
        resident = [r for r in usable if self.slot_of(r["task_id"]) is not None]
        if overdue:
            record = min(overdue, key=lambda r: r["enqueued_time"])
        elif resident:
            record = min(resident, key=lambda r: r["enqueued_time"])
        else:
            record = min(usable, key=lambda r: (self.swapped.get(r["task_id"], 0), r["enqueued_time"]))

        index = self.slot_of(record["task_id"])
        record["policy_slot_resident"] = index is not None
        record["policy_slot_evicted"] = None
        if index is None:
            index = min(idle, key=lambda i: (not self.is_free(self.slots[i], now), self.slots[i]["tokens"]))
            old = self.slots[index]
            if not self.is_free(old, now):            # a live task loses its slot
                self.swapped[old["task"]] = old["tokens"]
                record["policy_slot_evicted"] = old["task"]
            self.slots[index] = {"task": record["task_id"], "done": False,
                                 "tokens": self.swapped.pop(record["task_id"], 0)}
        self.slots[index].update(busy=True, last=now)
        record["policy_slot"] = index
        record["policy_recompute"] = self.slots[index]["tokens"] < self.recompute_below
        return record, index

    def finished(self, record):
        """Call when a request ends. Returns the slot index if its task is now over, else None."""
        index = record.get("policy_slot")
        if index is None or self.slots[index]["task"] != record["task_id"]:
            return None
        slot = self.slots[index]
        slot.update(busy=False, last=self.clock())
        if record.get("policy_slot_tokens"):
            slot["tokens"] = record["policy_slot_tokens"]
        failed = record.get("status") is None or not 200 <= record["status"] < 300
        slot["done"] = failed or record.get("policy_finish_reason") not in (None, "tool_calls")
        return index if slot["done"] else None

    def clear(self, index):
        self.slots[index].update(task=None, tokens=0, done=True)


class SlotAwareQueue(queue.Queue):
    """A queue.Queue whose get() returns the request the slot table prefers, not the oldest.

    `None` items (the scheduler's stop signal for a worker) are handed out
    only when no real request is waiting.
    """

    def __init__(self, maxsize, table):
        super().__init__(maxsize)
        self.table = table

    def _init(self, maxsize):
        self.queue = []

    def _qsize(self):
        return len(self.queue)

    def _put(self, item):
        self.queue.append(item)

    def _get(self):
        started = time.perf_counter()
        pending = [r for r in self.queue if r is not None]
        choice = self.table.choose(pending) if pending else None
        if choice is None:                          # only stop signals left, or K > slots
            item = None if None in self.queue else min(pending, key=lambda r: r["enqueued_time"])
            self.queue.remove(item)
            return item
        record, index = choice
        self.queue.remove(record)
        record["body"]["id_slot"] = index
        record["policy_decision_ms"] = (time.perf_counter() - started) * 1000   # cost of the policy itself
        if record["policy_recompute"]:
            record["body"]["cache_prompt"] = False
        return record

    def request_done(self, record):
        with self.mutex:
            return self.table.finished(record)

    def slot_cleared(self, index):
        with self.mutex:
            self.table.clear(index)
