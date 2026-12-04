"""Build the fixed task sets in data/ (run once; the outputs are committed).

    uv run --group build python scripts/build_tasks.py            # all task sets
    uv run --group build python scripts/build_tasks.py longqa     # only the long-context set

Downloads the raw datasets at pinned revisions into data/raw/ (gitignored), samples
N questions per dataset with a fixed seed, and writes:
    data/gsm8k_50.jsonl        {id, type, question, answer}
    data/hotpotqa_50.jsonl     {id, type, question, answer, qtype, supporting_titles}
    data/hotpotqa_corpus.jsonl {title, text}: every paragraph of the sampled HotpotQA
                               questions (2 gold + 8 distractors each), deduplicated by title
    data/hotpotqa_corpus_plus950.jsonl  the same + all paragraphs of 950 other dev questions
                               (extra distractors; a harder retrieval setting for item 8)
    data/longqa_50.jsonl       {id, type, question, answer, answers, n_words, pages}: LongBench's HotpotQA
                               subset (each question comes with its own ~10K-word document of Wikipedia
                               passages), documents of >= 8000 words only, passage order shuffled
                               (seeded), split into pages of ~1000 words

Phase 2 held-out short tasks: gsm8k_50 and hotpotqa_50 get TEST_EXTRA fresh questions appended (indices
50-69; the first 50 rows are unchanged). All 50 original short tasks were already run in Phase 1, so the
Phase 2 test set needs questions nobody has seen. New HotpotQA questions avoid every Wikipedia title an
existing task uses (HotpotQA supporting titles, LongQA document passages), and their paragraphs join the
shared corpus so the search tool can find them. The file names keep "_50" because the loaders expect them.
"""

import io
import json
import random
import re
import sys
import zipfile
from pathlib import Path

import httpx
import pyarrow.parquet as pq

N = 50
SEED = 0
EXTRA_DISTRACTOR_QUESTIONS = 950
TEST_EXTRA = 20  # Phase 2 held-out short tasks per type, appended after the original N
TEST_SEED = 2  # SEED samples the original N, SEED + 1 the distractor questions
GSM8K_URL = (
    "https://raw.githubusercontent.com/openai/grade-school-math/"
    "3101c7d5072418e28b9008a6636bde82a006892c/grade_school_math/data/test.jsonl"
)
LONGBENCH_URL = (
    "https://huggingface.co/datasets/zai-org/LongBench/resolve/"
    "5e628be450b7e67fb7ae6e201bd6d8f7056f7672/data.zip"
)
LONGQA_MIN_WORDS = 8000
PAGE_WORDS = 1000
HOTPOT_URL = (
    "https://huggingface.co/datasets/hotpotqa/hotpot_qa/resolve/"
    "1908d6afbbead072334abe2965f91bd2709910ab/distractor/validation-00000-of-00001.parquet"
)

DATA = Path(__file__).resolve().parent.parent / "data"
RAW = DATA / "raw"


def download(url: str) -> Path:
    path = RAW / url.rsplit("/", 1)[-1]
    if not path.exists():
        RAW.mkdir(parents=True, exist_ok=True)
        with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
    return path


def sample_indices(n_total: int) -> list[int]:
    return sorted(random.Random(SEED).sample(range(n_total), N))


def write_jsonl(path: Path, rows: list[dict]):
    with open(path, "w") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows):>4} rows -> {path.relative_to(DATA.parent)}")


def build_gsm8k():
    rows = [json.loads(line) for line in open(download(GSM8K_URL))]
    first = sample_indices(len(rows))
    taken = set(first)
    rest = [i for i in range(len(rows)) if i not in taken]
    held_out = sorted(random.Random(TEST_SEED).sample(rest, TEST_EXTRA))
    tasks = []
    for i in first + held_out:
        answer = rows[i]["answer"].split("####")[-1].strip().replace(",", "")
        tasks.append({"id": f"gsm8k-test-{i:04d}", "type": "gsm8k", "question": rows[i]["question"], "answer": answer})
    write_jsonl(DATA / f"gsm8k_{N}.jsonl", tasks)


def add_paragraphs(row: dict, corpus: list[dict], seen: dict):
    for title, sentences in zip(row["context"]["title"], row["context"]["sentences"]):
        text = re.sub(r"\s+", " ", "".join(sentences)).strip()
        if title in seen:
            if seen[title] != text:
                print(f"  note: '{title}' appears twice with different text; keeping the first")
            continue
        seen[title] = text
        corpus.append({"title": title, "text": text})


def longqa_titles() -> set[str]:
    """Wikipedia titles of every passage in the committed LongQA documents."""
    titles = set()
    for line in open(DATA / f"longqa_{N}.jsonl"):
        document = "\n".join(json.loads(line)["pages"])
        titles.update(m.strip() for m in re.findall(r"Passage \d+:\n([^\n]+)", document))
    return titles


def sample_held_out(rows: list[dict], excluded: set[int], used_titles: set[str]) -> list[int]:
    """TEST_EXTRA questions in seeded random order, skipping any whose supporting titles are already used."""
    candidates = [i for i in range(len(rows)) if i not in excluded]
    random.Random(TEST_SEED).shuffle(candidates)
    picked = []
    for i in candidates:
        if used_titles.isdisjoint(rows[i]["supporting_facts"]["title"]):
            picked.append(i)
            if len(picked) == TEST_EXTRA:
                return sorted(picked)
    raise RuntimeError("not enough source-disjoint HotpotQA questions")


def build_hotpotqa():
    rows = pq.read_table(download(HOTPOT_URL)).to_pylist()
    tasks, corpus, seen = [], [], {}
    sampled = sample_indices(len(rows))
    sampled_set = set(sampled)
    others = [i for i in range(len(rows)) if i not in sampled_set]
    distractors = sorted(random.Random(SEED + 1).sample(others, EXTRA_DISTRACTOR_QUESTIONS))
    used = {t for i in sampled for t in rows[i]["supporting_facts"]["title"]} | longqa_titles()
    held_out = sample_held_out(rows, sampled_set | set(distractors), used)
    for i in sampled + held_out:
        r = rows[i]
        tasks.append({
            "id": f"hotpotqa-{r['id']}",
            "type": "hotpotqa",
            "question": r["question"],
            "answer": r["answer"],
            "qtype": r["type"],  # "bridge" | "comparison"
            "supporting_titles": sorted(set(r["supporting_facts"]["title"])),
        })
        add_paragraphs(r, corpus, seen)
    write_jsonl(DATA / f"hotpotqa_{N}.jsonl", tasks)
    write_jsonl(DATA / "hotpotqa_corpus.jsonl", corpus)

    for i in distractors:
        add_paragraphs(rows[i], corpus, seen)
    write_jsonl(DATA / f"hotpotqa_corpus_plus{EXTRA_DISTRACTOR_QUESTIONS}.jsonl", corpus)


def paginate(text: str) -> list[str]:
    """Greedy: whole lines (a passage title, a paragraph) until the next would pass PAGE_WORDS words;
    a line longer than a page is cut into page-sized pieces."""
    pages, cur, n = [], [], 0
    for line in text.split("\n"):
        words = line.split()
        if n and n + len(words) > PAGE_WORDS:
            pages.append("\n".join(cur))
            cur, n = [], 0
        while len(words) > PAGE_WORDS:
            pages.append(" ".join(words[:PAGE_WORDS]))
            words = words[PAGE_WORDS:]
        if words:
            cur.append(" ".join(words))
            n += len(words)
    if cur:
        pages.append("\n".join(cur))
    return pages


def shuffle_passages(context: str, key: str) -> str:
    """LongBench puts the gold passages near the start; shuffle (seeded per question) so where they land,
    and so how many pages the agent must read, varies like in a real document."""
    passages = [p.strip() for p in re.split(r"Passage \d+:\n", context) if p.strip()]
    random.Random(f"{SEED}-{key}").shuffle(passages)
    return "\n".join(f"Passage {i}:\n{p}" for i, p in enumerate(passages, 1))


def build_longqa():
    with zipfile.ZipFile(download(LONGBENCH_URL)) as z:
        rows = [json.loads(line) for line in io.TextIOWrapper(z.open("data/hotpotqa.jsonl"), encoding="utf-8")]
    rows = [r for r in rows if r["length"] >= LONGQA_MIN_WORDS]
    tasks = []
    for i in sample_indices(len(rows)):
        r = rows[i]
        pages = paginate(shuffle_passages(r["context"], r["_id"]))
        tasks.append({
            "id": f"longqa-{r['_id']}",
            "type": "longqa",
            "question": f"{r['input']}\n\n(The document has {len(pages)} pages.)",
            "answer": r["answers"][0],
            "answers": r["answers"],
            "n_words": r["length"],
            "pages": pages,
        })
    write_jsonl(DATA / f"longqa_{N}.jsonl", tasks)


if __name__ == "__main__":
    builders = {"gsm8k": build_gsm8k, "hotpotqa": build_hotpotqa, "longqa": build_longqa}
    for name in sys.argv[1:] or builders:
        builders[name]()
