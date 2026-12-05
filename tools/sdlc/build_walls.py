"""The walls, checked when the build step ends (G6).

`policy.protected` and `policy.budget` are the walls a run's writes answer to:
files only the CLIs may touch, and a batch small enough for a person to read.
They were asked about one write or one batch at a time, by whoever remembered
to ask - and nothing asked them about what P4 had actually COMMITTED. So an
agent that wrote `.env`, or put two thousand lines in one commit, reached P5
with nobody told.

`build_walls` asks once, from the run's own record: for each tree the run
works in, every commit the run itself made since the base the record holds,
and every path those commits changed. `stage.verify` asks it for P4, so
leaving the build step is refused while a wall is broken, and `--force`
records the override the way every other one is recorded.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path

from tools.sdlc import policy as guardrails
from tools.sdlc import state as ledger
from tools.sdlc import worktree as trees

#: How many hex digits of a commit a problem names - enough to be unique in any
#: repository a person will read the sentence about.
SHORT = 12

# The rule for PINNED and AS_TEXT: anything a repository can set that changes
# what a patch prints is pinned or overridden here.

#: The settings a repository could set that change what a diff SAYS: a relative
#: diff hides a root file from a tree recorded at a subdirectory, no prefix breaks
#: the `b/` the budget reads, a quoted path is not the path (a non-ASCII path is
#: C-quoted and the lockfile exemption fails), a shown signature puts gpg's lines
#: before a commit's token line (and among the paths), a blank context line
#: printed empty (`suppressBlankEmpty`) is not the ` ` line a reader of the patch
#: expects, `dstPrefix` changes the `b/` the `diff --git` split relies on,
#: `srcPrefix` and `mnemonicPrefix` are pinned as defence only (`budget` reads
#: only the b-side, and `mnemonicPrefix` has no effect on `log -p` on git 2.5x),
#: `ignoreSubmodules` / `.gitmodules ignore` / `submodule.<name>.ignore` hides a
#: committed pointer bump, and `diff.submodule=diff` injects inner `diff --git`
#: headers that inflate the line count. Pinned on every log call.
PINNED = ("-c", "diff.relative=false", "-c", "diff.noprefix=false",
          "-c", "core.quotePath=false", "-c", "log.showSignature=false",
          "-c", "diff.suppressBlankEmpty=false",
          "-c", "diff.srcPrefix=a/", "-c", "diff.dstPrefix=b/",
          "-c", "diff.mnemonicPrefix=false",
          "-c", "diff.submodule=short")

#: How a patch is forced to show every line: as text even for a file git thinks
#: binary (or one a `-diff` attribute marks so), and never through a textconv
#: or an external diff a repository configures, either of which could print
#: fewer lines than the commit changed.
AS_TEXT = ("--text", "--no-textconv", "--no-ext-diff")

#: Flags both log calls need. `--ignore-submodules=none` undoes
#: `diff.ignoreSubmodules`, `.gitmodules ignore=all` AND
#: `submodule.<name>.ignore=all` (the `-c` form does not undo the file-based
#: ones, only the command-line flag does).
SHARED = ("--ignore-submodules=none",)

#: A commit id: sha-1, or sha-256 in a repository that uses it.
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _unchecked(name: str, why: str) -> str:
    return (f"{name}: the walls could not be checked in its tree, so they are not "
            f"satisfied: {why}")


def _trees(record: dict) -> tuple[list[tuple[str, str, str]], list[str]]:
    """`(name, tree, base)` once per tree the run still works in, and a problem for
    every component the walls cannot look at - an entry that is not a record, one
    with no tree or no base (the harness records an empty base for a component in
    no repository), or a tree that is gone. Zero silent drops: a component nobody
    looked at is not a clean one. A tree REMOVED (`removed_at`) is the one
    deliberate skip - the run is done with it. Components sharing a tree share its
    commits, so it is asked once, under the first name."""
    seen: set[str] = set()
    out, problems = [], []
    for name, entry in (record.get("components") or {}).items():
        if not isinstance(entry, dict):
            problems.append(_unchecked(name, "not a readable record entry"))
            continue
        if entry.get("removed_at"):
            continue
        tree, base = trees.tree_of(entry), str(entry.get("base") or "")
        if not tree:
            problems.append(_unchecked(name, "the record names no tree"))
            continue
        if not base:
            problems.append(_unchecked(name, "the record holds no base to diff against"))
            continue
        if not Path(tree).is_dir():
            problems.append(_unchecked(name, f"its tree {tree} is not there"))
            continue
        key = str(Path(tree).resolve())
        if key in seen:
            continue
        seen.add(key)
        out.append((name, tree, base))
    return out, problems


def _split_commits(text: str, token: str) -> list[tuple[str, str]]:
    """`(sha, patch)` per commit in a `git log -p` whose format line is `token`,
    a space and the sha. A line starts a commit only when it is that whole line:
    a patch's own lines start with `+`, `-`, a space or a header word, and the
    token is drawn fresh for each call, so no file's content can forge one. Any
    other shape - text before the first commit, a token line not followed by a
    commit id - raises, so the walls fail closed rather than guess."""
    out: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        if line.startswith(token + " "):
            sha = line[len(token) + 1:]
            if not _SHA.fullmatch(sha):
                raise trees.WorktreeError(f"the log could not be read: {sha[:80]!r} "
                                          "is not a commit id")
            out.append((sha, []))
        elif out:
            out[-1][1].append(line)
        elif line:
            raise trees.WorktreeError("the log could not be read: text before its "
                                      "first commit")
    # The blank line git prints after each sha, and at the very end, is not part
    # of the commit's patch.
    return [(sha, "\n".join(lines).strip("\n")) for sha, lines in out]


def _own_commits(where: Path, base: str, own: str) -> list[tuple[str, str]]:
    """`(sha, patch)` for each commit THIS RUN made since `base`: first parent only,
    so upstream's commits a merge brought in are never walked, and no merge commit
    itself, whose diff is upstream's work. The run folder is left out of every
    patch, and every patch is forced to text (`AS_TEXT`). One `git log -p` pass."""
    token = "sdlc-commit-" + secrets.token_hex(16)
    text = trees.git(where, *PINNED, "log", "-p", *AS_TEXT, *SHARED,
                     "--first-parent", "--no-merges", "--no-renames", "--no-color",
                     f"--format={token} %H",
                     f"{base}..HEAD", "--", ":/", f":(top,exclude){own}", raw=True)
    return _split_commits(text, token)


def _own_paths(where: Path, base: str, own: str) -> list[str]:
    """Every path the run's own commits (as `_own_commits` walks them) changed:
    the union of their diffs, so both walls answer about the same commits."""
    names = trees.git(where, *PINNED, "log", "--first-parent", "--no-merges",
                      "--no-renames", "--name-only", "-z", *SHARED, "--format=",
                      f"{base}..HEAD", "--", ":/", f":(top,exclude){own}", raw=True)
    return sorted({p.strip("\n") for p in names.split("\0") if p.strip("\n")})


def build_walls(target: Path, run_id: str) -> list[str]:
    """Every wall P4's committed work breaks, as sentences naming the component.

    Only the run's OWN commits answer: walked by first parent from the recorded
    base, merges left out, so upstream's work a merge brought in is not charged
    to the run. The protected-path set is the union of those commits' paths and
    each one is held to the batch budget. The run folder's own files are left
    out: the harness writes them and the run is committed with them, so
    `**/approvals.jsonl` being protected says nothing about the run's own
    ledger. A run with no worktree record has no trees and nothing to check. A
    component the walls cannot look at, and a git question that fails, are
    reported, never read as "nothing changed".
    """
    record = trees.load_record(target, run_id)
    found, problems = _trees(record)
    if not found:
        return problems
    rules = guardrails.load(target)
    own = ledger.run_rel(target, run_id).rstrip("/")
    for name, tree, base in found:
        where = Path(tree)
        try:
            root = Path(trees.git(where, "rev-parse", "--show-toplevel"))
            problems += [f"{name}: {p}" for p in
                         guardrails.protected(rules, root, _own_paths(where, base, own))]
            for sha, patch in _own_commits(where, base, own):
                problems += [f"{name}: commit {sha[:SHORT]}: {p}"
                             for p in guardrails.budget(rules, patch)]
        except trees.WorktreeError as exc:
            problems.append(_unchecked(name, str(exc)))
    return problems
