"""Role C manifests against D's planner: a draft audit is refused, the committed (team-approved) one is accepted,
and D's leakage guard still blocks a test task marked as observed."""

import json
import shutil
from pathlib import Path

import pytest

from agent.tasks import DATA
from scripts.phase2_c_split import source_groups
from scripts.phase2_plan import Blocked, file_hash, manifests

ROLE_C = Path(__file__).resolve().parent.parent / "role_c"
PARTS = ("development", "test", "audit")


def staged(tmp_path: Path, edit_audit=None) -> dict:
    """Copy role_c/ into tmp_path, optionally edit the audit, and return D's [split] references."""
    for name in PARTS:
        shutil.copy(ROLE_C / f"{name}.json", tmp_path / f"{name}.json")
    audit = json.loads((tmp_path / "audit.json").read_text())
    if edit_audit:
        edit_audit(audit)
    (tmp_path / "audit.json").write_text(json.dumps(audit))
    return {name: {"path": f"{name}.json", "sha256": file_hash(tmp_path / f"{name}.json")} for name in PARTS}


def approve(audit: dict):
    audit["approved"] = True


def draft(audit: dict):
    audit.update(approved=False, approved_by=None)


def test_draft_audit_is_refused(tmp_path):
    with pytest.raises(Blocked, match="approved=true"):
        manifests(tmp_path, staged(tmp_path, draft), need_test=True)


def test_committed_audit_is_approved_and_passes_d_leakage_checks(tmp_path):
    audit = json.loads((ROLE_C / "audit.json").read_text())
    assert audit["approved"] is True and audit["approved_by"]
    dev, test = manifests(tmp_path, staged(tmp_path), need_test=True)  # the committed files, unedited
    assert len(dev) == 140 and len(test) == 50


def test_d_blocks_a_test_task_marked_observed(tmp_path):
    test_id = json.loads((ROLE_C / "test.json").read_text())["tasks"][0]["task_id"]

    def leak(audit):
        approve(audit)
        audit["known_observed_task_ids"].append(test_id)

    with pytest.raises(Blocked, match="previously observed"):
        manifests(tmp_path, staged(tmp_path, leak), need_test=True)


def test_audit_hashes_match_committed_files():
    audit = json.loads((ROLE_C / "audit.json").read_text())
    for name, sha in audit["manifest_sha256"].items():
        assert file_hash(ROLE_C / f"{name}.json") == sha
    for name, sha in audit["data_sha256"].items():
        assert file_hash(DATA / name) == sha


def test_source_groups_follow_shared_titles_transitively():
    catalog = {
        "hotpotqa-a": {"type": "hotpotqa", "supporting_titles": ["X", "Y"]},
        "longqa-b": {"type": "longqa", "pages": ["Passage 1:\nY\ntext", "Passage 2:\nW\ntext"]},
        "hotpotqa-c": {"type": "hotpotqa", "supporting_titles": ["W"]},  # joins a through b
        "hotpotqa-d": {"type": "hotpotqa", "supporting_titles": ["Z"]},
        "gsm8k-e": {"type": "gsm8k"},
    }
    assert source_groups(catalog) == {
        "hotpotqa-a": "hotpotqa-a", "longqa-b": "hotpotqa-a", "hotpotqa-c": "hotpotqa-a",
        "hotpotqa-d": "hotpotqa-d", "gsm8k-e": "gsm8k-e",
    }
