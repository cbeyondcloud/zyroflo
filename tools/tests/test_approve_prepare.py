"""T714 - a gate decided elsewhere: `approve.prepare` and `approve.apply_signed`.

`record` works out what an entry holds AND signs it, with the key on this machine, in
one call. A decision made on another machine - the entry's bytes shown to an approver
there and signed with that approver's own key - needs the two halves apart:

* `prepare(target, run, gate, author=None)` - what `record` would write, less the
  decision's own fields, written nowhere and needing no key;
* `canonical_payload(entry)` - the bytes a signature covers, the one spelling;
* `apply_signed(target, run, entry)` - a signed entry appended with no signer, only
  when every field is what a fresh `prepare` says and the envelope verifies; every
  comparison is made before anything is written, and each refusal is an
  `ApplyRefused` whose `stale` says whether the state it was about has moved.

The pins compare `prepare` with a REAL `record` on the same tree, so a field later
added to `record` and not to `prepare` fails here.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.sdlc import approve as A  # noqa: E402
from tools.sdlc import events as E  # noqa: E402
from tools.sdlc import feedback as F  # noqa: E402
from tools.sdlc import state as L  # noqa: E402
from tools.tests import _runs as R  # noqa: E402

APPROVE = ROOT / "tools" / "sdlc" / "approve.py"
LEAD = "lead@example.invalid"
DEV = "dev@example.invalid"
OTHER = "other@example.invalid"
AT = "2026-11-11T09:00:00+00:00"
#: The decision's own fields: what `prepare` leaves out, spelled here rather than read
#: from the module, so this test pins the set.
DECISION = ("verdict", "approver", "at", "notes", "hash", "signature")
SIGNED = "gate_profile: regulated\nsigning: dsse\n"


# ── fixtures ─────────────────────────────────────────────────────────────────


def _key(path: Path) -> Path:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    path.write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return path


def _commit_as(repo: Path, email: str) -> None:
    (repo / "app.txt").write_text(f"work by {email}\n", encoding="utf-8")
    for args in (["add", "app.txt"],
                 ["-c", f"user.email={email}", "-c", "user.name=Someone", "commit", "-qm",
                  "work"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """A repository whose HEAD is DEV's, a run parked at P4 with a design pinned, and no
    signing key in the environment."""
    monkeypatch.delenv(A.SIGNING_KEY_ENV, raising=False)
    r = tmp_path / "repo"
    (r / ".sdlc").mkdir(parents=True)
    (r / ".sdlc" / "profile.yml").write_text(SIGNED, encoding="utf-8")
    subprocess.run(["git", "-C", str(r), "init", "-q"], check=True, capture_output=True)
    _commit_as(r, DEV)
    return r


@pytest.fixture
def key(tmp_path: Path) -> Path:
    return _key(tmp_path / "approver.pem")


def _run(repo: Path, phase: str = "P4") -> str:
    rid = L.create(repo, "requirement", "a change worth gating")["run_id"]
    (L.run_dir(repo, rid) / "design.md").write_text("the plan\n", encoding="utf-8")
    L.record_artifact(repo, rid, "design.md")
    R.park(repo, rid, phase)
    return rid


def _tree(root: Path) -> dict[str, str]:
    """Every file under `root`, git's own included, by digest: 'writes nothing'."""
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _signer(path: Path):
    return A.signer_from(path)


def _decide(prepared: dict, signer, verdict: str = "approve", approver: str = LEAD,
            notes: str = "decided elsewhere") -> dict:
    """What the other machine does: add the decision, hash, sign."""
    entry = {**prepared, "verdict": verdict, "approver": approver, "at": AT,
             "notes": notes}
    entry["hash"] = A.entry_hash(entry)
    entry["signature"] = A.sign_entry(entry, signer)
    return entry


def _resign(entry: dict, signer) -> dict:
    entry = {k: v for k, v in entry.items() if k not in ("hash", "signature")}
    entry["hash"] = A.entry_hash(entry)
    entry["signature"] = A.sign_entry(entry, signer)
    return entry


def _no_signing_here(monkeypatch) -> None:
    """`apply_signed` holds no signer: reaching for one is a failure, not a fallback."""
    def refuse(*_a, **_k):
        raise AssertionError("apply_signed must not sign")
    monkeypatch.setattr(A, "sign_entry", refuse)
    monkeypatch.setattr(A, "signer_from", refuse)
    monkeypatch.setattr(A, "dsse_blockers", refuse)


def _spawned_verify(repo: Path, rid: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", A.SIGNING_KEY_ENV)}
    return subprocess.run([sys.executable, str(APPROVE), "--target", str(repo), "--run",
                           rid, "--verify"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=300, env=env)


# ── prepare: what record would write, written nowhere ────────────────────────


@pytest.mark.parametrize("signing", ["none", "dsse"])
def test_prepare_writes_nothing_and_returns_what_record_writes(repo, key, monkeypatch,
                                                               signing):
    if signing == "none":
        (repo / ".sdlc" / "profile.yml").write_text("gate_profile: solo\n",
                                                    encoding="utf-8")
    rid = _run(repo)
    before = _tree(repo)
    prepared = A.prepare(repo, rid, "G3")
    assert _tree(repo) == before, "prepare wrote something"

    if signing == "dsse":
        monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    written = A.record(repo, rid, "G3", "approve", LEAD, notes="here")
    assert prepared == {k: v for k, v in written.items() if k not in DECISION}
    assert prepared["signing"] == signing and prepared["author"] == DEV


def test_prepare_with_an_author_is_record_with_that_author(repo, key, monkeypatch):
    rid = _run(repo)
    prepared = A.prepare(repo, rid, "G3", author=OTHER)
    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    written = A.record(repo, rid, "G3", "approve", LEAD, author=OTHER)
    assert prepared == {k: v for k, v in written.items() if k not in DECISION}
    assert (prepared["author"], prepared["author_source"]) == (OTHER, "flag")


def test_prepare_after_a_human_edit_returns_what_capture_repins(repo, key, monkeypatch):
    """A human improved the design before deciding: `record`'s capture re-pins the new
    bytes, so `prepare` must return those digests - read-only."""
    rid = _run(repo)
    design = L.run_dir(repo, rid) / "design.md"
    design.write_text("the plan, improved by a person\n", encoding="utf-8")
    edited_before = F.pending_edits(repo, rid)
    before = _tree(repo)

    prepared = A.prepare(repo, rid, "G3")
    assert _tree(repo) == before, "prepare re-pinned or captured"
    assert F.pending_edits(repo, rid) == edited_before, "the edit is still pending"
    assert prepared["artifacts"]["design.md"] == L.sha256_of(design)

    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    written = A.record(repo, rid, "G3", "approve", LEAD)
    assert prepared == {k: v for k, v in written.items() if k not in DECISION}


def test_prepare_needs_no_signing_key(repo, monkeypatch):
    """`signing: dsse` resolves, and no key is set: `record` refuses, `prepare` does
    not ask - the key is the other machine's."""
    rid = _run(repo)
    with pytest.raises(RuntimeError, match="cannot be honoured here"):
        A.record(repo, rid, "G3", "approve", LEAD)
    _no_signing_here(monkeypatch)
    assert A.prepare(repo, rid, "G3")["signing"] == "dsse"


# ── every refusal record makes before it writes ──────────────────────────────


def _not_reached(repo: Path) -> str:
    return _run(repo, "P2")


def _owed(repo: Path) -> str:
    rid = L.create(repo, "requirement", "nothing delivered")["run_id"]
    R.deliver(repo, rid, "P3")
    L.advance(repo, rid, phase="P4", status="awaiting_approval")
    return rid


def _loosened(repo: Path) -> str:
    rid = _run(repo)
    (repo / ".sdlc" / "profile.yml").write_text(
        SIGNED + "review:\n  block_on: []\n", encoding="utf-8")
    return rid


def _bad_policy(repo: Path) -> str:
    rid = _run(repo)
    (repo / ".sdlc" / "policy.yml").write_bytes(b"self_approval: forbid\ntypo_key: 3\n")
    return rid


def _bad_signing(repo: Path) -> str:
    rid = _run(repo)
    (repo / ".sdlc" / "profile.yml").write_text("gate_profile: solo\nsigning: maybe\n",
                                                encoding="utf-8")
    return rid


def _terminal(repo: Path) -> str:
    rid = _run(repo)
    L.advance(repo, rid, status="rejected")
    return rid


def _bad_chain(repo: Path) -> str:
    rid = _run(repo)
    A.approvals_path(repo, rid).write_bytes(b"{not json\n")
    return rid


def _bad_events(repo: Path) -> str:
    rid = _run(repo)
    path = L.run_dir(repo, rid) / E.EVENTS
    path.write_bytes(path.read_bytes() + b"{not json\n")
    return rid


REFUSALS = {"phase-not-reached": _not_reached, "owed-artifacts": _owed,
            "policy-loosened": _loosened, "policy-unreadable": _bad_policy,
            "unknown-signing-mode": _bad_signing, "terminal-run": _terminal,
            "chain-unreadable": _bad_chain, "events-unappendable": _bad_events}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_every_refusal_record_makes_before_writing_applies_to_prepare(repo, key,
                                                                      monkeypatch, case):
    rid = REFUSALS[case](repo)
    before = _tree(repo)
    with pytest.raises(Exception) as prepared:
        A.prepare(repo, rid, "G3")
    assert _tree(repo) == before
    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    with pytest.raises(Exception) as recorded:
        A.record(repo, rid, "G3", "approve", LEAD)
    assert (type(prepared.value), str(prepared.value)) == \
        (type(recorded.value), str(recorded.value))


# ── canonical_payload ────────────────────────────────────────────────────────


def test_canonical_payload_is_the_bytes_a_signature_covers(repo, key, monkeypatch):
    rid = _run(repo)
    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    entry = A.record(repo, rid, "G3", "approve", LEAD, notes="café")
    signed = base64.b64decode(entry["signature"]["dsse"]["payload"])
    body = {k: v for k, v in entry.items() if k not in ("hash", "signature")}
    assert A.canonical_payload(entry) == signed == json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert entry["hash"] == "sha256:" + hashlib.sha256(signed).hexdigest()
    assert A.verify_signatures(repo, rid) == []


# ── apply_signed: success ────────────────────────────────────────────────────


@pytest.mark.parametrize("verdict, status", [("approve", "running"), ("reject", "halted")])
def test_apply_signed_appends_the_decision_as_record_would(repo, key, monkeypatch,
                                                           verdict, status):
    rid = _run(repo)
    # A human edit before the decision: the line must pin the edited bytes and the
    # capture must re-pin them, or `--verify` would call the approval void.
    (L.run_dir(repo, rid) / "design.md").write_text("improved\n", encoding="utf-8")
    # It arrives as JSON from another machine, not as this process's own dict.
    entry = json.loads(json.dumps(_decide(A.prepare(repo, rid, "G3"), _signer(key),
                                          verdict=verdict)))
    sent = json.loads(json.dumps(entry))        # what was sent, before any call
    _no_signing_here(monkeypatch)

    applied = A.apply_signed(repo, rid, entry)
    assert applied == sent and entry == sent, "the decision was changed in passing"
    lines = A.approvals_path(repo, rid).read_text(encoding="utf-8").splitlines()
    assert lines == [json.dumps(sent, sort_keys=True, ensure_ascii=False)]
    decided = [e for e in E.read(repo, rid) if e.get("event") == E.GATE_DECIDED]
    assert [(e["gate"], e["decision"], e["approver"], e["ledger_hash"]) for e in decided] \
        == [("G3", verdict, LEAD, entry["hash"])]
    gate_rows = [r for r in F.read(repo, rid) if r.get("kind") == "gate"]
    assert [(r["verdict"], r["by"]) for r in gate_rows] == [(verdict, LEAD)]
    assert F.pending_edits(repo, rid) == ([], []), "capture re-pinned the edit"
    assert L.load(repo, rid)["status"] == status
    done = _spawned_verify(repo, rid)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_author_is_the_applying_machines_decision_never_the_entrys(repo, key,
                                                                       monkeypatch):
    """`record`'s rule: HEAD's author unless the CALLER names one. An entry that claims a
    flag author of its own is a claim the applying machine did not make."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3", author=OTHER), _signer(key))
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "field-mismatch", True)
    assert A.apply_signed(repo, rid, entry, author=OTHER)["author"] == OTHER
    assert _spawned_verify(repo, rid).returncode == 0


def test_a_head_author_entry_applies_with_no_author_named(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    _no_signing_here(monkeypatch)
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, entry, author=OTHER)
    assert caught.value.code == "field-mismatch"
    assert A.apply_signed(repo, rid, entry)["author"] == DEV


# ── apply_signed: refusals, each before anything is written ──────────────────


def _refused(repo: Path, rid: str, entry: dict, code: str, stale: bool) -> A.ApplyRefused:
    before = _tree(repo)
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, entry)
    assert (caught.value.code, caught.value.stale) == (code, stale), str(caught.value)
    assert str(caught.value), "a refusal says why"
    assert _tree(repo) == before, "a refused decision left a trace"
    assert not F.path_of(repo, rid).exists() or not [
        r for r in F.read(repo, rid) if r.get("kind") == "gate"], "a feedback row"
    return caught.value


def test_a_moved_prev_is_stale(repo, key, monkeypatch):
    rid = _run(repo)
    prepared = A.prepare(repo, rid, "G3")
    first = _decide(prepared, _signer(key), approver=LEAD)
    second = _decide(prepared, _signer(key), approver=OTHER)
    _no_signing_here(monkeypatch)
    A.apply_signed(repo, rid, first)
    before = A.approvals_path(repo, rid).read_bytes()
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, second)
    assert (caught.value.code, caught.value.stale) == ("prev-moved", True)
    assert A.approvals_path(repo, rid).read_bytes() == before
    assert len([r for r in F.read(repo, rid) if r.get("kind") == "gate"]) == 1


def test_an_artifact_edited_after_the_decision_is_stale(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    (L.run_dir(repo, rid) / "design.md").write_text("edited after\n", encoding="utf-8")
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "artifact-drift", True)


@pytest.mark.parametrize("tamper", ["changed", "added", "removed", "author", "run"])
def test_any_field_that_differs_from_a_fresh_prepare_is_stale(repo, key, monkeypatch,
                                                              tamper):
    rid = _run(repo)
    entry = {k: v for k, v in _decide(A.prepare(repo, rid, "G3"), _signer(key)).items()}
    if tamper == "changed":
        entry["gate_regime"] = "solo"
    elif tamper == "added":
        entry["extra_claim"] = "not prepared"
    elif tamper == "removed":
        del entry["policy_source"]
    elif tamper == "author":      # a git-head author is recomputed, never taken
        entry["author"] = OTHER
    else:
        entry["run_id"] = "r-elsewhere"
    entry = _resign(entry, _signer(key))
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "field-mismatch", True)


def test_a_hash_that_disagrees_is_refused_not_stale(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    entry["hash"] = "sha256:" + "0" * 64
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "hash-mismatch", False)


@pytest.mark.parametrize("damage", ["other-bytes", "other-key", "none"])
def test_an_envelope_that_does_not_verify_is_refused_not_stale(repo, key, tmp_path,
                                                               monkeypatch, damage):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    if damage == "other-bytes":   # re-hashed, not re-signed
        entry["notes"] = "edited after signing"
        entry["hash"] = A.entry_hash(entry)
    elif damage == "other-key":   # signed by another key, carrying this one's
        forged = A.sign_entry(entry, _signer(_key(tmp_path / "forger.pem")))
        entry["signature"] = {**entry["signature"], "dsse": forged["dsse"]}
    else:
        del entry["signature"]
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "bad-signature", False)


def test_an_unsigned_regime_is_refused_not_stale(repo, key, monkeypatch):
    (repo / ".sdlc" / "profile.yml").write_text("gate_profile: solo\n", encoding="utf-8")
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    assert entry["signing"] == "none"
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "not-dsse", False)


@pytest.mark.parametrize("fault, code", [
    ("chain", "chain-unreadable"), ("policy", "policy-unreadable"),
    ("terminal", "terminal-run"), ("events", "events-unappendable")])
def test_a_machine_fault_is_refused_and_never_stale(repo, key, monkeypatch, fault, code):
    """A broken chain or an unreadable policy is this machine's fault: calling it stale
    would have the decision thrown away and asked again for nothing."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    if fault == "chain":
        A.approvals_path(repo, rid).write_bytes(b"{not json\n")
    elif fault == "policy":
        (repo / ".sdlc" / "policy.yml").write_bytes(b"self_approval: forbid\ntypo: 3\n")
    elif fault == "terminal":
        L.advance(repo, rid, status="rejected")
    else:
        path = L.run_dir(repo, rid) / E.EVENTS
        path.write_bytes(path.read_bytes() + b"{not json\n")
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, code, False)


def test_a_self_approval_under_forbid_is_refused_as_record_refuses_it(repo, key,
                                                                      monkeypatch):
    """HEAD is DEV's, and DEV decided: `record` refuses it, and so does `apply_signed`,
    in the same words."""
    (repo / ".sdlc" / "policy.yml").write_bytes(b"self_approval: forbid\n")
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key), approver=DEV)
    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    with pytest.raises(RuntimeError) as recorded:
        A.record(repo, rid, "G3", "approve", DEV)
    monkeypatch.delenv(A.SIGNING_KEY_ENV)
    _no_signing_here(monkeypatch)
    refused = _refused(repo, rid, entry, "self-approval", False)
    assert str(refused) == str(recorded.value)


# ── review round 1 ───────────────────────────────────────────────────────────


def test_a_line_appended_during_the_capture_does_not_fork_the_chain(repo, key,
                                                                    monkeypatch):
    """The capture runs code that is not `apply_signed`'s. A second decision applied
    from inside it must not leave two entries naming one `prev`."""
    rid = _run(repo)
    prepared = A.prepare(repo, rid, "G3")
    first = _decide(prepared, _signer(key), approver=LEAD)
    second = _decide(prepared, _signer(key), approver=OTHER)
    _no_signing_here(monkeypatch)
    real, injected = F.capture, []

    def capture(*args, **kwargs):
        rows = real(*args, **kwargs)
        if not injected:
            injected.append(True)
            A.apply_signed(repo, rid, second)
        return rows
    monkeypatch.setattr(F, "capture", capture)
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, first)
    assert (caught.value.code, caught.value.stale) == ("prev-moved", True)
    assert [e["approver"] for e in A.read_chain(repo, rid)] == [OTHER]
    assert A.verify_chain(repo, rid) == []


def test_a_gate_row_the_capture_would_refuse_is_refused_before_anything_is_written(
        repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    F.path_of(repo, rid).write_text(
        json.dumps({"id": "gate:G3:" + "9" * 5000, "kind": "note"}) + "\n",
        encoding="utf-8")
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "feedback-unwritable", False)


@pytest.mark.parametrize("damage", ["not-an-object", "no-gate", "artifacts-list",
                                    "digest-number", "prev-null", "hash-null",
                                    "not-json"])
def test_a_malformed_entry_is_refused_by_name_never_a_raw_exception(repo, key,
                                                                     monkeypatch, damage):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    if damage == "not-an-object":
        entry = [entry]
    elif damage == "no-gate":
        del entry["gate"]
    elif damage == "artifacts-list":
        entry["artifacts"] = sorted(entry["artifacts"])
    elif damage == "digest-number":
        entry["artifacts"] = {rel: 1 for rel in entry["artifacts"]}
    elif damage == "prev-null":
        entry["prev"] = None
    elif damage == "hash-null":
        entry["hash"] = None
    else:
        entry["notes"] = {"a", "set"}
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "malformed-entry", False)


@pytest.mark.parametrize("field, value", [("forced", 0), ("schema_version", 1.0),
                                          ("schema_version", True)])
def test_a_value_python_calls_equal_and_the_line_does_not_is_a_mismatch(
        repo, key, monkeypatch, field, value):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    entry[field] = value
    entry = _resign(entry, _signer(key))
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "field-mismatch", True)


def test_a_signature_block_holds_exactly_what_sign_entry_writes(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    entry["signature"]["comment"] = "smuggled beside a valid envelope"
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "bad-signature", False)


@pytest.mark.parametrize("at", ["yesterday", "2026-11-11T09:00:00",
                                "2026-11-11T09:00:00.500000+00:00",
                                "2026-11-11T10:00:00+01:00", "2026-11-11T09:00:00Z", 12])
def test_at_is_an_instant_in_the_ledgers_own_form(repo, key, monkeypatch, at):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    entry["at"] = at
    entry = _resign(entry, _signer(key))
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "bad-at", False)


def test_notes_are_bounded(repo, key, monkeypatch):
    rid = _run(repo)
    prepared = A.prepare(repo, rid, "G3")
    too_long = _decide(prepared, _signer(key), notes="x" * (A.APPLIED_NOTES_MAX + 1))
    at_most = _decide(prepared, _signer(key), notes="x" * A.APPLIED_NOTES_MAX)
    _no_signing_here(monkeypatch)
    _refused(repo, rid, too_long, "bad-notes", False)
    assert A.apply_signed(repo, rid, at_most)["notes"] == "x" * A.APPLIED_NOTES_MAX


@pytest.mark.parametrize("cause", ["unknown-verdict", "no-approver",
                                   "approver-not-as-judged", "phase-unreadable",
                                   "author-unreadable", "bad-author"])
def test_each_refusal_names_its_own_cause(repo, key, monkeypatch, cause):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    author = None
    if cause == "unknown-verdict":
        entry = _resign({**entry, "verdict": "maybe"}, _signer(key))
    elif cause == "no-approver":
        entry = _resign({**entry, "approver": "   "}, _signer(key))
    elif cause == "approver-not-as-judged":
        entry = _resign({**entry, "approver": f" {LEAD} "}, _signer(key))
    elif cause == "phase-unreadable":
        st = L.load(repo, rid)
        st["phase"] = "P99"
        L.save(repo, st)
    elif cause == "author-unreadable":
        def broken(_target):
            raise OSError("git could not be asked")
        monkeypatch.setattr(A.guardrails, "head_author", broken)
    else:
        author = 123
    _no_signing_here(monkeypatch)
    before = _tree(repo)
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, entry, author=author)
    assert (caught.value.code, caught.value.stale) == (cause, False), str(caught.value)
    assert _tree(repo) == before


def _codes_in_source() -> set[str]:
    """Every literal code `approve.py` raises an `ApplyRefused` with or steps to."""
    tree = ast.parse(Path(A.__file__).read_text(encoding="utf-8"))
    codes = set()
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and call.args
                and isinstance(call.args[0], ast.Constant)):
            continue
        func = call.func
        if (isinstance(func, ast.Name) and func.id in ("ApplyRefused", "at")) or (
                isinstance(func, ast.Attribute) and func.attr == "append"
                and isinstance(func.value, ast.Name) and func.value.id == "steps"):
            codes.add(call.args[0].value)
    return codes


def test_every_raise_names_a_listed_code_and_every_listed_code_is_raised():
    assert _codes_in_source() == set(A.REFUSAL_CODES)
    assert len(A.REFUSAL_CODES) == len(set(A.REFUSAL_CODES))


def test_stale_is_derived_from_the_code_and_an_unknown_code_is_refused():
    stale = {"prev-moved", "artifact-drift", "field-mismatch"}
    assert set(A.STALE_CODES) == stale
    for code in A.REFUSAL_CODES:
        assert A.ApplyRefused(code, "why").stale is (code in stale)
    with pytest.raises(ValueError):
        A.ApplyRefused("no-such-code", "why")


def test_a_recorded_key_the_ledger_would_refuse_is_prepared_as_record_keeps_it(
        repo, key, monkeypatch):
    """A key this harness once wrote and would refuse today is kept as recorded and
    never re-pinned (`state.key_refusal`): `prepare` must agree with `record`."""
    rid = _run(repo)
    outside = L.run_dir(repo, rid).parent / "escape.md"
    outside.write_text("recorded once\n", encoding="utf-8")
    st = L.load(repo, rid)
    st["artifacts"]["../escape.md"] = L.sha256_of(outside)
    L.save(repo, st)
    outside.write_text("edited since\n", encoding="utf-8")
    prepared = A.prepare(repo, rid, "G3")
    monkeypatch.setenv(A.SIGNING_KEY_ENV, str(key))
    written = A.record(repo, rid, "G3", "approve", LEAD)
    assert prepared == {k: v for k, v in written.items() if k not in DECISION}
    assert prepared["artifacts"]["../escape.md"] == st["artifacts"]["../escape.md"]


def test_no_verifier_is_refused_not_stale(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    _no_signing_here(monkeypatch)
    monkeypatch.setitem(sys.modules, "securesystemslib.dsse", None)
    _refused(repo, rid, entry, "no-verifier", False)


# ── review round 2 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["dsse", "public_key", "pad"])
def test_a_signature_extra_nested_beyond_the_envelope_is_refused(repo, key, monkeypatch,
                                                                 where):
    """`canonical_payload` excludes `signature`, so bytes nested INSIDE the block are
    covered by neither the hash nor the DSSE payload. A smuggled extra - a key inside
    `dsse` or `public_key`, or a megabytes-long pad - verifies under the old top-level
    key check and used to be appended as delivered. It must be refused `bad-signature`
    with nothing written: the block is rebuilt from its own parsed envelope and key."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    if where == "dsse":
        entry["signature"]["dsse"]["x"] = "unhashed"
    elif where == "public_key":
        entry["signature"]["public_key"]["unlocks"] = "nothing"
    else:
        entry["signature"]["public_key"]["pad"] = "A" * (5 * 1024 * 1024)
    _no_signing_here(monkeypatch)
    _refused(repo, rid, entry, "bad-signature", False)


def test_a_clean_delivery_appends_the_rebuilt_block_byte_for_byte(repo, key, monkeypatch):
    """The rebuild is identity for a clean block: a clean delivery still appends a line
    byte-identical to what was sent, so the rebuild refuses smuggling without touching
    an honest signature."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    sent = json.loads(json.dumps(entry))
    _no_signing_here(monkeypatch)
    applied = A.apply_signed(repo, rid, entry)
    assert applied == sent, "the rebuild changed a clean block"
    line = A.approvals_path(repo, rid).read_text(encoding="utf-8").strip()
    assert line == json.dumps(sent, sort_keys=True, ensure_ascii=False)


def test_applying_the_identical_entry_again_is_idempotent(repo, key, monkeypatch):
    """Delivery is at-least-once, so the same signed line may arrive twice. The second
    time is a no-op: no second ledger line, feedback row, event or status move."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    _no_signing_here(monkeypatch)
    first = A.apply_signed(repo, rid, entry)
    ledger_after = A.approvals_path(repo, rid).read_bytes()
    events_after = [e for e in E.read(repo, rid) if e.get("event") == E.GATE_DECIDED]
    rows_after = [r for r in F.read(repo, rid) if r.get("kind") == "gate"]
    status_after = L.load(repo, rid)["status"]

    again = A.apply_signed(repo, rid, json.loads(json.dumps(entry)))
    assert again == first
    assert A.approvals_path(repo, rid).read_bytes() == ledger_after, "a second line"
    assert [e for e in E.read(repo, rid)
            if e.get("event") == E.GATE_DECIDED] == events_after, "a second event"
    assert [r for r in F.read(repo, rid)
            if r.get("kind") == "gate"] == rows_after, "a second feedback row"
    assert L.load(repo, rid)["status"] == status_after


def test_a_different_entry_sharing_a_hash_is_not_idempotent(repo, key, tmp_path,
                                                            monkeypatch):
    """The hash does not cover the signature, so re-signing the same fields with another
    key gives an entry of the SAME hash and DIFFERENT bytes. It is not the applied line,
    so it is refused (its `prev` is now behind the tip), never silently taken as a
    repeat."""
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key))
    other = {k: v for k, v in entry.items() if k != "signature"}
    other["signature"] = A.sign_entry(other, _signer(_key(tmp_path / "second.pem")))
    assert other["hash"] == entry["hash"] and other["signature"] != entry["signature"]
    _no_signing_here(monkeypatch)
    A.apply_signed(repo, rid, entry)
    before = A.approvals_path(repo, rid).read_bytes()
    with pytest.raises(A.ApplyRefused) as caught:
        A.apply_signed(repo, rid, other)
    assert (caught.value.code, caught.value.stale) == ("prev-moved", True)
    assert A.approvals_path(repo, rid).read_bytes() == before
    assert len([r for r in F.read(repo, rid) if r.get("kind") == "gate"]) == 1


def test_an_at_far_in_the_future_is_refused_and_near_now_applies(repo, key, monkeypatch):
    """`_instant` checks the form; a far-future `at` is well-formed but cannot be when a
    decision was signed. Beyond `AT_FUTURE_SKEW` is `bad-at` (not stale); within it, a
    delivery whose clock is a touch ahead still applies."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    rid = _run(repo)
    prepared = A.prepare(repo, rid, "G3")
    now = _dt.now(_tz.utc)
    far = (now + _td(hours=1)).isoformat(timespec="seconds")
    near = (now + _td(minutes=1)).isoformat(timespec="seconds")
    future = _resign({**_decide(prepared, _signer(key)), "at": far}, _signer(key))
    within = _resign({**_decide(prepared, _signer(key)), "at": near}, _signer(key))
    _no_signing_here(monkeypatch)
    _refused(repo, rid, future, "bad-at", False)
    assert A.apply_signed(repo, rid, within)["at"] == near
