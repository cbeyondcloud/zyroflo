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


# ── fix round 1 ──────────────────────────────────────────────────────────────


def test_upstream_work_merged_into_the_run_is_not_charged_to_it(repo):
    """A run that merges its base branch brings upstream's commits into `base..HEAD`.
    Only the run's own commits, walked by first parent, answer to the walls."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 10\n", encoding="utf-8")
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    run_id = _run_on_its_tree(repo)
    _git(repo, "checkout", "-q", "-b", "sdlc/run")
    _commit(repo, "src/mine.py", "a = 1\n", "the run's own work")
    _git(repo, "checkout", "-q", main)
    _commit(repo, ".env", "EXAMPLE=1\n", "upstream")
    _commit(repo, "src/upstream.py", "".join(f"u{i} = {i}\n" for i in range(60)), "upstream")
    _git(repo, "checkout", "-q", "sdlc/run")
    _git(repo, "-c", "user.name=walls", "-c", "user.email=walls@example.invalid",
         "merge", "-q", "--no-ff", "-m", "merge upstream", main)
    assert W.build_walls(repo, run_id) == []

    _commit(repo, ".env", "EXAMPLE=2\n", "the run touches it too")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1 and ".env: a protected path" in problems[0]


@pytest.mark.parametrize("entry, why", [
    ("not-an-object", "not a readable record entry"),
    ({"mode": "worktree", "tree": "{repo}", "home": "{repo}", "base": ""}, "no base"),
    ({"mode": "in-place", "home": "{repo}"}, "no base"),
    ({"mode": "worktree", "base": "abc"}, "no tree"),
    ({"mode": "worktree", "tree": "{repo}/gone", "home": "{repo}/gone", "base": "abc"},
     "not there"),
])
def test_a_component_the_walls_could_not_look_at_is_a_problem(repo, entry, why):
    run_id = L.create(repo, "requirement", "a change")["run_id"]
    if isinstance(entry, dict):
        entry = {k: v.replace("{repo}", str(repo)) for k, v in entry.items()}
    _record(repo, run_id, {"api": entry})
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1
    assert problems[0].startswith("api: the walls could not be checked")
    assert why in problems[0]


def test_a_removed_tree_is_still_skipped(repo):
    run_id = L.create(repo, "requirement", "a change")["run_id"]
    _record(repo, run_id, {"api": {"mode": "worktree", "tree": str(repo / "gone"),
                                   "home": str(repo / "gone"), "base": "abc",
                                   "removed_at": "2026-12-03T00:00:00Z"}})
    assert W.build_walls(repo, run_id) == []


def test_diff_settings_in_the_repository_change_nothing(repo):
    """`diff.relative` hid a root file from a tree recorded at a subdirectory, and
    `diff.noprefix` broke the budget's `b/` reading. The walls pin both."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 3\n", encoding="utf-8")
    (repo / "api").mkdir()
    (repo / "api" / "keep.txt").write_text("k\n", encoding="utf-8")
    _git(repo, "add", "api/keep.txt")
    _git(repo, "commit", "-q", "-m", "a component")
    run_id = L.create(repo, "requirement", "a change")["run_id"]
    _record(repo, run_id, {"api": {"mode": "worktree", "home": str(repo / "api"),
                                   "base": _git(repo, "rev-parse", "HEAD")}})
    _git(repo, "config", "diff.relative", "true")
    _git(repo, "config", "diff.noprefix", "true")
    _commit(repo, ".env", "EXAMPLE=1\n")
    big = _commit(repo, "src/big.py", "".join(f"b{i} = {i}\n" for i in range(5)))
    problems = W.build_walls(repo, run_id)
    assert any(".env: a protected path" in p for p in problems), problems
    assert any(f"commit {big[:12]}: 5 changed lines" in p for p in problems), problems


def test_nuls_inside_a_file_do_not_cut_a_commit_apart(repo):
    """Text at the head and NULs further on is diffed as text, so the NULs reach
    the patch. A NUL was the commit separator: the commit fell into pieces, each
    under the budget, and a 485-line commit passed a 50-line one."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    text = "x\n" * 4500 + "".join(f"\0 line {i}\n" for i in range(485))
    big = _commit(repo, "src/data.txt", text, "nuls")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1, problems
    assert f"commit {big[:12]}: 4985 changed lines in one batch, budget 50" in problems[0]


def test_a_diff_attribute_does_not_hide_lines_from_the_budget(repo):
    """`*.py -diff` made git print "Binary files differ" for a 400-line commit,
    which counted as no lines at all."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    (repo / ".gitattributes").write_text("*.py -diff\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    big = _commit(repo, "src/big.py", "".join(f"b{i} = {i}\n" for i in range(400)), "hidden")
    problems = W.build_walls(repo, run_id)
    assert any(f"commit {big[:12]}: 401 changed lines in one batch, budget 50" in p
               for p in problems), problems


def test_a_carriage_return_cannot_forge_an_exempt_file_header(repo):
    """git ends a patch line only at a LF; `budget` read lines with `splitlines`,
    which also breaks at a bare CR. A CR then `diff --git ... b/uv.lock` inside
    one added line made the lines after it count as an exempt lockfile's."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    text = "x\rdiff --git a/uv.lock b/uv.lock\n" + "".join(f"b{i}\n" for i in range(99))
    big = _commit(repo, "src/big.txt", text, "forged")
    problems = W.build_walls(repo, run_id)
    assert any(f"commit {big[:12]}: 100 changed lines in one batch, budget 50" in p
               for p in problems), problems


@pytest.mark.parametrize("prefix", ["++", "--"])
def test_a_line_whose_content_starts_like_a_header_is_still_counted(repo, prefix):
    """An added `++x` prints as `+++x` and a removed `--x` as `---x`. `budget`
    took both for file headers, so 400 such lines passed a 50-line budget."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 50\n", encoding="utf-8")
    lines = "".join(f"{prefix} line {i}\n" for i in range(400))
    if prefix == "--":
        _commit(repo, "src/big.txt", lines, "to remove")
    run_id = _run_on_its_tree(repo)
    big = _commit(repo, "src/big.txt", "" if prefix == "--" else lines, "header-like")
    problems = W.build_walls(repo, run_id)
    assert any(f"commit {big[:12]}: 400 changed lines in one batch, budget 50" in p
               for p in problems), problems


def test_suppress_blank_empty_in_the_repositorys_config_changes_nothing(repo):
    """`diff.suppressBlankEmpty` prints a blank context line as an empty line.
    `budget` lost its place in the hunk there, and the `+++ y` lines of the next
    hunk vanished as file headers: 102 changed lines were counted as 2."""
    (repo / ".sdlc" / "policy.yml").write_text("max_lines_per_batch: 50\n", encoding="utf-8")
    blanks = "".join(f"line {i}\n" if i % 3 else "\n" for i in range(60))
    _commit(repo, "src/a.txt", blanks, "blanks")
    run_id = _run_on_its_tree(repo)
    _git(repo, "config", "diff.suppressBlankEmpty", "true")
    big = _commit(repo, "src/a.txt", blanks.replace("line 2\n", "two\n").replace(
        "line 50\n", "line 50\n" + "".join(f"++ y{i}\n" for i in range(100))), "work")
    problems = W.build_walls(repo, run_id)
    assert any(f"commit {big[:12]}: 102 changed lines in one batch, budget 50" in p
               for p in problems), problems


def test_a_signature_shown_by_the_repositorys_config_changes_nothing(repo):
    """`log.showSignature` prints gpg's verdict before each signed commit, on
    the same output the walls read: every P4 failed closed, and the paths call
    read gpg's lines as paths. The walls pin it off."""
    run_id = _run_on_its_tree(repo)
    (repo / ".env").write_text("EXAMPLE=1\n", encoding="utf-8")
    _git(repo, "add", "-f", ".env")
    body = (f"tree {_git(repo, 'write-tree')}\nparent {_git(repo, 'rev-parse', 'HEAD')}\n"
            "author walls <walls@example.invalid> 1700000000 +0000\n"
            "committer walls <walls@example.invalid> 1700000000 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQEzBAABCAAdFiEE\n"
            " -----END PGP SIGNATURE-----\n\nsigned\n")
    (repo.parent / "commit.txt").write_bytes(body.encode("utf-8"))
    signed = _git(repo, "hash-object", "-t", "commit", "-w", str(repo.parent / "commit.txt"))
    _git(repo, "update-ref", "HEAD", signed)
    _git(repo, "config", "log.showSignature", "true")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1, problems
    assert problems[0].startswith("api: .env: a protected path"), problems


@pytest.mark.parametrize("text", [
    "stray text before any commit\n",
    "TOKEN not-a-sha\n",
    "TOKEN " + "a" * 39 + "\n",
])
def test_a_log_the_walls_cannot_split_fails_closed(text):
    with pytest.raises(W.trees.WorktreeError, match="could not be read"):
        W._split_commits(text, "TOKEN")


# ── prefix and quoting config ───────────────────────────────────────────────
# Pin → test that goes red without it (or "defence only"):
#   diff.noprefix       → test_noprefix (overrides src/dstPrefix; lockfile exemption fails)
#   diff.dstPrefix      → test_dst_prefix (the split on ` b/` breaks)
#   core.quotePath      → test_quoted_path (a non-ASCII path is C-quoted, exemption fails)
#   diff.srcPrefix      → defence only (budget reads b-side); test_defence_only_prefix_pins
#   diff.mnemonicPrefix → defence only (no effect on log -p); test_defence_only_prefix_pins
#   diff.suppressBlankEmpty → defence only (fix round 4 removed the hunk arithmetic)


def test_noprefix_does_not_break_lockfile_exemption(repo):
    """`diff.noprefix=true` strips the `a/` and `b/` from `diff --git`, `---`
    and `+++` lines. The budget's `diff --git` split on ` b/` then fails and
    lockfiles cease to be exempt. `noprefix=true` overrides the `srcPrefix`/
    `dstPrefix` pins too, so this pin cannot be replaced by them."""
    (repo / ".sdlc" / "policy.yml").write_text(
        "max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    _git(repo, "config", "diff.noprefix", "true")
    _commit(repo, "uv.lock",
            "".join(f"lock-{i}\n" for i in range(60)), "lockfile update")
    big = _commit(repo, "src/big.py",
                  "".join(f"b{i} = {i}\n" for i in range(55)), "big change")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1, (
        f"expected exactly 1 problem (the big commit), got: {problems}")
    assert f"commit {big[:12]}: 55 changed lines" in problems[0], problems


def test_dst_prefix_setting_in_the_repository_changes_nothing(repo):
    """`diff.dstPrefix` changes the `b/` in `diff --git a/... b/...`.  Without
    the pin the budget's split on ` b/` fails, a lockfile ceases to be exempt,
    and its lines are counted: a commit over the budget when it should be under."""
    (repo / ".sdlc" / "policy.yml").write_text(
        "max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    _git(repo, "config", "diff.dstPrefix", "dst/")
    # A lockfile change (60 lines, budget_exempt) in one commit, and a 55-line
    # non-exempt file in another.
    _commit(repo, "uv.lock",
            "".join(f"lock-{i}\n" for i in range(60)), "lockfile update")
    big = _commit(repo, "src/big.py",
                  "".join(f"b{i} = {i}\n" for i in range(55)), "big change")
    problems = W.build_walls(repo, run_id)
    # The lockfile commit must NOT appear (exempt). The big commit must.
    assert len(problems) == 1, (
        f"expected exactly 1 problem (the big commit), got: {problems}")
    assert f"commit {big[:12]}: 55 changed lines in one batch, budget 50" in (
        problems[0]), problems


@pytest.mark.parametrize("key, value", [
    ("diff.srcPrefix", "src/"),
    ("diff.mnemonicPrefix", "true"),
])
def test_defence_only_prefix_pins(repo, key, value):
    """`diff.srcPrefix` and `diff.mnemonicPrefix` are pinned as defence only:
    `budget` reads the b-side so `srcPrefix` cannot bite, and `mnemonicPrefix`
    has no effect on `git log -p` on git 2.5x.  This is a no-change check: the
    walls still see the same files and counts with the setting on."""
    (repo / ".sdlc" / "policy.yml").write_text(
        "max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    _git(repo, "config", key, value)
    big = _commit(repo, "src/big.py",
                  "".join(f"b{i} = {i}\n" for i in range(55)), "big change")
    problems = W.build_walls(repo, run_id)
    assert len(problems) == 1, problems
    assert f"commit {big[:12]}: 55 changed lines" in problems[0], problems


def test_quoted_path_does_not_break_lockfile_exemption(repo):
    """`core.quotePath=true` C-quotes a non-ASCII path in the patch text,
    so the `diff --git` split yields the escaped form and the lockfile
    exemption fails. The walls pin `core.quotePath=false`."""
    (repo / ".sdlc" / "policy.yml").write_text(
        "max_lines_per_batch: 50\n", encoding="utf-8")
    run_id = _run_on_its_tree(repo)
    _git(repo, "config", "core.quotePath", "true")
    _commit(repo, "é.lock",
            "".join(f"lock-{i}\n" for i in range(60)), "lockfile update")
    big = _commit(repo, "src/big.py",
                  "".join(f"b{i} = {i}\n" for i in range(55)), "big change")
    problems = W.build_walls(repo, run_id)
    # The lockfile commit must NOT appear (exempt). The big commit must.
    assert len(problems) == 1, (
        f"expected exactly 1 problem (the big commit), got: {problems}")
    assert f"commit {big[:12]}: 55 changed lines" in problems[0], problems


# ── submodule settings ──────────────────────────────────────────────────────


def _add_submodule(parent: Path, child: Path, name: str) -> None:
    """Add `child` as a submodule of `parent` at path `name`."""
    _git(parent, "-c", "protocol.file.allow=always",
         "submodule", "add", str(child), name)
    _git(parent, "commit", "-q", "-m", f"add submodule {name}")


def _make_sub_repo(tmp_path: Path, name: str) -> Path:
    """A minimal repository that can be added as a submodule."""
    sub = tmp_path / name
    sub.mkdir()
    _git(sub, "init", "-q")
    (sub / "lib.py").write_text("v = 1\n", encoding="utf-8")
    _git(sub, "add", "lib.py")
    _git(sub, "commit", "-q", "-m", "initial")
    return sub


def _bump_submodule(repo: Path, sub: Path, name: str) -> None:
    """Push a new commit in `sub` and record the pointer bump in `repo`."""
    (sub / "lib.py").write_text("v = 2\n", encoding="utf-8")
    _git(sub, "add", "lib.py")
    _git(sub, "commit", "-q", "-m", "bump")
    _git(repo / name, "fetch")
    _git(repo / name, "checkout", _git(sub, "rev-parse", "HEAD"))
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", "bump submodule")


@pytest.mark.parametrize("hide_via", [
    "gitmodules",
    "config",
    "per-submodule",
])
def test_submodule_pointer_seen_despite_ignore_settings(repo, tmp_path, hide_via):
    """`diff.ignoreSubmodules=all`, `.gitmodules ignore=all` or
    `submodule.<name>.ignore=all` hides a committed submodule pointer change
    from `git log`. The walls must pass `--ignore-submodules=none` so the bump
    is still seen as a changed path."""
    sub = _make_sub_repo(tmp_path, "ext")
    _add_submodule(repo, sub, "ext")
    run_id = _run_on_its_tree(repo)
    _bump_submodule(repo, sub, "ext")
    # Hide the pointer change.
    if hide_via == "gitmodules":
        gm = repo / ".gitmodules"
        gm.write_text(
            gm.read_text(encoding="utf-8").rstrip()
            + "\n\tignore = all\n", encoding="utf-8")
        _git(repo, "add", ".gitmodules")
        _git(repo, "commit", "-q", "-m", "hide submodule in .gitmodules")
    elif hide_via == "per-submodule":
        _git(repo, "config", "submodule.ext.ignore", "all")
    else:
        _git(repo, "config", "diff.ignoreSubmodules", "all")
    # Make the submodule path protected so the walls catch it.
    (repo / ".sdlc" / "policy.yml").write_text(
        'protected_paths: ["ext"]\n', encoding="utf-8")
    problems = W.build_walls(repo, run_id)
    assert any("ext" in p and "protected path" in p for p in problems), (
        f"expected the submodule bump to be seen as a protected path, "
        f"got: {problems}")


def test_submodule_diff_format_does_not_inflate_the_budget(repo, tmp_path):
    """`diff.submodule=diff` injects inner `diff --git` headers for each file
    inside the submodule, so a 1-line pointer bump is counted as many lines.
    The walls must pin `diff.submodule=short` so the count stays small.
    Positive: the bump commit IS seen and its patch holds `Subproject commit`."""
    (repo / ".sdlc" / "policy.yml").write_text(
        "max_lines_per_batch: 10\n", encoding="utf-8")
    sub = _make_sub_repo(tmp_path, "ext")
    _add_submodule(repo, sub, "ext")
    run_id = _run_on_its_tree(repo)
    # Bump the submodule with many inner changes.
    for i in range(80):
        (sub / f"f{i}.py").write_text(f"x = {i}\n", encoding="utf-8")
    _git(sub, "add", ".")
    _git(sub, "commit", "-q", "-m", "many files")
    _git(repo / "ext", "fetch")
    _git(repo / "ext", "checkout", _git(sub, "rev-parse", "HEAD"))
    _git(repo, "add", "ext")
    _git(repo, "commit", "-q", "-m", "bump submodule")
    bump = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", "diff.submodule", "diff")
    problems = W.build_walls(repo, run_id)
    # With `diff.submodule=short` pinned, the bump is a few short-form lines.
    budget_problems = [p for p in problems if "changed lines" in p]
    assert budget_problems == [], (
        f"expected no over-budget commit (submodule pinned short), "
        f"got: {budget_problems}")
    # Positive: the bump commit is seen and its patch has the short form.
    record = W.trees.load_record(repo, run_id)
    base = record["components"]["api"]["base"]
    own = L.run_rel(repo, run_id).rstrip("/")
    commits = W._own_commits(repo, base, own)
    bump_patches = [patch for sha, patch in commits if sha == bump]
    assert bump_patches, f"the bump commit {bump[:12]} was not seen"
    assert "Subproject commit" in bump_patches[0], bump_patches[0]
