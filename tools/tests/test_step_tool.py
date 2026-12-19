"""T733: `step_finished` names the AI tool that made the change, when it is known.

The tool is DECLARED, never inferred: a runner's `tool:` in `runners:`, and for a
step the driving tool runs, `SDLC_TOOL` in the environment. It is an id (no
prose), written only when known, and a malformed one is refused by name before
anything is written. An event without it is what it always was, so a trail
written before T733 verifies unchanged.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.sdlc import drive as D  # noqa: E402
from tools.sdlc import events as E  # noqa: E402
from tools.sdlc import intake as entry  # noqa: E402
from tools.sdlc import policy as P  # noqa: E402
from tools.sdlc import stage as S  # noqa: E402
from tools.tests import _runs as R  # noqa: E402

RUNNER_CMD = '"' + sys.executable + '" -c pass'
SCHEMA = ROOT / "sdlc_templates" / "schemas" / "events.schema.json"


def _repo(tmp_path: Path, tool_line: str = "") -> Path:
    r = tmp_path / "repo"
    (r / ".sdlc").mkdir(parents=True)
    (r / ".sdlc" / "profile.yml").write_text(
        "stack: python\ngate_profile: solo\n"
        "phases: [intake, requirements, design, implementation, test, review, "
        "triage, closeout]\n"
        "runners:\n  - name: writer\n"
        f"    command: '{RUNNER_CMD}'\n    capabilities: chat\n{tool_line}"
        "phase_runners:\n  intake: writer\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "i"]):
        subprocess.run(["git", "-C", str(r), *args], check=True, capture_output=True)
    return r


def _run(repo: Path) -> str:
    return entry.open_run(repo, "title: a change\n\nkind: requirement\n\n"
                                "## What\n\nA small change.\n")["run_id"]


def _ok(command, prompt, cwd, timeout=3600):
    return 0, "doc\n"


def _finished(repo: Path, rid: str) -> list[dict]:
    return [e for e in E.read(repo, rid) if e["event"] == E.STEP_FINISHED]


@pytest.fixture(autouse=True)
def _no_tool_env(monkeypatch):
    monkeypatch.delenv(E.TOOL_ENV, raising=False)


def test_a_runners_declared_tool_is_recorded(tmp_path):
    repo = _repo(tmp_path, "    tool: claude-code\n")
    rid = _run(repo)
    got = D.step(repo, rid, {}, run=_ok)
    assert got["advanced_to"] == "P1", got
    (finished,) = _finished(repo, rid)
    assert (finished["runner"], finished["tool"]) == ("writer", "claude-code")
    assert E.verify(repo, rid) == []
    jsonschema.validate(finished, json.loads(SCHEMA.read_text(encoding="utf-8")))


def test_no_declared_tool_writes_no_field(tmp_path):
    """Absent, not null: an event without a tool is byte-for-byte as before T733."""
    repo = _repo(tmp_path)
    rid = _run(repo)
    D.step(repo, rid, {}, run=_ok)
    (finished,) = _finished(repo, rid)
    assert "tool" not in finished


def test_a_malformed_runner_tool_is_refused_at_step_entry(tmp_path):
    repo = _repo(tmp_path, "    tool: Claude Code\n")
    rid = _run(repo)
    with pytest.raises(P.RunnerError, match="tool"):
        P.runner_for(repo, "intake")
    got = D.step(repo, rid, {}, run=_ok)
    assert got.get("stop") and "tool" in got["why"], got
    assert _finished(repo, rid) == [], "refused before anything ran"


def test_the_driving_tool_names_itself_through_the_environment(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    rid = _run(repo)
    R.deliver(repo, rid, "P0")
    monkeypatch.setenv(E.TOOL_ENV, "codex")
    S.advance(repo, rid, "P1")
    (finished,) = [e for e in _finished(repo, rid) if e["step"] == "P0"]
    assert (finished["actor"], finished["tool"]) == ("driving-tool", "codex")
    assert E.verify(repo, rid) == []


def test_a_malformed_environment_tool_refuses_the_advance_before_it_moves(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    rid = _run(repo)
    R.deliver(repo, rid, "P0")
    before = E.events_path(repo, rid).read_bytes()
    monkeypatch.setenv(E.TOOL_ENV, "rm -rf /")
    with pytest.raises(RuntimeError, match=E.TOOL_ENV):
        S.advance(repo, rid, "P1")
    assert E.events_path(repo, rid).read_bytes() == before, "nothing written"


def test_a_malformed_environment_tool_refuses_the_drivers_step_before_it_spawns(tmp_path):
    """Review I1: `advance`'s EventError escaped the driver AFTER the runner ran,
    so the step's `step_finished` was never written. The value is read before the
    runner is spawned now, and refused as the driver refuses anything: exit 1, by
    name, with every runner step it opened closed (here: none opened)."""
    repo = _repo(tmp_path)
    rid = _run(repo)
    spawned = repo / "spawned.txt"
    profile = repo / ".sdlc" / "profile.yml"
    marker = f'"{sys.executable}" -c "open(r\'{spawned}\', \'a\').write(\'x\')"'
    profile.write_text(profile.read_text(encoding="utf-8").replace(
        f"command: '{RUNNER_CMD}'", f"command: '{marker}'"), encoding="utf-8")
    env = {**os.environ, E.TOOL_ENV: "Claude Code"}
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "drive.py"), "--target", str(repo),
         "--run", rid, "--limit", "1", "--spend", "writer"],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=300)
    assert done.returncode == 1, done.stdout + done.stderr
    assert E.TOOL_ENV in done.stdout + done.stderr
    assert "did not finish" not in done.stdout + done.stderr
    assert not spawned.exists(), "refused before the runner was spawned"
    events = E.read(repo, rid)
    runner_started = [e for e in events if e["event"] == E.STEP_STARTED
                      and e.get("actor") == "runner"]
    assert len(runner_started) == len(_finished(repo, rid)) == 0
    assert E.verify(repo, rid) == []

    env[E.TOOL_ENV] = "claude-code"         # the control: the same walk, a good id
    ok = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "drive.py"), "--target", str(repo),
         "--run", rid, "--limit", "1", "--spend", "writer"],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=300)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert spawned.exists()


def test_advance_refuses_a_malformed_environment_tool_as_a_stage_error(
        tmp_path, monkeypatch):
    """Review I1: the one vocabulary the driver catches."""
    repo = _repo(tmp_path)
    rid = _run(repo)
    R.deliver(repo, rid, "P0")
    monkeypatch.setenv(E.TOOL_ENV, "Claude Code")
    with pytest.raises(S.StageError, match=E.TOOL_ENV):
        S.advance(repo, rid, "P1")


def test_validate_refuses_a_malformed_runner_tool(tmp_path):
    """Review M3: the pre-flight refuses what `runner_for` refuses."""
    repo = _repo(tmp_path, "    tool: Claude Code\n")
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "policy.py"), "--target", str(repo),
         "--validate"], capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "tool" in done.stdout + done.stderr


@pytest.mark.parametrize("value", ["9-", "x.", "a_", "claude-code-"])
def test_a_tool_id_ends_with_a_letter_or_digit(value):
    """Review M5: the pattern says what its message says."""
    assert E.tool_problem(value) is not None
    assert E.tool_problem("claude-code") is None and E.tool_problem("x") is None


def test_report_usage_carries_the_tool(tmp_path):
    repo = _repo(tmp_path)
    rid = _run(repo)
    env = {**os.environ, E.TOOL_ENV: "cursor"}
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "stage.py"), "--target", str(repo),
         "--report-usage", "input=10,output=5", "--run", rid, "--phase", "P0"],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    (finished,) = _finished(repo, rid)
    assert (finished["outcome"], finished["tool"]) == ("self-reported", "cursor")

    env[E.TOOL_ENV] = "no spaces allowed"
    refused = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "stage.py"), "--target", str(repo),
         "--report-usage", "input=1", "--run", rid, "--phase", "P0"],
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=300)
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert E.TOOL_ENV in refused.stdout
    assert len(_finished(repo, rid)) == 1, "the refused report wrote nothing"


@pytest.mark.parametrize("value", ["", "Codex", "a b", "x" * 65, "-lead", "a\nb", "a/b"])
def test_append_refuses_a_tool_that_is_not_an_id(tmp_path, value):
    repo = _repo(tmp_path)
    rid = _run(repo)
    before = E.events_path(repo, rid).read_bytes()
    with pytest.raises(E.EventError, match="tool"):
        E.append(repo, rid, E.STEP_FINISHED, "P0", tool=value)
    assert E.events_path(repo, rid).read_bytes() == before


def test_append_drops_a_none_tool(tmp_path):
    repo = _repo(tmp_path)
    rid = _run(repo)
    entry_ = E.append(repo, rid, E.STEP_FINISHED, "P0", tool=None)
    assert "tool" not in entry_


def test_a_trail_written_before_t733_still_verifies(tmp_path):
    """A pre-T733 `step_finished` (no `tool`) and a new one in the same chain. Review
    M4: the old line is written by hand as the code before T733 wrote it (the
    chain's own hash over its sorted JSON), not by the T733 `append`."""
    repo = _repo(tmp_path)
    rid = _run(repo)
    chain = E.read(repo, rid)
    old_line = {"schema_version": E.SCHEMA_VERSION, "run_id": rid, "seq": len(chain) + 1,
                "at": chain[-1]["at"], "event": E.STEP_FINISHED, "step": "P0",
                "step_name": "intake", "actor": "runner", "runner": "writer",
                "prev": chain[-1]["hash"]}
    old_line["hash"] = E._hash(old_line)
    with E.events_path(repo, rid).open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(old_line, ensure_ascii=False, sort_keys=True) + "\n")
    E.append(repo, rid, E.STEP_FINISHED, "P0", actor="runner", runner="writer",
             tool="gemini")
    assert E.verify(repo, rid) == []
    old, new = _finished(repo, rid)
    assert "tool" not in old and new["tool"] == "gemini"


def test_the_csv_header_is_unchanged_and_ndjson_carries_the_tool(tmp_path):
    """A warehouse `COPY`s the CSV by position (docs/warehouse-loading.md), so the
    header keeps its columns; the NDJSON export and the store's payload carry it."""
    from tools.sdlc import metrics as M

    assert "tool" not in M.export_columns(E.STEP_FINISHED)
    assert M.export_columns(E.STEP_FINISHED)[-1] == "forced"
    # Review M4: and the NDJSON export does carry it.
    repo = _repo(tmp_path, "    tool: claude-code\n")
    rid = _run(repo)
    D.step(repo, rid, {}, run=_ok)
    out = tmp_path / "export"
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "metrics.py"), "--target", str(repo),
         "--export", "ndjson", "--out", str(out)],
        capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    files = [f for f in out.rglob("*.ndjson") if E.STEP_FINISHED in f.parts]
    rows = [json.loads(line) for f in files
            for line in f.read_text(encoding="utf-8").splitlines()]
    assert [r.get("tool") for r in rows] == ["claude-code"], files
