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
    entry = _decide(A.prepare(repo, rid, "G3"), _signer(key), verdict=verdict)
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


def test_apply_signed_recomputes_a_flag_author_from_the_entry(repo, key, monkeypatch):
    rid = _run(repo)
    entry = _decide(A.prepare(repo, rid, "G3", author=OTHER), _signer(key))
    _no_signing_here(monkeypatch)
    assert A.apply_signed(repo, rid, entry)["author"] == OTHER
    assert _spawned_verify(repo, rid).returncode == 0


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
