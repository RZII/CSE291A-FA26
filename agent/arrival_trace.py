"""Generate, validate, and replay a fixed open-loop arrival schedule."""

import argparse
import hashlib
import json
import math
import random
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

TASK_TYPES = ("gsm8k", "hotpotqa", "longqa")
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _digest(payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TaskOffer:
    task_id: str
    task_type: str
    arrival_s: float


@dataclass(frozen=True)
class ArrivalTrace:
    seed: int
    tasks: tuple[TaskOffer, ...]

    def __post_init__(self):
        if type(self.seed) is not int or not self.tasks:
            raise ValueError("trace requires an integer seed and at least one task")
        seen = set()
        previous = 0.0
        for task in self.tasks:
            if not isinstance(task.task_id, str) or not TASK_ID.fullmatch(task.task_id):
                raise ValueError(f"invalid task ID: {task.task_id!r}")
            if task.task_id in seen or task.task_type not in TASK_TYPES:
                raise ValueError(f"duplicate ID or unknown task type: {task!r}")
            if (type(task.arrival_s) not in (int, float) or not math.isfinite(task.arrival_s)
                    or task.arrival_s < previous):
                raise ValueError(f"arrival offsets must be finite, nonnegative, and sorted: {task!r}")
            seen.add(task.task_id)
            previous = task.arrival_s

    def payload(self) -> dict:
        return {"version": 1, "seed": self.seed, "tasks": [asdict(task) for task in self.tasks]}

    @property
    def trace_sha256(self) -> str:
        return _digest(self.payload())

    def save(self, path: Path):
        with Path(path).open("x", encoding="utf-8") as output:
            json.dump(self.payload() | {"trace_sha256": self.trace_sha256}, output, indent=2, ensure_ascii=False)
            output.write("\n")

    @classmethod
    def load(cls, path: Path):
        with Path(path).open(encoding="utf-8") as source:
            raw = json.load(source)
        if (not isinstance(raw, dict) or set(raw) != {"version", "seed", "tasks", "trace_sha256"}
                or type(raw["version"]) is not int or raw["version"] != 1 or not isinstance(raw["tasks"], list)):
            raise ValueError("invalid or unsupported trace schema")
        try:
            trace = cls(raw["seed"], tuple(TaskOffer(**row) for row in raw["tasks"]))
        except TypeError as error:
            raise ValueError(f"invalid trace task: {error}") from error
        if raw["trace_sha256"] != trace.trace_sha256:
            raise ValueError(f"trace digest mismatch in {path}")
        return trace

    @classmethod
    def generate(cls, tasks: Sequence[dict], *, seed: int, rate: float, distribution: str = "constant"):
        """Return shuffled task IDs with fixed or seeded exponential gaps, in seconds."""
        if not math.isfinite(rate) or rate <= 0 or distribution not in ("constant", "poisson"):
            raise ValueError("arrival rate must be finite and positive, with constant or poisson gaps")
        order = sorted(tasks, key=lambda task: task["id"])
        random.Random(seed).shuffle(order)
        gaps = random.Random(seed)
        elapsed = 0.0
        offers = []
        for task in order:
            offers.append(TaskOffer(task["id"], task["type"], round(elapsed, 9)))
            elapsed += 1 / rate if distribution == "constant" else gaps.expovariate(rate)
        return cls(seed, tuple(offers))

    def resolve_tasks(self) -> dict[str, dict]:
        """Resolve IDs against existing data while preserving the dataset index for response-length selection."""
        from agent.tasks import load_tasks

        required_kinds = dict.fromkeys(task.task_type for task in self.tasks)
        catalogs = {}
        for task_type in required_kinds:
            catalog = {}
            for index, task in enumerate(load_tasks(task_type)):
                if task["type"] != task_type or task["id"] in catalog:
                    raise ValueError(f"wrong type or duplicate dataset ID in {task_type}: {task['id']}")
                catalog[task["id"]] = task | {"index": index}
            catalogs[task_type] = catalog
        resolved = {}
        for task in self.tasks:
            try:
                resolved[task.task_id] = catalogs[task.task_type][task.task_id]
            except KeyError as error:
                raise ValueError(f"trace task {task.task_id!r} missing from dataset {task.task_type}") from error
        return resolved


def main():
    from agent.tasks import select_tasks

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("specs", nargs="+", help="known development task specs, e.g. gsm8k:0-2 longqa:0-1")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--rate", type=float, required=True, help="offered tasks per second")
    parser.add_argument("--distribution", choices=("constant", "poisson"), default="constant")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        trace = ArrivalTrace.generate(select_tasks(args.specs), seed=args.seed, rate=args.rate, distribution=args.distribution)
        trace.save(args.out)
    except (KeyError, ValueError, IndexError, OSError) as error:
        parser.error(str(error))
    print(f"{len(trace.tasks)} tasks, SHA256 {trace.trace_sha256}")


if __name__ == "__main__":
    main()
