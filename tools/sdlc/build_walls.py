"""The walls, checked when the build step ends (G6).

`policy.protected` and `policy.budget` are the walls a run's writes answer to:
files only the CLIs may touch, and a batch small enough for a person to read.
They were asked about one write or one batch at a time, by whoever remembered
to ask - and nothing asked them about what P4 had actually COMMITTED. So an
agent that wrote `.env`, or put two thousand lines in one commit, reached P5
with nobody told.

`build_walls` asks once, from the run's own record: for each tree the run
works in, every path changed since the base the record holds, and every
commit since that base. `stage.verify` asks it for P4, so leaving the build
step is refused while a wall is broken, and `--force` records the override
the way every other one is recorded.
"""
from __future__ import annotations

from pathlib import Path

from tools.sdlc import policy as guardrails
from tools.sdlc import state as ledger
from tools.sdlc import worktree as trees

#: How many hex digits of a commit a problem names - enough to be unique in any
#: repository a person will read the sentence about.
SHORT = 12


def _trees(record: dict) -> list[tuple[str, str, str]]:
    """`(name, tree, base)` once per tree the run still works in. Components that
    share a tree share its diff, so it is asked once, under the first name; a
    tree removed, never made, or with no base to diff against has nothing to
    ask."""
    seen: set[str] = set()
    out = []
    for name, entry in (record.get("components") or {}).items():
        if not isinstance(entry, dict) or entry.get("removed_at"):
            continue
        tree, base = trees.tree_of(entry), str(entry.get("base") or "")
        if not tree or not base or not Path(tree).is_dir():
            continue
        key = str(Path(tree).resolve())
        if key in seen:
            continue
        seen.add(key)
        out.append((name, tree, base))
    return out


def build_walls(target: Path, run_id: str) -> list[str]:
    """Every wall P4's committed work breaks, as sentences naming the component.

    The run folder's own files are left out: the harness writes them and the
    run is committed with them, so `**/approvals.jsonl` being protected says
    nothing about the run's own ledger. A run with no worktree record has no
    trees and nothing to check. A git question that fails is reported, never
    read as "nothing changed".
    """
    record = trees.load_record(target, run_id)
    found = _trees(record)
    if not found:
        return []
    rules = guardrails.load(target)
    own = ledger.run_rel(target, run_id).rstrip("/")
    problems: list[str] = []
    for name, tree, base in found:
        where = Path(tree)
        try:
            root = Path(trees.git(where, "rev-parse", "--show-toplevel"))
            names = trees.git(where, "diff", "--name-only", "-z", base, "HEAD", raw=True)
            changed = [p for p in names.split("\0")
                       if p and p != own and not p.startswith(own + "/")]
            problems += [f"{name}: {p}" for p in guardrails.protected(rules, root, changed)]
            # Merges are left out: a merge commit's diff is upstream's work, not
            # a batch this run wrote.
            commits = trees.git(where, "rev-list", "--no-merges", f"{base}..HEAD").split()
            for sha in commits:
                text = trees.git(where, "show", "--format=", sha, "--", ":/",
                                 f":(top,exclude){own}")
                problems += [f"{name}: commit {sha[:SHORT]}: {p}"
                             for p in guardrails.budget(rules, text)]
        except trees.WorktreeError as exc:
            problems.append(f"{name}: the walls could not be checked in its tree, so "
                            f"they are not satisfied: {exc}")
    return problems
