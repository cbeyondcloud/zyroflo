"""The walls checked when the build step ends (G6).

`policy.protected` and `policy.budget` were walls the CLIs asked about one write
or one batch at a time - and nothing asked them about what P4 had actually
committed. A protected file written by an agent, or one commit far over the batch
budget, could reach P5 with nobody told. `verify` now asks, for P4, what the
run's trees hold since their recorded base, so leaving P4 is refused while a
wall is broken and `--force` records the override like every other one.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.sdlc import build_walls as W  # noqa: E402
from tools.sdlc import stage as ST  # noqa: E402
from tools.sdlc import state as L  # noqa: E402
from tools.tests import _runs as R  # noqa: E402

SOLO = ("phases: [intake, requirements, design, implementation, test, review, "
        "triage, closeout]\n")


def _git(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=walls", "-c", "user.email=walls@example.invalid",
         "-c", "core.autocrlf=false", "-C", str(where), *args],
        check=True, capture_output=True, text=True, timeout=120).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / ".sdlc").mkdir(parents=True)
    (r / ".sdlc" / "profile.yml").write_text(
        "stack: python\ngate_profile: solo\n" + SOLO +
        'test_command: "pytest -q"\nreview:\n  block_on: [critical, high]\n',
        encoding="utf-8")
    _git(r, "init", "-q")
    (r / "README.md").write_text("a repository\n", encoding="utf-8")
    _git(r, "add", "README.md")
    _git(r, "commit", "-q", "-m", "base")
    return r


def _record(repo: Path, run_id: str, homes: dict) -> None:
    """A worktree record of the shape `worktree.create` writes."""
    folder = L.run_dir(repo, run_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "worktrees.json").write_text(json.dumps({
        "schema_version": 1, "run_id": run_id, "components": homes,
    }), encoding="utf-8")


def _run_on_its_tree(repo: Path) -> str:
    """A run whose one component's tree is the repository itself, based on HEAD."""
    run_id = L.create(repo, "requirement", "a change")["run_id"]
    _record(repo, run_id, {"api": {"mode": "worktree", "home": str(repo),
                                   "tree": str(repo), "base": _git(repo, "rev-parse", "HEAD"),
                                   "branch": "sdlc/" + run_id}})
    return run_id


def _commit(repo: Path, rel: str, text: str, message: str = "work") -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-f", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_a_protected_path_in_the_diff_refuses_leaving_p4(repo):
    run_id = _run_on_its_tree(repo)
    R.park(repo, run_id, "P4", status="running")
    _commit(repo, "src/app.py", "print('ok')\n")
    assert W.build_walls(repo, run_id) == []
    assert not [p for p in ST.verify(repo, run_id, "P4") if "protected" in p]

    _commit(repo, ".env", "EXAMPLE=1\n")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1
    assert ".env" in problems[0] and "protected path" in problems[0]
    assert any(".env" in p for p in ST.verify(repo, run_id, "P4"))
    with pytest.raises(ST.StageError, match=r"\.env: a protected path"):
        ST.advance(repo, run_id, "P5")
    assert L.load(repo, run_id)["phase"] == "P4"


def test_the_run_folders_own_files_are_not_protected_paths(repo):
    """`**/approvals.jsonl` is protected, and the run's own ledger is one - but the
    run folder is the harness's own record, committed with the run on purpose."""
    run_id = _run_on_its_tree(repo)
    own = f"{L.run_rel(repo, run_id)}/approvals.jsonl"
    _commit(repo, own, "{}\n")
    assert W.build_walls(repo, run_id) == []

    _commit(repo, "elsewhere/approvals.jsonl", "{}\n")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1
    assert "elsewhere/approvals.jsonl" in problems[0]


def test_a_commit_over_the_budget_is_named(repo):
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 3\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    small = _commit(repo, "src/small.py", "a = 1\n", "small")
    big = _commit(repo, "src/big.py", "".join(f"b{i} = {i}\n" for i in range(5)), "big")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1
    assert f"commit {big[:12]}: 5 changed lines in one batch, budget 3" in problems[0]
    assert small[:12] not in problems[0]


def test_force_still_records_the_override(repo):
    run_id = _run_on_its_tree(repo)
    R.park(repo, run_id, "P4", status="running")
    _commit(repo, ".env", "EXAMPLE=1\n")
    state = ST.advance(repo, run_id, "P5", force=True)
    assert state["phase"] == "P5"
    last = state["history"][-1]
    assert last.get("forced") is True
    assert ST.FORCED_NOTE + "P4" in last["note"]
    assert ".env: a protected path" in last["note"]


def test_no_worktree_record_is_no_problem(repo):
    run_id = L.create(repo, "requirement", "a change")["run_id"]
    _commit(repo, ".env", "EXAMPLE=1\n")
    assert W.build_walls(repo, run_id) == []
    assert not [p for p in ST.verify(repo, run_id, "P4") if "protected" in p]
