"""Build, pin and validate the Phase 2 experiment matrix before starting a runtime."""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
import re
import tomllib
from pathlib import Path

from agent.tasks import DATA, load_tasks, normalize_answer

KINDS = ("gsm8k", "hotpotqa", "longqa")
HISTORICAL_DEV = dict(zip(KINDS, (10, 10, 20)))
GROUPS = {
    "fifo": ("fifo", False, False),
    "kv": ("kv-admission", False, False),
    "adaptive-k": ("kv-admission", False, True),
    "working-set": ("kv-admission", True, False),
    "agentgate": ("kv-admission", True, True),
    "slot-aware": ("slot-aware", False, False),
}
# 每个 slot 独立一块 KV（不共享池）。3 x 21760 = 65280 token，不超过共享池的 65536。
SLOT_ARMS = ["fifo-k1", "fifo-k1-split3", "slot-aware-k1-split3"]
SLOT_ARM = re.compile(r"(fifo|slot-aware)-k([1-8])(-split3)?(?:-a([1-9][0-9]?))?")
SPLIT_SLOTS = {"np": 3, "ctx": 65280, "kv_unified": False, "retain_idle_slots": True}
RESOURCES = {
    "ctx": 65536, "np": 8, "cache_ram": 8192, "ngl": 99, "kv_offload": True, "fit": "off", "lv": 4,
    "agents": 16, "task_queue_capacity": 64, "request_queue_capacity": 64, "request_connections": 128,
    "request_queue_timeout_s": 600.0, "network_timeout_s": 600.0, "memory_interval_s": 0.5, "drain_timeout_s": 60.0,
    "cooldown_s": 10.0, "arrival_lag_limit_s": 0.5,
}
AGENT = {
    "agent.max_steps": 16, "agent.task_timeout_s": 600, "tasks.response_length": "short",
    "tools.python_delay_s": 3.0, "tools.search_delay_s": 3.0, "llm.cache_prompt": True,
}
DIGEST = re.compile(r"[0-9a-f]{64}")
LABEL = re.compile(r"[a-z0-9][a-z0-9-]*")
ELASTIC_GATE = "agent.elastic_working_set_gate:ElasticWorkingSetGate"
SHARED_GROWTH_GATE = "agent.shared_growth_gate:SharedGrowthGate"


class Blocked(ValueError):
    """An experiment requires a missing input, decision or environment."""


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def checked_file(root: Path, ref: dict, label: str) -> Path:
    if not isinstance(ref, dict) or not ref.get("path") or not DIGEST.fullmatch(str(ref.get("sha256", ""))):
        raise Blocked(f"{label} needs path and SHA256")
    path = (root / ref["path"]).resolve()
    if not path.is_file() or file_hash(path) != ref["sha256"]:
        raise Blocked(f"{label} missing or SHA256 mismatch: {path}")
    return path


def task_catalog() -> dict:
    catalog = {}
    for kind in KINDS:
        for index, task in enumerate(load_tasks(kind)):
            if task["id"] in catalog or task["type"] != kind:
                raise ValueError(f"repeated dataset ID or wrong task type: {task['id']}")
            catalog[task["id"]] = task | {"index": index}
    return catalog


def manifests(root: Path, split: dict, *, need_test: bool) -> tuple[dict, dict]:
    def load(name):
        path = checked_file(root, split.get(name), f"C {name} manifest")
        value = read_json(path)
        if value.get("partition") != name or value.get("frozen") is not True:
            raise Blocked(f"{path} needs partition={name}, frozen=true")
        entries = value.get("tasks", [])
        rows = {row["task_id"]: row for row in entries}
        if not rows or len(rows) != len(entries):
            raise Blocked(f"{path} has no tasks or duplicate task IDs")
        for task_id, row in rows.items():
            task = catalog.get(task_id)
            if task is None or row.get("task_type") != task["type"] or not row.get("source_id"):
                raise Blocked(f"{path} has an unknown task/type or missing source_id: {task_id}")
        return rows

    catalog = task_catalog()
    audit = read_json(checked_file(root, split.get("audit"), "C source/leakage audit"))
    if audit.get("approved") is not True or not audit.get("method") or not audit.get("known_observed_task_ids"):
        raise Blocked("C source/leakage audit needs approved=true, method and known_observed_task_ids")
    dev = load("development")
    test = load("test") if need_test else {}
    if test:
        observed = set(audit["known_observed_task_ids"])
        observed.update(task_id for task_id, t in catalog.items()
                        if t["index"] < (40 if t["type"] == "longqa" else HISTORICAL_DEV[t["type"]]))
        for name, left, right in (
            ("task IDs", set(dev), set(test)),
            ("previously observed IDs", observed, set(test)),
            ("source IDs", {r["source_id"] for r in dev.values()}, {r["source_id"] for r in test.values()}),
            ("normalized questions", {normalize_answer(catalog[k]["question"]) for k in dev},
             {normalize_answer(catalog[k]["question"]) for k in test}),
        ):
            if left & right:
                raise Blocked(f"development/test leakage check failed for {name} ({len(left & right)} overlaps)")
    return dev, test


def profiles_for(stage: str, spec: dict, root: Path) -> list[dict]:
    def profile(name, group, k, **parameters):
        return {"profile": name, "group": group, "k": k, "parameters": parameters}

    fifo = [profile(f"fifo-k{k}", "fifo", k) for k in (1, 2, 4)]
    kv = [profile(f"kv-k{k}-b{b}-m{m}-h{round(h * 1000)}", "kv", k,
                  kv_budget=b, kv_margin_tokens=m, kv_headroom=h)
          for k, b, m, h in itertools.product((1, 2, 4), spec.get("kv_budgets", [spec["resource"]["ctx"]]),
                                             spec.get("kv_margins", [256]), spec.get("kv_headrooms", [0.9]))]
    if spec.get("slot_pilot"):
        if stage != "pilot" or spec.get("part_b_pilot") or spec.get("profile_pilot"):
            raise Blocked("slot_pilot is a separate development pilot, not a tuning or final matrix")
        # 同一批题、同一条到达轨迹。默认三组：基线 / 只换服务器 / 换服务器 + slot 调度。
        # 组名即配置：<fifo|slot-aware>-k<并发请求数>[-split3 每个 slot 独立 KV][-a<同时进行的任务数上限>]
        profiles = []
        for name in spec.get("slot_pilot_arms", SLOT_ARMS):
            match = SLOT_ARM.fullmatch(name) if type(name) is str else None
            if not match or match[1] == "slot-aware" and not match[3]:
                raise ValueError(f"unknown slot pilot arm {name!r}")
            parameters = dict(SPLIT_SLOTS) if match[3] else {}
            if match[4]:
                parameters["agents"] = int(match[4])
            profiles.append(profile(name, match[1], int(match[2]), **parameters))
        return profiles
    if spec.get("profile_pilot"):
        if stage != "pilot" or spec.get("part_b_pilot"):
            raise Blocked("profile_pilot is a separate development pilot, not a tuning or final matrix")
        options = {"kv_budget": 65536, "kv_margin_tokens": 256, "kv_headroom": .9,
                   "working_set_budget": 65536, "reuse_low": .6, "reuse_high": .85,
                   "min_k": 1, "max_k": 1, "window_requests": 20,
                   "backfill_window": 2, "backfill_max_skips": 2, "shared_growth": True}
        return [profile("fifo-k1", "fifo", 1), profile("shared-growth-k1", "agentgate", 1, **options),
                profile("fifo-k1-retain", "fifo", 1, retain_idle_slots=True),
                profile("shared-growth-k1-retain", "agentgate", 1, **options, retain_idle_slots=True)]
    if spec.get("part_b_pilot"):
        if stage != "pilot":
            raise Blocked("part_b_pilot is an engineering pilot, not a tuning or final matrix")
        settings = {"kv_budget": spec["resource"]["ctx"], "kv_margin_tokens": 256, "kv_headroom": 0.9}
        return [profile("fixed-k2", "kv", 2, **settings),
                profile("adaptive-k", "adaptive-k", 2, **settings, reuse_low=0.4, reuse_high=0.7,
                        min_k=1, max_k=4, window_requests=20)]
    if stage == "smoke" and spec.get("test_adapters") is True:
        request_settings = kv[0]["parameters"]
        return fifo + kv + [
            profile("working-set-fixture", "working-set", 2, **request_settings, working_set_budget=32768),
            profile("agentgate-fixture", "agentgate", 2, **request_settings, working_set_budget=32768,
                    reuse_low=0.4, reuse_high=0.7, min_k=1, max_k=4, window_requests=20),
        ]
    if stage in {"smoke", "pilot", "development"}:
        return fifo + kv
    if stage not in {"tuning", "k-diagnostic", "final"}:
        raise ValueError(f"unknown stage {stage}")
    selections = spec.get("selections", {})
    split = spec.get("split", {})
    baseline = read_json(checked_file(root, selections.get("baseline"), "D fixed FIFO and KV selection"))
    if (baseline.get("status") != "selected" or baseline.get("stage") != "development"
            or baseline.get("mode") != "gpu" or not baseline.get("candidates") or not baseline.get("inputs")):
        raise Blocked("D baseline selection needs a completed GPU development result")
    baseline_split = baseline.get("development_split", {})
    same_split = baseline_split == split.get("development")
    if stage == "k-diagnostic":
        same_split = baseline_split.get("sha256") == split.get("development", {}).get("sha256")
    if not same_split:
        raise Blocked("D fixed baseline was selected on a different frozen development manifest")
    prior_controls = baseline.get("control", {})
    def runtime_pins(pins):
        return {key: value for key, value in pins.items() if key != "project_commit"}

    if (any(prior_controls.get(key) != spec[key] for key in ("resource", "agent", "data_sha256"))
            or runtime_pins(prior_controls.get("pins", {})) != runtime_pins(spec.get("pins", {}))):
        raise Blocked("D fixed baseline was selected with different shared agent or pinned runtime settings")
    base = []
    for group in ("fifo", "kv"):
        chosen = baseline.get(group)
        if chosen not in (fifo if group == "fifo" else kv):
            raise Blocked(f"D {group} selection does not match the development candidate grid")
        base.append(chosen)
    if stage in {"tuning", "k-diagnostic"}:
        kv_settings = base[1]["parameters"]
        grid = [profile(f"agentgate-b{b}-r{i + 1}", "agentgate", 2, **kv_settings,
                        working_set_budget=b, reuse_low=low, reuse_high=high, min_k=1, max_k=4,
                        window_requests=20)
                for b in (32768, 49152, 65536)
                for i, (low, high) in enumerate(((0.4, 0.7), (0.6, 0.85)))]
        if stage == "tuning":
            return grid
        reference = spec.get("k_diagnostic", {}).get("profile")
        chosen = next((candidate for candidate in grid if candidate["profile"] == reference), None)
        if chosen is None:
            raise Blocked("k_diagnostic.profile must name a profile from the formal tuning grid")
        diagnostic = spec["k_diagnostic"]
        if "adaptive_backfill" in diagnostic:
            mode = diagnostic["adaptive_backfill"]
            if (mode not in ("standard", "elastic-tool", "restore-credit", "shared-growth")
                    or reference != "agentgate-b65536-r2"
                    or "backfill" in diagnostic or "max_k" in diagnostic):
                raise Blocked("adaptive backfill requires the matched b65536-r2 profile and the original K limits")
            if mode == "shared-growth":
                options = chosen["parameters"] | {"min_k": 1, "max_k": 1, "backfill_window": 2,
                                                    "backfill_max_skips": 2, "shared_growth": True}
                return [profile("fifo-k1", "fifo", 1),
                        profile(f"{reference}-shared-growth-k1", "agentgate", 1, **options)]
            elastic = {"elastic_tool_reservation": True} if mode != "standard" else {}
            if mode == "restore-credit":
                params = chosen["parameters"]
                # Use the pinned request pool's unallocated headroom, once per working set.
                credit = params["kv_budget"] - int(params["kv_budget"] * params["kv_headroom"])
                options = params | {"backfill_window": 2, "backfill_max_skips": 2, **elastic}
                return [base[0],
                        profile(f"{reference}-elastic-original", "agentgate", chosen["k"], **options),
                        profile(f"{reference}-elastic-credit", "agentgate", chosen["k"],
                                **options, restore_credit_tokens=credit)]
            return [profile(f"{reference}-adaptive-backfill-{mode}", "agentgate", chosen["k"],
                            **chosen["parameters"], backfill_window=2, backfill_max_skips=2, **elastic)]
        caps = spec["k_diagnostic"].get("max_k", [4, 2, 1])
        if (not isinstance(caps, list) or not caps
                or any(type(cap) is not int or cap not in (1, 2, 4) for cap in caps)
                or len(set(caps)) != len(caps)):
            raise Blocked("k_diagnostic.max_k must contain distinct values from 1, 2 and 4")
        backfill = spec["k_diagnostic"].get("backfill")
        if backfill is not None:
            if (caps != [1] or not isinstance(backfill, dict)
                    or any(type(backfill.get(name)) is not int or backfill[name] < 1
                           for name in ("window", "max_skips"))):
                raise Blocked("backfill diagnostic requires fixed K=1 and positive scan and skip bounds")
            return [profile(f"{reference}-k1-max1-backfill", "agentgate", 1,
                            **(chosen["parameters"] | {"max_k": 1}), backfill_window=backfill["window"],
                            backfill_max_skips=backfill["max_skips"])]
        return [profile(f"{reference}-k1-max{cap}", "agentgate", 1,
                        **(chosen["parameters"] | {"max_k": cap})) for cap in caps]
    frozen = read_json(checked_file(root, selections.get("agentgate"), "C frozen AgentGate selection"))
    if frozen.get("status") != "frozen" or frozen.get("stage") != "tuning" or not frozen.get("reason"):
        raise Blocked("C AgentGate selection needs status=frozen, stage=tuning and a selection reason")
    evidence = read_json(checked_file(root, frozen.get("evidence"), "C GPU tuning summary"))
    chosen = frozen.get("chosen", {})
    if (chosen.get("group") != "agentgate" or chosen != evidence.get("chosen")
            or evidence.get("status") != "eligible" or evidence.get("stage") != "tuning"
            or evidence.get("mode") != "gpu" or evidence.get("development_split") != split.get("development")
            or evidence.get("baseline") != base[0] or evidence.get("control") != prior_controls):
        raise Blocked("C frozen AgentGate choice needs matching eligible GPU tuning evidence")
    allowed = profiles_for("tuning", spec, root)
    if chosen not in allowed:
        raise Blocked("C frozen AgentGate choice needs an eligible configured candidate")
    # Groups 2 and 3 share fixed K and settings. Group 4 introduces its controller and its frozen initial K.
    gate = profile("working-set", "working-set", base[1]["k"], **base[1]["parameters"],
                   working_set_budget=chosen["parameters"]["working_set_budget"])
    return base + [gate, chosen]


def make_design(path: Path, stage: str) -> dict:
    path = path.resolve()
    source = tomllib.loads(path.read_text())
    spec = source | {"resource": RESOURCES | source.get("resource", {}), "agent": AGENT | source.get("agent", {})}
    if ("k_diagnostic" in source) != (stage == "k-diagnostic"):
        raise Blocked("[k_diagnostic] is required and applies only to the k-diagnostic stage")
    if "profile_pilot" in source and type(source["profile_pilot"]) is not bool:
        raise Blocked("profile_pilot must be a boolean")
    profile_pilot = source.get("profile_pilot") is True
    if "slot_pilot" in source and type(source["slot_pilot"]) is not bool:
        raise Blocked("slot_pilot must be a boolean")
    slot_pilot = source.get("slot_pilot") is True
    shared_mode = source.get("k_diagnostic", {}).get("adaptive_backfill") == "shared-growth" or profile_pilot
    shared_factory = source.get("components", {}).get("task_gate", {}).get("factory") == SHARED_GROWTH_GATE
    if shared_mode != shared_factory or shared_factory and not (stage == "k-diagnostic" or profile_pilot and stage == "pilot"):
        raise Blocked("shared-growth diagnostic mode requires the SharedGrowthGate factory exclusively")
    root = path.parent
    mode = "fixture" if stage == "smoke" else "gpu"
    settings = spec["resource"]
    if set(settings) != set(RESOURCES):
        raise ValueError(f"unknown shared resource settings: {set(settings) - set(RESOURCES)}")
    for key, default in RESOURCES.items():
        value = settings[key]
        if (type(default) is int and (type(value) is not int or value < (0 if key == "task_queue_capacity" else 1))
                or type(default) is float and (type(value) not in (int, float) or not math.isfinite(value)
                                               or (value < 0 if key == "cooldown_s" else value <= 0))
                or type(default) in (str, bool) and type(value) is not type(default)):
            raise ValueError(f"invalid shared resource setting {key}: {value!r}")
    if stage == "final" and any(settings[k] != RESOURCES[k] for k in ("ctx", "np", "cache_ram", "kv_offload")):
        raise Blocked("final main comparison needs the shared 65536-token GPU KV pool, 8 slots and 8192 MiB cache")
    if (mode == "gpu" and (settings["ngl"] < 1 or not settings["kv_offload"])
            or settings["request_connections"] < settings["agents"]):
        raise ValueError("GPU offload and enough request connections for the task cap are required")
    if spec["agent"]["agent.task_timeout_s"] <= 0:
        raise ValueError("Phase 2 requires a positive task deadline")
    dataset_files = [DATA / f"{kind}_50.jsonl" for kind in KINDS]
    corpus = spec["agent"].get("tasks.hotpotqa_corpus", "hotpotqa_corpus.jsonl")
    if Path(corpus).name != corpus:
        raise ValueError("HotpotQA corpus must name a file inside data/")
    dataset_files.append(DATA / corpus)
    spec["data_sha256"] = {p.name: file_hash(p) for p in dataset_files}
    profiles = profiles_for(stage, spec, root)
    if len({profile["profile"] for profile in profiles}) != len(profiles):
        raise ValueError("candidate grid generates repeated profile IDs")
    for profile in profiles:
        params = profile["parameters"]
        slots = params.get("np", settings["np"])
        if profile["k"] > slots or params.get("max_k", 0) > slots:
            raise ValueError("request concurrency exceeds runtime slots")
        if profile["group"] not in ("fifo", "slot-aware") and (
                not 0 < params["kv_budget"] <= settings["ctx"] or params["kv_margin_tokens"] < 0
                or not 0 < params["kv_headroom"] <= 1):
            raise ValueError(f"invalid request budget profile {profile['profile']}")
    catalog = task_catalog()
    split = spec.get("split", {})
    if slot_pilot and source.get("slot_pilot_partition", "development") == "test":
        # 方法在开发集上定稿后，同一套 slot pilot 流程在留出的测试集上跑（先过 C 的泄漏检查）。
        _, test = manifests(root, split, need_test=True)
        pool_ids, partition = set(test), "test"
    elif profile_pilot or slot_pilot:
        if source.get("slot_pilot_partition", "development") != "development":
            raise Blocked("slot_pilot_partition must be development or test")
        dev, _ = manifests(root, split, need_test=False)
        pool_ids, partition = set(dev), "development"
    elif stage in {"smoke", "pilot"}:
        # B's engineering pilot uses the same first-ten-per-type allowlist as
        # its historical growth table. It does not define C's formal split.
        pool_ids = {task_id for task_id, t in catalog.items()
                    if t["index"] < (10 if spec.get("part_b_pilot") else HISTORICAL_DEV[t["type"]])}
        partition = "historical-development"
    else:
        dev, test = manifests(root, split, need_test=stage == "final")
        pool_ids = set(test if stage == "final" else dev)
        partition = "test" if stage == "final" else "development"
    by_kind = {kind: sorted(k for k in pool_ids if catalog[k]["type"] == kind) for kind in KINDS}
    scenarios = spec["scenario"]
    repeats = spec["repeats"]
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    if stage in {"development", "tuning", "final"} and repeats < 3 and not spec.get("repeat_decision"):
        raise Blocked("a reduced formal repeat count needs the team's pre-result repeat_decision")
    if stage != "smoke" and not scenarios:
        raise Blocked("missing paired scenarios")
    mixes_and_rates = {(s["mix"], s["arrival_rate"]) for s in scenarios.values()}
    required = {("mixed", "light"), ("mixed", "queued")}
    if stage in {"development", "final"}:
        required |= set(itertools.product(("short", "long"), ("light", "queued")))
    if stage == "final":
        required.add(("mixed", "high"))
    if stage not in {"smoke", "pilot"} and not required <= mixes_and_rates:
        raise Blocked(f"missing paired mix/rate conditions: {sorted(required - mixes_and_rates)}")
    if stage in {"tuning", "k-diagnostic"} and (mixes_and_rates != required or len(scenarios) != 2):
        raise Blocked("tuning uses the paired mixed light and queued conditions")
    if stage == "k-diagnostic" and repeats != 3:
        raise Blocked("K diagnostic requires the original three paired repeats")
    if stage == "final" and not any(s.get("low_benefit") is True for s in scenarios.values()):
        raise Blocked("final matrix must identify a low-benefit scenario")
    if len(mixes_and_rates) != len(scenarios):
        raise ValueError("mix/rate labels must uniquely identify scenarios")
    for mix in {m for m, _ in mixes_and_rates}:
        if len({tuple(row.get(kind, 0) for kind in KINDS)
                for row in scenarios.values() if row["mix"] == mix}) > 1:
            raise ValueError(f"{mix}: vary time spacing on the same task mix and count")
    for mix, rate in mixes_and_rates:
        by_rate = {s["arrival_rate"]: s["interval_s"] for s in scenarios.values() if s["mix"] == mix}
        if ("light" in by_rate and "queued" in by_rate and by_rate["queued"] >= by_rate["light"]
                or "high" in by_rate and "queued" in by_rate and by_rate["high"] >= by_rate["queued"]):
            raise ValueError(f"{mix}: intervals must decrease from light to queued to high")
    traces = {}
    jobs = []
    from agent.open_loop import make_trace
    for name, scenario in scenarios.items():
        if not LABEL.fullmatch(name):
            raise ValueError(f"invalid scenario name {name}")
        mix, rate = scenario["mix"], scenario["arrival_rate"]
        counts = [scenario.get(kind, 0) for kind in KINDS]
        interval = scenario["interval_s"]
        if not isinstance(interval, (int, float)) or isinstance(interval, bool) or not math.isfinite(interval) or interval < 0:
            raise ValueError(f"{name}: interval_s must be finite and nonnegative")
        if any(type(n) is not int or not 0 <= n <= len(by_kind[kind]) for kind, n in zip(KINDS, counts)):
            raise ValueError(f"{name}: task counts outside the available split")
        short = counts[0] > 0 and counts[1] > 0
        if mix not in {"short", "long", "mixed"} or (
                mix == "short" and (not short or counts[2])
                or mix == "long" and (any(counts[:2]) or not counts[2])
                or mix == "mixed" and (not short or not counts[2])):
            raise ValueError(f"{name}: task counts do not match the declared mix")
        for repeat in range(repeats):
            seed = spec["seed"]
            rng = random.Random(f"{seed}/{mix}")
            task_ids = [t for kind, count in zip(KINDS, counts) for t in rng.sample(by_kind[kind], count)]
            rng.shuffle(task_ids)
            key = f"{name}-r{repeat}"
            traces[key] = make_trace([(t, catalog[t]["type"], i * interval) for i, t in enumerate(task_ids)], seed)
            for profile in profiles:
                jobs.append(profile | {"scenario": name, "mix": mix, "arrival_rate": rate, "replicate": repeat,
                                       "trace": key, "job_id": f"{key}--{profile['profile']}"})
    random.Random(spec["order_seed"]).shuffle(jobs)
    design = {"schema_version": 1, "stage": stage, "mode": mode, "repeats": repeats, "partition": partition,
            "resource": settings, "agent": spec["agent"], "pins": spec.get("pins", {}),
            "components": spec.get("components", {}), "split": split, "selections": spec.get("selections", {}),
            "scenarios": scenarios, "seed": spec["seed"], "order_seed": spec["order_seed"],
            "repeat_decision": spec.get("repeat_decision"),
            "data_sha256": spec["data_sha256"], "traces": traces, "jobs": jobs}
    if slot_pilot:
        design["slot_pilot"] = True
    if profile_pilot:
        original_ref = source.get("profile_reference_plan")
        original = read_json(checked_file(root, original_ref, "profile pilot reference tuning plan"))
        prior = original["design"]
        checked_plan(prior, original)
        if (prior["stage"] != "tuning" or prior["mode"] != "gpu" or prior["partition"] != "development"
                or len(prior["jobs"]) != 36):
            raise Blocked("profile pilot requires the original 36-run development tuning plan")
        reference_jobs = [job for job in prior["jobs"] if job["profile"] == "agentgate-b65536-r2"]
        expected_reference = {key: value for key, value in profiles[1]["parameters"].items()
                              if key not in {"shared_growth", "backfill_window", "backfill_max_skips"}}
        expected_reference["max_k"] = 4
        if len(reference_jobs) != 6 or any(job["k"] != 2 or job["parameters"] != expected_reference
                                           for job in reference_jobs):
            raise Blocked("profile pilot requires the frozen b65536-r2 request and growth settings")
        queued = {name: value for name, value in prior["scenarios"].items()
                  if value["mix"] == "mixed" and value["arrival_rate"] == "queued"}
        if (len(queued) != 1 or scenarios != queued or next(iter(queued.values())) != {
                "mix": "mixed", "arrival_rate": "queued", "interval_s": 3.0,
                "gsm8k": 5, "hotpotqa": 5, "longqa": 10}
                or any(design[key] != prior[key] for key in ("resource", "agent", "data_sha256", "seed", "order_seed"))
                or set(split) != {"development", "audit"}
                or any(split[key]["sha256"] != prior["split"][key]["sha256"] for key in split)):
            raise Blocked("profile pilot must replay D's original queued development workload and split")
        reference_traces = {digest(value) for name, value in prior["traces"].items()
                            if name.startswith(next(iter(queued)) + "-r")}
        if len(reference_traces) != 1 or any(digest(value) not in reference_traces for value in traces.values()):
            raise Blocked("profile pilot arrival trace differs from D's frozen development trace")
        actual_components = design["components"]
        prior_components = prior["components"]
        def component_control(record):
            return {key: record.get(key) for key in ("kind", "factory", "sha256", "config")}
        if component_control(actual_components.get("adaptive_k", {})) != component_control(prior_components["adaptive_k"]):
            raise Blocked("profile pilot must retain the frozen production adaptive controller and configuration")
        gate = actual_components["task_gate"]
        old_gate = prior_components["task_gate"]
        actual_source = checked_file(root, gate, "profile pilot SharedGrowthGate")
        if (gate.get("kind") != "production" or actual_source != Path(__file__).resolve().parents[1] / "agent/shared_growth_gate.py"
                or gate.get("config") != old_gate.get("config")
                or set(gate.get("inputs", {})) != {"growth_table_path"}
                or gate["inputs"]["growth_table_path"]["sha256"] != old_gate["inputs"]["growth_table_path"]["sha256"]):
            raise Blocked("profile pilot must pin SharedGrowthGate with D's original frozen growth table")
        checked_file(root, gate["inputs"]["growth_table_path"], "profile pilot frozen growth table")
        design |= {"profile_pilot": True, "profile_reference_plan": original_ref,
                   "profile_reference_design_sha256": original["design_sha256"]}
    if stage == "k-diagnostic":
        diagnostic = source["k_diagnostic"]
        original = read_json(checked_file(root, diagnostic.get("original_plan"), "original tuning plan"))
        prior = original["design"]
        checked_plan(prior, original)
        if prior["stage"] != "tuning" or prior["mode"] != "gpu" or len(prior["jobs"]) != 36:
            raise Blocked("K diagnostic requires the original 36-job GPU tuning plan")
        def controls(value):
            return {
                **{key: value[key] for key in ("resource", "agent", "data_sha256", "traces",
                                               "scenarios", "seed", "order_seed", "repeats")},
                "pins": {k: v for k, v in value["pins"].items() if k != "project_commit"},
                "split": {k: v["sha256"] for k, v in value["split"].items()},
                "baseline": value["selections"]["baseline"]["sha256"],
                "components": {name: {**{k: component.get(k) for k in ("kind", "factory", "sha256", "config")},
                                       "inputs": {k: v["sha256"] for k, v in component.get("inputs", {}).items()}}
                               for name, component in value["components"].items()},
            }
        actual_controls, original_controls = controls(design), controls(prior)
        if diagnostic.get("adaptive_backfill") in {"elastic-tool", "restore-credit", "shared-growth"}:
            actual_gate = actual_controls["components"]["task_gate"]
            prior_gate = original_controls["components"]["task_gate"]
            base = checked_file(root, diagnostic.get("base_gate"), "original working-set gate")
            source = Path(__file__).resolve().parents[1] / "agent/working_set_gate.py"
            expected_factory = (SHARED_GROWTH_GATE if diagnostic["adaptive_backfill"] == "shared-growth"
                                else ELASTIC_GATE)
            if (actual_gate["factory"] != expected_factory or base.resolve() != source
                    or file_hash(base) != prior_gate["sha256"]):
                raise Blocked("diagnostic reservation adapter requires the pinned original gate and matching factory")
            if expected_factory == SHARED_GROWTH_GATE:
                actual_source = checked_file(root, design["components"]["task_gate"], "shared-growth source")
                if actual_source != Path(__file__).resolve().parents[1] / "agent/shared_growth_gate.py":
                    raise Blocked("shared-growth factory must pin its production source file")
            # The adapter identity is the only component change. Compare its config and inputs below.
            actual_gate.update(factory=prior_gate["factory"], sha256=prior_gate["sha256"])
        if actual_controls != original_controls:
            raise Blocked("K diagnostic differs from original tuning controls or paired traces")
        reference_jobs = [job for job in prior["jobs"] if job["profile"] == diagnostic["profile"]]
        adaptive_profiles = [profile for profile in profiles if profile["group"] == "agentgate"]
        variant_keys = {"backfill_window", "backfill_max_skips", "elastic_tool_reservation", "restore_credit_tokens",
                        "shared_growth"}
        if (len(reference_jobs) != 6 or any(job["k"] != 2 or
                job["parameters"] != ({k: v for k, v in profile["parameters"].items()
                                       if k not in variant_keys} | {"max_k": 4})
                for job in reference_jobs for profile in adaptive_profiles)):
            raise Blocked("K diagnostic original profile is not the matched initial-K=2, max-K=4 control")
        if "adaptive_backfill" in diagnostic:
            diagnostic = diagnostic | {"adaptive_control_design_sha256": original["design_sha256"]}
        if "backfill" in diagnostic:
            fixed = read_json(checked_file(root, diagnostic["backfill"].get("strict_plan"),
                                          "strict FIFO K=1 plan"))
            strict = fixed["design"]
            checked_plan(strict, fixed)
            if (strict["stage"] != "k-diagnostic" or strict["mode"] != "gpu"
                    or len(strict["jobs"]) != 6 or controls(design) != controls(strict)):
                raise Blocked("backfill differs from strict K=1 controls or paired traces")
            def paired(jobs):
                return {job["trace"]: (job["group"], job["k"], job["arrival_rate"], job["replicate"],
                                       {key: val for key, val in job["parameters"].items()
                                        if key not in {"backfill_window", "backfill_max_skips"}}) for job in jobs}
            if any("backfill_window" in job["parameters"] or "backfill_max_skips" in job["parameters"]
                   for job in strict["jobs"]) or paired(jobs) != paired(strict["jobs"]):
                raise Blocked("backfill requires six matched strict FIFO runs and changes only task admission order")
            diagnostic = diagnostic | {"strict_design_sha256": fixed["design_sha256"]}
        design["k_diagnostic"] = diagnostic
    return design


def checked_plan(design: dict, original: dict) -> str:
    if design != original.get("design") or digest(design) != original.get("design_sha256"):
        raise Blocked("plan does not match the current spec, inputs or matrix SHA256")
    return original["design_sha256"]
