"""Phase 2 role C: audit task provenance and write the development/test manifests D's planner reads.

    uv run python -m scripts.phase2_c_split      # writes role_c/development.json, test.json, audit.json
    uv run python -m scripts.phase2_c_split --approve "<names>"   # only after the team approves the split

Split (team plan §3): every task that existed before Phase 2 is development (GSM8K/HotpotQA 0-49,
LongQA 0-39); the test set is LongQA 40-49 plus the 20 fresh GSM8K/HotpotQA questions per type that
scripts/build_tasks.py appends (indices 50-69). The script then checks that claim:
  - exposure: scan logs and results (local + every team branch) for task IDs, and experiment TOMLs
    for task ranges like "longqa:0-9"; no test task may appear;
  - source groups: tasks sharing a Wikipedia title (HotpotQA supporting titles, LongQA passages) are
    one group; no group may span development and test;
  - questions: no identical normalized question across the split; the most similar pairs are listed.
Output is deterministic (no timestamps): rerunning on the same data and refs reproduces the files.
Without --approve the audit says approved=false, which D's planner refuses.
"""

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

from agent.tasks import DATA, normalize_answer
from scripts.phase2_plan import file_hash, task_catalog, write_json

ROOT = Path(__file__).resolve().parent.parent
SPLIT = {  # task type -> (development indices, test indices)
    "gsm8k": (range(0, 50), range(50, 70)),
    "hotpotqa": (range(0, 50), range(50, 70)),
    "longqa": (range(0, 40), range(40, 50)),
}
LOCAL_SCANS = ("logs", "work")  # gitignored: only on this machine
REF_SCANS = (
    "origin/main", "origin/phase1-real-tasks", "origin/yijun/aws-reproduction",
    "origin/phase2-role-d", "origin/yijun/phase2-part-b", "origin/phase2-role-a-prototype",
)
REF_DIRS = ("logs", "phase1", "results", "experiments", "role_b", "role_d")
ID_RE = re.compile(r"gsm8k-test-\d{4}|hotpotqa-[0-9a-f]{24}|longqa-[0-9a-f]{48}")
RANGE_RE = re.compile(r"\b(gsm8k|hotpotqa|longqa):(\d+)(?:-(\d+))?")
TEXT_SUFFIXES = (".jsonl", ".json", ".csv", ".tsv", ".toml", ".md", ".txt", ".log")
LIMITATIONS = [
    "Scanned: logs/results on the GitHub branches listed under scans, plus Hanxiang's local logs/ and work/. "
    "Teammates' unpublished local logs are not covered; the team is asked to confirm.",
    "Exposure means a literal task ID in a log/result file or a task range in an experiment TOML. "
    "A run that left no file cannot be detected.",
    "Source groups use exact Wikipedia titles only; the same content under a different title is not detected.",
    "GSM8K problems are treated as independent (one group each). Near-duplicate questions are listed, not blocked.",
    "The LongQA test set has only 10 tasks.",
]


# ---- exposure scan ----


def ids_in(name: str, text: str, catalog: dict, by_index: dict) -> set[str]:
    found = {m for m in ID_RE.findall(text) if m in catalog}
    if name.endswith(".toml"):  # experiment specs select tasks by range, e.g. "longqa:20-39"
        for kind, first, last in RANGE_RE.findall(text):
            found |= {by_index[kind, i] for i in range(int(first), int(last or first) + 1) if (kind, i) in by_index}
    return found


def scan_blob(name: str, data: bytes, catalog: dict, by_index: dict) -> tuple[int, set[str]]:
    """(text files read, task IDs found); archives are opened recursively."""
    if name.endswith((".tar.gz", ".tgz", ".tar")):
        files, found = 0, set()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            for member in tar:
                if member.isfile():
                    n, ids = scan_blob(member.name, tar.extractfile(member).read(), catalog, by_index)
                    files, found = files + n, found | ids
        return files, found
    if name.endswith(TEXT_SUFFIXES):
        return 1, ids_in(name, data.decode("utf-8", "replace"), catalog, by_index)
    return 0, set()


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True).stdout


def scan_all(catalog: dict) -> tuple[list[dict], set[str]]:
    by_index = {(t["type"], t["index"]): k for k, t in catalog.items()}
    scans, observed = [], set()
    for name in LOCAL_SCANS:
        files, found = 0, set()
        for path in sorted((ROOT / name).rglob("*")) if (ROOT / name).is_dir() else []:
            if path.is_file():
                n, ids = scan_blob(path.name, path.read_bytes(), catalog, by_index)
                files, found = files + n, found | ids
        scans.append({"source": f"local:{name}/", "text_files": files, "task_ids_found": len(found)})
        observed |= found
    for ref in REF_SCANS:
        present = set(git("ls-tree", "-d", "--name-only", ref).decode().split())
        dirs = [d for d in REF_DIRS if d in present]
        files, found = 0, set()
        if dirs:  # git archive with no paths would archive the whole tree, data/ included
            files, found = scan_blob(".tar", git("archive", "--format=tar", ref, "--", *dirs), catalog, by_index)
        commit = git("rev-parse", ref).decode().strip()
        scans.append({"source": f"{ref}@{commit[:12]}", "dirs": dirs, "text_files": files,
                      "task_ids_found": len(found)})
        observed |= found
    return scans, observed


# ---- source groups ----


def titles(task: dict) -> set[str]:
    if task["type"] == "hotpotqa":
        return set(task["supporting_titles"])
    if task["type"] == "longqa":
        return {t.strip() for t in re.findall(r"Passage \d+:\n([^\n]+)", "\n".join(task["pages"]))}
    return set()  # GSM8K: each problem stands alone


def source_groups(catalog: dict) -> dict[str, str]:
    """task ID -> source ID: union-find over shared titles; a group is named by its smallest task ID."""
    parent = {task_id: task_id for task_id in catalog}

    def root(task_id):
        while parent[task_id] != task_id:
            task_id = parent[task_id]
        return task_id

    owner = {}  # title -> first task seen with it
    for task_id in sorted(catalog):
        for title in titles(catalog[task_id]):
            if title not in owner:
                owner[title] = task_id
                continue
            a, b = root(owner[title]), root(task_id)
            parent[max(a, b)] = min(a, b)
    return {task_id: root(task_id) for task_id in catalog}


# ---- questions ----


def question_words(task: dict) -> set[str]:
    question = task["question"].split("\n\n(The document has")[0]  # LongQA appends the page count
    return set(normalize_answer(question).split())


def most_similar(dev: list[str], test: list[str], catalog: dict, top: int = 5) -> list[dict]:
    """Word-set Jaccard between every test and development question, highest first."""
    words = {k: question_words(catalog[k]) for k in dev + test}
    pairs = sorted(((len(words[t] & words[d]) / len(words[t] | words[d]), t, d) for t in test for d in dev),
                   reverse=True)
    return [{"jaccard": round(j, 3), "test": t, "development": d} for j, t, d in pairs[:top]]


# ---- main ----


def split_ids(catalog: dict) -> tuple[list[str], list[str]]:
    dev, test = [], []
    for task_id, task in sorted(catalog.items(), key=lambda kv: (kv[1]["type"], kv[1]["index"])):
        dev_range, test_range = SPLIT[task["type"]]
        if task["index"] in dev_range:
            dev.append(task_id)
        elif task["index"] in test_range:
            test.append(task_id)
        else:
            raise ValueError(f"task outside the split: {task_id}")
    return dev, test


def manifest(partition: str, ids: list[str], catalog: dict, source: dict) -> dict:
    tasks = [{"task_id": k, "task_type": catalog[k]["type"], "source_id": source[k]} for k in ids]
    return {"partition": partition, "frozen": True, "tasks": tasks}


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--out", type=Path, default=ROOT / "role_c")
    cli.add_argument("--approve", metavar="NAME", help="record the team's approval (only after the team agrees)")
    args = cli.parse_args()

    catalog = task_catalog()
    dev, test = split_ids(catalog)
    source = source_groups(catalog)
    scans, observed = scan_all(catalog)
    question = {k: normalize_answer(catalog[k]["question"]) for k in catalog}
    overlaps = {
        "task_ids": sorted(set(dev) & set(test)),
        "previously_observed": sorted(observed & set(test)),
        "source_ids": sorted({source[k] for k in dev} & {source[k] for k in test}),
        "normalized_questions": sorted({question[k] for k in dev} & {question[k] for k in test}),
    }
    if any(overlaps.values()):
        print(json.dumps(overlaps, indent=2), file=sys.stderr)
        print("blocked: development/test overlap; manifests not written", file=sys.stderr)
        return 1

    corpus = DATA / "hotpotqa_corpus.jsonl"
    corpus_titles = {json.loads(line)["title"] for line in open(corpus)}
    test_gold = {t for k in test if catalog[k]["type"] == "hotpotqa" for t in catalog[k]["supporting_titles"]}
    groups = {}
    for task_id, src in source.items():
        groups.setdefault(src, []).append(task_id)

    args.out.mkdir(parents=True, exist_ok=True)
    write_json(args.out / "development.json", manifest("development", dev, catalog, source))
    write_json(args.out / "test.json", manifest("test", test, catalog, source))
    audit = {
        "approved": bool(args.approve),
        "approved_by": args.approve,
        "method": "Development = every task that existed before Phase 2; test = LongQA 40-49 and 20 fresh "
                  "GSM8K/HotpotQA questions per type appended by scripts/build_tasks.py. Checked: no test "
                  "task ID in any scanned log/result/experiment range; no source group (tasks sharing a "
                  "Wikipedia title) or identical normalized question spans the split.",
        "known_observed_task_ids": sorted(observed),
        "split": {kind: {"development": [r.start, r.stop - 1], "test": [t.start, t.stop - 1]}
                  for kind, (r, t) in SPLIT.items()},
        "counts": {p: {kind: sum(catalog[k]["type"] == kind for k in ids) for kind in SPLIT}
                   for p, ids in (("development", dev), ("test", test))},
        "build": {"script": "scripts/build_tasks.py", "sha256": file_hash(ROOT / "scripts/build_tasks.py"),
                  "seeds": {"original_50": 0, "hotpotqa_distractor_questions": 1, "held_out_20": 2}},
        "data_sha256": {p.name: file_hash(p) for p in sorted(DATA.glob("*.jsonl"))},
        "manifest_sha256": {p: file_hash(args.out / f"{p}.json") for p in ("development", "test")},
        "scans": scans,
        "observed_indices": {kind: sorted(catalog[k]["index"] for k in observed if catalog[k]["type"] == kind)
                             for kind in SPLIT},
        "source_groups": {"groups": len(groups),
                          "multi_task": sorted(sorted(v) for v in groups.values() if len(v) > 1)},
        "overlap_checks": {name: len(found) for name, found in overlaps.items()},
        "most_similar_questions": most_similar(dev, test, catalog),
        "hotpotqa_shared_corpus": {
            "file": corpus.name, "sha256": file_hash(corpus), "paragraphs": len(corpus_titles),
            "test_gold_titles": len(test_gold), "test_gold_titles_in_corpus": len(test_gold & corpus_titles),
            "note": "All HotpotQA tasks search one shared corpus, so development runs can retrieve test "
                    "paragraphs. This is the retrieval environment, not a task source: Phase 2 tunes "
                    "scheduler parameters, not the model, and dev and test keep the same corpus so task "
                    "difficulty does not shift between them.",
        },
        "limitations": LIMITATIONS,
    }
    write_json(args.out / "audit.json", audit)
    for p in ("development", "test", "audit"):
        print(f"{p:>11}: {args.out / f'{p}.json'}  sha256={file_hash(args.out / f'{p}.json')}")
    print(f"dev {audit['counts']['development']}  test {audit['counts']['test']}  "
          f"observed {len(observed)}  source groups {len(groups)}  approved={audit['approved']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
