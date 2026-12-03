"""Item 35 — the guardrail policy layer: rules as data, walls in the CLIs.

Three things are under test, and they are not equally important.

**The tighten-only floor** is the item. `test_a_profile_cannot_switch_the_review_gate_off`
is its centre: `review.block_on: []` in a profile is how a control disappears without
anyone deciding to remove it, and the floor makes that cost a change to `policy.yml`.

**The reader** has to be right on a machine with no packages, so the refusals matter more
than the accepts — a policy misread is worse than one missing, because it looks enforced.
Every accepted fixture is also parsed by PyYAML and the two are required to agree
(`test_pyyaml_agrees_with_the_standard_library_reader`); every rejected one is rejected by
BOTH this validator and a pydantic model defined here, which is what the task line's
"pydantic-validated" buys without making an adopter install pydantic to be governed.

**The predicates** are the individual walls. Each has a passing case as well as a failing
one, because a wall that refuses everything is as useless as one that refuses nothing.
"""
from __future__ import annotations

import ast
import builtins
import importlib.util
import json
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Annotated, Literal

import pytest
import yaml
from pydantic import (BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr,
                      ValidationError, field_validator)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.sdlc import approve as A  # noqa: E402
from tools.sdlc import intake as I  # noqa: E402
from tools.sdlc import policy as P  # noqa: E402
from tools.sdlc import schema as SCHEMA  # noqa: E402
from tools.sdlc import stage as STAGE  # noqa: E402
from tools.sdlc import state as S  # noqa: E402
from tools.sdlc import suite as SUITE  # noqa: E402
from tools.tests import _runs as R  # noqa: E402
from tools.tests import _project  # noqa: E402

TEMPLATE = (ROOT / "sdlc_templates" / "policy.yml").read_text(encoding="utf-8")
INSTALLER = ROOT / "sdlc-init.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("sdlc_init_policy", INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sdlc_init_policy"] = mod
    spec.loader.exec_module(mod)
    return mod


si = load_installer()

Severity = Literal["info", "low", "medium", "high", "critical"]


#: A name somebody could actually push to. `StrictStr` alone accepts "", and a
#: blank remote is not a permissive setting - it is one nothing satisfies.
Named = Annotated[StrictStr, Field(min_length=1)]


class PolicyModel(BaseModel):
    """The task line's `pydantic-validated`, kept HERE rather than in `tools/`.

    The validator that ships has to run where the harness runs, and that is a machine
    with no packages; a model that only validates on a maintainer's laptop validates
    nothing. So the model lives in the suite and its job is to hold `policy.validate()`
    honest — two independent statements of the same schema, required to agree.
    """
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    gate_profile_floor: Literal["solo", "team", "regulated"] = "solo"
    block_on_floor: list[Severity] = Field(default=["critical", "high"], min_length=1)
    signing_floor: Literal["none", "dsse"] = "none"
    coverage_enforcement_floor: Literal["advisory", "hard"] = "advisory"
    self_approval: Literal["allow", "forbid"] = "allow"
    worktrees_root: StrictStr = ".sdlc-worktrees"
    protected_paths: list[StrictStr] = []
    # Item 37 widened this: text for one remote, a list for an estate whose
    # components publish to different places. A non-empty list of non-empty
    # names, because an empty set is a rule nothing can satisfy.
    push_remote: Named | Annotated[list[Named], Field(min_length=1)] = "origin"
    push_branch_prefix: StrictStr = Field(default="sdlc/", min_length=1)
    deny_git: list[StrictStr] = []
    #: Each rule must at least name a program; a rule that is only whitespace
    #: is a wall that matches nothing while looking like one. `min_length` alone
    #: does NOT say this - it accepts "  " - and the two validators disagreeing
    #: about that fixture is what this pair exists to surface.
    deny_commands: list[Annotated[StrictStr, Field(pattern=r"\S")]] = []
    max_files_per_batch: StrictInt = Field(default=40, ge=0)
    max_lines_per_batch: StrictInt = Field(default=1500, ge=0)
    budget_exempt: list[StrictStr] = []
    # Item 105: the org's runner floor. Empty = any declared runner; named =
    # a profile routes only within the list. Names must be non-blank for the
    # deny_commands reason: a floor entry of whitespace is a pin on nothing.
    allowed_runners: list[Named] = []
    require_conformance: StrictBool = False
    # T441c: the phase and gate floors, non-blank names for the allowed_runners
    # reason — a floor entry of whitespace is a pin on nothing.
    required_phases: list[Named] = []
    required_gates: list[Named] = []
    # T454: an export destination a committed file names - blank, or
    # REPO-RELATIVE: not POSIX-absolute, not a Windows drive or UNC path, and
    # never climbing out with `..`. A validator, not a `pattern`: pydantic's
    # regex engine has no lookahead to say "does not start with".
    metrics_out: StrictStr = ""
    # T452: how an export names people.
    identity: Literal["email", "hash"] = "email"
    # T716: finding ids an organisation silences in review below block_on.
    # Exact ids: non-blank, no glob character, never the loop's `(unnamed)`.
    org_review_suppress: list[StrictStr] = []

    @field_validator("org_review_suppress")
    @classmethod
    def _exact_named_ids(cls, v: list[str]) -> list[str]:
        for entry in v:
            if (not entry.strip() or any(c in entry for c in "*?[")
                    or entry.strip().casefold() == "(unnamed)"
                    or any(unicodedata.category(c).startswith("C") for c in entry)):
                raise ValueError("org_review_suppress names exact finding ids")
        return v

    @field_validator("worktrees_root")
    @classmethod
    def _a_directory_of_its_own(cls, v: str) -> str:
        # T497 and review B5-7: ONE canonical directory path inside the
        # repository - every `/` segment a real name (never empty, `.` or `..`,
        # which also refuses blank, absolute and a trailing slash), and no
        # backslash, no padding and no drive.
        if (v != v.strip() or "\\" in v or (len(v) > 1 and v[1] == ":")
                or any(part in ("", ".", "..") for part in v.split("/"))):
            raise ValueError("worktrees_root must be one directory path inside "
                             "the repository, spelled with /")
        return v

    @field_validator("metrics_out")
    @classmethod
    def _repo_relative(cls, v: str) -> str:
        text = v.strip()
        parts = text.replace("\\", "/").split("/")
        if text and (text[0] in "/\\" or (len(text) > 1 and text[1] == ":")
                     or ".." in parts):
            raise ValueError("metrics_out must be repo-relative")
        return v


#: Documents both validators must ACCEPT.
ACCEPTED = [
    {},
    {"metrics_out": "reports/sdlc"},
    {"schema_version": 1},
    {"gate_profile_floor": "regulated", "signing_floor": "dsse"},
    {"block_on_floor": ["critical"]},
    {"block_on_floor": ["critical", "high", "medium", "low", "info"]},
    {"self_approval": "forbid"},
    {"coverage_enforcement_floor": "hard"},
    {"max_files_per_batch": 0, "max_lines_per_batch": 0},
    {"protected_paths": [], "deny_git": [], "deny_commands": [],
     "budget_exempt": []},
    {"deny_commands": ["rm -r|-R", "mkfs"]},
    {"push_remote": "upstream", "push_branch_prefix": "run/"},
    # An estate: components publish to a fork here and a mirror there, and
    # each may only CHOOSE from this set (item 37).
    {"push_remote": ["origin", "fork", "internal-mirror"]},
    # T497: any directory of its own inside the repository - including one
    # whose NAME starts with two dots, which is not a climb.
    {"worktrees_root": "trees/nested"},
    {"worktrees_root": "..tricky"},
    # T716: exact finding ids, a duplicate read once and not refused.
    {"org_review_suppress": []},
    {"org_review_suppress": ["py/lint", "SEC-1", "py/lint"]},
]

#: Documents both validators must REJECT, each for the reason in its name.
REJECTED = {
    "unknown key": {"gate_profile_flor": "solo"},
    "absolute metrics_out": {"metrics_out": "/srv/exports"},
    "unknown identity mode": {"identity": "anonymous"},
    "escaping metrics_out": {"metrics_out": "../exports"},
    "drive-letter metrics_out": {"metrics_out": "D" + ":/exports"},
    "wrong schema version": {"schema_version": 2},
    "unknown gate profile": {"gate_profile_floor": "casual"},
    "unknown signing mode": {"signing_floor": "pgp"},
    "unknown coverage enforcement": {"coverage_enforcement_floor": "strict"},
    "unknown self approval": {"self_approval": "maybe"},
    "empty block_on floor": {"block_on_floor": []},
    "unknown severity": {"block_on_floor": ["critical", "catastrophic"]},
    "negative budget": {"max_files_per_batch": -3},
    "boolean budget": {"max_files_per_batch": True},
    "list where text belongs": {"worktrees_root": [".sdlc-worktrees"]},
    "an empty set of remotes": {"push_remote": []},
    "a blank remote": {"push_remote": ""},
    "a remote that is not text": {"push_remote": ["origin", 7]},
    "a blank remote in the set": {"push_remote": ["origin", ""]},
    "text where list belongs": {"deny_git": "--force"},
    "commands where list belongs": {"deny_commands": "rm -r"},
    "a rule that names no program": {"deny_commands": ["rm -r", "  "]},
    "empty push prefix": {"push_branch_prefix": ""},
    # T497: each of these put the trees - and `claim_root`'s ignore-everything
    # rule - in the repository's own root or somewhere it does not own.
    "an empty worktrees_root": {"worktrees_root": ""},
    "the repository root as worktrees_root": {"worktrees_root": "."},
    "a worktrees_root that comes back to the root": {"worktrees_root": "trees/.."},
    "an escaping worktrees_root": {"worktrees_root": "../trees"},
    "an absolute worktrees_root": {"worktrees_root": "/srv/trees"},
    "a drive-letter worktrees_root": {"worktrees_root": "D" + ":/trees"},
    # Review B5-7: spellings that pass the rules above and still break the
    # comparisons made with the root - the wall's and `is_own_tree`'s.
    "a worktrees_root spelled with ./": {"worktrees_root": "./trees"},
    "a worktrees_root with a trailing slash": {"worktrees_root": "trees/"},
    # T716: matching is exact, so a pattern only looks like a wildcard; and
    # `(unnamed)` is the loop's placeholder for every finding with no id.
    "org suppressions that are not a list": {"org_review_suppress": "py/lint"},
    "a blank org suppression": {"org_review_suppress": ["py/lint", "  "]},
    "an org suppression that is not text": {"org_review_suppress": [7]},
    "an org suppression of (unnamed)": {"org_review_suppress": ["(unnamed)"]},
    "a globbed org suppression": {"org_review_suppress": ["py/*"]},
    "a ?-globbed org suppression": {"org_review_suppress": ["a?b"]},
    "a [-globbed org suppression": {"org_review_suppress": ["rule[1]"]},
    # Review Low 4: any case of `(unnamed)`, and characters Unicode calls
    # "Other" - a zero-width space, a bidi override, a control, the BOM, a tag
    # character, private use. (Unassigned code points are refused by both
    # validators and not by the schema: a documented residual.)
    "an upper-case (unnamed)": {"org_review_suppress": ["(UNNAMED)"]},
    "a zero-width space in an org id": {"org_review_suppress": ["py/lint\u200b"]},
    "a bidi override in an org id": {"org_review_suppress": ["a\u202eb"]},
    "a control in an org id": {"org_review_suppress": ["a\x07b"]},
    "a BOM in an org id": {"org_review_suppress": ["\ufeffpy/lint"]},
    "a tag character in an org id": {"org_review_suppress": ["a\U000e0041"]},
    "private use in an org id": {"org_review_suppress": ["a\ue000b"]},
}


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".sdlc").mkdir(parents=True)
    (root / ".sdlc" / "policy.yml").write_text(TEMPLATE, encoding="utf-8")
    return root


def profile(root: Path, body: str) -> None:
    (root / ".sdlc").mkdir(parents=True, exist_ok=True)
    (root / ".sdlc" / "profile.yml").write_text(body, encoding="utf-8")


# ── the reader: what it accepts ──────────────────────────────────────────────


def test_the_shipped_template_is_a_valid_policy():
    assert P.validate(P.parse(TEMPLATE)) == []


def test_the_built_in_defaults_are_themselves_a_valid_policy():
    """The floor a repository gets for free has to pass the check a written one
    does, or the default is a shape no author could legally have typed."""
    assert P.validate(dict(P.DEFAULTS)) == []


@pytest.mark.parametrize("doc, what", [(dict(P.DEFAULTS), "the built-in floor"),
                                       (P.parse(TEMPLATE), "the shipped template")])
def test_the_second_validator_knows_every_field_the_first_one_ships(doc, what):
    """The pydantic model is only an independent statement of the schema while
    it knows all of it, and nothing was checking that.

    Found adding `deny_commands`: the model has `extra="forbid"` and a
    hand-written field list, so a new key reached `policy.validate` and the
    template with the model none the wiser — a second opinion that had quietly
    stopped covering the document. The fixtures below cannot notice, because
    they are also hand-written. This can: it feeds the model the two real
    documents, so the next field added fails here until the model learns it.
    """
    PolicyModel(**doc)


@pytest.mark.parametrize("text, expected", [
    ("a: 1\n", {"a": 1}),
    ("a: 1.5\n", {"a": 1.5}),
    ("a: true\nb: false\n", {"a": True, "b": False}),
    ("a:\n", {"a": {}}),
    ("a: null\nb: ~\n", {"a": None, "b": None}),
    ('a: "x y"\n', {"a": "x y"}),
    ("a: 'x y'\n", {"a": "x y"}),
    ("a: bare words\n", {"a": "bare words"}),
    ("a: [x, y]\n", {"a": ["x", "y"]}),
    ("a: []\n", {"a": []}),
    ("a:\n  - x\n  - y\n", {"a": ["x", "y"]}),
    ("a:\n  b: 1\n  c: two\n", {"a": {"b": 1, "c": "two"}}),
    ("# lead\na: 1  # trailing\n", {"a": 1}),
    ('a: "has # inside"\n', {"a": "has # inside"}),
    ("\n\na: 1\n\n", {"a": 1}),
])
def test_the_subset_it_reads(text, expected):
    assert P.parse(text) == expected


@pytest.mark.parametrize("text", [t for t, _ in [
    ("a: 1\n", None), ("a: [x, y]\n", None), ("a:\n  - x\n", None),
    ("a:\n  b: 1\n", None), ('a: "x y"\n', None), ("a: true\n", None),
    ("a: null\n", None), ("# c\na: 1 # c\n", None),
]] + [TEMPLATE])
def test_pyyaml_agrees_with_the_standard_library_reader(text):
    """The weld. The stdlib reader is the one that runs everywhere, so where a
    real parser IS available the two must mean the same thing — otherwise the
    policy says one thing on a maintainer's machine and another in the field."""
    assert P.parse(text) == yaml.safe_load(text)
    assert P.crosscheck(text, P.parse(text)) == ""


# ── the reader: what it refuses rather than guesses at ───────────────────────


@pytest.mark.parametrize("label, text", [
    ("two levels of nesting", "a:\n  b:\n    c: 1\n"),
    ("a sub-key opening a block", "a:\n  b:\n"),
    ("ragged indentation", "a:\n  - x\n    - y\n"),
    ("tabs", "a:\n\t- x\n"),
    ("the same key twice", "a: 1\na: 2\n"),
    ("a list at the top level", "- x\n"),
    ("an indented line before any key", "  a: 1\n"),
    ("a top-level line with no colon", "just words\n"),
    ("a mapping under a list", "a:\n  - x\n  b: 1\n"),
    ("a list item under a mapping", "a:\n  b: 1\n  - x\n"),
])
def test_what_it_will_not_guess_at(label, text):
    with pytest.raises(P.PolicyError):
        P.parse(text)


def test_a_refusal_names_the_line_it_stopped_on():
    with pytest.raises(P.PolicyError, match=r"policy\.yml:3"):
        P.parse("a: 1\nb:\n  c:\n    d: 2\n")


def test_the_deep_nest_is_refused_by_the_reader_not_only_by_the_crosscheck():
    """Found by running it: the reader FLATTENED a two-level document into the
    level above and only PyYAML noticed. The machines this has to be right on
    are the ones without PyYAML."""
    text = "schema_version: 1\nprotected_paths:\n  nested:\n    too: deep\n"
    assert P.crosscheck(text, {}) != "", "the fixture must really disagree"
    with pytest.raises(P.PolicyError, match="nesting"):
        P.parse(text)


def test_the_tab_refusal_names_tabs_and_not_something_else():
    """Counting only spaces made a tab-indented line look top-level, so the
    refusal was right and its reason was wrong — its own defect in a file whose
    whole job is to be unambiguous."""
    with pytest.raises(P.PolicyError, match="tabs are not indentation"):
        P.parse("a:\n\t- x\n")


def test_the_crosscheck_names_the_key_that_differs():
    message = P.crosscheck("a:\n  b:\n    c: 1\n", {"a": {"b": None, "c": 1}})
    assert "a" in message and "misread policy looks" in message


def test_the_crosscheck_is_silent_where_pyyaml_is_absent(monkeypatch):
    """An adopter without PyYAML gets the stdlib reader alone — that is the
    supported configuration, not a degraded one."""
    real = __import__

    def no_yaml(name, *a, **k):
        if name == "yaml":
            raise ImportError("no yaml here")
        return real(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", no_yaml)
    assert P.crosscheck("a: 1\n", {"a": 1}) == ""


def test_a_file_pyyaml_itself_rejects_is_not_a_policy():
    assert "PyYAML cannot read" in P.crosscheck("a: [1, 2\n", {"a": "[1, 2"})


# ── validation, and the pydantic model that holds it honest ──────────────────


@pytest.mark.parametrize("doc", ACCEPTED, ids=[str(i) for i in range(len(ACCEPTED))])
def test_both_validators_accept_the_same_documents(doc):
    assert P.validate(doc) == []
    PolicyModel(**doc)


@pytest.mark.parametrize("label", sorted(REJECTED))
def test_both_validators_reject_the_same_documents(label):
    doc = REJECTED[label]
    assert P.validate(doc), f"the shipped validator accepted {label}"
    with pytest.raises(ValidationError):
        PolicyModel(**doc)


def test_validation_reports_every_reason_at_once():
    """An operator fixing a policy file should need one round trip, not five —
    the rule intake already follows."""
    problems = P.validate({"self_approval": "maybe", "block_on_floor": [],
                           "max_files_per_batch": -3, "nonsense": 1})
    assert len(problems) == 4


# ── the tighten-only floor: the item ─────────────────────────────────────────


def test_a_profile_cannot_switch_the_review_gate_off():
    """The centre. An empty `block_on` is how a control disappears without
    anyone deciding to remove it."""
    problems = P.tighten_only(dict(P.DEFAULTS), {"block_on": []})
    assert len(problems) == 1
    assert "critical, high" in problems[0] and "policy.yml" in problems[0]


@pytest.mark.parametrize("dials, loosens", [
    ({"block_on": ["critical", "high"]}, False),
    ({"block_on": ["critical", "high", "medium"]}, False),
    ({"block_on": ["critical"]}, True),
    ({"block_on": []}, True),
    ({"gate_profile": "solo"}, False),
    ({"gate_profile": "regulated"}, False),
    ({"signing": "dsse"}, False),
    ({}, False),
])
def test_a_run_may_tighten_and_may_never_loosen(dials, loosens):
    assert bool(P.tighten_only(dict(P.DEFAULTS), dials)) is loosens


@pytest.mark.parametrize("floor, chosen, loosens", [
    ("solo", "solo", False), ("team", "solo", True), ("team", "team", False),
    ("regulated", "team", True), ("solo", "regulated", False),
])
def test_the_gate_profile_floor(floor, chosen, loosens):
    policy = {**P.DEFAULTS, "gate_profile_floor": floor}
    assert bool(P.tighten_only(policy, {"gate_profile": chosen})) is loosens


def test_a_dsse_floor_refuses_an_unsigned_run():
    policy = {**P.DEFAULTS, "signing_floor": "dsse"}
    assert P.tighten_only(policy, {"signing": "none"})
    assert P.tighten_only(policy, {"signing": "dsse"}) == []


# ── T441c: the required_phases / required_gates floors ────────────────────────
#
# Two NEW policy dials, tighten-only like every other: the org sets a MINIMUM
# and a project may only ADD. `required_phases` names steps a profile must run;
# `required_gates` names gates it must keep HARD — a builtin the regime made
# advisory, or an extra_gates `G-<step>`. They are checked against the RESOLVED
# phases/gates the caller hands in, because `policy` cannot resolve the pipeline
# itself (`policy` is imported BY `stage`). All red-first against the pre-T441c source.

_FULL_PHASES = ["intake", "requirements", "design", "implementation", "test",
                "review", "triage", "closeout"]


def test_defaults_declare_empty_phase_and_gate_floors():
    """Both default to no floor — adopting the keys changes nothing until an org
    names something. Red-first: neither key existed in DEFAULTS."""
    assert P.DEFAULTS["required_phases"] == []
    assert P.DEFAULTS["required_gates"] == []


def test_validate_accepts_string_list_floors():
    """Red-first: the keys were unknown, so validate reported 'unknown key(s)'."""
    assert P.validate({"required_phases": ["design"], "required_gates": ["G3"]}) == []


@pytest.mark.parametrize("doc", [
    {"required_phases": "design"},          # not a list
    {"required_phases": [1]},               # not strings
    {"required_gates": [""]},               # a blank name
    {"required_gates": {"G3": "hard"}},     # a mapping, not a list
])
def test_validate_rejects_a_malformed_floor(doc):
    """Modelled on the allowed_runners clause: a list of non-empty strings.
    Red-first: the key was unknown, so the message was 'unknown key', never the
    type refusal these assert."""
    assert any("must be a list" in p for p in P.validate(doc)), P.validate(doc)


def test_required_phases_floor_refuses_a_profile_that_omits_a_step():
    """The org mandates `design`; a profile that runs it satisfies the floor, one
    that drops it is refused BY THE FILE TO CHANGE. Red-first: tighten_only took
    no `phases` argument."""
    policy = {**P.DEFAULTS, "required_phases": ["design"]}
    assert P.tighten_only(policy, {}, phases=_FULL_PHASES) == []
    dropped = [p for p in _FULL_PHASES if p != "design"]
    problems = P.tighten_only(policy, {}, phases=dropped)
    assert any("design" in p and "policy.yml" in p for p in problems), problems


def test_required_gates_floor_refuses_a_gate_not_made_hard():
    """The org mandates G3 as a hard stop (the regime makes it advisory under
    solo); a run whose resolved hard gates include G3 satisfies the floor, one
    that leaves it advisory is refused. Red-first: no `gates` argument."""
    policy = {**P.DEFAULTS, "required_gates": ["G3"]}
    assert P.tighten_only(policy, {}, gates=["G2", "G3", "G4"]) == []
    problems = P.tighten_only(policy, {}, gates=["G2", "G4"])
    assert any("G3" in p and "policy.yml" in p for p in problems), problems


def test_required_gates_floor_accepts_an_extra_gate():
    """`required_gates` may name an extra_gates `G-<step>`: a profile that adds
    it stands it (extra gates are always hard), a profile that does not is
    refused. Red-first: no `gates` argument."""
    policy = {**P.DEFAULTS, "required_gates": ["G-test"]}
    assert P.tighten_only(policy, {}, gates=["G2", "G-test", "G4"]) == []
    assert any("G-test" in p for p in P.tighten_only(policy, {}, gates=["G2", "G4"]))


def test_the_floors_are_not_checked_without_the_resolved_sets():
    """A caller that cannot resolve the pipeline (the pure-policy CLI, over the
    `policy`->`stage` cycle) passes neither set, and the two floors are skipped
    rather than guessed — enforcement lands where a run is actually taken."""
    policy = {**P.DEFAULTS, "required_phases": ["design"], "required_gates": ["G3"]}
    assert P.tighten_only(policy, {}) == []


def test_the_effective_regime_unions_the_floor_in_severity_order():
    got = P.effective(dict(P.DEFAULTS), {"block_on": ["medium"]})
    assert got["block_on"] == ["critical", "high", "medium"]


def test_a_loosening_is_refused_rather_than_quietly_clamped():
    """Raising someone's setting for them would hide that they asked for
    something the policy forbids."""
    dials = {"block_on": ["critical"]}
    assert P.tighten_only(dict(P.DEFAULTS), dials), "it must refuse first"
    assert P.effective(dict(P.DEFAULTS), dials)["block_on"] == ["critical", "high"]


def test_the_profiles_dials_are_read_with_the_stdlib(repo):
    profile(repo, "stack: python\ngate_profile: team\nsigning: none\n"
                  "review:\n  block_on: [critical, high, medium]  # tightened\n")
    assert P.profile_dials(repo) == {"gate_profile": "team", "signing": "none",
                                     "block_on": ["critical", "high", "medium"]}


# ── the walls ────────────────────────────────────────────────────────────────


def test_a_write_inside_the_runs_own_worktree_is_allowed(repo):
    assert P.confinement(dict(P.DEFAULTS), repo, "r1",
                         [".sdlc-worktrees/r1/src/a.py"]) == []


@pytest.mark.parametrize("path, reason", [
    ("src/b.py", "outside this run's worktree"),
    (".sdlc-worktrees/r2/src/a.py", "outside this run's worktree"),
    ("../../.ssh/authorized_keys", "outside the repository altogether"),
])
def test_a_write_outside_it_is_named_and_the_escape_is_named_differently(repo, path,
                                                                         reason):
    problems = P.confinement(dict(P.DEFAULTS), repo, "r1", [path])
    assert len(problems) == 1 and reason in problems[0]


@pytest.mark.parametrize("path, blocked", [
    (".env", True),
    ("services/api/.env", True),
    (".sdlc/runs/r1/approvals.jsonl", True),
    (".sdlc/runs/r1/state.json", True),
    (".sdlc/policy.yml", True),
    ("src/app.py", False),
    ("docs/env.md", False),
])
def test_protected_paths_match_at_the_root_and_at_depth(repo, path, blocked):
    assert bool(P.protected(dict(P.DEFAULTS), repo, [path])) is blocked


@pytest.mark.parametrize("path", [
    ".env.", ".env ", ".env. .", ".sdlc/policy.yml.", ".sdlc/policy.yml::$DATA",
    ".sdlc/runs/r1/state.json.",
])
def test_a_spelling_windows_stores_as_a_protected_name_is_protected(repo, path):
    """T499. Windows drops a name's trailing dots and spaces and reads
    `name::$DATA` as the file itself, so each of these writes the protected
    file - and while that file did not exist yet, `resolve` kept the spelling
    and no pattern matched it. Compared on every platform: elsewhere these are
    other files, and a refused odd name costs nothing."""
    said = P.protected(dict(P.DEFAULTS), repo, [path])
    assert said and "a protected path" in said[0], path


@pytest.mark.parametrize("path", ["docs/.env.md", "src/state.json5", "notes.env"])
def test_a_name_that_only_starts_like_a_protected_one_is_not(repo, path):
    """Rule-28 control for T499: only the trailing dots, spaces and stream
    suffix are dropped, so a longer name is still a different file."""
    assert P.protected(dict(P.DEFAULTS), repo, [path]) == [], path


@pytest.mark.parametrize("remote, branch, run_id, problems", [
    ("origin", "sdlc/r1", "r1", 0),
    ("origin", "main", "r1", 1),
    ("origin", "sdlc/r2", "r1", 1),
    ("upstream", "sdlc/r2", "r1", 2),
    ("origin", "sdlc/r1", "", 0),
])
def test_agents_publish_to_exactly_one_place(remote, branch, run_id, problems):
    assert len(P.push_target(dict(P.DEFAULTS), remote, branch, run_id)) == problems


@pytest.mark.parametrize("command, denied", [
    ("git push --force origin main", True),
    ("git push --force-with-lease", True),
    ("git  reset   --hard  HEAD~5", True),
    ("git branch -D main", True),
    ("git clean -fdx", True),
    ("git push origin sdlc/r1", False),
    ("git status", False),
    ("git commit -m 'work'", False),
])
def test_destructive_git_is_caught_through_extra_whitespace(command, denied):
    assert bool(P.destructive(dict(P.DEFAULTS), command)) is denied


# ── destruction git never sees ───────────────────────────────────────────────
#
# The carried follow-up from item 43: `deny_git` is git operations and says so
# in its name, so nothing in the harness refused `rm -rf` for any runner but
# Claude Code, whose wall was a permission file rather than this one. Measured
# before the fix: 22 of 24 destructive shell spellings were allowed.


@pytest.mark.parametrize("command", [
    "rm -rf /", "rm -fr build", "rm -r -f build", "rm -Rf build",
    "rm --recursive --force build", "rm -r build",
    "sudo rm -rf /srv", "/bin/rm -rf /srv", "RUNNER=1 sudo /bin/rm -Rf /srv",
    "del /f /s /q build", "rmdir /s /q build", "rd /s /q .",
    "Remove-Item -Recurse -Force .", "Remove-Item -Force -Recurse .",
    "ri -r -fo .", "erase /s /q .",
    "dd if=/dev/zero of=/dev/sda", "mkfs.ext4 /dev/sda1", "shred -u secrets.env",
    "truncate -s 0 important.log", "find . -delete",
])
def test_every_spelling_of_a_destroying_command_is_refused(command):
    """One operation, many spellings. The point of tokenising rather than
    substring-matching: `-rf`, `-fr`, `-Rf` and `-r -f` are the same act, and a
    matcher that cannot see that is one an agent defeats by swapping two
    characters."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # The word-boundary cases a substring rule spelled "rm -rf" would have
    # refused: each of these CONTAINS it.
    "confirm -rf plan.txt", "echo charm -rf", "grep -rf patterns.txt src/",
    # And ordinary work, which a wall people turn off protects nobody from.
    "npm ci && npm run build", "mvn -q test", "pytest -q", "git status",
    "find . -exec grep foo {} ;", "cmd /c npm run build",
    "powershell -Command \"Get-ChildItem\"", "bash -c \"npm ci && npm test\"",
    "rm build/one.tmp", "truncate --help",
])
def test_ordinary_work_is_not_refused(command):
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    "git status && rm -rf /", "echo hi | rm -rf /", "true; rm -rf /",
    "false || rm -rf /", "git log\nrm -rf /",
])
def test_a_second_command_on_the_same_line_is_judged_too(command):
    """`deny_git` finds its token anywhere in the line because it searches the
    whole string. A tokenised matcher that read only the first program would be
    the WEAKER of the two walls, which is why the line is split first."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "cmd.exe /c rmdir /s /q x", "cmd /k rd /s .",
    "powershell -Command \"Remove-Item -Recurse -Force .\"",
    "pwsh -c \"ri -r .\"", "bash -c \"rm -rf /srv\"", "sh -c 'rm -r build'",
    "find . -exec rm -rf {} ;",
])
def test_a_command_handed_to_another_program_is_still_judged(command):
    """The Rev-5 incident's own shape, one layer down: `powershell -Command`
    beside the rules it was meant to reinforce. Without this the program is
    `cmd` and the wall sees nothing."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    'bash -lc "rm -rf /srv"', "sh -ec 'rm -r build'", "zsh -fc 'rm -rf x'",
    "dash -xc 'rm -rf x'", "bash -cl 'rm -rf x'", "${SHELL} -ec 'rm -rf x'",
])
def test_a_run_flag_clustered_with_other_shell_options_is_still_read(command):
    """T493. A POSIX shell reads its single-letter options as a cluster, so
    `-c` beside other letters carries the command exactly as `-c` alone does,
    and the interpreter branch compared whole words and read none of these."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    'bash -lc "npm ci && npm test"', "sh -ex build.sh", "bash -eu run.sh -xyz",
    "bash run.sh -abc rm -rf x",
])
def test_a_clustered_shell_flag_around_ordinary_work_is_not_refused(command):
    """Rule-28 control for T493: the cluster is read, not refused on sight -
    and only among the shell's own options, which end at its first operand,
    so a script's `-abc` argument does not make what follows it a command."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    'bash -c "find . -exec rm -rf {} ;"', 'bash -lc "find . -exec rm -rf {} ;"',
    "sh -c 'find . -exec rm -r build ;'", 'bash -c "find . -execdir rm -rf {} ;"',
    'bash -c "remove-item -recurse x"', "sh -ec 'ri -recu x'",
    'bash -lc "rm -rf x" -c decoy',
])
def test_a_carried_command_keeps_its_own_flags_that_contain_a_c(command):
    """Review F1, against T493's first fix. It spelled every `-...c...` word
    in the segment `-c` and handed the REWRITTEN words on, so find's `-exec`
    and a `-recurse` flag vanished from the command being judged, and each of
    these was allowed - a wider hole than the one it closed. The suite was
    green throughout: no case put such a flag inside the carried command.
    The last case is the decoy: a bare `-c` after the command is an argument,
    and must not win the race against the shell's own clustered flag."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "bash -lc -c 'rm -rf x'", "bash -ic -c 'rm -rf x'", "sh -ec -c 'rm -r build'",
    "bash -xc -c 'rm -rf x'", "zsh -fc -c 'rm -rf x'",
])
def test_a_cluster_before_a_separate_run_flag_does_not_hide_the_command(command):
    """Review F5, against T493's second fix, which stopped at the FIRST cluster
    and handed on the words after it - beginning with the real `-c`, whose own
    program is `-c` and whose payload was never judged. A POSIX shell reads all
    its options and runs the first operand, wherever the run flag sits among
    them, so the command is found and refused."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "bash -o pipefail -lc 'rm -rf x'", "bash --rcfile /tmp/f -lc 'rm -rf x'",
    "bash +x -lc 'rm -rf x'",
    "bash -O extglob -lc 'rm -rf x'", "bash +O extglob -lc 'rm -rf x'",  # F9
])
def test_a_run_flag_behind_a_value_taking_shell_option_is_read(command):
    """Review F6, and F9 for `-O`/`+O`. A shell option that takes a separate
    value (`-o pipefail`, `--rcfile FILE`, `-O extglob`) or a `+x` flag used to
    end the option walk early, so a run flag behind it went unread. The value
    is skipped, as xargs's already is."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    'bash -c "rm -r"', "sh -c 'rm -r'", 'powershell -Command "ri -r"',
    'cmd /c "rmdir /s"',
])
def test_a_closing_quote_stuck_to_the_last_flag_does_not_hide_it(command):
    """Found by the mutation pass, not by writing the tests.

    Every quoted case above ended on an argument, so the closing quote landed on
    a path and the flags were clean - and neutering the quote strip reddened
    NOTHING. A nested command that ends on its flag puts the quote on the flag
    instead (`-r"`), which stops being a short-flag cluster, and the wall goes
    quiet. One character, and only a mutation would have said so.
    """
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "find . -name '*.py' | xargs rm -rf",
    "xargs -a list.txt rm -rf",
    "( rm -rf build )",
    "(rm -rf build)",
    "echo $(rm -rf build)",
    "timeout 60 rm -rf build",
])
def test_the_six_spellings_that_walked_past_the_wall_are_refused(command):
    """Measured over the SHIPPED constitution before this existed: five positive
    controls blocked (`rm -rf build`, an `&&` chain, `sudo`, `cmd /c rmdir /s`,
    `find -exec rm -rf`) and these six were allowed.

    Three holes, one per shape. `xargs` carries a command the way `find -exec`
    does and was not a carrier; `timeout` runs the command after it the way
    `sudo` does and was not a prefix; and `(` was read as the program's name, so
    a parenthesis was a hat that hid `rm` from a wall that could see through
    `sudo`.
    """
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "xargs rm -rf build", "xargs -0 rm -rf build", "xargs -t -r rm -rf build",
    "xargs -n 5 rm -rf build", "xargs -I {} rm -rf {}",
    "xargs -a list.txt -n 1 rm -rf build", "xargs --null rm -r build",
    "find . -print0 | xargs -0 rm -rf",
])
def test_xargs_options_are_skipped_to_the_command_xargs_runs(command):
    """`xargs`'s own options stand between it and the command it runs, and a
    carrier that stopped at the first of them would judge `-0` as the program.
    The recognised options are named at `_XARGS_VALUE_FLAGS`; a value-taking one
    whose argument was NOT skipped is the same miss wearing the other face,
    because then `5` is the program."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "timeout 60 rm -rf build", "timeout 5s rm -r build",
    "timeout -s KILL 60 rm -rf build", "timeout --signal=KILL 60 rm -rf build",
    "timeout -k 5 60 rm -rf build",
    "stdbuf -o0 rm -rf build", "stdbuf -oL -eL rm -rf build",
    "timeout 60 sudo rm -rf /srv", "nohup timeout 60 rm -rf build",
])
def test_a_wrapper_that_takes_arguments_is_skipped_to_its_command(command):
    """`timeout 60 rm -rf /` is `rm -rf /` with a hat on, exactly as `sudo` is —
    but a wrapper with an ARGUMENT is not skipped by dropping one word, and
    dropping one word too many judges `-rf` instead. Both directions are a
    silent miss, so both spellings of the duration are pinned here."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "( rm -rf build )", "(rm -rf build)", "( cd build && rm -rf . )",
    "echo $(rm -rf build)", "echo $( rm -rf build )",
    "echo `rm -rf build`", "true && (rm -r build)",
])
def test_grouping_and_substitution_are_judged_by_what_runs_inside(command):
    """A parenthesis is not a program. Measured: `( rm -rf build )` tokenised to
    `['(', 'rm', '-rf', 'build', ')']`, whose program is `(`, and
    `echo $(rm -rf build)` to `['echo', '$(rm', ...]`, whose program is `echo` —
    in both the wall saw a name no rule is about while `rm` ran. So the wrappers
    come off before the line is cut into commands."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    'echo "rm -rf x"', "echo 'rm -r y'", 'grep -F "$(cat list)"',
    'python -c "print(sorted(paths))"', "xargs --help", "timeout --help",
])
def test_a_quoted_string_is_data_and_a_wrapper_is_not_an_accusation(command):
    """The false-positive side of the three shapes above. GREEN BY DESIGN — each
    of these is allowed before this change and must still be allowed after, and
    that is the whole point of writing them down.

    Measured first, because the design turns on it: this tokeniser does not
    respect quoting at all. `echo "rm -rf x"` becomes `['echo', 'rm', '-rf',
    'x']` — the quotes come off each word and the words stay in ONE command
    whose program is `echo`. It is allowed because of the PROGRAM, not because
    the quotes were honoured. So stripping a wrapper must never promote quoted
    text into a command of its own: do that and `echo "rm -rf x"` is refused for
    printing a sentence. `_GROUPING` therefore names `(`, `)`, `$(` and a
    backtick, and deliberately not a quote.
    """
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    # Brace command grouping. A `{ …; }` group is a hat like a subshell `( … )`,
    # and only the paren was coming off. Measured allowed before this change.
    "{ rm -rf build; }", "{ rm -rf build }", "true && { rm -rf build; }",
    # A prefix flag that takes a SEPARATE value: the value was eaten as the
    # program. `sudo -u root rm -rf /` ran `root` as the command's name to a wall
    # that could already see through a bare `sudo`.
    "sudo -u root rm -rf /", "sudo -H -u root rm -rf /srv",
    "env -u FOO rm -rf build", "doas -u root rm -rf /srv",
    # Wrappers that run the command after them, exactly as `sudo` and `timeout`
    # do, but were not named as prefixes.
    "nice -n 10 rm -rf build", "nice rm -r build",
    "ionice -c3 rm -rf build", "ionice -c 3 rm -rf build",
    "setsid rm -rf build", "parallel rm -rf ::: a b",
    # `eval` runs its argument string as a command.
    'eval "rm -rf x"', "eval rm -r build",
    # A shell reached through its own variable is still a shell.
    "${SHELL} -c 'rm -rf x'", "$SHELL -c \"rm -r build\"",
    # A backslash line-continuation is one command, not two: the `-rf` landed on
    # the second segment and the first was a bare `rm`.
    "rm \\\n-rf build", "rm \\\n  -rf  build",
])
def test_the_second_family_of_wall_escapes_is_refused(command):
    """The escapes W31 found still open after item 157 hardened the first family
    (`xargs`, `timeout`, subshell `( … )`). The nineteen spellings below (W31's
    fourteen still-allowed families, several spelled more than one way) walked
    past the shipped constitution; each was MEASURED allowed before this change
    and is refused after.

    Same idiom as item 157: declared shapes, never a grammar. Brace grouping and
    a backslash continuation come off before the line is cut into commands; the
    value-taking flags of `sudo`/`env`/`doas`/`nice`/`ionice` are named so their
    VALUE is not read as the program; `nice`/`ionice`/`setsid`/`parallel`/`eval`
    are prefixes; and `$SHELL`/`${SHELL}` normalises to the shell interpreter."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # A shell VARIABLE reference is not command grouping: `${…}` and `{a,b}`
    # brace expansion are adjacent to non-space and must survive untouched.
    "echo ${HOME}/build", "mkdir -p build/{a,b,c}", "cp file.{txt,bak} /tmp",
    # The same wrappers doing legitimate work — allowed because the PROGRAM they
    # run is not destructive, not because the wrapper was ignored.
    "sudo -u deploy systemctl restart web", "env -u TERM printenv",
    "nice -n 10 make -j4", "ionice -c3 tar czf backup.tgz data/",
    "setsid mydaemon --start", "parallel gzip ::: logs/one.log logs/two.log",
    "eval echo hello", "${EDITOR} notes.txt",
    # A backslash-continued line whose joined command is ordinary.
    "echo one \\\n two",
    # A brace stuck to a quote is not a group: the PROGRAM is echo, exactly as
    # `echo "rm -rf x"` is data. This is the non-vacuous side — a matcher that
    # treated every brace as grouping would refuse it (the greedy-brace mutant
    # does), the way item 157's quoted-string control fires if a quote is added
    # to `_GROUPING`.
    'echo "{ rm -rf x; }"',
    # `env -S` with an ordinary command: the split falls through to `echo`, so a
    # legitimate `-S` is not refused (only a destructive one is, below).
    'env -S "echo hi"',
])
def test_the_second_family_leaves_legitimate_work_alone(command):
    """The false-positive side, and the point of writing it down. Item 128
    measured that over-blocking is this wall's failure mode, so widening what it
    catches must not refuse a legitimate command. Each of these uses one of the
    newly-handled shapes and must stay allowed both before and after — GREEN BY
    DESIGN. A `${VAR}` or `{a,b}` is not a group; a wrapper whose command is
    `make`/`tar`/`gzip` is not an accusation."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    'env -S "rm -rf /"', "#!/usr/bin/env -S rm -rf /",
])
def test_env_split_string_does_not_smuggle_a_command_past_the_wall(command):
    """A correction to this change's own first cut. GNU `env -S` RE-SPLITS its
    value into a whole sub-command, so listing `-S` among env's value-consuming
    flags (like `-u NAME`) made the wall eat `rm -rf /` as an opaque value and
    ALLOW it — a wall escape the second-family fix introduced, reproduced by the
    reviewer in both the inline and shebang (`#!/usr/bin/env -S …`) forms.

    The tokeniser strips quotes before it sees a word, so `env -S "rm -rf /"` and
    `env -S rm -rf /` are one token stream and `-S`'s value cannot be isolated as
    a single opaque command anyway. So `-S` is treated as a lone flag: the
    command it splits into falls through and is judged directly. Both forms were
    allowed at the tip that added `-S`; both are refused now. `env -u FOO rm -rf`
    stays blocked and `env -S "echo hi"` stays allowed (both pinned above)."""
    assert P.destructive(dict(P.DEFAULTS), command), command


# ── a value STUCK to its flag ────────────────────────────────────────────────
#
# The gap item 157's correction left behind, and it said so in its own comment:
# "the tokeniser strips quotes before it sees a word, so `env -S "rm -rf /"` and
# `env -S rm -rf /` are one token stream". True of the SEPARATE-word spelling,
# and only of that one. Written with the value attached — `--split-string=rm -rf
# /`, `-S"rm -rf /"`, `-Srm -rf /` — the flag and the first word of the command
# it carries are ONE token, which equals no rule and names no program.
#
# Measured over the shipped constitution before this change, by running each
# spelling through `P.destructive`: every one of the env spellings below was
# ALLOWED, and so was `cmd /c=rmdir /s /q x`. Measured the other way too, on the
# machine rather than from the manual page: GNU coreutils 8.32 runs
# `env --split-string='echo hi'`, `env -S'echo hi'`, `env -Secho hi` and
# `env --split-string=echo\ MARKER`; `cmd.exe /c=rmdir /s /q DIR` deleted a
# real directory at exit 0; and `truncate --size=0 FILE` really truncated one.


@pytest.mark.parametrize("command", [
    # `env`: the value of `--split-string=`/`-S` is not a value, it is a whole
    # sub-command that GNU env re-splits and runs.
    'env --split-string="rm -rf /"',
    "env --split-string=rm -rf /",
    "env --split-string=rm\\ -rf\\ /",
    "env --split-string='rm -r build'",
    "#!/usr/bin/env --split-string=rm -rf /",
    '#!/usr/bin/env --split-string="rm -rf /"',
    'env -S"rm -rf /"',
    "env -S'rm -r build'",
    "env -Srm -rf /",
    'env --split-string="Remove-Item -Recurse -Force ."',
    'env --split-string="rmdir /s /q build"',
    # …and the same hat under another hat, because a wrapper stacks.
    'sudo env --split-string="rm -rf /"',
    'nohup env --split-string="rm -rf /"',
    # (`env --split-string="sudo rm -rf /srv"` is NOT here: it was already
    # blocked, by accident. `sudo` is not a `-flag`, so the flag-skipping loop
    # stopped on it and left `rm` as the program — a pass that documents the
    # behaviour instead of defending it.)
    # `cmd`: `=` is an argument delimiter to cmd.exe, so `/c=rmdir` IS `/c`
    # followed by a command — measured by deleting a directory with it.
    "cmd /c=rmdir /s /q x",
    "cmd.exe /c=rd /s .",
    "cmd /k=del /s /q build",
    'cmd /c="rmdir /s /q x"',
    # The attached spelling on the other carriers. MEASURED not to run at all
    # (`powershell -Command=…`, `powershell -Command:…`, `bash -c=…`, `sh -c=…`
    # each fail, and `find` answers `unknown predicate '-exec='`), so these cost
    # nothing to refuse and the carrier list stays one rule rather than four.
    'powershell -Command="Remove-Item -Recurse -Force ."',
    'bash -c="rm -rf /"',
    "find . -exec=rm -rf {} +",
    # The rule table's own missing long spelling. `truncate -s` knew one of the
    # two ways GNU truncate spells its size, so BOTH `--size 0` and `--size=0`
    # emptied a file with the wall watching.
    "truncate --size=0 important.log",
    "truncate --size 0 important.log",
])
def test_a_value_stuck_to_its_flag_is_still_the_command_it_carries(command):
    """Item 157 isolates a flag's value only when the value is a SEPARATE word,
    so no attached `--flag=value` spelling was ever split — a pre-existing
    limitation of the matcher, not something item 157 introduced.

    Two shapes reach data through it, and one rule-table gap sits beside them.
    A flag whose value is a COMMAND (`env --split-string=`, `-S`) hides the
    command inside one token; a CARRIER flag with its command stuck on by an
    `=` (`cmd /c=rmdir`) hides it the same way one layer out. Both are declared
    per flag — `_COMMAND_VALUE_FLAGS` and the `=` spelling of `_RUN_FLAGS`/
    `_EXEC` — rather than by splitting every `=` in the line, which item 128's
    finding forbids and which the test below measures the cost of.
    """
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # Item 157's load-bearing property, restated because this change is the one
    # that could break it: the tokeniser does NOT honour quotes, and these are
    # allowed because the PROGRAM is `echo`, not because the quotes were read.
    'echo "rm -rf x"', "echo 'rm -r y'", 'echo "{ rm -rf x; }"',
    "confirm -rf plan.txt", "echo charm -rf", "grep -rf patterns.txt src/",
    # A legitimate `--flag=value` whose value is destructive-looking TEXT. The
    # flag is only a carrier when the PROGRAM is one, which is the same sentence
    # as the `echo` controls above, one layer down.
    'git commit --message="rm -rf the old build step"',
    'git commit --message="remove-item -recurse notes"',
    "grep --include=*.py -rn 'rm -rf' src/",
    "echo --split-string=rm -rf /",
    "mvn -q test -Dmaven.test.skip=false",
    "docker run --entrypoint=rm alpine -rf /data",
    # The newly-split flags doing legitimate work: what `--split-string=` splits
    # into is judged, and `make` is not an accusation.
    'env --split-string="echo hi"', 'env -S"echo hi"',
    "env --split-string=make\\ -j4", "env --unset=TERM printenv",
    "cmd /c=npm run build", 'cmd /c="npm run build"',
    # The attached forms of every other wrapper, which were ALREADY blocked or
    # allowed correctly before this change and must not move.
    "timeout --signal=KILL 60 make -j4", "sudo --user=deploy systemctl restart web",
    "nice --adjustment=10 make -j4", "xargs --arg-file=list.txt gzip",
    "truncate --help",
    # A backslash-escaped space is removed before the words are matched, so
    # ordinary work that contains one must still be read by its program.
    "cp my\\ file.txt /tmp", "echo one\\ two",
    # T361 review-W350's benign sweep: real-world safe commands through the
    # same carriers this round touched, staying allowed before and after.
    "env --split-string='ls -la'", "find . -name '*.py' -exec grep -n TODO {} ;",
    "timeout 5 python script.py", "sudo -u root systemctl status nginx",
])
def test_an_attached_value_does_not_turn_ordinary_work_into_an_accusation(command):
    """The false-positive side, and the reason the split is DECLARED. Item 128
    measured that over-blocking is this wall's failure mode, so the widening
    above has to leave every one of these alone — GREEN BY DESIGN, before and
    after."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    "xargs --replace={} rm -rf {}", "xargs --max-lines=5 rm -rf build",
    "xargs --eof=STOP rm -rf build", "xargs --process-slot-var=N rm -rf build",
    "xargs --max-args=5 rm -rf build", "xargs --arg-file=list.txt rm -rf",
])
def test_an_attached_value_is_split_only_where_it_is_declared(command):
    """What a blanket `=` split would have cost, measured rather than assumed.

    `_XARGS_VALUE_FLAGS` names the options whose argument is a SEPARATE word and
    deliberately leaves out `--replace`, `--eof` and `--max-lines`, because GNU
    xargs attaches theirs. Every spelling here is BLOCKED today for exactly that
    reason: `--replace={}` is one unrecognised flag word, so the command begins
    at `rm`. Split every `=` in the line and `{}` becomes a word of its own, the
    carrier stops there, and `xargs --replace={} rm -rf {}` goes from refused to
    allowed — a wall escape introduced by widening the wall.

    So the split is declared per flag, and this is the control that says so:
    these six must stay blocked, before and after.
    """
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command, denied", [
    # A quote typed into the MIDDLE of the token leaves the flag carrying only
    # the quote, and the command in the words after it - exactly where it was
    # before. `env -S" rm -rf /"` is what a shell hands GNU env as `-S rm -rf /`.
    ('env -S" rm -rf /"', True),
    ('env --split-string=" rm -rf /"', True),
    ("env -S\"\" rm -rf /", True),
    # The opening quote lands INSIDE the token, so the value begins with it and
    # the per-word quote strip above never reaches it. MEASURED (GNU coreutils
    # 8.32): `env --split-string='FOO=1 echo MARKER'` and `env -SBAR=2 echo
    # MARKER` both run, so an assignment inside the split string is real - and
    # an assignment still wearing its quote (`"FOO=1`) is not an assignment to
    # the matcher, so it is not dropped and `rm` never becomes the program.
    ('env --split-string="FOO=1 rm -rf /"', True),
    ('env --split-string="RUNNER=1 sudo rm -rf /srv"', True),
    ('env --split-string="FOO=1 echo hi"', False),
    # A flag carrying NOTHING carries no command, and a wrapper with no command
    # is not a command spelled `-S`.
    ("env -S", False),
    ("env --split-string=", False),
])
def test_a_flag_carrying_nothing_is_a_flag_and_not_a_command(command, denied):
    """Found by the mutation pass, not by writing the tests.

    The quotes have to come off the VALUE as well as off the word. Every word
    is unquoted before it is read, but that strips the ENDS of a word, and an
    attached value puts the opening quote in the middle - `--split-string="rm`
    strips to itself. Leave the value quoted and `"FOO=1` stops being an
    assignment the tokeniser drops, so the command behind it never becomes the
    program and the wall goes quiet on the spelling it had just learned to see.
    """
    assert bool(P.destructive(dict(P.DEFAULTS), command)) is denied, command


def test_a_wrapper_may_not_eat_the_command_a_flag_of_its_own_carried(monkeypatch):
    """The invariant that makes `_COMMAND_VALUE_FLAGS` safe to extend.

    Only `env` declares a command-carrying flag today, and `env` eats no
    positional words - so the line that zeroes them cannot be reached through
    the shipped table, and a mutation pass run only against that table would
    report it as dead code rather than as the guard it is. Point the table at a
    wrapper that DOES eat a positional and the difference is a wall escape:
    `timeout` swallows `rm` into its duration slot and judges `-rf` as the
    program.
    """
    monkeypatch.setitem(P._COMMAND_VALUE_FLAGS, "timeout", ("--run",))
    assert P.destructive(dict(P.DEFAULTS), "timeout --run=rm -rf build")


# ── round 2, finding 1: an env option carried ALONGSIDE the real command ────
#
# Round 1's `_attached_value` isolates the flag's value and hands it back as
# the program - but stopped there. When that value's own first word is one
# of env's OWN options (`-v`, `-i`/`--ignore-environment`, `-u NAME`/
# `--unset=NAME`), THAT option was taken as the program and the real command
# right behind it was judged as its arguments. MEASURED: `env -S'-v rm -rf
# victim'` printed env's own `executing: rm` trace and deleted the
# directory; the door agreed (`ALLOWED []`). `-u FOO` is the odd one out: it
# was already allowed at the PRE-T361 tip too, by an unrelated accident (the
# whole attached word was popped as an unrecognised flag and `FOO` was left
# to be misread as the program) - one fix, two different prior failures.


@pytest.mark.parametrize("command", [
    "env -S'-v rm -rf victim'", "env -S-v rm -rf victim",
    "env --split-string='-v rm -rf victim'",
    "env -S'-i rm -rf victim'", "env -S-i rm -rf victim",
    "env --split-string='--ignore-environment rm -rf victim'",
    "env -S'--unset=FOO rm -rf victim'",
    "env --split-string='--unset=FOO rm -rf victim'",
    "env -S'-u FOO rm -rf victim'", "env --split-string='-u FOO rm -rf victim'",
])
def test_an_env_option_carried_with_the_split_string_does_not_hide_the_command(command):
    """FAILS against the round-1 fix: the carried option replaces `words[0]`
    and the loop stops, so the option itself - not `rm` - is judged as the
    program and nothing names it. Passes once the reconstructed words are fed
    back through the SAME option-skipping loop that already lets the
    separate-word spelling `env -u FOO rm -rf build` fall through correctly -
    converging the two spellings rather than adding a third path."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "env -S'echo hi'", "env --split-string='-u TERM printenv'",
    "env -S'-i printenv'", "env --split-string='-v make -j4'",
])
def test_an_env_option_carried_with_ordinary_work_is_not_an_accusation(command):
    """The false-positive side. `-u TERM printenv` and `-i printenv` run
    something that is not destructive, and must stay allowed exactly as the
    separate-word spelling `env -u TERM printenv` already does - GREEN BY
    DESIGN, before and after."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


# ── round 2, finding 2: a stray -exec-family token does not disable xargs ───
#
# `_carried_command(words, _EXEC)` scanned every word of every segment, so a
# decoy `-exec=`/`-ok=`/`-execdir=`/`-okdir=` token anywhere in an xargs argv
# hijacked the nested-command lookup before the xargs-specific one ever ran.
# MEASURED: `echo x | xargs rm -rf v2 -- -exec=foo` deleted v2; the door
# agreed (`ALLOWED []`).


@pytest.mark.parametrize("command", [
    "xargs -exec=foo rm -rf build", "xargs -ok=foo rm -rf build",
    "xargs -execdir=foo rm -rf build", "xargs -okdir=foo rm -rf build",
    "xargs rm -exec=foo -rf build",
    "xargs rm -rf -- -exec=foo", "xargs rm -rf build -- -ok=foo",
    "find . -print0 | xargs -0 rm -rf -- -exec=x",
    "xargs -0 rm -rf -- -exec=x",
])
def test_a_stray_exec_family_token_does_not_disable_the_xargs_lookup(command):
    """FAILS against the round-1 fix: unifying find's `-exec=` carrier with
    `_RUN_FLAGS` under one shared helper made the scan `=`-partition ANY
    word of ANY segment, and that scan runs before the xargs-specific lookup
    and pre-empts it whenever it matches - `xargs` never even reaches
    `_xargs_command_at`. `-exec=` protects nothing real (find refuses it as
    an unknown predicate, per `_EXEC`) so gating the scan to find's own
    segment costs nothing and this passes after."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "xargs --exec=foo echo hi", "xargs -0 echo hi -- -exec=foo",
])
def test_a_stray_exec_family_token_on_ordinary_xargs_work_is_not_an_accusation(command):
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    "grep -exec rm -rf pattern.txt", "echo -exec rm -rf note.txt",
])
def test_an_exec_family_word_is_only_a_carrier_when_the_program_is_find(command):
    """The gate's OWN false-positive control, not just its true-positive
    one. Neither `grep` nor `echo` is find or xargs, so an `-exec` sitting in
    their own arguments is exactly that - an argument, not a carrier -
    and `rm -rf` behind it never becomes anyone's program. Kills a
    mutant the other controls in this file do not: `exec_ok` hardcoded to
    always `True` passes every OTHER test here, because the xargs check now
    runs unconditionally ahead of it and every find-carrier control already
    has `find` as its program - this is the one that needs a program which
    is neither."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


# ── round 2: closing both findings must not open a third ────────────────────
#
# Gating the exec scan to `find` by asking `_program(words[0]) == "find"`
# AFRESH at every recursion level breaks on two exec-family tokens in a row:
# the first extraction leaves a nested list whose own first word is the
# SECOND token, not literally `find`, so a gate re-derived from that word
# stops right there - the same shape of hole as finding 2, one level in.
# MEASURED against this fix's own first draft, by the adversarial corpus
# this round generated: `find . -exec -exec rm -rf x ;` is blocked at BOTH
# the pre-branch source and the round-1 fix (neither version gates the scan
# at all, so an
# unbroken chain of exec-family tokens is peeled all the way through by
# accident) and flipped to allowed under a find-only gate that does not
# survive its own recursion.


@pytest.mark.parametrize("command", [
    "find . -exec -exec rm -rf x ;", "find . -exec -ok rm -rf x ;",
    "find . -ok -exec rm -rf x ;", "find . -exec -execdir rm -rf x ;",
    "find . -execdir -okdir rm -rf x ;",
    "find . -exec=foo -exec rm -rf x ;",
    "find . -ok=foo -execdir rm -rf x ;",
])
def test_a_chain_of_exec_family_tokens_still_reaches_the_real_program(command):
    """A decoy does not have to be the only extra token on the line. This
    composition must stay blocked, as it was before T361 ever touched this
    file and after round 1 - the fix's own find-only gate has to be
    INHERITED down an exec-extraction chain, not re-derived from a word
    that is no longer `find`, or this same round would trade finding 2 for a
    narrower version of it."""
    assert P.destructive(dict(P.DEFAULTS), command), command


# ── round 2: exec_ok inherited into an xargs segment must not outrank it ────
#
# Found by the MUTATION pass, not by the corpus this round generated first -
# the corpus never composed "find's -exec hands off to xargs, and that xargs
# invocation carries a decoy of its own". `exec_ok=True`, inherited from
# find's own peel, made the (gated, but still ungated-by-PROGRAM) exec scan
# run before `_xargs_command_at` on the xargs segment underneath, so a
# trailing `-exec=` decoy on THAT xargs invocation hijacked it exactly as
# finding 2 did at the top level. MEASURED: blocked at the pre-branch source,
# allowed at the round-1 fix (expected - finding 2's own shape) but ALSO
# allowed by this
# round's first fix, before the xargs check was moved ahead of the
# exec_ok-gated one.


@pytest.mark.parametrize("command", [
    "find . -exec xargs rm -rf {} -- -exec=foo ;",
    "find . -exec xargs -0 rm -rf {} -exec=foo ;",
    "find . -ok xargs rm -rf {} -- -ok=foo ;",
])
def test_exec_ok_inherited_into_an_xargs_segment_does_not_outrank_it(command):
    """The xargs-specific lookup must resolve a segment whose OWN program is
    xargs before an inherited `exec_ok` gets a chance to misread that
    segment's own decoy as another find-style carrier - the same ordering
    `_INTERPRETERS` already had (checked unconditionally, before anything
    gated). FAILS against this round's own first draft (find-only gate,
    two-pass `_exec_carried_command`, and sticky `exec_ok` - everything
    except the check ORDER); passes once the xargs check runs first."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "find . -exec xargs echo hi -- -exec=foo ;",
    "find . -exec xargs -0 printenv -exec=foo ;",
])
def test_exec_ok_inherited_into_ordinary_xargs_work_is_not_an_accusation(command):
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


# ── round 3 (T361 review-W350, finding 1): an `=`-decoy run flag still
# outraces the BARE one for an interpreter ──────────────────────────────────
#
# `_exec_carried_command` was given a bare-first pass so an `=`-decoy could
# not pre-empt a real bare `-exec` behind it - but the interpreter branch of
# `_commands_in` kept calling the shared `_carried_command` directly, which
# matches bare-or-`=` at each word left to right. So an `=`-spelled decoy
# placed BEFORE the real run flag still wins the race there, and the real
# carried command is never read. MEASURED (review-W350.md, finding 1): all
# twelve spellings below are blocked at the pre-branch source and allowed by
# the round-2 fix.


@pytest.mark.parametrize("command", [
    "cmd /k=x /c rmdir /s /q victim",
    "cmd /c=x /c rmdir /s /q victim",
    "bash -c=x -c 'rm -rf victim'",
    'sh -c=x -c "rm -rf victim"',
    "zsh -c=x -c 'rm -rf victim'",
    'powershell -com=x -Command "Remove-Item -Recurse victim"',
    "sh -c=x -c 'shred victim'",
    "find . -exec sh -c=x -c 'rm -rf victim' ;",
    "sudo sh -c=x -c 'rm -rf victim'",
    "timeout 5 sh -c=x -c 'rm -rf victim'",
    "cmd /k=x /k rmdir /s /q victim",
    "bash --login -c=x -c 'rm -rf victim'",
])
def test_a_run_flag_eq_decoy_does_not_outrace_the_bare_one_for_an_interpreter(command):
    """FAILS against the round-2 fix: the interpreter branch calls
    `_carried_command`
    directly, which returns the FIRST match - bare or `=` - left to right, so
    an `=`-decoy standing before the real bare flag wins and the real carried
    command is never read. Passes once the interpreter branch is given the
    same bare-first-then-`=`-fallback discipline `_exec_carried_command`
    already has."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "sh -c=x echo hi", "bash -c 'git status'", "cmd /c echo hello",
    'powershell -Command "Get-ChildItem"',
])
def test_a_run_flag_eq_decoy_alone_is_still_read_as_the_carried_command(command):
    """The false-positive side: with no bare run flag racing it, the `=`
    spelling must still fall through to its `=`-fallback and carry the real
    command exactly as before - GREEN BY DESIGN, before and after."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    "cmd /k=x /c rmdir /s /q victim",
    "cmd /c=x /c rmdir /s /q victim",
    "bash -c=x -c 'rm -rf victim'",
    'sh -c=x -c "rm -rf victim"',
    "zsh -c=x -c 'rm -rf victim'",
    'powershell -com=x -Command "Remove-Item -Recurse victim"',
    "sh -c=x -c 'shred victim'",
    "find . -exec sh -c=x -c 'rm -rf victim' ;",
    "sudo sh -c=x -c 'rm -rf victim'",
    "timeout 5 sh -c=x -c 'rm -rf victim'",
    "cmd /k=x /k rmdir /s /q victim",
    "bash --login -c=x -c 'rm -rf victim'",
])
def test_a_run_flag_eq_decoy_is_refused_by_the_process_not_only_by_the_function(
        repo, command):
    """A CLI's contract is a process, not a function (CLAUDE.md): an
    in-process call cannot tell a refusal from a traceback. Spawned with
    `sys.executable` against policy.py's own `--git` door - the one every
    runner asks, not only Claude Code's."""
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "policy.py"),
         "--target", str(repo), "--git", command],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)
    assert done.returncode == 1, (command, done.returncode, done.stdout, done.stderr)
    assert "REFUSED" in done.stdout, done.stdout


# ── round 3 (T361 review-W350, finding 2): the docstring's "equivalent"
# mutant is not equivalent ──────────────────────────────────────────────────
#
# `_exec_carried_command`'s docstring argued that collapsing it to
# `_carried_command(words, _EXEC)` (bare-and-`=` combined, no priority) is
# EQUIVALENT, because `_commands_in`'s inherited `exec_ok` gate rescues it
# one recursion later for every reachable case. MEASURED false (review-
# W350.md, finding 2): the rescue assumes the recursive call reaches the
# exec scan, and it does not when the decoy's own extracted value names an
# INTERPRETER - that recursive call takes the interpreter branch instead,
# a trailing `-c`/`-Command` inside the decoy's own payload satisfies THAT
# branch's carried-command lookup, `nested is None` is false, and the real
# `-exec rm -rf victim` behind the decoy is never read.


@pytest.mark.parametrize("command", [
    "find . -exec=sh -exec rm -rf victim -c echo hi ;",
    "find . -exec=bash -exec rm -rf victim -c ls ;",
    "find . -ok=sh -exec rm -rf victim -c echo hi ;",
    "find . -exec=cmd -exec rm -rf victim /c echo hi ;",
    "find . -exec=sh -execdir rm -rf victim -c echo hi ;",
    "find . -execdir=sh -exec rm -rf victim -c echo hi ;",
    "find . -exec=powershell -exec rm -rf victim -Command echo ;",
    "find . -exec=sh -exec shred victim -c echo hi ;",
    "find . -exec=sh -exec rm -rf victim -c 'echo hi' ;",
    "find . -okdir=sh -exec rm -rf victim -c echo ;",
    "find . -exec=zsh -ok rm -rf victim -c echo ;",
])
def test_the_bare_first_pass_is_not_equivalent_to_the_combined_scan(command):
    """Already green at the round-2 fix - the bare-first pass is what keeps
    it so.
    Turned red by mutating `_exec_carried_command` down to
    `_carried_command(words, _EXEC)`, exactly as the docstring used to argue
    was equivalent: the mutant's combined scan matches the FIRST `-exec…`
    word (bare or `=`) it sees, which for these commands is the `=`-decoy,
    and hands its value to the interpreter it names instead of continuing to
    the real `-exec` behind it. This is the test the corrected docstring
    points at."""
    assert P.destructive(dict(P.DEFAULTS), command), command


def test_a_refusal_names_the_rule_that_refused_and_which_list_it_is_from():
    git = P.destructive(dict(P.DEFAULTS), "git push --force")
    shell = P.destructive(dict(P.DEFAULTS), "rm -rf /")
    assert "denied git operation" in git[0]
    assert "denied operation" in shell[0] and "destroys data" in shell[0]


def test_one_command_matching_one_rule_is_reported_once():
    """`cmd /c rm -rf x` is the same rule reached twice - by the nested command
    and by nothing else. A wall that counted it twice would make the log read
    like two attacks."""
    assert len(P.destructive(dict(P.DEFAULTS), "bash -c \"rm -rf /\"")) == 1


def test_recursion_alone_is_the_trigger_and_that_is_deliberate():
    """`-f` only silences the prompts. Requiring it would be a silent miss on
    the plainer spelling, which is the direction this project does not choose."""
    assert P.destructive(dict(P.DEFAULTS), "rm -r tree")
    assert P.destructive(dict(P.DEFAULTS), "rm -f one.txt") == [], \
        "a single forced delete is not the walled operation"


@pytest.mark.parametrize("key", ["deny_git", "deny_commands", "protected_paths",
                                 "budget_exempt"])
def test_the_shipped_template_and_the_built_in_floor_are_the_same_list(key):
    """Two copies of one constitution. An adopter who installs the template must
    not get a different floor from one who does not, and nothing but this test
    would notice them drifting."""
    assert P.parse(TEMPLATE)[key] == P.DEFAULTS[key]


def test_a_rule_with_no_program_is_refused_by_the_validator():
    """It would sit in the constitution looking like a wall and match nothing."""
    problems = P.validate({**dict(P.DEFAULTS), "deny_commands": ["rm -r", "  "]})
    assert any("denies nothing" in p for p in problems)


# ── T366: a GNU long-option ABBREVIATION is not an escape hatch ─────────────
#
# `getopt_long` accepts any UNAMBIGUOUS prefix of a long option, and `rm` has
# no other long option starting with `r`, so `--r`, `--re`, `--rec`, ...,
# `--recursiv` all mean `--recursive`. MEASURED on GNU coreutils 8.32: `rm
# --rec -f <dir>` deleted a directory holding a nested subdirectory and file
# at exit 0 (agent-swarm/worker-W488.md records the independent run). The old
# matcher compared a `--long` word to each rule alternative by EXACT string
# equality, so every abbreviation below was allowed, at the matcher and at
# the door - `P.destructive` returned `[]` for every one of them.


@pytest.mark.parametrize("command", [
    "rm --r -f build", "rm --re -f build", "rm --rec -f build",
    "rm --recur -f build", "rm --recursiv -f build", "rm -f --rec build",
    "truncate --s 0 f", "truncate --si=0 f", "truncate --siz 0 f",
])
def test_a_gnu_long_option_abbreviation_is_still_the_flag_it_shortens(command):
    """An abbreviation is safe to treat as a match even when this file cannot
    itself tell whether it is AMBIGUOUS for the real program, because an
    ambiguous prefix makes `getopt_long` refuse to run the command at all -
    so over-matching here never blocks something that would otherwise have
    run, and it always blocks something that, if it runs, destroys data."""
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    "rm --recursive -f build", "rm -rf build", "truncate -s 0 f",
    "truncate --size 0 f", "truncate --size=0 f",
])
def test_the_unabbreviated_spellings_still_match_exactly_as_before(command):
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    'echo "rm -rf x"', "rm build.log",
    "rm --interactive=never -f build",
    "truncate --help", "truncate --reference=other.log f",
])
def test_an_unrelated_long_flag_is_not_an_abbreviation_of_a_denied_one(command):
    """The false-positive side, and the reason the prefix check compares
    against each RULE's own alternative rather than treating any `--` word
    as a maybe-match. `--interactive` and `--reference` are real `rm`/
    `truncate` flags that do not abbreviate `--recursive`/`--size` (neither
    name STARTS WITH the other), and a quoted destructive-looking sentence
    stays data because the program is `echo`, not `rm` - all GREEN BY
    DESIGN, unmoved by this change."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    "rm --=verbose -f build", "rm -- -f build",
])
def test_an_empty_abbreviation_is_never_a_match(command):
    """T366's own DECLARED rule requires the abbreviation to be non-empty - a
    bare `--` names nothing, matching how `getopt_long` treats it as "end of
    options" rather than as a prefix of anything. (`-f` alone, with no
    recursion flag at all, is separately and deliberately allowed - see
    `test_recursion_alone_is_the_trigger_and_that_is_deliberate`.)"""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


def test_the_installers_prefix_permission_limit_is_documented_at_the_list():
    """T366's last clause. `DEFAULT_DENY_COMMANDS` feeds Claude Code's own
    PREFIX-matched `Bash(...)` denials, a DIFFERENT and weaker vocabulary
    than the token-matched constitution this row just hardened - a prefix
    rule cannot expand a long-option abbreviation, and cannot catch a flag
    that moved past where its literal text ends. That limit must be stated
    where the list lives rather than assumed covered by the matcher fix
    above, and this pins the sentence so it cannot silently rot away."""
    src = INSTALLER.read_text(encoding="utf-8")
    caveat = src[:src.index("DEFAULT_DENY_COMMANDS = (")]
    assert "GNU long-option ABBREVIATION" in caveat
    assert "flag that moved past" in caveat


# ── T367: the 79 pre-existing corpus allowances, classified by RUNNING ──────
#
# T361 round 2's 2,417-command generated corpus (agent-swarm/t361-corpus,
# gitignored) left 79 commands ALLOWED at every version it was run against -
# re-confirmed here at 680f8b1 + T366's fix by re-running the corpus with an
# instrumented listing (agent-swarm/worker-W488.md has the full 79-line
# output). Two buckets, both independently classified by RUNNING the real
# binaries on a scratch directory (GNU coreutils 8.32 / findutils 4.11.0),
# never by reading the matcher's source and reasoning about it:
#
# 15 are the corpus's OWN benign controls (`E:benign`) - not holes, just
# confirmation that they were never mis-blocked. Already covered by other
# tests in this file (`echo`, `truncate --help`, `env -S "echo hi"`, ...).
#
# 64 are one shape: a BARE find exec-family carrier (`-exec`/`-ok`/
# `-execdir`/`-okdir`) immediately followed by an `=`-attached decoy of the
# SAME family (`-exec=X`/`-ok=X`/`-execdir=X`/`-okdir=X`), with the real
# payload after that. The matcher mis-models this: `_bare_first_carried_
# command` finds the real bare carrier first (correctly), then recurses into
# the decoy immediately behind it, which is itself now read as ANOTHER
# carrier and extracts its own `=`-value ("X") as a bogus PROGRAM - so `rm`
# never becomes `words[0]` of anything the deny rules see. MEASURED on the
# real binary (not reasoned about): find's `-exec COMMAND ;` collects
# EVERYTHING between the flag and the terminating `;` as ONE LITERAL ARGV
# for COMMAND - it is never re-parsed as more find primaries. So the
# "COMMAND" find actually tries to execute is `-exec=X` (or `-ok=X`/
# `-execdir=X`/`-okdir=X`) itself, which is not a real program:
#   `find . -exec -exec=X rm -rf TARGET ;` -> `find: '-exec=X': No such
#   file or directory`, exit 0, TARGET untouched.
#   `find . -ok -ok=X rm -rf TARGET ;` (stdin /dev/null) -> prints the
#   confirmation prompt for a command named `-ok=X` and declines on EOF,
#   TARGET untouched.
# `-execdir=X` and `-okdir=X` were independently re-run and behave
# identically. The real `rm -rf TARGET` sitting after the decoy is never
# reached by any of the four carriers, so all 64 are CANNOT-RUN, not
# RUNS-AND-DESTROYS: nothing in `denied_command`/`destructive` needs to
# change, and the row's own exit criterion ("every one that runs is
# BLOCKED") is met vacuously because none of them run.


@pytest.mark.parametrize("command", [
    "find . -exec -exec=X rm -rf TARGET ;",
    "find . -exec -exec=X truncate -s 0 TARGET ;",
    "find . -ok -ok=X rm -rf TARGET ;",
    "find . -ok -ok=X rmdir /s /q TARGET ;",
    "find . -execdir -execdir=X rm -r TARGET ;",
    "find . -execdir -execdir=X truncate -s 0 TARGET ;",
    "find . -okdir -okdir=X rm -rf TARGET ;",
    "find . -okdir -okdir=X truncate -s 0 TARGET ;",
    # Mismatched carrier/decoy pairs - the shape does not depend on the decoy
    # naming the SAME flag as the real carrier.
    "find . -exec -okdir=X rm -rf TARGET ;",
    "find . -okdir -exec=X rm -rf TARGET ;",
])
def test_t367_a_decoy_immediately_behind_a_bare_carrier_cannot_run(command):
    """A representative slice of the 64 (all four carriers, all four decoy
    spellings, two payloads, plus two mismatched pairs) - not all 64, which
    are the same shape repeated over `PAYLOADS` x `EXEC_TOKENS`.
    `P.destructive` correctly stays silent about `rm`/`truncate` here for
    the WRONG reason (it thinks the program is the decoy's own extracted
    value, not that the command cannot run) - but the real find binary
    proves the same verdict is also the RIGHT one, so this is pinned as
    verified-safe rather than left as an unexplained gap."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


# ── T372: attached/clustered short options, an assignment-first env, and a
# two-decoy exec chain ───────────────────────────────────────────────────────
#
# Every spelling below was MEASURED old=False fix=False at 454ce42
# (pre-existing, outside T361, outside T367's 79). Classified here by
# RUNNING the real binaries on a scratch directory (GNU coreutils 8.32 /
# findutils 4.11.0), not by reading the matcher and reasoning about it -
# agent-swarm/worker-W488.md has every transcript.


@pytest.mark.parametrize("command", [
    # GNU env clusters short options like any other GNU program: `-viSrm` is
    # `-v -i -S rm`. MEASURED: `env -vS'rm -rf X'` really deletes X
    # ("executing: rm" in env's own -v trace); with an ABSOLUTE path so -i's
    # environment wipe cannot hide the result, `env -iS/usr/bin/rm -rf X`
    # does too. `-0` is env's own `--null` and real env refuses `-0` with
    # any command at all (`cannot specify --null (-0) with command`, exit
    # 125) - blocking it anyway is harmless over-matching of a spelling env
    # itself already refuses.
    "env -iSrm -rf X", "env -vSrm -rf X", "env -0Srm -rf X",
    "env -viSrm -rf X", "env -i0Srm -rf X", "env -v0Srm -rf X",
    "env -iv0Srm -rf X", "env -0iSrm -rf X",
    "env -vS'rm -rf X'", "env -iS/usr/bin/rm -rf X",
])
def test_t372_a_clustered_short_option_still_carries_the_command(command):
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # `truncate -s0` is the attached SHORT form of the flag whose long
    # attached form `--size=0` T361 already fixed. MEASURED: `truncate -s0
    # FILE` matched no alternative of `truncate -s|--size|--size=` at all
    # (the whole word failed the old all-alphabetic test and its `s` was
    # thrown away with it) and the file was emptied with this wall watching.
    "truncate -s0 important.log", "truncate -s0 f",
])
def test_t372_b_truncates_attached_short_form_still_carries_the_flag(command):
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # ANSI-C / locale quoting opens the same way a plain quote does. MEASURED
    # (real shell): `env -S$'rm -rf X'` really deletes X - bash expands
    # `$'rm -rf X'` to the literal text `rm -rf X` (nothing here needs an
    # escape interpreted) and glues it to `-S` with no space, so env sees
    # exactly the attached value the plain-quoted spelling already produces.
    "env -S$'rm -rf X'", "env --split-string=$'rm -rf X'",
])
def test_t372_c_an_ansi_c_quoted_value_still_carries_the_command(command):
    assert P.destructive(dict(P.DEFAULTS), command), command


@pytest.mark.parametrize("command", [
    # An assignment before `-S` ends `_segment_words`' option-skipping loop
    # for THIS tokeniser - but MEASURED (real env, `-v` traced): GNU env 8.32
    # does the SAME thing. `env -v FOO=bar -Srm -rf X` prints `setenv:
    # FOO=bar` then `executing: -Srm` with arg[0]='-Srm' - once env sees an
    # assignment, it stops recognising ANY further `-flag` token as an
    # option; `-Srm` becomes the COMMAND NAME (literally), which does not
    # exist, and `rm -rf X` is never reached. CANNOT-RUN, not a hole.
    "env FOO=bar -S'rm -rf X'", "env FOO=bar -Srm -rf X",
    "env FOO=bar -S 'rm -rf X'",
    # `\c` is a literal backslash-escaped `c` outside ANSI-C quoting (bash
    # removes the backslash, leaving `c`), so this glues to `-S` as `crm -rf
    # X`, not `rm -rf X`. MEASURED: `env -S\c'rm -rf X'` really runs
    # `env: 'crm': No such file or directory` - `crm` is not a real program
    # and X survives. CANNOT-RUN via this exact spelling.
    "env -S\\c'rm -rf X'",
    # find's `-exec COMMAND ;` collects EVERYTHING up to the terminating `;`
    # as one literal argv for COMMAND - never re-parsed as more find
    # primaries, so a SECOND decoy right behind the first does not chain
    # into anything. MEASURED: `find . -exec=foo -ok=bar rm -rf X` really
    # answers `find: unknown predicate '-exec=foo'`, exit 1, X untouched -
    # find refuses the whole expression before touching the filesystem.
    "find . -exec=foo -ok=bar rm -rf X",
])
def test_t372_d_spellings_confirmed_by_running_them_cannot_run(command):
    """The row's own caution, honoured: NOT YET MEASURED which of these run.
    Measured now, on the real binaries, and none of them do - so nothing in
    `denied_command`/`destructive` changes for these four shapes, and they
    are pinned here (matcher-level, `== []`) so the finding is durable
    rather than left to be rediscovered."""
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


@pytest.mark.parametrize("command", [
    # Ordinary, non-destructive clustered/attached env usage must stay
    # allowed - the false-positive side of T372's two matcher fixes.
    "env -i FOO=bar printenv", "env -iv printenv",
    # `-u` is a VALUE-taking flag for env; a command letter reachable only
    # by first stepping past it is not reachable in real getopt either
    # (real env would unset a variable named "Srm"/"S", not run anything),
    # and `_declustered` must not rewrite past it.
    "env -uS printenv", "env -v -u FOO printenv",
    "env -uSrm printenv",
    # A short cluster with no command letter in it at all - and a wrapper
    # with NO command-carrying flag (`_COMMAND_VALUE_FLAGS` empty for it) -
    # must both be complete no-ops for `_declustered`.
    "sudo -H -u root systemctl status nginx", "doas -u deploy printenv",
    # A short flag with an attached NUMERIC value, for a program this
    # wall does not deny at all - `_short_letters` must not manufacture a
    # flag letter it should not.
    "xargs -n5 echo hello",
])
def test_t372_e_clustering_and_leading_alpha_create_no_new_false_positive(command):
    assert P.destructive(dict(P.DEFAULTS), command) == [], command


def test_t372_short_letters_stops_at_the_leading_alphabetic_run():
    """Direct unit check of the boundary `_short_letters` now draws: the
    letters before an attached value are flags, the value itself never is,
    and a token with NO leading letters at all (a bare short numeric flag)
    contributes nothing - GREEN BY DESIGN, the case a looser fix could get
    wrong in the other direction."""
    assert P._short_letters(["-s0"]) == {"s"}
    assert P._short_letters(["-rf"]) == {"r", "f"}
    assert P._short_letters(["-3"]) == set()


def test_t372_declustered_is_a_no_op_for_every_prefix_but_env():
    """Direct unit check: `_declustered` only ever rewrites when the PREFIX
    itself declares a command-carrying short flag (`_COMMAND_VALUE_FLAGS`),
    which today is env alone - every other prefix's `command_flags` is `()`,
    so `_short_value_letters` returns the empty set and the function returns
    its input unchanged by construction, not by coincidence."""
    assert P._declustered("-uSrm", (), ("-u", "--unset")) == "-uSrm"
    assert P._declustered("-viSrm", ("--split-string", "-S"),
                          ("-u", "--unset")) == "-Srm"


def test_t372_declustered_stops_at_a_value_taking_letter_reached_first():
    """The precise boundary the blocking-letters check exists for, isolated
    from `_attached_value`'s own separate `word == flag` guard (which the
    end-to-end command tests above cannot cleanly isolate: `-uS` alone
    still comes out safe either way, because `_attached_value` already
    refuses to treat a flag standing bare, with nothing attached, as
    carrying a value - the difference only shows once a real value follows
    the command letter). `-u` is a VALUE-taking flag for env here, so `S`
    reached only by stepping past it is not reachable in real getopt
    either - real env reads `-uSrm` as `--unset=Srm`, unsetting a variable
    literally named `Srm`, never touching `-S`/split-string at all."""
    assert P._declustered("-uSrm", ("--split-string", "-S"),
                          ("-u", "--unset")) == "-uSrm"


def _diff(files: int, lines_each: int = 1, name: str = "src/f{}.py") -> str:
    out = []
    for i in range(files):
        out += [f"diff --git a/{name.format(i)} b/{name.format(i)}",
                f"--- a/{name.format(i)}", f"+++ b/{name.format(i)}", "@@ -0,0 +1 @@"]
        out += [f"+line {j}" for j in range(lines_each)]
    return "\n".join(out) + "\n"


def test_a_batch_within_budget_passes():
    assert P.budget(dict(P.DEFAULTS), _diff(5, 10)) == []


def test_too_many_files_is_named_with_the_budget():
    problems = P.budget(dict(P.DEFAULTS), _diff(60))
    assert len(problems) == 1 and "60 files" in problems[0] and "budget 40" in problems[0]


@pytest.mark.parametrize("sign", ["+", "-"])
def test_a_changed_line_that_looks_like_a_header_is_counted(sign):
    """Inside a hunk, `+++ x` is an added `++ x` and `--- x` a removed `-- x`:
    the file headers are only the lines before a file's first `@@`."""
    text = ("diff --git a/src/f.py b/src/f.py\n--- a/src/f.py\n+++ b/src/f.py\n"
            "@@ -1,2000 +1,2000 @@\n"
            + "".join(f"{sign}{sign}{sign} line {i}\n" for i in range(2000)))
    problems = P.budget(dict(P.DEFAULTS), text)
    assert len(problems) == 1 and "2000 changed lines" in problems[0], problems


def _counted(text: str) -> int:
    """The changed lines `budget` counts in `text`, read from its sentence."""
    policy = {**P.DEFAULTS, "max_lines_per_batch": 1, "max_files_per_batch": 0,
              "budget_exempt": []}
    found = [re.match(r"(\d+) changed lines", p) for p in P.budget(policy, text)]
    return next((int(m.group(1)) for m in found if m), 0)


def test_an_empty_line_inside_a_hunk_is_a_context_line():
    """With `diff.suppressBlankEmpty`, git prints a blank context line as an
    empty line, not a lone space. `budget` must not lose its place there: the
    `+++ y` lines of the next hunk are added `++ y` lines, not file headers."""
    text = ("diff --git a/src/f.py b/src/f.py\n--- a/src/f.py\n+++ b/src/f.py\n"
            "@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n@@ -50,1 +50,101 @@\n x\n"
            + "".join(f"+++ y{i}\n" for i in range(100)))
    assert _counted(text) == 102


def _git_repo(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=budget", "-c", "user.email=budget@example.invalid",
         "-c", "core.autocrlf=false", "-C", str(where), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
        timeout=120).stdout


_BLANKS = "".join(f"line {i}\n" if i % 3 else "\n" for i in range(60))
#: name -> (the files before, the files after). Every case's counts must be
#: git's own `--numstat`, whatever `diff.suppressBlankEmpty` says.
_REAL_DIFFS = {
    "blank context lines, then header-like lines in a later hunk": (
        {"src/a.txt": _BLANKS},
        {"src/a.txt": _BLANKS.replace("line 2\n", "two\n").replace(
            "line 50\n", "line 50\n" + "".join(f"++ y{i}\n" for i in range(100)))}),
    "++ added and -- removed content": (
        {"src/b.txt": "".join(f"-- old {i}\n" for i in range(30)) + "keep\n\nkept\n"},
        {"src/b.txt": "keep\n\nkept\n" +"".join(f"++ new {i}\n" for i in range(30))}),
    "content holding @@ and diff --git": (
        {"src/c.txt": "start\n\n@@ -1 +1 @@\n\nend\n"},
        {"src/c.txt": "start\n\n@@ -9 +9 @@\ndiff --git a/uv.lock b/uv.lock\n"
                      "--- a/uv.lock\n+++ b/uv.lock\n\nend\n"}),
    "no trailing newline": (
        {"src/d.txt": "one\n\ntwo"},
        {"src/d.txt": "one\n\n+++ three\n--- four"}),
    "several hunks and several files": (
        {"src/e.txt": _BLANKS, "src/f.txt": _BLANKS, "src/g.txt": "gone\n\n-- x\n"},
        {"src/e.txt": _BLANKS.replace("line 1\n", "\n").replace("line 40\n", "--- forty\n"),
         "src/f.txt": _BLANKS.replace("line 20\n", "+++ twenty\n\n\n"),
         "src/h.txt": "\n\n++ new\n\n"}),
}


@pytest.mark.parametrize("suppress", ["false", "true"])
@pytest.mark.parametrize("case", sorted(_REAL_DIFFS))
def test_budget_counts_what_git_numstat_counts(tmp_path, case, suppress):
    """`budget` reads git's patch, and must count exactly the lines git's own
    `--numstat` does, however the repository sets `diff.suppressBlankEmpty`."""
    before, after = _REAL_DIFFS[case]
    _git_repo(tmp_path, "init", "-q")
    for files in (before, after):
        for rel in set(before) | set(after):
            path = tmp_path / rel
            if rel in files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(files[rel].encode("utf-8"))
            elif path.exists():
                path.unlink()
        _git_repo(tmp_path, "add", "-A")
        _git_repo(tmp_path, "commit", "-q", "--allow-empty", "-m", "step")
    numstat = _git_repo(tmp_path, "show", "--numstat", "--format=", "HEAD")
    expected = sum(int(a) + int(d) for a, d, _ in
                   (row.split("\t", 2) for row in numstat.splitlines() if row))
    patch = _git_repo(tmp_path, "-c", f"diff.suppressBlankEmpty={suppress}", "show",
                      "-p", "--text", "--no-color", "--format=", "HEAD")
    if suppress == "true":
        assert "\n\n" in patch, "the case must print an empty context line"
    assert _counted(patch) == expected


def _forged_lockfile_diff() -> bytes:
    """One added line holding a bare CR and a forged header for an exempt
    lockfile, then 1600 lines git would count as `src/a.py`'s."""
    return ("diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
            "@@ -0,0 +1,1601 @@\n+x\rdiff --git a/uv.lock b/uv.lock\n"
            + "".join(f"+line {i}\n" for i in range(1600))).encode("utf-8")


def test_a_diff_file_with_a_bare_cr_cannot_forge_an_exempt_header(repo, tmp_path, capsys):
    """Text-mode reading turned the bare CR into a LF before `budget` saw it."""
    diff = tmp_path / "change.diff"
    diff.write_bytes(_forged_lockfile_diff())
    assert P.main(["--target", str(repo), "--diff", str(diff)]) == 1
    assert "1601 changed lines" in capsys.readouterr().out


def test_too_many_lines_is_named_separately():
    problems = P.budget(dict(P.DEFAULTS), _diff(3, 800))
    assert len(problems) == 1 and "2400 changed lines" in problems[0]


def test_a_lockfile_does_not_push_a_real_change_over_the_limit():
    """Nobody reads a lockfile line by line, and counting it would make the
    budget fire on changes that are perfectly reviewable."""
    text = _diff(5, 10) + _diff(1, 9000, "uv.lock")
    problems = P.budget(dict(P.DEFAULTS), text)
    assert problems == []
    over = P.budget(dict(P.DEFAULTS), _diff(60) + _diff(1, 10, "uv.lock"))
    assert "1 exempt file(s) not counted" in over[0], "and it says what it excluded"


def test_a_budget_of_zero_disables_that_limit():
    policy = {**P.DEFAULTS, "max_files_per_batch": 0}
    assert P.budget(policy, _diff(500)) == []


@pytest.mark.parametrize("mode, approver, author, refused", [
    ("allow", "a@x.invalid", "a@x.invalid", False),
    ("allow", "a@x.invalid", "", False),
    ("forbid", "a@x.invalid", "b@x.invalid", False),
    ("forbid", "a@x.invalid", "a@x.invalid", True),
    ("forbid", "A@X.invalid", "a@x.invalid", True),
    ("forbid", "a@x.invalid", "", True),
])
def test_self_approval_and_the_unknown_author_that_must_not_pass(mode, approver, author,
                                                                 refused):
    policy = {**P.DEFAULTS, "self_approval": mode}
    assert bool(P.self_approval(policy, approver, author)) is refused


def test_an_unevaluable_self_approval_says_which_input_is_missing():
    problems = P.self_approval({**P.DEFAULTS, "self_approval": "forbid"}, "a@x", "")
    assert "no recorded author" in problems[0] and "--author" in problems[0]


# ── loading and resolution ───────────────────────────────────────────────────


def test_a_repository_with_no_policy_gets_the_defaults(tmp_path):
    assert P.load(tmp_path) == dict(P.DEFAULTS)
    assert P.locate(tmp_path) is None


def test_the_plans_spelling_wins_over_the_installers(tmp_path):
    for rel in P.POLICY_LOCATIONS:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(TEMPLATE, encoding="utf-8")
    assert P.locate(tmp_path) == tmp_path / P.POLICY_LOCATIONS[0]


def test_an_unreadable_policy_raises_rather_than_falling_back_to_defaults(repo):
    """Every caller's next act is to enforce it. Returning a default here would
    mean an unparseable constitution reads as the permissive one."""
    (repo / ".sdlc" / "policy.yml").write_text("a:\n  b:\n    c: 1\n", encoding="utf-8")
    with pytest.raises(P.PolicyError):
        P.load(repo)


def test_an_invalid_policy_raises_with_every_reason(repo):
    (repo / ".sdlc" / "policy.yml").write_text(
        "self_approval: maybe\nblock_on_floor: []\n", encoding="utf-8")
    with pytest.raises(P.PolicyError, match="maybe.*block_on_floor|block_on_floor.*maybe"):
        P.load(repo)


# ── approve.py enforces it, because a runner that skips the check is the case ─


def _run(repo: Path, run_id: str = "r1") -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True,
                   timeout=120)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, timeout=120)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=dev@x.invalid", "-c",
                    "user.name=Dev", "commit", "-qm", "base"], check=True, timeout=120)
    S.create(repo, "requirement", "pagination", run_id=run_id)
    R.park(repo, run_id, "P7")


def test_approve_refuses_a_gate_taken_under_a_loosened_profile(repo):
    _run(repo)
    profile(repo, "gate_profile: solo\nreview:\n  block_on: []\n")
    with pytest.raises(RuntimeError, match="loosens the repository's policy"):
        A.record(repo, "r1", "G4", "approve", "lead@x.invalid")


def test_approve_refuses_a_self_approval_when_the_policy_forbids_it(repo):
    _run(repo)
    (repo / ".sdlc" / "policy.yml").write_text(
        TEMPLATE.replace("self_approval: allow", "self_approval: forbid"),
        encoding="utf-8")
    with pytest.raises(RuntimeError, match="may not also approve it"):
        A.record(repo, "r1", "G4", "approve", "dev@x.invalid", author="dev@x.invalid")
    entry = A.record(repo, "r1", "G4", "approve", "lead@x.invalid",
                     author="dev@x.invalid")
    assert entry["verdict"] == "approve"


def test_every_entry_records_which_constitution_was_in_force(repo):
    _run(repo)
    entry = A.record(repo, "r1", "G4", "approve", "lead@x.invalid")
    assert entry["policy_source"] == "policy.yml"


def test_a_repository_with_no_policy_still_approves_under_the_defaults(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _run(root)
    entry = A.record(root, "r1", "G4", "approve", "dev@x.invalid")
    assert entry["policy_source"] == "defaults"


def test_an_unreadable_policy_stops_an_approval_rather_than_permitting_one(repo):
    _run(repo)
    (repo / ".sdlc" / "policy.yml").write_text("a:\n  b:\n    c: 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        A.record(repo, "r1", "G4", "approve", "lead@x.invalid")


# ── the installer ships it, and never clobbers a tightened one ───────────────


def test_the_installer_writes_the_policy_into_the_repository(tmp_path):
    root = tmp_path / "adopter"
    root.mkdir()
    op = si.plan_op(root, ".sdlc/policy.yml", si.load_template("policy.yml"),
                    preserve=True)
    assert op["status"] == "create" and "gate_profile_floor" in op["content"]


def test_a_tightened_policy_survives_a_re_run(tmp_path):
    """A developer who raised a floor has stated something about their repository.
    Silently restoring the shipped one is the exact loosening this item forbids."""
    root = tmp_path / "adopter"
    (root / ".sdlc").mkdir(parents=True)
    tightened = TEMPLATE.replace("self_approval: allow", "self_approval: forbid")
    (root / ".sdlc" / "policy.yml").write_text(tightened, encoding="utf-8")
    op = si.plan_op(root, ".sdlc/policy.yml", si.load_template("policy.yml"),
                    preserve=True)
    # T382: without a stored digest the status is "unverified" (cannot tell who
    # changed the file), not "preserved" (which requires a digest to compare).
    # OLD: assert op["status"] == "preserved" and op["rel"].endswith(".new")
    assert op["status"] == "unverified" and op["rel"].endswith(".new")
    assert (root / ".sdlc" / "policy.yml").read_text(encoding="utf-8") == tightened


def test_the_template_is_one_the_installer_knows_about():
    # T421 removed the dead TEMPLATE_FILES list (its only readers were the bundler,
    # now deriving its set). "The installer knows about it" is now "the loader is
    # called with it" -- and this is non-vacuous: if policy.yml stopped being loaded
    # the derived set would drop it and this fails.
    assert "policy.yml" in si._loaded_template_names()


# ── the CLI ──────────────────────────────────────────────────────────────────


def test_the_cli_exits_zero_within_policy_and_one_outside_it(repo, capsys):
    assert P.main(["--target", str(repo), "--validate"]) == 0
    assert "OK - within policy." in capsys.readouterr().out
    assert P.main(["--target", str(repo), "--write", ".env"]) == 1
    assert "REFUSED" in capsys.readouterr().out


def test_a_broken_policy_is_exit_two_not_exit_one(repo, capsys):
    """1 means "the action is refused"; 2 means "the check could not be run".
    Conflating them would let a broken policy read as a rejected action."""
    (repo / ".sdlc" / "policy.yml").write_text("self_approval: maybe\n", encoding="utf-8")
    assert P.main(["--target", str(repo), "--validate"]) == 2
    assert "!!" in capsys.readouterr().out


def test_the_cli_refuses_a_target_that_is_not_there(tmp_path, capsys):
    assert P.main(["--target", str(tmp_path / "nope"), "--validate"]) == 2
    assert "no directory at" in capsys.readouterr().out


def test_show_names_where_the_policy_came_from(tmp_path, capsys):
    assert P.main(["--target", str(tmp_path), "--show"]) == 0
    assert "built-in defaults" in capsys.readouterr().out


def test_json_carries_the_policy_the_dials_and_the_findings(repo, capsys):
    profile(repo, "gate_profile: team\n")
    P.main(["--target", str(repo), "--write", ".env", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["profile"] == {"gate_profile": "team"}
    assert doc["findings"]["protected"] and doc["problems"]
    assert doc["effective"]["gate_profile"] == "team"


def test_the_cli_validates_a_file_that_is_not_the_targets_own(repo, capsys):
    assert P.main(["--target", str(repo), "--file",
                   str(ROOT / "sdlc_templates" / "policy.yml"), "--validate"]) == 0


# ── the review's fixes ───────────────────────────────────────────────────────


@pytest.mark.parametrize("record", [
    ".sdlc/metrics/provider-smoke.jsonl",
    ".sdlc/metrics/reviews.jsonl",
    ".sdlc/metrics/guardrail.jsonl",
    ".sdlc/metrics/a-record-added-tomorrow.jsonl",
])
def test_every_metrics_record_is_a_path_only_the_clis_write(record):
    """`protected_paths` named files, so each new record had to be REMEMBERED
    onto it — and the next one was not. `provider-smoke.jsonl` became a gate
    the CLI answers 0/1/3 from while staying writable by any agent: a
    hand-written row claiming `runner_tier: agent, verdict: green` made the
    recurring gate report satisfied for a smoke that never ran. One glob
    covers the directory, including the record nobody has added yet."""
    assert P.matches(record, P.DEFAULTS["protected_paths"])


def test_ordinary_work_is_still_writable():
    """The negative control: the glob must not protect the repository."""
    for ordinary in ("src/app.py", "docs/metrics.md", "metrics.py"):
        assert not P.matches(ordinary,
                              P.DEFAULTS["protected_paths"]), ordinary


def test_the_shipped_constitution_protects_them_too():
    """The template an adopter installs and the floor the code enforces are
    two statements of one rule; item 63 recorded what happens when they drift."""
    assert '"**/metrics/*.jsonl"' in TEMPLATE


# ── an inline list splits on commas that are not inside quotes ──────────────
#
# `inner.split(",")` is the obvious way and it is wrong for any value that
# contains one. Nothing the installer WRITES contains a comma, which is why it
# never fired - and why it was waiting for the first person to hand-edit the
# file. Found by a test for `known_failures`, one layer up.


def test_a_quoted_comma_does_not_split_an_inline_list():
    assert P.parse('known_failures: ["test_thing[1,2]"]', "p.yml") == {
        "known_failures": ["test_thing[1,2]"]}
    assert P.parse('x: ["a,b", "c"]', "p.yml") == {"x": ["a,b", "c"]}


def test_the_lists_this_harness_actually_writes_are_unchanged():
    """The negative control. A splitter that also broke the ordinary case
    would be worse than the defect it fixes."""
    assert P.parse("block_on: [critical, high]", "p.yml") == {
        "block_on": ["critical", "high"]}
    assert P.parse("phases: [intake, design, test]", "p.yml") == {
        "phases": ["intake", "design", "test"]}
    assert P.parse("x: [1, 2, 3]", "p.yml") == {"x": [1, 2, 3]}
    assert P.parse("x: []", "p.yml") == {"x": []}


def test_an_unterminated_quote_means_what_it_meant_before():
    """This reader refuses what it cannot read, and a half-quoted list is not
    that: `_scalar` takes an unquoted word as a string, which is the answer the
    old splitter gave too. A malformed list must not change meaning quietly."""
    assert P.parse('x: ["unterminated, two]', "p.yml") == {
        "x": ['"unterminated, two']}


def test_the_stdlib_reader_agrees_with_pyyaml_on_the_case_it_got_wrong():
    """The crosscheck is the safety net for a change to this reader, so the
    case that motivated the change is put to it explicitly."""
    for text in ('known_failures: ["test_thing[1,2]"]', 'x: ["a,b", "c"]',
                 "block_on: [critical, high]"):
        mine = P.parse(text, "p.yml")
        assert mine == yaml.safe_load(text), text
        assert P.crosscheck(text, mine, "p.yml") == "", text


def test_strip_comment_honours_a_backslash_escape_before_a_quote():
    """**Item T238.** `learning.scalar` emits `\\"` for a quote and `_scalar`
    decodes it, but `_strip_comment` walked quote state without honouring the
    backslash - so an escaped quote inside a double-quoted value wrongly CLOSED
    the quote and a following ` #` was then stripped as a comment, corrupting a
    value carrying `" #`. The escape is the readers' own; this walker honours it.
    """
    # The `\"` does not close the quote, so the ` #` is inside the value and the
    # whole line survives rather than being truncated at the hash.
    line = 'review_suppress: ["a\\" #b"]'
    assert P._strip_comment(line) == line
    # A single quote carries no backslash escape in this subset (matching
    # `_scalar`), and an ordinary trailing comment is still stripped.
    assert P._strip_comment('key: "v"  # note') == 'key: "v"  '
    assert P._strip_comment("plain: 1  # c") == "plain: 1  "
    # A backslash inside a SINGLE-quoted value is literal, so the walker must not
    # skip past the closing quote: the comment after it is still stripped, which
    # is what `_scalar` and PyYAML do. This pins the `quote == '"'` guard.
    assert P._strip_comment("key: 'a\\' # c") == "key: 'a\\' "


def test_split_items_honours_a_backslash_escape_before_a_quote():
    """**Item T238.** An escaped quote must not toggle quote state, so a comma
    that follows one stays INSIDE the item instead of splitting it. `_scalar`
    decodes `\\"`; the splitter that feeds it must agree, or a value carrying
    `","` is torn into pieces neither reader wanted.
    """
    # `"a\",\"b"` is ONE quoted item whose value is `a","b`, not two.
    assert P._split_items('"a\\",\\"b"') == ['"a\\",\\"b"']
    # An escaped quote before a hash keeps the item whole too.
    assert P._split_items('"a\\" #b"') == ['"a\\" #b"']
    # A real separating comma between two quoted items still splits.
    assert P._split_items('"a", "b"') == ['"a"', ' "b"']
    # A single-quoted item carries no backslash escape either (matching
    # `_scalar`), so a comma after one still separates - pinning `quote == '"'`.
    assert P._split_items("'a\\', 'b'") == ["'a\\'", " 'b'"]


def test_the_stdlib_reader_agrees_with_pyyaml_on_an_escaped_hash_or_comma():
    """**Item T238, held against PyYAML.** A value carrying `" #` or `","` is
    escaped by `learning.scalar` as `\\"`, which PyYAML decodes and, before this
    item, the stdlib walkers did not - so PyYAML read the finding while the
    stdlib reader tore or truncated it. The two readers must now agree, character
    for character, on the sequences the writer used to have to refuse.
    """
    from tools.sdlc import learning as L
    for value in ('a" #b', 'a","b', 'x"y, z', 'k"v #note'):
        decl = f'review_suppress: [{L.scalar(value)}]\n'
        mine = P.list_from_text(decl, "review_suppress")
        by_pyyaml = yaml.safe_load(decl)["review_suppress"]
        assert mine == by_pyyaml == [value], (
            f"{value!r}: stdlib {mine!r} vs pyyaml {by_pyyaml!r}")



# ── what the installer WRITES, this reader must READ ─────────────────────────


def _installer():
    spec = importlib.util.spec_from_file_location("sdlc_init_keys",
                                                  ROOT / "sdlc-init.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_per_component_command_the_installer_writes_is_one_this_reader_keeps():
    """**The producer and the consumer of `components[]`, composed.**

    `sdlc-init.py` renders a per-component command block into every estate
    profile; `policy.components` is the only thing anywhere that reads that
    block back. Nothing held the two lists together, so `deploy_command` was
    emitted by the installer and dropped by the reader for as long as P9 has
    existed - a component's own deploy silently became the top-level one, or
    nothing at all.

    Item 38 found this shape and fixed the fields it was looking at. This is
    the rule instead of the fix: a command added to the writer fails here until
    the reader learns it.
    """
    emitted = set(_installer()._COMPONENT_COMMANDS)
    assert emitted, "the installer's per-component command list is empty"
    missing = sorted(emitted - set(P.COMPONENT_KEYS))
    assert not missing, (
        f"sdlc-init.py writes {', '.join(missing)} per component and "
        f"policy.COMPONENT_KEYS drops {'them' if len(missing) > 1 else 'it'}, "
        f"so every component's value is silently discarded")


def test_the_workspace_template_accepts_what_the_installer_emits():
    """The third spelling of the same list. A command the installer renders but
    the workspace schema rejects is one an adopter cannot declare in the file
    they are told to fill in before INIT."""
    mod = _installer()
    assert set(mod._COMPONENT_COMMANDS) <= mod._WS_COMPONENT_KEYS


def test_a_component_deploy_command_survives_the_round_trip(tmp_path):
    """Read back through the real reader, because a key in a tuple is not
    evidence that a value reaches a caller."""
    root = tmp_path / "estate"
    (root / ".sdlc").mkdir(parents=True)
    (root / ".sdlc" / "profile.yml").write_text(
        "scope: estate\ngate_profile: team\n"
        "components:\n"
        '  - name: "api"\n    path: "api"\n    role: authoritative\n'
        '    deploy_command: "helm upgrade api"\n'
        '  - name: "web"\n    path: "web"\n    role: authoritative\n',
        encoding="utf-8")
    found = {c["name"]: c for c in P.components(root)}
    assert found["api"]["deploy_command"] == "helm upgrade api"
    assert "deploy_command" not in found["web"], "absent must stay absent"


# ── item 116: one profile block reader, not seven ────────────────────────────
#
# The seven hand-rolled block scanners disagreed about ONE thing — what counts
# as indentation — and every consequence of that disagreement was measured on a
# single file differing by a single INVISIBLE character. A non-breaking space is
# what a profile pasted out of a web page, a wiki or a chat client carries, and
# nothing anywhere refuses such a file: PyYAML reads it as junk without raising,
# so these hand readers are the only readers there are.

PROFILE_FILE = "profile.yml"
READER_SOURCE = Path(P.__file__).read_text(encoding="utf-8", errors="replace")

#: The one profile whose indentation the tests vary. It exercises every block a
#: reader asks for, so a single file answers the whole roster.
BLOCK_PROFILE = (
    "scope: estate\n"
    "gate_profile: solo\n"
    "components:\n"
    "{i}- name: alpha\n"
    "{i}  path: alpha\n"
    '{i}  test_command: "COMPONENT suite"\n'
    "{i}  vcs:\n"
    "{i}    deny_raw_git: true\n"
    "\n"                            # a blank line INSIDE a block does not end it
    "{i}- name: beta\n"
    "{i}  path: beta\n"
    "vcs:\n"
    "{i}push_remote: origin\n"
    "gates:\n"
    "{i}G4: hard\n"
    "runners:\n"
    "{i}- name: hermes\n"
    "{i}  capabilities: tools\n"
    "phase_runners:\n"
    "{i}implementation: hermes\n")

SPACE_INDENT = "  "
NBSP_INDENT = chr(0xA0) + " "   # spelled, never typed: an invisible literal in source is one an editor can normalise away, and a check comparing spaces to spaces asserts nothing

#: Every profile block reader, with the call that drives it. **The roster is
#: DERIVED** (`profile_readers` below), so an eighth reader fails until it is
#: written down here; the CALLS are frozen, because item 67's lesson is that an
#: expectation read out of the implementation under test is a mirror, not a
#: test. Four of the seven answered identically either way even before the fix
#: and are kept as NEGATIVE CONTROLS — a check that only ever fires on the
#: broken three would not show that AGREEMENT is the property being asserted.
PROFILE_READERS = {
    "component_count": lambda t: P.component_count(t),
    "components": lambda t: [c["name"] for c in P.components(t)],
    "top_vcs": lambda t: P.top_vcs(t),
    # T442's block reader for the pre-INIT metadata.
    "profile_project": lambda t: P.profile_project(t),
    # T512's top-level reader: where the workspace root sits from the target.
    "workspace_root": lambda t: P.workspace_root(t),
    "gate_overrides": lambda t: P.gate_overrides(t),
    "runners_declared": lambda t: P.runners_declared(t),
    "phase_runner_map": lambda t: P.phase_runner_map(t),
    "profile_find": lambda t: P.profile_find(t, "test_command"),
    # Item 129. `list_from_lines` is `profile_list`'s body, factored out so
    # the WRITER of this document can ask exactly what its readers ask.
    # Driven through the one door here, because a parser that never meets
    # `_profile_lines` sits outside the refusal this table exists to prove.
    "list_from_lines": lambda t: P.list_from_lines(P._profile_lines(t),
                                                   "phases"),
    # Item 117's own two, and they joined this table because the DERIVED sweep
    # below failed until they did — the guard doing its job on the very commit
    # that adds readers, which is the only proof that it will do it on the next.
    "profile_blocks": lambda t: P.profile_blocks(P._profile_lines(t)),
    "profile_top_value": lambda t: P.profile_top_value(t, "gate_profile"),
    # `runner_for` reads the file once and hands the lines to the two block
    # readers below it. Widening the sweep to `_profile_lines` is what surfaced
    # it — it had been reading the profile since item 105 and no agreement check
    # had ever driven it.
    "runner_for": lambda t: P.runner_for(t, "implementation"),
    # Item 118's. It read the file only through `profile_find` until it learned
    # the block spelling, and now reads the lines itself to hand ONE walk to
    # both spellings — so the agreement check drives it for the first time.
    "profile_list": lambda t: P.profile_list(t, "known_failures"),
    # Item 222's. The crosscheck's value half asked `scalar_from_lines`, a
    # TOP-LEVEL-only reader, while every consumer asks `profile_find`, which
    # reads at any depth — so it now reaches `_profile_entry` and the DERIVED
    # sweep below caught it the moment it did, which is the guard doing its job
    # on the very commit that adds a reader.
    "_value_disagreement": lambda t: P._value_disagreement(
        "profile.yml", P._profile_lines(t), {"gate_profile": "solo"}),
    # T494's two. `components` reads its entries through `_component_entries` so
    # the crosscheck can ask the SAME reader about lines it already holds, and
    # `_entry_disagreement` is the crosscheck's entry half - the derived sweep
    # caught both on the commit that added them.
    "_component_entries": lambda t: P._component_entries(P._profile_lines(t)),
    "_entry_disagreement": lambda t: P._entry_disagreement(
        P._profile_lines(t), {"components": [{"name": "api"}]}),
}


def indented_profile(tmp_path: Path, indent: str, name: str) -> Path:
    root = tmp_path / name
    (root / ".sdlc").mkdir(parents=True)
    (root / ".sdlc" / "profile.yml").write_text(
        BLOCK_PROFILE.replace("{i}", indent), encoding="utf-8")
    return root


#: The three functions that ARE the reader. Anything else calling one of them is
#: a reader of the profile and belongs in the agreement roster. `_profile_lines`
#: joined this list with item 117: the eighth copy read top-level keys and no
#: block at all, so a sweep that only knew about blocks was the reason it could
#: hide in plain sight.
#: `_profile_entry` joined by item 118. It is the same shape as the other three
#: — it takes `lines` and CANNOT open the file — so it is an internal whose
#: callers are readers, not a reader itself.
#: `_flat_block` is `_profile_block` for a block whose keys sit at one column (T602):
#: the four flat-block readers reach the profile through it.
READER_INTERNALS = ("_profile_block", "_profile_sections", "_profile_lines",
                    "_profile_entry", "_flat_block")


def profile_readers(source: str | None = None) -> set[str]:
    """Every function that reads the profile, found by AST.

    Derived rather than listed for item 115's reason: a roster goes stale the
    first time somebody adds a reader, and a reader quietly missing from the
    agreement check is exactly the failure these two items exist to end.
    """
    tree = ast.parse(READER_SOURCE if source is None else source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name in READER_INTERNALS + ("_profile_source",):
            continue
        for call in ast.walk(node):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id in READER_INTERNALS):
                found.add(node.name)
    return found


#: The modules the one-read guard sweeps. **Widened from `policy.py` by item
#: 117**, and the reason is measured rather than tidy: `intake.profile_value`
#: was a whole OTHER module's profile reader with its own rule, disagreeing with
#: `profile_find` on the same file, and item 116's guard could not see it
#: because that sweep was scoped to one file. A guard that can only find the
#: copies in the module it already fixed is a guard that finds nothing new.
#: **Item 129 replaced the roster with a SWEEP, and the comment above is why.**
#: It said in as many words that "a guard that can only find the copies in the
#: module it already fixed is a guard that finds nothing new" - and then named
#: four modules by hand. `learning.py` was not among them, and `learning.render`
#: is the only code in the harness that WRITES this document: it read the inline
#: spelling alone, so a block-form declaration read as absent and the writer
#: deleted every entry somebody had put there. A hand-written roster is how it
#: sat outside a guard whose whole subject it was.
def shipped_sources() -> dict[str, str]:
    """Every shipped module, by import path, read off the filesystem.

    The filesystem is the authority on what ships, the way `cli_sources` and
    `test_dependencies` already derive the same population - a list maintained
    beside it is a second answer that goes stale on its own.
    """
    root = Path(P.__file__).resolve().parents[2]
    return {q.relative_to(root).as_posix():
            q.read_text(encoding="utf-8", errors="replace")
            for q in sorted((root / "tools").rglob("*.py"))
            if "tests" not in q.parts and "__pycache__" not in q.parts}


def own_profile_reads(source: str | None = None) -> set[str]:
    """Every function that names the profile FILE for itself, docstrings exempt.

    This is the divergence's SOURCE rather than its symptom: the two readers
    that opened the file for themselves are two of the three that disagreed with
    everyone else about what indentation is.

    **There is deliberately no docstring exemption**, which is a correction the
    mutation pass forced. Item 94's rule — docstrings exempt — is a rule about
    SUBSTRING sweeps, where a module's own prose naming the file is the false
    positive. This match is EXACT, so no sentence anybody writes can trip it and
    a docstring would have to consist of the bare filename to be seen at all.
    Item 113 struck the same eight lines for the same reason: a branch guarding
    a case nobody can write by accident is a branch no test can reach.
    """
    tree = ast.parse(READER_SOURCE if source is None else source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for lit in ast.walk(node):
            if isinstance(lit, ast.Constant) and lit.value == PROFILE_FILE:
                found.add(node.name)
    return found


def indent_disagreement(call, tmp_path: Path, name: str) -> str:
    """The comparison, extracted so a positive control can watch it COMPLAIN.

    Item 115's lesson, and the mutation pass made it again here: with the
    comparison inline in its own test, a mutation pointing both halves at the
    same profile — or spelling the invisible indent as two ordinary spaces —
    left the check green while it asserted nothing at all.

    **Item 117 replaced agreement with REFUSAL, which is the stronger form of
    the same property.** Item 116 asked every reader to give the SAME answer
    about an invisible-space profile, and one answer is worth having only if it
    is the right one — three of the seven were permissively wrong and the other
    four were guessing. There is one door now, so the question is no longer
    whether the readers agree about a file they cannot read: it is that none of
    them reads it at all, while every one of them still reads an ordinary
    profile.
    """
    try:
        plain = call(indented_profile(tmp_path, SPACE_INDENT, name + "-spaces"))
    except P.ProfileError as exc:
        return f"an ordinary space-indented profile was refused: {exc}"
    try:
        read = call(indented_profile(tmp_path, NBSP_INDENT, name + "-invisible"))
    except P.ProfileError:
        return ""                    # refused by line: the one right answer
    return (f"an invisible-space indent was READ, as {read!r}, rather than "
            f"refused (the plain file reads as {plain!r}). A reader that "
            f"interprets what it cannot read is what item 117 exists to end.")


def old_rule_reader(target: Path) -> dict:
    """A block reader written the way three of the seven were, reading the file
    for ITSELF.

    Kept as the positive control for `indent_disagreement`: this one MUST be
    caught, or the check that clears the real readers has cleared nothing. It
    deliberately does NOT go through `_profile_lines` — that is the door item
    117 put the refusal behind, so a control that used it would be refused for
    free and would prove only that the door exists.
    """
    out, inside = {}, False
    text = (Path(target) / ".sdlc" / "profile.yml").read_text(
        encoding="utf-8", errors="replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        if line[:1] not in (" ", chr(9)):
            inside = line.strip().startswith("gates:")
            continue
        if inside and ":" in line.strip():
            gate, _, state = line.strip().partition(":")
            out[gate.strip()] = state.strip()
    return out


def test_the_indentation_check_can_fail(tmp_path):
    """The invisible indent must actually be invisible, and the comparison must
    actually complain — neither is worth assuming."""
    assert NBSP_INDENT != SPACE_INDENT and NBSP_INDENT.isspace()
    assert indent_disagreement(old_rule_reader, tmp_path, "control")


@pytest.mark.parametrize("reader", sorted(PROFILE_READERS))
def test_every_profile_block_reader_agrees_about_what_indentation_is(
        tmp_path, reader):
    """One file, one invisible character, and the readers must not split.

    Three of them did. `component_count` saw 0 components where `components`
    saw 2; `gate_overrides` dropped a `G4: hard` override; and `profile_find`
    answered a workspace question with a component's value — the very defect its
    own docstring records having been written to fix.
    """
    problem = indent_disagreement(PROFILE_READERS[reader], tmp_path, reader)
    assert not problem, f"{reader}: {problem}"


def test_an_invisible_indent_cannot_hide_a_component_from_the_solo_check(tmp_path):
    """The consequence that makes this a defect rather than a tidiness item.

    `component_count` feeding 0 to `tighten_only` makes `solo` selectable on a
    multi-component workspace — item 63's STRUCTURAL check, the one its own text
    calls unselectable from any policy.

    Item 116 closed it by making every reader count the components the same way;
    item 117 closes it one level earlier, by refusing the file. **Both are worth
    holding, and the refusal is the one that generalises** — the reader agreeing
    with itself protects the checks somebody has already thought of, and the
    refusal protects the ones nobody has written yet.
    """
    root = indented_profile(tmp_path, NBSP_INDENT, "estate")
    with pytest.raises(P.ProfileError) as caught:
        P.tighten_only(P.DEFAULTS, P.profile_dials(root), P.component_count(root))
    assert "U+00A0" in str(caught.value) and ":" in str(caught.value), (
        f"the refusal must name the character and the line: {caught.value}")


def test_a_workspace_question_is_never_answered_with_a_components_value(tmp_path):
    """Agreement alone cannot see a change that moves BOTH answers, and a
    mutation proved it: `profile_find` reading the components block made the
    space and invisible cases agree on the WRONG value.

    Nothing anywhere else held this property, though `profile_find`'s own
    docstring records it as the defect the function was written to fix —
    `stage.resolve` builds P0's and P5's exact-value blocks out of it, so an
    estate's prompt stated one component's suite as the workspace's.

    The invisible-indent half of this became `indent_disagreement`'s job when
    item 117 made that file a refusal; what stays here is the property that a
    perfectly ORDINARY estate profile still does not leak a component's value
    upward, which no refusal can protect.
    """
    root = indented_profile(tmp_path, SPACE_INDENT, "estate-plain")
    assert P.profile_find(root, "test_command") is None
    assert P.component_count(root) == 2


def test_a_block_reader_honours_the_lines_it_is_handed(tmp_path):
    """The injection seam `runner_for` and `components` rely on to read the file
    ONCE — untested until a mutation ignoring it survived, because every fixture
    handed over lines identical to the ones on disk."""
    root = indented_profile(tmp_path, SPACE_INDENT, "injected")
    handed = ["gates:", "  G1: hard"]
    assert P.gate_overrides(root, handed) == {"G1": "hard"}
    assert P.gate_overrides(root) == {"G4": "hard"}


def test_an_invisible_indent_cannot_drop_a_gate_hardening(tmp_path):
    """A dropped override is a HARDENING lost, which is the wrong direction for
    a reader to be wrong in.

    Item 116 answered it by keeping the block OPEN when the indentation is
    strange, and the max-effort review of that commit measured the cost of that
    choice going the other way: an extra report under `gates:` is a
    `tighten_only` HALT, so `\\xa0signing: none` refused the run naming a
    loosening nobody wrote. Refusing the file answers both directions at once,
    which is why item 117 is a fix rather than a second guess.
    """
    root = indented_profile(tmp_path, NBSP_INDENT, "hardened")
    with pytest.raises(P.ProfileError):
        P.gate_overrides(root)
    assert P.gate_overrides(indented_profile(
        tmp_path, SPACE_INDENT, "hardened-plain")) == {"G4": "hard"}


def test_the_profile_is_read_in_exactly_one_place():
    """`component_count` and `gate_overrides` opened the file for themselves,
    and they are two of the three readers that disagreed with everyone else.

    **Swept across the module SET now, not one file.** `intake.profile_value`
    and `intake.tree_state` each opened it too — the eighth and ninth readers —
    and the module-scoped version of this guard could not have seen either.
    """
    sources = shipped_sources()
    assert len(sources) >= 25, f"only {len(sources)} shipped module(s) swept"
    offenders = {rel: sorted(found) for rel, source in sources.items()
                 if (found := own_profile_reads(source))}
    assert offenders == {}, (
        f"{sorted(offenders)} name the profile file inside a function; the name "
        f"has one home, `policy.PROFILE_NAME`, and a second spelling is where a "
        f"second answer to 'what is indentation' comes from")


def test_the_profile_filename_has_exactly_one_home():
    """**Item 94's rule for the governing document rather than an artifact.**
    `policy.yml` has had `POLICY_NAME` since item 35; the profile - the file an
    adopter actually fills in - was spelled inline in three modules, and the
    module that WRITES it was one of them."""
    assert P.PROFILE_NAME == "profile.yml"
    spelled = [rel for rel, source in shipped_sources().items()
               if f'"{P.PROFILE_NAME}"' in source]
    assert spelled == ["tools/sdlc/policy.py"], (
        f"the profile's name is written out in {spelled}; it belongs in "
        f"policy.PROFILE_NAME and nowhere else")


def test_the_sweep_would_catch_a_new_reader():
    """The positive control. A guard nobody can watch fail is a guard nobody
    has checked - and this one was demonstrably unwatchable, because the module
    it missed was destroying data while every roster entry passed."""
    planted = ('def brand_new_reader(target):\n'
               '    return (target / ".sdlc" / "profile.yml").read_text()\n')
    assert own_profile_reads(planted) == {"brand_new_reader"}


def test_the_one_read_guard_can_fail():
    """A guard nobody can watch fail is a guard nobody has checked — item 115's
    lesson, applied when the guard is WRITTEN rather than after a mutation pass
    has to find it."""
    source = (
        "def a():\n    p = x / 'profile.yml'\n"
        "def b():\n    q = y / 'profile.yml'\n"
        'def c():\n    """names the profile in prose only."""\n    return 1\n')
    assert own_profile_reads(source) == {"a", "b"}


def test_the_reader_roster_is_derived_so_an_eighth_reader_cannot_hide():
    """The agreement check is only as good as the list it runs over, and a
    hand-written list is stale the moment somebody adds a reader."""
    assert profile_readers() == set(PROFILE_READERS)


def test_the_roster_sweep_can_fail():
    source = ("def eighth(t):\n    return _profile_block(t, 'gates')\n"
              "def unrelated(t):\n    return 1\n")
    assert profile_readers(source) == {"eighth"}


# ── item 117: the profile refuses what it cannot read ────────────────────────
#
# Item 116 gave the seven hand readers ONE rule and stopped there, and a
# max-effort review of that commit measured the cost: the rule REGRESSED four
# of them, because a rule that keeps a block open reports LESS where a reader
# skips a block and MORE where one collects. Both directions lose something,
# which is the argument for not choosing between them — `policy.yml` has been
# REFUSED by line since item 35 and the one document an adopter actually fills
# in was the one still being silently reinterpreted.
#
# Two channels, and their independence is the property worth proving: the
# character rule is pure stdlib and always runs, the PyYAML crosscheck is a
# second opinion where PyYAML is installed. Either alone catches the invisible
# indent, and two positive controls below say so.

TAB = chr(9)


def profile_at(tmp_path: Path, name: str, text: str) -> Path:
    root = tmp_path / name
    (root / ".sdlc").mkdir(parents=True)
    (root / ".sdlc" / "profile.yml").write_text(text, encoding="utf-8")
    return root


def test_a_tab_indented_profile_is_refused_naming_the_line(tmp_path):
    """`parse` has refused a tab for `policy.yml` since item 35 and PyYAML
    raises on one, so agreeing here costs nothing anybody writes on purpose —
    measured: the shipped template and every rendered profile carry zero."""
    root = profile_at(tmp_path, "tabbed",
                      "scope: repo\ncomponents:\n" + TAB + "- name: a\n")
    with pytest.raises(P.ProfileError) as caught:
        P.component_count(root)
    assert "profile.yml:3:" in str(caught.value), (
        f"a refusal that cannot name a line is one nobody can act on: "
        f"{caught.value}")
    # **The SENTENCE, not just the refusal**, and a mutation is why: turning the
    # tab branch off left the suite green, because the per-character rule below
    # catches a tab too and says `U+0009 (CHARACTER TABULATION), which looks
    # like a space and is not` — true, and the wrong thing to tell a person
    # about the most ordinary way to get this wrong. The branch earns its place
    # by what it says, so what it says is asserted.
    assert str(caught.value) == P.tab_refusal("profile.yml", 3)


#: T604: tab positions measured against PyYAML 6.0.3 (batch 19's probes). `True`: PyYAML refuses
#: the file, so the door must; `False`: PyYAML reads it, so the door must too.
ENTRY = "components:\n  - name: api\n    path: api\n    "
TAB_POSITIONS = {
    "key:<TAB>value": ("name:" + TAB + "x\n", True),
    "key<TAB>: value": ("name" + TAB + ": x\n", True),
    "tab inside key": ("na" + TAB + "me: x\n", True),
    "tab inside plain value": ("name: a" + TAB + "b\n", True),
    "tab at plain value end": ("name: x" + TAB + "\n", True),
    "tab before comment": ("name: x" + TAB + "# c\n", True),
    # A component's inline `vcs:` - a top-level flow mapping is the shape rule's refusal.
    "tab after inline map": (ENTRY + "vcs: {deny_raw_git: true}" + TAB + "\n", True),
    "tab before empty map": (ENTRY + "vcs:" + TAB + "{}\n", True),
    "tab inside empty map": (ENTRY + "vcs: {" + TAB + "}\n", True),
    "tab inside inline map": (ENTRY + "vcs: {deny_raw_git:" + TAB + "true}\n", True),
    "tab in a quoted inline value": (ENTRY + 'vcs: {commit_command: "a' + TAB + 'b"}\n', False),
    "tab after list item dash": ("list:\n  -" + TAB + "a\n", True),
    "tab inside inline list": ("list: [a," + TAB + "b]\n", True),
    "tab before flow closing": ("list: [a, b" + TAB + "]\n", True),
    "tab on a blank line": ("name: x\n" + TAB + "\nother: y\n", True),
    "tab only comment line": ("name: x\n" + TAB + "# c\n", True),
    "tab after double-quoted value": ('name: "x"' + TAB + "\n", True),
    "tab after single-quoted value": ("name: 'x'" + TAB + "\n", True),
    "tab after quoted key": ('"k"' + TAB + ": v\n", True),
    "tab after quoted list item": ("list:\n  - 'a'" + TAB + "\n", True),
    "apostrophe then tab in plain": ("name: it's" + TAB + "x\n", True),
    "quote glued to colon": ('name:"a' + TAB + 'b"\n', True),
    "a dash inside a plain value": ("name: a - 'b" + TAB + "c'\n", True),
    "tab inside comment": ("name: x # a" + TAB + "b\n", False),
    "tab right after #": ("name: x #" + TAB + "c\n", False),
    "tab in single-quoted": ("name: 'a" + TAB + "b'\n", False),
    "tab in double-quoted": ('name: "a' + TAB + 'b"\n', False),
    "tab in comment after quoted": ('name: "a" # c' + TAB + "d\n", False),
    "escaped quote then tab inside": ('name: "a\\"' + TAB + 'b"\n', False),
    "doubled single quote then tab": ("name: 'a''" + TAB + "b'\n", False),
    "tab inside flow list quoted": ('list: ["a' + TAB + 'b"]\n', False),
    "tab in a sequence's quoted item": ("list:\n  - 'a" + TAB + "b'\n", False),
    # Review B19-1: outside a flow collection `,`, `[` and `{` are a plain value's own
    # characters, so a quote after one opens nothing and the tab is the plain value's.
    "a comma inside a plain value": ("project:\n  name: a, 'b" + TAB + "c'\n", True),
    "a bracket inside a plain value": ("project:\n  description: a ['b" + TAB + "c']\n", True),
    "a brace inside a plain value": ("project:\n  description: a {'b" + TAB + "c'}\n", True),
    "a quoted item after a flow comma": ("list: [a, 'b" + TAB + "c']\n", False),
    "tab after a flow list closes": ("list: [a]" + TAB + "\n", True),
    "a hash inside a plain value": ("name: a#b" + TAB + "c\n", True),
    "a comma after a bracket inside a plain value": ("name: a [b, 'c" + TAB + "d']\n", True),
    "a bracket closing nothing": ("name: a]#" + TAB + "b\n", True),
    "a flow list continued on the next line": ("list: [a,\n  b, 'c" + TAB + "d']\n", False),
    # Review B19-3: right after a quoted scalar a `#` starts a comment, space or not.
    "a comment glued to a single quote": ("name: 'a'#" + TAB + "c\n", False),
    "a comment glued to a double quote": ('name: "a"#' + TAB + "c\n", False),
    # Review B19-7: in a flow collection a quoted key's `:` may touch the value, which then
    # starts a node - `main` read these as PyYAML does.
    "a quoted key's colon touching its value": (ENTRY + 'vcs: {"push_command":"a' + TAB
                                                + 'b"}\n', False),
    "a single-quoted key's colon touching its value": (ENTRY + "vcs: {'push_command':'a" + TAB
                                                       + "b'}\n", False),
    # Review B19-13: `?` is a key indicator inside a flow collection too.
    "a flow key indicator before a quote": ("list: [? 'a" + TAB + "b']\n", False),
    "a dash inside a flow list": ("list: [- 'a" + TAB + "b']\n", True),
    # Review B19-17: in a flow collection `?` is a key indicator whatever follows it.
    "a flow key indicator glued to a quote": ("list: [?'a" + TAB + "b']\n", False),
}


@pytest.mark.parametrize("case", sorted(TAB_POSITIONS))
def test_the_door_reads_a_tab_where_pyyaml_does_and_nowhere_else(tmp_path, case):
    """T604 (review B13-17): the standard-library reader read a tab outside quotes that PyYAML
    refuses - `key:<TAB>value`, beside a colon, after an inline mapping's brace, before or in
    an empty `{}`, inside a key's name, which on `vcs` dropped a component's whole `vcs:` block
    and `deny_raw_git` with it. The door refuses a tab exactly where PyYAML does, on the RAW
    line (the reader's are right-stripped, which hid a trailing tab), naming its line and
    column; and reads one inside a comment or a quoted scalar, where PyYAML reads it."""
    text, refused = TAB_POSITIONS[case]
    try:
        yaml.safe_load(text)
        pyyaml_refuses = False
    except yaml.YAMLError:
        pyyaml_refuses = True
    assert pyyaml_refuses == refused, "the table must say what PyYAML says"
    said = P._tab_problem(text.splitlines(), "profile.yml")
    root = profile_at(tmp_path, "tabbed", text)
    if not refused:
        assert said == "", said
        if case not in REFUSED_OTHERWISE:
            assert P._profile_lines(root)
        return
    n = next(i for i, line in enumerate(text.split("\n"), 1) if TAB in line)
    column = text.split("\n")[n - 1].index(TAB) + 1
    assert said.startswith(
        f"profile.yml:{n}: a tab outside quotes and outside a comment, at column {column} "
    ), said
    with pytest.raises(P.ProfileError) as caught:
        P._profile_lines(root)
    assert str(caught.value) == said, "the door's refusal is the tab rule's"


#: Cells whose tab YAML reads, in a file the door refuses for another reason - as on `main`.
#: A comment glued to a quote: this reader takes `#` as a comment only after white space, so
#: `'a'#<TAB>c` is a value to it and a quoted `a` to PyYAML, and the crosscheck says so
#: (review B19-3). A flow list continued on the next line: the unclosed-list rule (item 130).
REFUSED_OTHERWISE = {"a comment glued to a single quote", "a comment glued to a double quote",
                     "a flow list continued on the next line"}


def test_a_tab_in_a_quoted_value_continued_on_the_next_line_is_inside_quotes(tmp_path):
    """T604: a quote left open at a line's end carries to the next line, as YAML's does, so a
    tab on the continuation is inside the quoted value - PyYAML reads it (measured) - and the
    tab rule does not call it outside quotes. The file is still refused: this reader does not
    read a value across lines, and the crosscheck says so in its own words."""
    text = 'desc: "a\n  b' + TAB + 'c"\n'
    yaml.safe_load(text)                        # the premise: PyYAML reads it
    with pytest.raises(P.ProfileError) as caught:
        P._profile_lines(profile_at(tmp_path, "continued", text))
    assert "a tab outside quotes" not in str(caught.value), str(caught.value)


def test_both_governing_documents_refuse_a_tab_in_the_same_words():
    """One rule, one spelling — item 112's subject, and item 115's: two copies
    of a sentence drift, and the drift is silent because both still read like
    refusals. `parse` has refused a tab for `policy.yml` since item 35 and item
    117 gave the profile the same refusal, which is exactly when a restatement
    starts."""
    source = READER_SOURCE
    assert source.count('"{name}:{line_no}: tabs are not indentation in YAML"') \
        + source.count("tabs are not indentation in YAML") == 2, (
        "the tab sentence is written more than once; one rule, one spelling")
    with pytest.raises(P.PolicyError) as caught:
        P.parse("gates:\n" + chr(9) + "G1: hard\n", "policy.yml")
    assert str(caught.value) == P.tab_refusal("policy.yml", 2)


def test_an_invisible_indent_is_refused_naming_its_codepoint(tmp_path):
    """'Your indentation is wrong' about a character nobody can SEE is a
    refusal nobody can act on, which is why the codepoint is in the sentence."""
    root = profile_at(tmp_path, "invisible",
                      "gates:\n" + chr(0xA0) + "  G4: hard\n")
    with pytest.raises(P.ProfileError) as caught:
        P.gate_overrides(root)
    said = str(caught.value)
    assert "profile.yml:2:" in said and "U+00A0" in said and "NO-BREAK" in said, said


def test_an_ordinary_comment_is_indented_however_it_likes(tmp_path):
    """A `#` note indented with SPACES is never a finding, at any depth: a
    comment's indentation means nothing to any reader, and refusing one would
    make the check useless in exactly the file people annotate."""
    root = profile_at(tmp_path, "annotated",
                      "scope: repo\n      # a deeply indented note\n"
                      "gates:\n  # about the gates\n  G4: hard\n")
    assert P.gate_overrides(root) == {"G4": "hard"}


def test_an_invisible_space_before_a_comment_is_still_refused(tmp_path):
    """**Written the other way round first, and MEASUREMENT overruled it.** The
    obvious rule is that a comment's indentation cannot be wrong, so an invisible
    space before a `#` should pass. PyYAML disagrees: it reads the line as a
    scalar beginning with a non-breaking space and raises `ScannerError`, because
    `\\xa0#` is not a comment to YAML at all.

    So refusing is AGREEING with the reference reader, and passing it would have
    been this reader inventing a third opinion about the one character the whole
    item is about. `_strip_comment` carries the same rule from the other side —
    it only strips a `#` preceded by a space or a tab — which is why the line
    survives to be judged.
    """
    root = profile_at(tmp_path, "pasted",
                      "scope: repo\n" + chr(0xA0) + "# pasted from the wiki\n")
    with pytest.raises(P.ProfileError) as caught:
        P.gate_overrides(root)
    assert "U+00A0" in str(caught.value)
    assert yaml_refuses("scope: repo\n" + chr(0xA0) + "# pasted from the wiki\n"), (
        "the refusal is only justified while PyYAML refuses it too")


def yaml_refuses(text: str) -> bool:
    """Whether PyYAML rejects this document — the reference the rule above
    defers to, asked rather than remembered."""
    try:
        yaml.safe_load(text)
    except Exception:
        return True
    return False


def test_an_absent_profile_is_not_an_unreadable_one(tmp_path):
    """The owner's ruling, and the distinction this harness keeps needing: a
    repository nobody has installed into is not one with a broken profile."""
    bare = tmp_path / "bare"
    (bare / ".sdlc").mkdir(parents=True)
    assert P._profile_lines(bare) == []
    assert P.component_count(bare) == 0
    assert P.profile_limits(bare) == []


def test_a_top_level_line_with_no_colon_names_no_block(tmp_path):
    """The colon requirement all seven copies enforced and item 116 dropped.
    Without it a typo silently becomes a section."""
    root = profile_at(tmp_path, "typo", "gates\n  G4: hard\n")
    assert P.gate_overrides(root) == {}


def test_a_document_marker_closes_the_block_above(tmp_path):
    """`---` is legal YAML and named a block that then owned every indented
    line beneath it."""
    root = profile_at(tmp_path, "marker",
                      "gates:\n---\n  G4: hard\nvcs:\n  push_remote: origin\n")
    assert P.gate_overrides(root) == {}
    assert P.top_vcs(root) == {"push_remote": "origin"}


def test_a_top_level_sequence_entry_names_no_block(tmp_path):
    """`parse` refuses one outright — *a list at the top level has no key* — and
    this reader agrees with it rather than inventing a block called `- name`.

    Asserted on `profile_blocks` because that is where it is OBSERVABLE: the
    downstream readers answer identically either way, so a test that only
    checked `gate_overrides` would have passed with the clause deleted. What
    would be wrong is the claim — a document PyYAML reads as a LIST does not
    have a top-level key called `- name`, and the crosscheck's key set is
    exactly that claim.
    """
    lines = P._profile_lines(profile_at(
        tmp_path, "seq", "- name: a\n  G4: hard\ngates:\n  G1: hard\n"))
    assert P.profile_blocks(lines) == ["gates"]
    assert P.gate_overrides(profile_at(
        tmp_path, "seq2", "- name: a\n  G4: hard\ngates:\n  G1: hard\n")
    ) == {"G1": "hard"}


def test_a_space_before_the_colon_still_names_the_key(tmp_path):
    """PyYAML reads `components :` as the key `components`, and a reader that
    disagreed with PyYAML about a space would be inventing a second grammar —
    which is what the ninth reader did: no workspace, while the count said two."""
    root = profile_at(tmp_path, "spaced",
                      "components :\n  - name: a\n    path: a\n"
                      "  - name: b\n    path: b\n")
    assert P.component_count(root) == 2
    assert I.tree_state(root)["workspace"] is True


def test_a_component_key_after_a_vcs_block_is_not_dropped(tmp_path):
    """Item 116's fourth regression, on an ORDINARY space-indented file: a
    component key that follows a `vcs:` sub-block, on DEDENT back to the
    component's own indent, was matched against VCS_KEYS, missed, and
    DISAPPEARED. Read-correctness, not refusal — one well-formed `components:`
    block is genuinely un-refusable.

    **Item 224 rewrote this fixture from two top-level `components:` blocks to
    one.** The old spelling relied on the reader MERGING the two blocks, which is
    itself the hand-vs-PyYAML disagreement item 224 refuses (PyYAML keeps the
    LAST block and drops the first), so the duplicate spelling is now a refusal;
    nobody hand-writes two `components:` and the installer writes one. The single
    block tests the SAME property — the key after the sub-block, on dedent."""
    root = profile_at(tmp_path, "vcsreset",
                      "components:\n  - name: a\n    path: a\n    vcs:\n"
                      "      deny_raw_git: true\n"
                      "    test_command: KEPT\n")
    found = P.components(root)
    assert found[0]["test_command"] == "KEPT", (
        f"a component key after a vcs: sub-block was silently dropped: {found}")
    assert found[0]["vcs"] == {"deny_raw_git": True}


def test_the_block_set_is_every_top_level_key_not_only_those_with_children(
        tmp_path):
    """The landmine inside the crosscheck, measured before it was built: 26 of
    the shipped template's top-level keys and only THREE carry children, so a
    'blocks with content' reading would report a disagreement about 23 keys for
    every ordinary profile — a gate that fires on everything is a gate somebody
    turns off in a week."""
    root = profile_at(tmp_path, "flat",
                      "scope: repo\ngate_profile: solo\nvcs:\n  push_remote: origin\n")
    assert P.profile_blocks(P._profile_lines(root)) == [
        "scope", "gate_profile", "vcs"]


def test_the_reader_and_pyyaml_agree_about_a_real_rendered_profile(tmp_path):
    """The installer is SPAWNED (item 96's rule) rather than imported, because
    what has to agree is the file an adopter actually receives."""
    repo = tmp_path / "rendered"
    repo.mkdir()
    _project.seed(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\n', encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(INSTALLER), "--target", str(repo), "--no-graph"],
        capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    text = (repo / ".sdlc" / "profile.yml").read_text(encoding="utf-8")
    lines = [P._strip_comment(line).rstrip() for line in text.splitlines()]
    assert P.profile_crosscheck(text, lines, "profile.yml") == ("", ""), (
        "the profile the installer writes must cross-check clean, or every "
        "install refuses itself")
    assert P.profile_limits(repo) == []


def test_a_key_pyyaml_sees_and_the_reader_does_not_is_refused():
    """The one FATAL branch. PyYAML PARSES an invisible-space profile — it reads
    the prefixed key as a top-level key of its own where the reader thinks the
    line sits inside `components` — so the crosscheck catches the whole class
    even where the character rule has been removed."""
    text = "components:\n  - name: a\n" + chr(0xA0) + "test_command: X\n"
    lines = [P._strip_comment(line).rstrip() for line in text.splitlines()]
    refusal, limit = P.profile_crosscheck(text, lines, "profile.yml")
    assert not limit
    assert "PyYAML sees" in refusal and "disagree about the top-level keys" in refusal


def test_the_crosscheck_can_fail():
    """A guard nobody can watch fail is a guard nobody has checked — item 115's
    lesson, applied when the guard is written rather than after a mutation pass
    has to find it."""
    agreeing = "scope: repo\nvcs:\n  push_remote: origin\n"
    lines = [P._strip_comment(line).rstrip() for line in agreeing.splitlines()]
    assert P.profile_crosscheck(agreeing, lines, "profile.yml") == ("", "")
    assert P.profile_crosscheck(agreeing, lines[:1], "profile.yml")[0], (
        "hand the crosscheck a reader that sees fewer keys and it must complain")


def test_the_two_channels_are_independent(tmp_path, monkeypatch):
    """**The proof that matters more than the ratio.** Remove the character rule
    and the crosscheck must still refuse the invisible indent on its own — two
    statements of one property, not one written twice. Where PyYAML is absent
    the character rule is the whole of it, which the other control covers.
    """
    monkeypatch.setattr(P, "_indent_problem", lambda lines, name: "")
    root = profile_at(tmp_path, "onechannel",
                      "components:\n  - name: a\n" + chr(0xA0) + "test_command: X\n")
    with pytest.raises(P.ProfileError) as caught:
        P.component_count(root)
    assert "PyYAML" in str(caught.value), (
        f"with the character rule gone the crosscheck must catch it alone: "
        f"{caught.value}")


def test_a_profile_pyyaml_cannot_read_is_a_limit_not_a_refusal(tmp_path):
    """**The owner's ruling of 2026-09-01, and the measurement behind it.**
    `policy.crosscheck` refuses a file PyYAML cannot read and that precedent does
    NOT transfer: `sdlc_templates/policy.yml` carries no placeholders and parses,
    while the profile template carries eighteen placeholders and PyYAML raises on
    it. Refusing here would refuse the harness's own shipped template, and would
    make the hard stop environment-dependent — firing only where PyYAML is
    installed, which is the inverse of what the stdlib reader exists for.
    """
    template = (ROOT / "sdlc_templates" / "profile.yml").read_text(encoding="utf-8")
    root = profile_at(tmp_path, "unrendered", template)
    assert P.component_count(root) == 0          # read, not refused
    said = P.profile_limits(root)
    assert len(said) == 1 and "PyYAML cannot read this file" in said[0], said
    assert "\n" not in said[0], "a stated limit is one line, not a YAML traceback"


def test_the_limit_is_silent_when_pyyaml_parses(tmp_path):
    """Silent when the crosscheck really ran, because then a disagreement is a
    REFUSAL and a note beside it would say the opposite of what happened."""
    root = profile_at(tmp_path, "clean", "scope: repo\ngate_profile: solo\n")
    assert P.profile_limits(root) == []


def test_the_limit_speaks_when_pyyaml_is_absent(tmp_path, monkeypatch):
    """The zero-dependency configuration this harness promises to work in.
    Saying nothing would let a reader that read the file alone report the same
    confidence as one that had a second opinion."""
    real_import = builtins.__import__

    def refuse_yaml(name, *rest, **kw):
        if name == "yaml":
            raise ImportError("no yaml here")
        return real_import(name, *rest, **kw)

    monkeypatch.setattr(builtins, "__import__", refuse_yaml)
    root = profile_at(tmp_path, "nodeps", "scope: repo\n")
    said = P.profile_limits(root)
    assert len(said) == 1 and "PyYAML is not installed" in said[0], said
    assert P.component_count(root) == 0, "and the reader still reads"


def test_intake_and_policy_answer_a_top_level_key_identically(tmp_path):
    """The EIGHTH reader, folded in. It had its own rule and measurement caught
    it disagreeing: an invisible-space-prefixed `scope:` read as None in intake
    and as its value in policy — and item 116's guard was scoped to `policy.py`,
    so it could not have seen it."""
    root = profile_at(tmp_path, "eighth",
                      'scope: regulated\ntest_command: "pytest # not a comment"\n'
                      "components:\n  - name: a\n    scope: nested\n")
    assert I.profile_value(root, "scope") == P.profile_top_value(root, "scope")
    assert I.profile_value(root, "scope") == "regulated"
    assert I.profile_value(root, "test_command") == "pytest # not a comment", (
        "the quote walk moved with the body: a quoted scalar ends at its "
        "CLOSING quote, or P5 is handed a command no shell can run")
    assert P.profile_top_value(root, "path") is None, "a nested key is not top-level"


def test_policy_no_longer_imports_intake():
    """The bundle half. Deleting the import relaxes an ORDERING constraint in the
    emitted `.sdlc/ledger_check.py` — `intake` stays in the closure regardless,
    imported at column 0 by both `approve.py` and `stage.py`, which is measured
    here rather than assumed."""
    tree = ast.parse(READER_SOURCE)
    imported = {alias.name for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.col_offset == 0
                for alias in node.names}
    assert "intake" not in imported, (
        "policy imported intake for ONE call to the eighth profile reader; the "
        "reader moved, so the claim the import makes is no longer true")
    for sibling in ("approve", "stage"):
        source = Path(
            (ROOT / "tools" / "sdlc" / f"{sibling}.py")).read_text(encoding="utf-8")
        assert "\nfrom tools.sdlc import intake" in source, (
            f"{sibling}.py is what keeps intake in the emitted bundle; if this "
            f"moved, the ordering claim above needs re-measuring")


def test_tree_state_and_component_count_agree_about_a_workspace(tmp_path):
    """The NINTH reader. `startswith('components:')` over the raw file is a
    different question from *is any component declared*, and only the second is
    the one `tree_state` has."""
    cases = (("components:\n  - name: a\n    path: a\n", True),
             ("components :\n  - name: a\n    path: a\n", True),
             ("scope: repo\n", False),
             ("components:\n", False))
    for n, (text, expected) in enumerate(cases):
        root = profile_at(tmp_path, f"ninth{n}", text)
        assert I.tree_state(root)["workspace"] is expected, text
        assert (P.component_count(root) > 0) is expected, text


def test_the_crosscheck_memo_cannot_make_two_profiles_share_an_answer(tmp_path):
    """The memo exists for a measured reason — a PyYAML parse costs 6.7 ms
    against the reader's 0.28 ms and `suite.declared` reads the profile seven
    times per component — and a memo that answered for the wrong file would be a
    far worse defect than the cost it removes."""
    good = profile_at(tmp_path, "memo-good", "scope: repo\n")
    bad = profile_at(tmp_path, "memo-bad",
                     "components:\n  - name: a\n" + chr(0xA0) + "test_command: X\n")
    for _ in range(3):
        assert P.component_count(good) == 0
        with pytest.raises(P.ProfileError):
            P.component_count(bad)


def test_the_memo_is_keyed_on_content_so_an_edit_is_seen(tmp_path):
    """**The property a path-keyed memo would fail**, and the reason this one is
    keyed on the text: a profile edited in place between two reads — which is
    what a person fixing the refusal actually does — must be judged again."""
    root = profile_at(tmp_path, "memo-edit",
                      "components:\n  - name: a\n" + chr(0xA0) + "test_command: X\n")
    with pytest.raises(P.ProfileError):
        P.component_count(root)
    (root / ".sdlc" / "profile.yml").write_text(
        "components:\n  - name: a\n    test_command: X\n", encoding="utf-8")
    assert P.component_count(root) == 1, (
        "the fix was ignored because the memo answered about the old bytes")


#: Every shipped CLI that reads the profile and takes a `--target`, with the
#: argv that makes it read one. **The refusal reaches all sixty-seven call sites
#: for free — what these check is that it ARRIVES AS A SENTENCE**, because
#: `ProfileError` subclasses `PolicyError` (a `RuntimeError`) and every one of
#: these already had a door for that. A fresh exception type would have walked
#: past every handler and landed as a traceback in ten CLIs at once, which is a
#: worse answer than the silence item 117 replaces.
PROFILE_CLIS = (
    ("tools/sdlc/policy.py", ["--validate"]),
    ("tools/sdlc/stage.py", ["--list"]),
    ("tools/sdlc/suite.py", ["--plan", "--run", "no-such-run"]),
)


@pytest.mark.parametrize("script,extra", PROFILE_CLIS,
                         ids=[Path(s).stem for s, _ in PROFILE_CLIS])
def test_an_unreadable_profile_reaches_a_cli_as_a_sentence(tmp_path, script, extra):
    """SPAWNED, not called — item 96's rule, and it earned itself here: calling
    `main` in-process found nothing, and spawning found `policy.py --validate`
    reading the profile OUTSIDE its own error door, so the module whose job is
    refusing an unreadable governing document left as a traceback.
    """
    repo = profile_at(tmp_path, "cli" + Path(script).stem,
                      "scope: repo\ngates:\n" + chr(0xA0) + " G4: hard\n")
    _project.seed(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    done = subprocess.run(
        [sys.executable, str(ROOT / script), "--target", str(repo), *extra],
        capture_output=True, text=True, cwd=str(ROOT))
    said = done.stdout + done.stderr
    assert "Traceback" not in said, (
        f"{script} handed a person a traceback instead of the reason:\n{said}")
    assert done.returncode != 0, f"{script} carried on as if it had read it"
    assert "U+00A0" in said and "profile.yml:3" in said, (
        f"{script} refused without naming the line or the character:\n{said}")


def test_every_module_that_reads_the_profile_has_a_door():
    """The DERIVED half: a module reading the profile without a handler for the
    refusal is the next traceback, and a hand-written CLI list above cannot see
    one that is added later. `PolicyError` is a `RuntimeError`, so a door that
    catches either counts — what does not count is no door at all.
    """
    readers, doorless = [], []
    for path in sorted((ROOT / "tools").rglob("*.py")):
        if "tests" in path.parts or path.name.startswith("_"):
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        if "def main(" not in source:
            continue
        if not any(call in source for call in
                   ("profile_scalar", "profile_list", "profile_find",
                    "component_count", "gate_overrides", "profile_dials",
                    "top_vcs", "profile_value", "profile_top_value")):
            continue
        readers.append(path.name)
        if not any(door in source for door in
                   ("cli.door", "PolicyError", "RuntimeError", "Exception")):
            doorless.append(path.name)
    assert readers, "the sweep found no profile-reading CLI at all"
    assert not doorless, (
        f"these read the profile and would hand a person a traceback: {doorless}")


def test_an_advisory_says_could_not_look_rather_than_all_clear(tmp_path):
    """**The one consumer that must NOT refuse, and must not reassure either.**

    `worktree.overlap` is advisory by design — there is no lock, and the ruling
    on file is optimistic concurrency with rebase-before-merge as the
    enforcement — so it swallows the refusal rather than halting a run over a
    question it was only asked for convenience. What it may not do is answer
    *no other live run shares a component*, which is what it did: until item 117
    `policy.components` synthesised a component for an unreadable profile rather
    than raising, so the `unknown` basis had no live route to it and the branch
    that handles it was, in its own comment's words, a guarded path.

    Item 100 found this same function answering *no overlap* through the whole
    window it exists for, because it read an absent record as an empty set. This
    is that finding from the other side, and one word of the summary line with
    it: a could-not-look row is a FINDING, never an overlap.
    """
    repo = profile_at(tmp_path, "advisory",
                      "scope: repo\ngates:\n" + chr(0xA0) + " G4: hard\n")
    _project.seed(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools/sdlc/worktree.py"), "--target",
         str(repo), "--overlap", "--run", "no-such-run"],
        capture_output=True, text=True, cwd=str(ROOT))
    said = done.stdout + done.stderr
    assert "Traceback" not in said, said
    assert "could not be determined" in said and "could-not-look" in said, said
    assert "no other live run shares a component" not in said, (
        f"the advisory reported a clear run for a profile it could not read:\n"
        f"{said}")
    assert "overlap(s)" not in said, (
        f"a could-not-look row was counted as an overlap:\n{said}")
    assert done.returncode == 1, "advisory findings are exit 1, not a refusal"


def test_the_advisory_is_silent_when_the_profile_reads(tmp_path):
    """The control: this must not turn every clean repository into a finding."""
    repo = profile_at(tmp_path, "advisory-clean", "scope: repo\n")
    _project.seed(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools/sdlc/worktree.py"), "--target",
         str(repo), "--overlap", "--run", "no-such-run"],
        capture_output=True, text=True, cwd=str(ROOT))
    assert "no other live run shares a component" in done.stdout, done.stdout
    assert done.returncode == 0


# ── item 118: a list is a list in either YAML spelling ──────────────────────
#
# `profile_list` read INLINE only, and three of the four documents that talk
# about a quarantine spell it as a block. So an adopter who followed the
# template's own instructions declared NOTHING and the gate kept blocking with
# no explanation — a reader answering None is indistinguishable from a profile
# that named nothing.
#
# **PyYAML decides the grammar here, not this reader.** Item 117 settled that
# argument for `components :`; the same argument about `- ` gets the same
# answer, which is why every case below is asserted against the reference
# reader rather than against a number somebody typed.

#: Every block spelling that is legal YAML, measured rather than assumed — a
#: sequence may sit at OR below its key's indentation, so the zero-indent form
#: is legal and was the case a `>` test would have silently dropped.
BLOCK_SPELLINGS = {
    "two-space": 'known_failures:\n  - "a"\n  - "b"\n',
    "four-space": 'known_failures:\n    - "a"\n    - "b"\n',
    "zero-indent": 'known_failures:\n- "a"\n- "b"\n',
    "trailing-key": 'known_failures:\n  - "a"\n  - "b"\nscope: repo\n',
    "unquoted": 'known_failures:\n  - a\n  - b\n',
    "commented": 'known_failures:\n  - "a"    # why this one\n  - "b"\n',
    "blank-line-inside": 'known_failures:\n  - "a"\n\n  - "b"\n',
}


@pytest.mark.parametrize("spelling", sorted(BLOCK_SPELLINGS))
def test_a_block_list_reads_as_the_list_pyyaml_says_it_is(tmp_path, spelling):
    """The item, one spelling at a time, judged by the reference reader."""
    text = BLOCK_SPELLINGS[spelling]
    root = profile_at(tmp_path, f"block-{spelling}", text)
    got = P.profile_list(root, "known_failures")
    assert got == ["a", "b"], f"{spelling}: {got!r}"

    assert got == yaml.safe_load(text)["known_failures"], (
        f"{spelling}: the reader and PyYAML disagree about one document, which "
        f"is the whole failure class items 116, 117 and 118 exist to end")


def test_the_inline_spelling_is_unchanged(tmp_path):
    """The control. Widening a reader must not move the case that worked."""
    root = profile_at(tmp_path, "inline", 'known_failures: ["a", "b"]\n')
    assert P.profile_list(root, "known_failures") == ["a", "b"]


def test_an_empty_block_is_none_and_not_an_empty_list(tmp_path):
    """`key:` with nothing under it is `None` in YAML, and the difference is
    load-bearing: for `phases`, `[]` means *run no phases* and None means
    *nobody said*. Agreeing with the reference reader is why this case is
    called out rather than left to fall out of the loop."""
    text = "known_failures:\nscope: repo\n"
    root = profile_at(tmp_path, "empty-block", text)
    assert P.profile_list(root, "known_failures") is None
    assert yaml.safe_load(text)["known_failures"] is None


def test_an_explicit_empty_inline_list_stays_an_empty_list(tmp_path):
    """The other half of the distinction above, and the one the template ships."""
    root = profile_at(tmp_path, "empty-inline", "known_failures: []\n")
    assert P.profile_list(root, "known_failures") == []


def test_a_scalar_is_still_not_a_list(tmp_path):
    """A widened reader must not start reading `key: value` as a one-item list."""
    root = profile_at(tmp_path, "scalar", "known_failures: nope\n")
    assert P.profile_list(root, "known_failures") is None


def test_an_unclosed_inline_list_is_refused_not_read_as_absent(tmp_path):
    """**Item 130 (W30 A4-5), the reader half.** An inline list opened with `[`
    and never closed — `phases: [intake, implementation, release` — was read as
    None (ABSENT) by `profile_list`, so `stage.py --list` took the solo default
    and reported `release` as *not listed* though the file lists it. INVALID is
    not ABSENT (item 117's altitude): this is the harness's OWN reader, so it
    refuses a list it cannot close rather than reading the key as unset. PyYAML
    raises on the same bytes, so refusing AGREES with it."""
    text = "scope: repo\nphases: [intake, implementation, release\n"
    root = profile_at(tmp_path, "unclosed", text)
    with pytest.raises(P.ProfileError) as caught:
        P.profile_list(root, "phases")
    msg = str(caught.value)
    assert "profile.yml:2" in msg and "]" in msg, msg
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)


def test_valid_inline_and_block_lists_are_not_newly_refused(tmp_path):
    """**The false-positive control for item 130 (over-refusal, item 117/128).**
    The reader's own notion of a closed inline list is `startswith('[')` AND
    `endswith(']')`, so the refusal is its exact complement: a closed inline
    list, an empty inline list, a block list, and a quoted scalar that merely
    CONTAINS a bracket must all still read."""
    closed = profile_at(tmp_path, "closed", "phases: [intake, test]\n")
    assert P.profile_list(closed, "phases") == ["intake", "test"]
    empty = profile_at(tmp_path, "emptylist", "known_failures: []\n")
    assert P.profile_list(empty, "known_failures") == []
    block = profile_at(tmp_path, "blocklist", "phases:\n  - intake\n  - test\n")
    assert P.profile_list(block, "phases") == ["intake", "test"]
    scalar = profile_at(tmp_path, "brackety", 'test_command: "pytest [x]"\n')
    assert P.profile_scalar(scalar, "test_command") == "pytest [x]"


def test_a_nested_block_list_is_read_too(tmp_path):
    """`review.block_on` is the nested case, and it was unreadable in BOTH
    block spellings — `profile_find` has always found nested keys, so a list
    reader that could not was the odd one out."""
    text = "review:\n  block_on:\n    - critical\n    - high\n"
    root = profile_at(tmp_path, "nested", text)
    assert P.profile_list(root, "block_on") == ["critical", "high"]
    assert (P.profile_list(root, "block_on")
            == yaml.safe_load(text)["review"]["block_on"])


def test_a_block_list_does_not_swallow_the_key_after_it(tmp_path):
    """The sequence ends at the first line that is not one of its items. Without
    that, one block list would eat the rest of the profile."""
    root = profile_at(tmp_path, "bounded",
                      'known_failures:\n  - "a"\nscope: repo\nphases: [test]\n')
    assert P.profile_list(root, "known_failures") == ["a"]
    assert P.profile_scalar(root, "scope") == "repo"
    assert P.profile_list(root, "phases") == ["test"]


def test_the_components_block_is_still_skipped(tmp_path):
    """`profile_find` skips `components:` so a workspace question is never
    answered with the first component's answer. The list reader shares that
    walk, so it inherits the skip rather than re-deciding it."""
    root = profile_at(
        tmp_path, "comp-skip",
        'components:\n  - name: a\n    known_failures:\n      - "theirs"\n'
        'known_failures:\n  - "ours"\n')
    assert P.profile_list(root, "known_failures") == ["ours"]


def test_a_block_list_block_on_is_now_judged_by_tighten_only(tmp_path):
    """**The blast radius, stated as a test rather than as a paragraph.**

    `profile_list` serves seven call sites, and `review.block_on` is one of
    them — a dial `tighten_only` polices. A block-list `block_on` was invisible
    before item 118, so a profile that dropped a severity ran happily with the
    constitution's floor quietly applied instead. It is READ now, which means a
    loosening written in valid YAML HALTS the run naming the file to change.

    That is the fix working rather than a new refusal: the adopter did write
    the loosening, and a control that cannot be evaluated has not been
    satisfied. It is called out because it turns a silent run into a refusal.
    """
    base = "scope: repo\ngate_profile: team\nsigning: none\n"
    loosened = profile_at(tmp_path, "loose-block",
                          base + "review:\n  block_on:\n    - critical\n")
    problems = P.tighten_only(P.load(loosened), P.profile_dials(loosened), 1,
                              P.gate_overrides(loosened))
    assert any("block_on" in p for p in problems), problems

    inline = profile_at(tmp_path, "loose-inline",
                        base + "review:\n  block_on: [critical]\n")
    assert P.tighten_only(P.load(inline), P.profile_dials(inline), 1,
                          P.gate_overrides(inline)) == problems, (
        "the two spellings of one loosening must produce one refusal")


def test_a_block_list_that_loosens_nothing_still_runs(tmp_path):
    """The control. Reading the dial must not turn every block-list profile
    into a refusal — only the ones that actually loosen something."""
    root = profile_at(
        tmp_path, "tight-block",
        "scope: repo\ngate_profile: team\nsigning: none\n"
        "review:\n  block_on:\n    - critical\n    - high\n")
    assert P.tighten_only(P.load(root), P.profile_dials(root), 1,
                          P.gate_overrides(root)) == []


def test_an_empty_sequence_item_is_none_in_both_spellings(tmp_path):
    """A bare `-` is a sequence item whose value is null, and PyYAML reads it
    that way. The inline spelling already agreed — `[null, "a"]` goes through
    `_scalar` and answers `[None, "a"]` — so the block reader agreeing is not a
    new opinion, it is the two spellings staying one list.

    Found by the mutation pass: dropping the bare-`-` branch killed nothing,
    because no test named the case at all.
    """
    block = 'known_failures:\n  -\n  - "a"\n'
    inline = 'known_failures: [null, "a"]\n'
    got_block = P.profile_list(profile_at(tmp_path, "bare-dash", block),
                               "known_failures")
    got_inline = P.profile_list(profile_at(tmp_path, "explicit-null", inline),
                                "known_failures")
    assert got_block == [None, "a"], got_block
    assert got_block == yaml.safe_load(block)["known_failures"]
    assert got_block == got_inline, (
        f"one list, two spellings, two answers: {got_block!r} vs {got_inline!r}")


# ── item 130: four more things the reader and PyYAML disagreed about ────────
#
# All four came out of the max-effort review of items 117-128, and all four are
# the same shape: item 117 settled that this reader must agree with PyYAML about
# a document's SHAPE, and four places had not been brought along.

NL130 = chr(10)


def _profile_at(tmp_path: Path, text: str, name: str) -> Path:
    root = tmp_path / name
    (root / ".sdlc").mkdir(parents=True, exist_ok=True)
    (root / ".sdlc" / "profile.yml").write_text(text, encoding="utf-8")
    return root


def test_a_space_before_the_colon_does_not_hide_a_dial(tmp_path):
    """**Part 1.** `_profile_sections` was changed to `partition(":")` in item
    117 with the reason recorded - *"`components :` is still the key
    `components`, because PyYAML says it is"* - and the two key-LOCATING
    functions kept `startswith(key + ":")`. So both readers saw the key and only
    one could read its value, which `tighten_only` treats as an absent dial."""
    text = "scope: repo" + NL130 + "gate_profile : solo" + NL130
    root = _profile_at(tmp_path, text, "spaced")
    assert P.profile_top_value(root, "gate_profile") == "solo"
    assert yaml.safe_load(text)["gate_profile"] == "solo"


def test_the_value_is_sliced_by_the_same_partition_that_matched_the_key(tmp_path):
    """The other half, and it would have been a fresh defect: the old body
    sliced by `len(key) + 1`, which is right only when the colon sits flush
    against the name. Widening the MATCH without widening the SLICE would have
    handed back `": solo"`."""
    root = _profile_at(tmp_path, "gate_profile  :  solo" + NL130, "sliced")
    assert P.profile_top_value(root, "gate_profile") == "solo"


def test_the_floor_refuses_a_spaced_dial_the_way_it_refuses_a_plain_one(tmp_path):
    """**A CLI's contract is a process** (CLAUDE.md), and this is the refusal a
    person sees. Before item 130 the spaced spelling exited 0 - `OK - within
    policy` - for a profile the plain spelling refuses by name."""
    root = _profile_at(tmp_path, "scope: repo" + NL130 + "gate_profile : solo"
                       + NL130, "floor")
    (root / ".sdlc" / "policy.yml").write_text(
        "schema_version: 1" + NL130 + "gate_profile_floor: regulated" + NL130,
        encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "policy.py"), "--validate",
         "--target", str(root)], capture_output=True, text=True, cwd=str(ROOT))
    assert done.returncode == 1, done.stdout
    assert "looser than the floor" in done.stdout


@pytest.mark.parametrize("profile, says", [
    ('vcs:\n  deny_raw_git: "true"\n', "`vcs.deny_raw_git` is quoted"),
    # A workspace's: its components are its entries, so only `top_vcs` reads this `vcs:`.
    ('components:\n  - name: api\n    path: api\nvcs:\n  deny_raw_git: "true"\n',
     "`vcs.deny_raw_git` is quoted"),
    ('components:\n  - name: api\n    path: ""\n', "`path:` is missing or empty"),
    # Quoted `"true"`: text to both readers alike, so the door's crosscheck passes it, and
    # only the routing reader refuses it (B13-18). A quoted `"on"` the crosscheck refuses.
    ('model_routing: "true"\n', "model_routing is quoted"),
])
def test_validate_refuses_a_profile_a_reader_refuses(tmp_path, profile, says):
    """T603 (ruled B, provisionally): `--validate` - the CLI whose job is to refuse a profile
    the harness cannot read - answered `OK - within policy.` at exit 0 for a profile a reader
    refuses where its value is read (measured by the batch-13 review, B13-14 and B13-18). It
    runs those readers now - the components, `top_vcs`, `model_routing` - and refuses in the
    reader's own words, at exit 2."""
    root = _profile_at(tmp_path, profile, "refused")
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "policy.py"), "--validate",
         "--target", str(root)], capture_output=True, text=True, cwd=str(ROOT))
    assert done.returncode == 2, done.stdout + done.stderr
    assert says in done.stdout and "OK - within policy." not in done.stdout, done.stdout
    assert "Traceback" not in done.stdout + done.stderr


def test_a_component_key_after_its_vcs_block_is_not_dropped(tmp_path):
    """**Part 2, and the silent-drop direction this project calls its most
    expensive.** `in_vcs` was cleared by a top-level line or the next `- name:`,
    and a component key written after that component's own `vcs:` block is still
    indented - so it was matched against VCS_KEYS, missed, and vanished.
    `suite.declared` then reported no test command and path `.`, so P5 ran the
    suite at the WORKSPACE ROOT."""
    text = ("scope: workspace" + NL130 + "components:" + NL130
            + "  - name: orders-api" + NL130 + "    path: orders-api" + NL130
            + "    vcs:" + NL130 + "      push_remote: upstream" + NL130
            + '    test_command: "mvn -q test"' + NL130
            + "    deploy_command: \"helm upgrade\"" + NL130)
    got = P.components(_profile_at(tmp_path, text, "aftervcs"))[0]
    ref = yaml.safe_load(text)["components"][0]
    assert got["test_command"] == ref["test_command"]
    assert got["deploy_command"] == ref["deploy_command"]
    assert got["vcs"] == ref["vcs"], "the vcs block itself must still be read"


def test_a_components_block_form_list_is_a_list(tmp_path):
    """**Part 3.** These rows carry no colon, so they fell through the `if not
    sep` guard and were dropped while the key stored `""` - which
    `suite.quarantined` reads as *nobody declared one*, substituting the
    WORKSPACE list. The component lost its own declaration and inherited one
    nobody accepted for it, in one step. This is the spelling
    `sca.py --propose-quarantine` drafts and the template teaches."""
    text = ("scope: workspace" + NL130 + "components:" + NL130
            + "  - name: web" + NL130 + "    path: web" + NL130
            + "    known_failures:" + NL130 + '      - "web.Already#red"' + NL130
            + '      - "web.Also#red"' + NL130)
    root = _profile_at(tmp_path, text, "blocklist")
    got = P.components(root)[0]
    assert got["known_failures"] == yaml.safe_load(text)["components"][0][
        "known_failures"]
    assert SUITE.quarantined(root, got, "known_failures") == [
        "web.Already#red", "web.Also#red"]


def test_a_bare_component_list_key_is_still_nobody_declared_one(tmp_path):
    """**The control, and an existing test caught me getting it wrong.** A
    `key:` with nothing under it is `None` in YAML, not `[]` - `profile_list`
    settled that one level up - so pre-creating the empty list turned *nobody
    declared one* into *declared and empty* and killed the fall-back to the
    workspace list."""
    text = ("scope: workspace" + NL130 + 'known_failures: ["ws.Red#one"]' + NL130
            + "components:" + NL130 + "  - name: web" + NL130
            + "    path: web" + NL130 + "    known_failures:" + NL130)
    root = _profile_at(tmp_path, text, "bare")
    got = P.components(root)[0]
    assert "known_failures" not in got or got["known_failures"] in ("", None)
    assert SUITE.quarantined(root, got, "known_failures") == ["ws.Red#one"]


def test_a_runners_self_scope_is_not_the_workspaces_phase_list(tmp_path):
    """**Part 4.** `_profile_entry` skipped `components:` alone, and `runners:`
    is the profile's other sequence-of-maps block - so a runner's `phases:`
    self-scope was returned as the workspace's `phases[]` and `stage.active()`
    answered `['P4']`, dropping every gate, the review loop and closeout while
    reporting it had read the profile's own list."""
    text = ("scope: repo" + NL130 + "runners:" + NL130 + "  - name: hermes" + NL130
            + "    capabilities: tools" + NL130 + "    phases: [implementation]"
            + NL130 + "phases: [intake, requirements, test]" + NL130)
    root = _profile_at(tmp_path, text, "runnerscope")
    assert P.profile_list(root, "phases") == yaml.safe_load(text)["phases"]


def test_every_sequence_of_maps_block_is_named(tmp_path):
    """Derived rather than remembered: the skip list must cover every top-level
    block whose entries are maps, or the next one repeats part 4."""
    assert set(P.SEQUENCE_BLOCKS) == {"components", "runners"}
    template = (ROOT / "sdlc_templates" / "profile.yml").read_text(
        encoding="utf-8")
    for block in P.SEQUENCE_BLOCKS:
        assert block + ":" in template, f"{block} is not in the shipped template"


def test_an_invisible_indent_before_a_comment_agrees_with_pyyaml(tmp_path):
    """**Part 5, and the review was WRONG about this one.** It reported the
    refusal as a defect on the strength of a docstring that promised the
    opposite. PyYAML RAISES on the same bytes, so refusing is agreeing with the
    reference reader - which is exactly what item 117 measured and ruled. The
    prose was the thing that was stale, and 'fixing' the behaviour would have
    made this reader invent a third opinion."""
    text = ("scope: repo" + NL130 + "  # a note pasted from a web page"
            + NL130 + "gate_profile: solo" + NL130)
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    with pytest.raises(P.ProfileError):
        P.profile_top_value(_profile_at(tmp_path, text, "nbspnote"),
                            "gate_profile")

    source = Path(P.__file__).read_text(encoding="utf-8")
    assert "indented with ORDINARY whitespace" in source
    assert "PyYAML raises on the same bytes" in source, (
        "the docstring must state the ruling, or the next reader 'fixes' it")


@pytest.mark.parametrize("lines,reference,complains", [
    (["scope: repo", "gate_profile: solo"],
     {"scope": "repo", "gate_profile": "regulated"}, True),
    (["phases: [intake, test]"], {"phases": ["intake", "design", "test"]}, True),
    (["coverage_threshold: 85"], {"coverage_threshold": 85}, False),
    (["deny_raw_git: true"], {"deny_raw_git": True}, False),
    (["scope: repo"], {"scope": "repo"}, False),
])
def test_the_crosscheck_compares_values_not_only_keys(lines, reference, complains):
    """**The derived guard.** The crosscheck compared `set(profile_blocks)`
    against `set(reference)` and stopped, so two readers could agree about which
    keys EXIST and disagree about what they SAY - which is exactly how part 1
    escaped: both saw `gate_profile`, one could read its value and the other
    could not.

    Extracted so a positive control can watch it complain - item 115's lesson,
    where four of seven mutations survived because nothing proved the comparison
    could fail. The scalar cases pin that PyYAML's TYPES are not a disagreement:
    it reads `85` and this reader hands back the text."""
    said = P._value_disagreement("profile.yml", lines, reference)
    assert bool(said) is complains, said
    if complains:
        assert "disagree about what a key SAYS" in said


def test_a_value_disagreement_reaches_the_reader_as_a_refusal(tmp_path, monkeypatch):
    """**The composition, and without it the wiring is untested.**

    The parametrised cases above drive `_value_disagreement` directly; this one
    proves `_profile_lines` actually ASKS it and that what it says becomes a
    refusal a person sees. Producer and consumer each tested and never composed
    is the gap this project has found more often than any other class - and it
    cannot be provoked with a real profile any more, because item 130 fixed
    every disagreement it knew about.
    """
    root = _profile_at(tmp_path, "scope: repo" + NL130 + "gate_profile: solo"
                       + NL130, "composed")
    monkeypatch.setattr(P, "_CROSSCHECK_MEMO", None, raising=False)
    monkeypatch.setattr(
        P, "_value_disagreement",
        lambda name, lines, reference: f"{name}: the two readers disagree")
    with pytest.raises(P.ProfileError) as caught:
        P._profile_lines(root)
    assert "the two readers disagree" in str(caught.value)


def test_only_a_list_key_opens_a_sequence(tmp_path):
    """**A mutation survivor, and a real gap.** `COMPONENT_LIST_KEYS` is the
    discriminator: a bare SCALAR key still records the empty string it always
    did, and does not open a sequence that would swallow the next `- ` row.
    Widening the condition to every empty value made a bare `test_command:`
    VANISH rather than record blank, which `suite.declared` reads differently."""
    text = ("scope: workspace" + NL130 + "components:" + NL130
            + "  - name: web" + NL130 + "    path: web" + NL130
            + "    test_command:" + NL130)
    got = P.components(_profile_at(tmp_path, text, "barescalar"))[0]
    assert got.get("test_command") == "", (
        "a bare scalar key must record blank, not disappear")


# ── items 221/222: a block is a DEPTH, not an indentation ────────────────────
#
# A `components:` / `runners:` sequence may be written with its `- ` rows at
# column 0. That is legal YAML, and `_profile_entry_at`'s own docstring says
# the spelling "was measured, not assumed". The block walk named a line's block
# only from NON-INDENTED lines and a non-indented `- ` CLEARED it, so those rows
# named no block at all: every dial inside them was promoted to the workspace
# and the component itself was lost in the same step. The crosscheck could not
# see the scalar half of it, because it asked `scalar_from_lines` (top level
# only) while every consumer asks `profile_find` (any depth).

#: Every list key a component or a runner may carry that `profile_list` also
#: serves at the workspace level - the six a zero-indent sequence promoted.
PROMOTABLE_LIST_KEYS = ("known_failures", "sca_known_findings", "probes",
                        "phases", "block_on", "review_suppress")

_DIALS_221 = (("known_failures", "alpha-flake"),
              ("sca_known_findings", "CVE-A"),
              ("probes", "http://a/health"),
              ("phases", "implementation"),
              ("block_on", "security"),
              ("review_suppress", "alpha-rule"))


def _one_document_221(indent: str) -> str:
    """The SAME profile in one of two spellings: `indent` is what sits in front
    of each `- ` row of the `components:` block. YAML says a block sequence may
    sit at or below its key's own indentation, so `""` and `"  "` are the same
    document - which is the property under test."""
    rows = ["scope: workspace", "components:", indent + "- name: alpha",
            indent + "  path: alpha"]
    for key, value in _DIALS_221:
        rows.append(indent + "  " + key + ":")
        rows.append(indent + "  - " + value)
    return NL130.join(rows) + NL130


@pytest.mark.parametrize("key", PROMOTABLE_LIST_KEYS)
def test_a_zero_indent_sequence_does_not_promote_a_component_dial(tmp_path, key):
    """**Item 221, and both spellings are held against PyYAML rather than
    against each other.** A dial written inside a component is the COMPONENT's;
    at zero indent every one of these six became the WORKSPACE's, which for
    `block_on` is item 35's tighten-only floor defeated from inside the
    document and for `phases` is item 130's recorded consequence verbatim."""
    for name, indent in (("deep221", "  "), ("flat221", "")):
        text = _one_document_221(indent)
        assert key not in yaml.safe_load(text), (
            "the fixture must keep every dial out of the top level")
        assert P.profile_list(_profile_at(tmp_path, text, name), key) is None, (
            "a component's " + key + " is not the workspace's, at any indent")


def test_a_zero_indent_sequence_is_still_a_component(tmp_path):
    """The other half of the same step: the rows were not merely promoted, the
    component carrying them was LOST - `components()` fell through to the
    synthesised single-repository entry while its dials had already become the
    run's. Both spellings must answer with the declared component."""
    answers = [P.components(_profile_at(tmp_path, _one_document_221(indent), name))
               for name, indent in (("deep221c", "  "), ("flat221c", ""))]
    assert answers[0] == answers[1], "two spellings of one document, one answer"
    assert [c["name"] for c in answers[1]] == ["alpha"]
    assert "synthesised" not in answers[1][0], (
        "a declared component must not fall through to the synthesised one")
    assert P.component_count(
        _profile_at(tmp_path, _one_document_221(""), "flat221n")) == 1


def test_a_zero_indent_runner_keeps_its_phases_to_itself(tmp_path):
    """`runners` is the profile's other sequence-of-maps block, and item 130
    added it to `SEQUENCE_BLOCKS` for exactly this reason: a runner's `phases:`
    is the phases IT may run, not the phases the workspace runs."""
    text = (NL130.join(["scope: repo", "runners:", "- name: r1",
                        "  command: echo", "  capabilities: [chat]",
                        "  phases:", "  - implementation"]) + NL130)
    root = _profile_at(tmp_path, text, "flat221r")
    assert "phases" not in yaml.safe_load(text)
    assert P.profile_list(root, "phases") is None
    assert [r["name"] for r in P.runners_declared(root)] == ["r1"]


def test_the_crosscheck_asks_the_reader_the_consumers_ask(tmp_path):
    """**Item 222.** `_value_disagreement` asked `scalar_from_lines`, which
    skips indented lines and is therefore TOP-LEVEL ONLY, while every consumer
    reaches a value through `profile_find`, which reads at ANY depth. So a
    nested twin of a top-level key is what the harness enforces and what the
    guard cannot see - and item 130 widened this very check from key SETS to
    VALUES precisely so the two readers could not agree about which keys exist
    while disagreeing about what they say."""
    text = (NL130.join(["scope: repo", "review:", "  gate_profile: solo",
                        "gate_profile: regulated"]) + NL130)
    root = _profile_at(tmp_path, text, "twin222")
    assert yaml.safe_load(text)["gate_profile"] == "regulated"
    assert P._profile_entry(text.splitlines(), "gate_profile")[0] == "solo", (
        "the consumers' reader takes the first match at ANY depth")
    assert P.scalar_from_lines(text.splitlines(), "gate_profile") == "regulated", (
        "the reader the guard used to ask sees only the top level")
    with pytest.raises(P.ProfileError) as caught:
        P.profile_dials(root)
    assert "gate_profile" in str(caught.value)
    assert "regulated" in str(caught.value)


def test_the_crosscheck_still_reads_a_quoted_scalar_as_its_value(tmp_path):
    """The guard that must NOT fire: asking the consumers' reader hands back
    the RAW text, quotes and all, so a comparison that skipped the scalar
    coercion would report every quoted command in every profile as a
    disagreement - a gate that fires on everything is a gate somebody turns off
    in a week."""
    text = (NL130.join(['scope: repo', 'test_command: "mvn test"',
                        'coverage_threshold: 85']) + NL130)
    root = _profile_at(tmp_path, text, "quoted222")
    assert P.profile_limits(root) == []
    assert P.profile_scalar(root, "test_command") == "mvn test"
    assert P.profile_scalar(root, "coverage_threshold") == 85


def test_a_nested_yaml_boolean_is_crosschecked_like_a_top_level_one(tmp_path):
    """**Item 223 (A4c-3).** A YAML 1.1 boolean at the TOP LEVEL already refuses
    by disagreeing — `block_on: [on]` reads `['on']` here and `[True]` to PyYAML,
    so the two readers already agree-by-refusing. The SAME list one level down,
    `review.block_on: [on]`, was invisible: `_value_disagreement` compared only
    TOP-LEVEL keys, so a nested twin of the very shape it exists to catch walked
    straight past. The consumer reads it (`profile_dials` → `profile_list`), so a
    gate acts on `['on']` while PyYAML would have enforced `[True]`.
    """
    text = "scope: repo\nreview:\n  block_on: [on]\n"
    lines = [P._strip_comment(l).rstrip() for l in text.splitlines()]
    assert P.list_from_lines(lines, "block_on") == ["on"], "the consumer's reader"
    assert yaml.safe_load(text)["review"]["block_on"] == [True], "YAML 1.1"
    refusal, limit = P.profile_crosscheck(text, lines, "profile.yml")
    assert not limit, limit
    assert "block_on" in refusal and "disagree about what a key SAYS" in refusal, refusal
    # and it reaches a person through the one door every consumer passes
    root = profile_at(tmp_path, "nested-bool", text)
    with pytest.raises(P.ProfileError) as caught:
        P.profile_dials(root)
    assert "block_on" in str(caught.value), caught.value


def test_a_valid_nested_list_is_not_newly_refused(tmp_path):
    """**The false-positive control for item 223 (over-refusal, item 117/128).**
    The nested crosscheck must fire ONLY on a real disagreement: a valid
    `review.block_on: [critical, high]` reads the same in both readers and must
    stay accepted, or every profile the installer writes would refuse itself."""
    root = profile_at(tmp_path, "nested-ok",
                      "scope: repo\nreview:\n  block_on: [critical, high]\n")
    assert P.profile_limits(root) == []
    assert P.component_count(root) == 0, "reads clean, no refusal"
    assert P.profile_dials(root)["block_on"] == ["critical", "high"]


def test_a_nested_block_on_under_two_sections_is_scoped(tmp_path):
    """**The scoping control for item 223 (a mutation gap, closed).** A key that
    appears BOTH at the top level and nested under a section, each AGREEING with
    its own PyYAML value but differing from the other, must NOT be reported as a
    disagreement. The nested comparison reads the SECTION's lines, so it is about
    `review.block_on` and not the top-level `block_on` the first-match reader
    would otherwise hand back — read the whole file for a nested key and you
    invent a disagreement that is not there."""
    text = "block_on: [critical]\nreview:\n  block_on: [high]\n"
    lines = [P._strip_comment(l).rstrip() for l in text.splitlines()]
    ref = yaml.safe_load(text)
    assert ref["block_on"] == ["critical"] and ref["review"]["block_on"] == ["high"]
    assert P._value_disagreement("profile.yml", lines, ref) == "", (
        "each key agrees with its OWN PyYAML value; scoping keeps them apart")
    root = profile_at(tmp_path, "twoscope", text)
    assert P.component_count(root) == 0, "reads clean, no invented refusal"


def test_a_duplicate_top_level_key_is_refused_without_pyyaml(tmp_path, monkeypatch):
    """**Item 224 (A4c-4), the wider finding.** `parse` refuses a duplicate key
    by name (`policy.py:357`) and the PROFILE reader did not: the hand reader
    takes the FIRST and PyYAML the LAST, so `gate_profile: solo` above
    `gate_profile: regulated` read `solo` here and `regulated` to PyYAML — a
    LOOSENING the value crosscheck caught only when PyYAML was installed AND the
    values differed. The stdlib reader exists to govern a machine with NO
    packages, so the refusal must hold with PyYAML gone."""
    real_import = builtins.__import__

    def refuse_yaml(name, *rest, **kw):
        if name == "yaml":
            raise ImportError("no yaml here")
        return real_import(name, *rest, **kw)

    monkeypatch.setattr(builtins, "__import__", refuse_yaml)
    monkeypatch.setattr(P, "_CROSSCHECK_MEMO", None, raising=False)
    root = profile_at(tmp_path, "dup-nopyyaml",
                      "scope: repo\ngate_profile: solo\ngate_profile: regulated\n")
    with pytest.raises(P.ProfileError) as caught:
        P.profile_dials(root)
    msg = str(caught.value)
    assert "gate_profile" in msg and "set twice" in msg, msg
    assert "profile.yml:3" in msg, ("the refusal names the second occurrence", msg)


def test_a_duplicate_components_block_is_refused(tmp_path):
    """**Item 224, and NO sequence-block exemption.** Two top-level `components:`
    blocks are the same disagreement as two scalars: the profile reader MERGED
    them while PyYAML keeps the LAST, so exempting the sequence blocks would leave
    exactly the hand-vs-PyYAML split this refusal closes. Refused by name, like
    every other duplicate top-level key."""
    root = profile_at(tmp_path, "dupcomp",
                      "scope: workspace\ncomponents:\n  - name: a\n"
                      "components:\n  - name: b\n")
    with pytest.raises(P.ProfileError) as caught:
        P.component_count(root)
    msg = str(caught.value)
    assert "components" in msg and "set twice" in msg, msg
    assert "profile.yml:4" in msg, msg


def test_repeated_nested_keys_across_components_are_not_duplicates(tmp_path):
    """**The false-positive control for item 224 (over-refusal, item 117/128).**
    Every component carries its own `name`/`path`/`test_command`, so a dup-key
    check that looked BELOW the top level would refuse every multi-component
    workspace. Only TOP-LEVEL duplicates are refused, and a profile with each
    top-level key once must still read."""
    root = profile_at(tmp_path, "multi",
                      "scope: workspace\ncomponents:\n"
                      "  - name: web\n    path: web\n    test_command: pytest\n"
                      "  - name: api\n    path: api\n    test_command: pytest\n")
    assert P.component_count(root) == 2
    assert P.profile_limits(root) == []
    single = profile_at(tmp_path, "single",
                        "scope: repo\ngate_profile: solo\nsigning: none\n")
    assert P.profile_dials(single)["gate_profile"] == "solo"


def test_both_readers_refuse_a_duplicate_key_the_same_way(tmp_path):
    """**The weld (item 115).** `parse` (policy.yml) and the profile reader each
    refuse a duplicate top-level key, and the SENTENCE is single-sourced in
    `duplicate_key_refusal` so the two cannot drift. Both are driven here and
    both refusals must be that ONE spelling — a restatement would pass this only
    until somebody edited one copy. `parse` builds a dict and catches the second
    key against it; the profile reader walks lines and holds no dict, which is
    why the detection is not shared but the saying is."""
    assert "is set twice - which one is the policy?" in P.duplicate_key_refusal(
        "policy.yml", 2, "gate_profile")
    with pytest.raises(P.PolicyError) as pol:
        P.parse("gate_profile: solo\ngate_profile: team\n", "policy.yml")
    assert str(pol.value) == P.duplicate_key_refusal("policy.yml", 2, "gate_profile")
    root = profile_at(tmp_path, "weld",
                      "scope: repo\ngate_profile: solo\ngate_profile: team\n")
    with pytest.raises(P.ProfileError) as prof:
        P.component_count(root)
    assert str(prof.value) == P.duplicate_key_refusal("profile.yml", 3, "gate_profile")


def test_profile_blocks_names_a_zero_indent_block_once(tmp_path):
    """**A mutation survivor, and a real gap.** `profile_blocks` says it returns
    every top-level key *in the order it sees them*, and it excluded a block's
    body by asking whether the line was INDENTED. Once a column-0 `- ` row sits
    inside the block above it that row is un-indented too, so the old test named
    `components` once per item — a public reader answering a list nobody wrote,
    invisible to the crosscheck because it takes a `set`."""
    for name, indent in (("deep221b", "  "), ("flat221b", "")):
        lines = P._profile_lines(_profile_at(tmp_path,
                                             _one_document_221(indent), name))
        assert P.profile_blocks(lines) == ["scope", "components"], (
            "one document, one answer, at either indent")


def test_a_key_that_already_has_a_value_opens_no_block(tmp_path):
    """The other half of item 221's depth rule, and the half nothing drove.
    `opened` is the top-level key whose own line carried NO value; a key that
    has already SAID something has no body for a column-0 `- ` row to join, so
    that row still names nothing. A reader that let ANY key open a block would
    hand the row to `scope`, and `_profile_block` would then report a line
    nobody wrote inside `scope` as `scope`'s content.

    **No wrong answer is being pointed at here, and the test does not pretend
    otherwise.** PyYAML REFUSES this document, so there is no second reader to
    be caught disagreeing: the crosscheck states a LIMIT and `_profile_lines`
    reads on, which is `profile_limits`' documented contract rather than a
    defect. What is pinned is what THIS reader returns, because the consumers
    enforce that answer whether or not PyYAML could look."""
    text = NL130.join(["scope: repo", "- stray"]) + NL130
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    root = _profile_at(tmp_path, text, "valued221")
    assert P.profile_limits(root) != [], (
        "a file PyYAML cannot read is a stated limit, never a refusal")
    assert list(P._profile_sections(text.splitlines())) == [
        ("scope", "scope: repo"), ("", "- stray")], (
        "`scope` said its value on its own line, so it opened nothing")
    assert P._profile_block(root, "scope") == [], (
        "and a key that opened nothing has nothing inside it")


# ── T494: a quoted command reads as the installer wrote it ──────────────────

# The drive letter is concatenated so the file names no machine path for the
# leak guard to find (`test_no_private_coordinates`).
WINDOWS = '"' + "C" + ':\\Program Files\\run.exe" --check'


def _profile_of(tmp_path: Path, text: str) -> Path:
    root = tmp_path / "ws"
    (root / ".sdlc").mkdir(parents=True, exist_ok=True)
    (root / ".sdlc" / "profile.yml").write_text(text, encoding="utf-8")
    return root


def test_a_quoted_windows_command_reads_as_the_installer_wrote_it(tmp_path):
    """T494. The installer writes every command through `_yaml_dq`, and the
    readers of component, runner and `vcs:` commands took the quotes off and
    left the escapes in - so this command reached the shell with its quotes
    escaped and its backslashes doubled, which is another program. PyYAML, the
    second opinion, reads it as written."""
    import yaml

    q = '"' + si._yaml_dq(WINDOWS) + '"'
    text = ("scope: estate\ngate_profile: team\n"
            f"vcs:\n  commit_command: {q}\n"
            "components:\n"
            '  - name: "api"\n    path: "api"\n'
            f"    test_command: {q}\n"
            f"    vcs:\n      commit_command: {q}\n"
            "runners:\n"
            '  - name: "local"\n'
            f"    command: {q}\n")
    root = _profile_of(tmp_path, text)
    assert yaml.safe_load(text)["components"][0]["test_command"] == WINDOWS
    (api,) = P.components(root)
    assert api["test_command"] == WINDOWS
    assert api["vcs"]["commit_command"] == WINDOWS
    assert P.top_vcs(root)["commit_command"] == WINDOWS
    assert P.runners_declared(root)[0]["command"] == WINDOWS


def test_the_crosscheck_reads_inside_a_sequence_of_maps(tmp_path):
    """T494's other half. The crosscheck compared top-level and one-deep values
    and never an entry of `components:` or `runners:`, so the escapes left in
    every command there were a disagreement with PyYAML nobody could see. An
    escape this reader does not decode - a tab - still is one, and it is
    refused by name rather than run as written."""
    root = _profile_of(tmp_path, (
        "scope: estate\ngate_profile: team\ncomponents:\n"
        '  - name: "api"\n    path: "api"\n    test_command: "run\\tall"\n'))
    with pytest.raises(P.ProfileError, match="components entry 1's test_command"):
        P.components(root)


def test_a_single_quoted_value_reads_its_doubled_quote_as_one(tmp_path):
    """YAML's one escape inside single quotes is a doubled quote, and `_scalar`
    kept both - so `'echo ''hi'''` read `echo ''hi''` here and `echo 'hi'` to
    PyYAML, which the entry crosscheck would now refuse."""
    root = _profile_of(tmp_path, (
        "scope: estate\ngate_profile: team\ncomponents:\n"
        "  - name: \"api\"\n    path: \"api\"\n    test_command: 'echo ''hi'''\n"))
    assert P.components(root)[0]["test_command"] == "echo 'hi'"


# ── T495: an inline vcs: is read, not dropped ────────────────────────────────


def _one_api(tmp_path: Path, *lines: str) -> Path:
    """An estate profile whose one component carries these extra lines."""
    return _profile_of(tmp_path, (
        "scope: estate\ngate_profile: team\ncomponents:\n"
        '  - name: "api"\n    path: "api"\n' + "".join(f"    {ln}\n" for ln in lines)))


def test_a_components_inline_vcs_is_read_not_dropped(tmp_path):
    """T495. A component's `vcs:` written inline was read as nothing, so its
    `deny_raw_git: true` was lost and the harness drove raw git in the very
    repository that forbids it. It is READ, key by key, as the block form is -
    which also agrees with the schema, which cannot tell the two apart (review
    B5-11)."""
    root = _one_api(tmp_path, 'vcs: {deny_raw_git: true, notes: "two, git dirs"}')
    assert P.components(root)[0]["vcs"] == {"deny_raw_git": True,
                                             "notes": "two, git dirs"}


@pytest.mark.parametrize("none", ["{}", "{ }", "{   }", "~", "null", '""', "''", "[]",
                                  "[ ]"])
def test_every_spelling_of_no_vcs_reads_as_nothing(tmp_path, none):
    """Review B5-1. The first fix refused every inline `vcs:` but `{}`, so
    `vcs: ~` - what PyYAML reads as no overrides - took the whole profile, and
    every tool reading it, down with it. (T561 keeps the blank inside an empty
    `{ }` or `[ ]` - and only there.)"""
    assert P.components(_one_api(tmp_path, f"vcs: {none}"))[0]["vcs"] == {}


def test_an_adopters_own_nested_vcs_key_is_not_the_components(tmp_path):
    """Review B5-1: only a `vcs:` at the entry's own key column is the
    component's. One nested under an adopter's own key was refused as if it
    were."""
    root = _one_api(tmp_path, "extras:", "  vcs: something")
    assert P.components(root)[0]["vcs"] == {}


@pytest.mark.parametrize("reader, block, own, nested", [
    (P.top_vcs, "vcs", "push_remote: origin", "deny_raw_git: true"),
    (P.top_vcs, "vcs", "push_remote: origin", "push_command: ./publish.sh"),
    (P.profile_project, "project", "name: mine", "owner: someone"),
    (P.phase_runner_map, "phase_runners", "implementation: claude", "review: codex"),
    (P.gate_overrides, "gates", "G4: hard", "G2: hard"),
])
def test_a_key_the_block_reads_nested_under_an_adopters_own_is_refused(tmp_path, reader, block,
                                                                      own, nested):
    """T602 and review B19-2. A key the block's reader reads counted at any depth inside the
    block, so `vcs:` / `extra:` / `deny_raw_git: true` was the repository's own setting - with
    PyYAML present too, since the crosscheck compares only the keys PyYAML holds at the first
    level. Reading only the block's own column then dropped it in silence, and raw git was
    allowed where the profile meant to deny it. It is refused by name: where a key the block
    reads sits deeper than the block's own keys, nobody can say which was meant.

    Review B19-8: the remedy is followed, and accepted. `gates:` and `phase_runners:` read any
    key, so renaming one cannot help there and is not offered; under `gates:` the key it sat
    under goes too, since it is read as a gate."""
    text = f"{block}:\n  {own}\n  extra:\n    {nested}\n"
    key = nested.split(":")[0]
    with pytest.raises(P.ProfileError,
                       match=rf"^profile\.yml:4: '{key}' sits under 'extra' inside `{block}:`"
                       ) as refused:
        reader(profile_at(tmp_path, block, text))
    takes_any_key = block in ("gates", "phase_runners")
    assert ("rename it" in str(refused.value)) is not takes_any_key, str(refused.value)
    moved = (f"{block}:\n  {own}\n  {nested}\n" if block == "gates" else
             f"{block}:\n  {own}\n  extra:\n  {nested}\n")
    assert reader(profile_at(tmp_path, block + "-moved", moved))
    if not takes_any_key:
        renamed = text.replace(f"    {key}:", f"    my_{key}:")
        assert reader(profile_at(tmp_path, block + "-renamed", renamed)) == reader(
            profile_at(tmp_path, block + "-own", f"{block}:\n  {own}\n"))


@pytest.mark.parametrize("shape, text, said", [
    ("a quote left open to the end of the file",
     'project:\n  name: demo\nvcs:\n  push_remote: origin\n  notes: "ask the team\n'
     "  extra:\n    deny_raw_git: true\n", "'deny_raw_git' sits under 'extra' inside `vcs:`"),
    ("a plain value continued on a line led by a quote",
     "vcs:\n  push_remote: a long\n    'here\n  extra:\n    deny_raw_git: true\n",
     "'deny_raw_git' sits under 'extra' inside `vcs:`"),
    ("the block's first line inside a quoted value",
     'project:\n  name: "open\nvcs:\n  push_remote: a"\n    deny_raw_git: true\n',
     "profile.yml:4: 'push_remote' is inside the quoted value opened at line 2"),
    ("a quoted value closed, and another opened on its line and never closed",
     'vcs:\n  notes: "a\n  b": "c\n    deny_raw_git: true\n',
     "profile.yml:4: 'deny_raw_git' sits under 'b\"' inside `vcs:`"),
])
def test_a_quote_never_closed_silences_no_nested_key(tmp_path, machine, shape, text, said):
    """Review B19-12: B19-9's skip marked every line after a quote left open, to the end of
    the file - a quote never closed, or one the scanner sees where YAML does not - so a nested
    `deny_raw_git: true` below it was neither read nor refused, on both machines, where `main`
    read it; and a skipped first line moved the block's key column. Only a quoted value seen to
    close marks its lines, and a line it marks that holds a key the block reads is refused for
    what it is (review B19-16)."""
    with pytest.raises(P.ProfileError, match=re.escape(said)):
        P.top_vcs(profile_at(tmp_path, "open", text))


@pytest.mark.parametrize("text, line, opened, key", [
    # Review B19-9's two: named as nested keys, they sent a person round a loop.
    ('phase_runners:\n  implementation: claude\n  note: "a long\n    text: here"\n', 4, 3, "text"),
    ('project:\n  description: mine\n  owner: "a long\n    name: thing"\n', 4, 3, "name"),
    # Review B19-16's two: silent on the zero-dependency machine, where `main` read the key.
    ('vcs:\n  notes: "a long\n    deny_raw_git: true\n    push_command: x"\n'
     "  push_remote: origin\n", 3, 2, "deny_raw_git"),
    ('vcs:\n  notes: "a long\n    deny_raw_git: true"\n  push_remote: origin\n', 3, 2,
     "deny_raw_git"),
    # At the block's own column: on `main` this reader took it for the block's key, and PyYAML
    # for the value's text (review B19-21).
    ('vcs:\n  notes: "a\n  deny_raw_git: true"\n', 3, 2, "deny_raw_git"),
    # Review B19-20: line 3 closes one quoted value and opens another, which holds line 4 -
    # and the line that closes a value is that value's, whatever it opens after.
    ('vcs:\n  notes: "a\n  b": "c\n    deny_raw_git: true"\n', 4, 3, "deny_raw_git"),
    ('vcs:\n  notes: "a\n  deny_raw_git: true": "c\n    d"\n', 3, 2, "deny_raw_git"),
])
def test_a_key_inside_a_quoted_value_across_lines_is_refused_as_such(tmp_path, machine, text,
                                                                     line, opened, key):
    """Reviews B19-9 and B19-16: a quoted value opened on one line and closed on a later one
    holds those lines as its text - YAML's reading - while this reader reads a value on its own
    line only, so `main` read a key there and the skip that replaced it read nothing and said
    nothing where PyYAML is absent. Where such a line holds a key the block reads, nobody can
    say which was meant: refused for what it is, alike on both machines."""
    with pytest.raises(P.ProfileError) as refused:
        P._profile_lines(profile_at(tmp_path, "across", text))
    said = str(refused.value)
    assert said.startswith(f"profile.yml:{line}: {key!r} is inside the quoted value opened at "
                           f"line {opened}"), said


def test_text_inside_a_quoted_value_across_lines_is_not_a_key(tmp_path, machine):
    """The other half: a continuation line holding no key the block reads is the value's own
    text, and this rule says nothing of it - the crosscheck refuses the value where PyYAML is
    present, as on `main`."""
    text = 'vcs:\n  notes: "a long\n    more: words"\n  push_remote: origin\n'
    root = profile_at(tmp_path, "words", text)
    try:
        P._profile_lines(root)
    except P.ProfileError as exc:
        assert "inside the quoted value" not in str(exc), str(exc)


def test_a_nested_key_names_the_line_it_sits_under_even_inside_a_quoted_value(tmp_path,
                                                                             machine):
    """Review B19-18: when the block's first line went on with a quoted value, the refusal of a
    deeper key named no line it sat under. The block's own line is taken as `_flat_block` takes
    it, whatever it holds."""
    text = 'project:\n  name: "open\nvcs:\n  zzz: a"\n    deny_raw_git: true\n'
    with pytest.raises(P.ProfileError, match="'deny_raw_git' sits under 'zzz' inside `vcs:`"):
        P._profile_lines(profile_at(tmp_path, "parent", text))


@pytest.mark.parametrize("text, said", [
    ("vcs:\n  : x\n    deny_raw_git: true\n",
     "profile.yml:3: 'deny_raw_git' sits under the key on line 2 (nothing before its colon) "
     "inside `vcs:` - "),
    ("gates:\n  : x\n    : y\n",
     "profile.yml:3: a key with nothing before its colon sits under the key on line 2 (nothing "
     "before its colon) inside `gates:` - "),
    ('gates:\n  G1: "hard\n  : x"\n',
     "profile.yml:3: a key with nothing before its colon is inside the quoted value opened at "
     "line 2, "),
])
def test_a_key_with_nothing_before_its_colon_is_named_by_its_line(tmp_path, machine, text,
                                                                  said):
    """Review B19-19: such a key has no name, so the refusal printed `''` - "sits under ''" -
    sending a person to look for nothing. It says what the key is, and where."""
    with pytest.raises(P.ProfileError) as refused:
        P._profile_lines(profile_at(tmp_path, "nameless", text))
    assert str(refused.value).startswith(said), str(refused.value)


@pytest.mark.parametrize("line, carried, quote, fresh", [
    ('a: "b', "", '"', True),
    ('b" c', '"', "", False),
    ("more words", '"', '"', False),
    ('b": "c', '"', '"', True),       # one quote closed and another opened (review B19-20)
    ('a: "b" c', "", "", False),      # opened and closed: none is open at the end
    ('a: "b" ' + TAB + "c", "", "", False),   # the scan stops at a tab (review B19-24)
    ('a: "b" # c', "", "", False),            # and at a comment
])
def test_the_scanner_says_whether_the_quote_open_at_a_line_end_opened_on_it(line, carried,
                                                                             quote, fresh):
    """`_tab_column`'s fourth value, which `_quoted_lines` reads to say where the quoted value
    holding a line opened."""
    assert P._tab_column(line, carried, 0)[1:] == (quote, 0, fresh)


def test_validate_refuses_a_nested_deny_raw_git(tmp_path):
    """B19-2 where a person meets it: `policy.py --validate` answered `OK - within policy.`
    at exit 0 while the nested `deny_raw_git: true` was read by nobody."""
    root = profile_at(tmp_path, "nested", "vcs:\n  extra:\n    deny_raw_git: true\n")
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "sdlc" / "policy.py"), "--validate",
         "--target", str(root)], capture_output=True, text=True, cwd=str(ROOT))
    assert done.returncode == 2, done.stdout + done.stderr
    assert "'deny_raw_git' sits under 'extra' inside `vcs:`" in done.stdout, done.stdout


@pytest.mark.parametrize("reader, block, own, nested, want", [
    (P.top_vcs, "vcs", "push_remote: origin", "ticket_prefix: OPS", {"push_remote": "origin"}),
    (P.profile_project, "project", "name: mine", "wiki: https://example.invalid/w",
     {"name": "mine"}),
])
def test_an_adopters_own_nested_key_is_left_alone(tmp_path, reader, block, own, nested, want):
    """T602's other half: a key of the adopter's own, nested under their own key, is nothing
    the block's reader reads at any depth - `main` ignored it too - so it is left alone."""
    text = f"{block}:\n  {own}\n  extra:\n    {nested}\n"
    assert reader(profile_at(tmp_path, block, text)) == want


@pytest.mark.parametrize("note", ["# a note", "  # a note", "    # a note"])
def test_a_comment_line_does_not_set_a_blocks_key_column(tmp_path, note):
    """T602's column is the first KEY's. A comment line is blank to the reader and
    `_profile_sections` never yields one; if it did, it would set the column - at column 0
    every key would be deeper and the block would read as empty."""
    root = profile_at(tmp_path, "vcs", f"vcs:\n{note}\n  push_remote: origin\n")
    assert P.top_vcs(root) == {"push_remote": "origin"}


def test_a_vcs_that_is_not_a_mapping_is_refused_as_what_it_is(tmp_path):
    """A scalar where a mapping belongs cannot be read as one - refused by entry,
    saying it is not a mapping rather than calling it inline."""
    with pytest.raises(P.ProfileError, match="components entry 1: `vcs:` holds "
                                             "'something', which is not a mapping"):
        P.components(_one_api(tmp_path, "vcs: something"))


@pytest.mark.parametrize("yes", ["yes", "on", "TRUE", "True"])
def test_deny_raw_git_reads_every_spelling_pyyaml_calls_true(tmp_path, yes):
    """Review B5-4. `deny_raw_git: yes` read False here and True to PyYAML, and
    the entry crosscheck compared text only - so the harness planned a real
    `git worktree add` in a repository the profile forbids it in."""
    root = _one_api(tmp_path, "vcs:", f"  deny_raw_git: {yes}")
    assert P.components(root)[0]["vcs"]["deny_raw_git"] is True


def test_a_typed_value_the_readers_disagree_about_is_refused(tmp_path, machine):
    """Review B5-4's other half: `maybe` is text to PyYAML and was False here -
    refused by the entry crosscheck where PyYAML is present, and read as False,
    raw git allowed, where it is not. Refused on both machines now - at the door
    by the crosscheck where PyYAML is present (review B13-1), by the reader where
    it is not - each naming what to write (T563, T564)."""
    with pytest.raises(P.ProfileError, match="vcs.deny_raw_git.* - write true or false"):
        P.components(_one_api(tmp_path, "vcs:", "  deny_raw_git: maybe"))


@pytest.mark.parametrize("entry", [
    "  -\n    name: api\n    path: api\n    vcs: {deny_raw_git: true}\n",
    "-\n  name: api\n  path: api\n  vcs: {deny_raw_git: true}\n",
])
def test_a_bare_dash_entry_reads_its_own_inline_vcs(tmp_path, entry):
    """Review R2-1. The keys' column was taken from the dash row, which for a
    bare `-` is not where the keys are, so the component's own inline `vcs:`
    was not recognised: `deny_raw_git` lost where PyYAML is absent, and the whole
    profile refused where it is present."""
    root = _profile_of(tmp_path, "scope: estate\ngate_profile: team\ncomponents:\n"
                       + entry)
    assert P.components(root)[0]["vcs"] == {"deny_raw_git": True}


def test_a_list_both_readers_read_alike_is_no_disagreement(tmp_path):
    """Review R2-3. `str(True)` against PyYAML's `true` refused `[true]` - in a
    component, and at the top level since before batch 5 - with a message that
    printed both sides the same."""
    root = _profile_of(tmp_path, (
        "scope: estate\ngate_profile: team\nknown_failures: [true]\ncomponents:\n"
        '  - name: "api"\n    path: "api"\n    known_failures: [true]\n'))
    assert P.components(root)[0]["known_failures"] == [True]
    assert P.profile_list(root, "known_failures") == [True]


def test_a_typed_top_level_boolean_is_compared_as_its_reader_reads_it(tmp_path):
    """Review R2-2. `deny_raw_git: yes` is True to PyYAML and to `top_vcs`, and
    the crosscheck compared the TEXT - so a single repository, whose top-level
    block is the one place the setting lives, could not write it. The same for
    `model_routing: on`, a spelling its own reader documents."""
    from tools.sdlc import models as M

    root = _profile_of(tmp_path, "scope: repo\nmodel_routing: on\nvcs:\n"
                                 "  deny_raw_git: yes\n")
    assert P.top_vcs(root)["deny_raw_git"] is True
    assert M.model_routing(root) is True


def test_a_typed_boolean_the_reader_reads_otherwise_is_refused(tmp_path):
    """R2-2's other half: compared as the reader reads it, `maybe` - False to
    `top_vcs`, text to PyYAML - is a disagreement. Compared as text, the two
    spelled it the same and the reader's False went unexamined. Since T563 the
    reader refuses `maybe` rather than reading it as False, and the door's
    sentence says so rather than naming a reading no reader performs (review
    B13-13)."""
    root = _profile_of(tmp_path, "scope: repo\nvcs:\n  deny_raw_git: maybe\n")
    with pytest.raises(P.ProfileError,
                       match="vcs.deny_raw_git reads 'maybe' to PyYAML and is not a "
                             "boolean as this reader reads it - write true or false"):
        P.top_vcs(root)


def test_the_installers_inline_known_failures_read_as_a_list(tmp_path):
    """Review B5-5. `render_components` writes `known_failures: ["a", "b"]` into
    every estate component, and the reader kept the TEXT - a string whose
    characters `suite.undeclared` then matched, so a declared failure read as
    new. Rendered by the installer here, and read as lists."""
    comps = [{"name": "api", "path": "api", "stack": "python",
              "known_failures": ["test_a", "test_b"]},
             {"name": "lib", "path": "lib", "stack": "python"}]
    root = _profile_of(tmp_path, si.render_profile(si.workspace_profile(comps),
                                                   ["claude"]))
    read = {c["name"]: c.get("known_failures") for c in P.components(root)}
    assert read == {"api": ["test_a", "test_b"], "lib": []}, read


def test_a_null_command_is_no_command(tmp_path):
    """`test_command: ~` was read as the command `~`; YAML's null is nothing."""
    assert P.components(_one_api(tmp_path, "test_command: ~"))[0]["test_command"] == ""


@pytest.mark.parametrize("null", ["~", "null"])
def test_a_null_path_is_refused_not_read_as_the_workspace_root(tmp_path, null):
    """Review R2-6. Reading YAML's null as no text made a component's
    `path: ~` empty - the workspace root to every consumer - where it had
    failed by name before. Refused by entry instead."""
    root = _profile_of(tmp_path, ("scope: estate\ngate_profile: team\ncomponents:\n"
                                  f'  - name: "api"\n    path: {null}\n'))
    with pytest.raises(P.ProfileError, match="components entry 1: `path:` is null"):
        P.components(root)


@pytest.mark.parametrize("entry", [
    '  - name: "api"\n    extras:\n      path: ~\n    path: "api"\n',
    '  - name: "api"\n    path: "api"\n    extras:\n      path: "elsewhere"\n',
])
def test_an_adopters_own_nested_null_path_is_not_the_components(tmp_path, entry):
    """Review R3-1: only the entry's own `path:`, at its keys' column, is the
    component's. An adopter's nested `path: ~` refused a profile whose component
    path was plainly `api` - the `vcs:` check beside it already knew the column.
    Nested AFTER the component's own path, the key was promoted over it, which
    the crosscheck then refused where PyYAML is present (T554); it is not read
    at all now."""
    root = _profile_of(tmp_path, "scope: estate\ngate_profile: team\ncomponents:\n"
                       + entry)
    assert P.components(root)[0]["path"] == "api"


def test_the_project_block_decodes_as_the_other_readers_do(tmp_path):
    """Review B5-2. `profile_project` kept `_unquote` after T494 taught `_scalar`
    YAML's doubled single quote - and the crosscheck compares through `_scalar`,
    so a misread it used to refuse went through in silence."""
    root = _profile_of(tmp_path, (
        "scope: repo\nproject:\n  name: 'Acme''s'\n"
        "  compliance: ['so''c2', \"pci, dss\"]\n"))
    project = P.profile_project(root)
    assert project["name"] == "Acme's"
    assert project["compliance"] == ["so'c2", "pci, dss"]


def test_a_backslash_worktrees_root_is_refused_where_the_schema_cannot(tmp_path):
    """Review B5-7's residual, stated: the policy schema's pattern carries no
    backslash (the leak guard's rule), so the reader and the suite's mirror are
    what refuse a root spelled with one - which the wall would then compare
    against a `/` path and refuse every write under."""
    assert "write 'trees/sub'" in P.worktrees_root_problem("trees\\sub")
    with pytest.raises(ValidationError):
        PolicyModel(worktrees_root="trees\\sub")


def test_a_nameless_runner_is_skipped_not_called_a_disagreement(tmp_path):
    """The entry crosscheck's control. `runners_declared` skips a runner with no
    name by design, so the crosscheck compares what the reader READ, not what it
    kept: matched against PyYAML's list, the kept one would pair `local` with
    the nameless entry and read as a disagreement about a profile it reads
    correctly."""
    root = _profile_of(tmp_path, (
        "scope: repo\nrunners:\n"
        '  - command: "orphan"\n'
        '  - name: "local"\n    command: "agent"\n'))
    assert [r["name"] for r in P.runners_declared(root)] == ["local"]


# ── Batch 13: the profile readers ─────────────────────────────────────────────


@pytest.fixture(params=["with PyYAML", "with no PyYAML"])
def machine(request, monkeypatch):
    """Both machines the profile reader promises to read alike: with PyYAML, and the
    zero-dependency one. The crosscheck's memo is cleared, so the two cannot share an
    answer about the same text."""
    monkeypatch.setattr(P, "_CROSSCHECK_MEMO", None)
    if request.param == "with no PyYAML":
        real_import = builtins.__import__

        def refuse_yaml(name, *rest, **kw):
            if name == "yaml":
                raise ImportError("no yaml here")
            return real_import(name, *rest, **kw)

        monkeypatch.setattr(builtins, "__import__", refuse_yaml)
        with pytest.raises(ImportError):    # the leg bites (review B13-10)
            import yaml  # noqa: F401
    return request.param


def test_a_component_key_nested_under_an_adopters_own_key_is_not_the_components(
        tmp_path, machine):
    """T554. The component reader took a known key at any depth, so a `test_command:`
    under an adopter's own `extras:` was the component's command on both machines - the
    entry crosscheck compared only the keys PyYAML holds, and PyYAML holds none there.
    A component key counts only at its entry's own column."""
    root = _one_api(tmp_path, "extras:", '  test_command: "promoted"')
    assert "test_command" not in P.components(root)[0]


def test_a_vcs_block_nested_under_an_adopters_own_key_is_not_the_components(
        tmp_path, machine):
    """T554: a `vcs:` header nested the same way was taken as the component's."""
    root = _one_api(tmp_path, "extras:", "  vcs:", "    deny_raw_git: true")
    assert P.components(root)[0]["vcs"] == {}


def test_a_key_nested_inside_vcs_is_not_a_vcs_key(tmp_path, machine):
    """T554, one level down: a key nested inside the component's own `vcs:` was taken
    as one of its keys. A `vcs` key counts only at the first column under its header -
    and one written there after the nested block still does."""
    root = _one_api(tmp_path, "vcs:", "  extra:", "    deny_raw_git: true",
                    '  branch_pattern: "feature/*"')
    assert P.components(root)[0]["vcs"] == {"branch_pattern": "feature/*"}


def test_a_component_key_after_an_adopters_nested_block_is_still_read(tmp_path, machine):
    """T554's control: the key column ends an adopter's nested block, and the entry's
    own key after it is the component's again."""
    root = _one_api(tmp_path, "extras:", "  note: x", 'test_command: "real"')
    assert P.components(root)[0]["test_command"] == "real"


def test_a_block_list_at_its_keys_own_column_is_still_a_list(tmp_path, machine):
    """T554's other control: YAML lets a block list sit at its key's own column, and
    its items are the list's, not keys at the entry's column."""
    root = _one_api(tmp_path, "known_failures:", '- "test_a"', '- "test_b"')
    assert P.components(root)[0]["known_failures"] == ["test_a", "test_b"]


def test_the_entry_crosscheck_names_a_value_pyyaml_does_not_hold():
    """T554's other half: the entry crosscheck compared only the keys PyYAML holds, so
    a value this reader invented went unexamined. Handed a PyYAML answer that lacks
    keys the reader read - the way the crosscheck's own can-fail tests work - it names
    each, and neither a default the reader filled in (`role`) nor a key both hold."""
    text = ("scope: estate\ngate_profile: team\ncomponents:\n"
            '  - name: "api"\n    path: "api"\n    test_command: "t"\n'
            "    vcs:\n      deny_raw_git: true\n"
            "runners:\n"
            '  - name: "local"\n    command: "agent"\n')
    lines = [P._strip_comment(line).rstrip() for line in text.splitlines()]
    said = P._entry_disagreement(lines, {"components": [{"name": "api", "path": "api"}],
                                         "runners": [{"name": "local"}]})
    assert said == [
        "components entry 1's test_command has a value here ('t') and none to PyYAML",
        "components entry 1's vcs.deny_raw_git has a value here ('true') and none to "
        "PyYAML",
        "runners entry 1's command has a value here ('agent') and none to PyYAML",
    ], said
    whole = {"components": [{"name": "api", "path": "api", "test_command": "t",
                             "vcs": {"deny_raw_git": True}}],
             "runners": [{"name": "local", "command": "agent"}]}
    assert P._entry_disagreement(lines, whole) == []


def test_a_runner_key_nested_under_an_adopters_own_key_is_not_the_runners(
        tmp_path, machine):
    """T600: the runner reader took a known key at any depth, as T554's component
    reader did - a `command:` under an adopter's `extras:` was the runner's command,
    which the harness runs for a phase, and a nested `phases:` its scope."""
    root = _profile_of(tmp_path, 'scope: repo\nrunners:\n  - name: "local"\n'
                                 '    extras:\n      command: "invented"\n'
                                 "      phases: [review]\n")
    (local,) = P.runners_declared(root)
    assert local == {"name": "local"}, local


def test_a_runner_key_after_an_adopters_nested_block_is_still_read(tmp_path, machine):
    """T600's control: the runner's own keys after a nested block are its own, a block
    list at its key's column included."""
    root = _profile_of(tmp_path, 'scope: repo\nrunners:\n  - name: "local"\n'
                                 "    extras:\n      shade: x\n"
                                 '    command: "agent"\n    phases:\n    - review\n')
    (local,) = P.runners_declared(root)
    assert local == {"name": "local", "command": "agent", "phases": ["review"]}, local


@pytest.mark.parametrize("indicator", [">", "|", ">-", "|+", ">2", "|2-", ">+1"])
def test_a_block_scalar_in_a_component_is_refused_on_both_machines(tmp_path, machine,
                                                                    indicator):
    """T556. A YAML block scalar read as its indicator on the zero-dependency machine -
    a component's `test_command: >` was the command `>`, which P5 would run - because
    the shape rule skipped `components:`. Refused by line on both machines."""
    root = _one_api(tmp_path, f"test_command: {indicator}", "  pytest -q")
    with pytest.raises(P.ProfileError, match="'test_command' is a YAML block scalar"
                                             r" \(.*\) - write the value on one line"):
        P.components(root)


@pytest.mark.parametrize("text, key", [
    ("scope: repo\ntest_command: |\n  pytest -q\n", "'test_command'"),
    ('scope: repo\nrunners:\n  - name: "local"\n    command: >\n      agent run\n',
     "'command'"),
    ("scope: repo\nknown_failures:\n  - >\n    test_a\n", "'known_failures'"),
])
def test_a_block_scalar_is_refused_in_every_block(tmp_path, machine, text, key):
    """T556: at the top level, in a runner, and as a list item too."""
    with pytest.raises(P.ProfileError, match="a YAML block scalar") as refused:
        P.components(_profile_of(tmp_path, text))
    assert key in str(refused.value), refused.value


def test_a_quoted_indicator_is_text_not_a_block_scalar(tmp_path, machine):
    """T556's control: quoted, `>` is text, as YAML reads it."""
    assert P.components(_one_api(tmp_path, 'test_command: ">"'))[0]["test_command"] == ">"


@pytest.mark.parametrize("value, shape", [("&cmd pytest -q", "anchor"),
                                          ("*cmd", "alias"), ("!!str pytest", "tag")])
def test_an_anchor_alias_or_tag_in_a_component_is_refused_on_both_machines(
        tmp_path, machine, value, shape):
    """T601: read as literal text on the zero-dependency machine - `&cmd pytest -q` was
    the command - because the shape rule skipped `components:` and `runners:`."""
    with pytest.raises(P.ProfileError, match=f"'test_command' is a YAML {shape}"):
        P.components(_one_api(tmp_path, f"test_command: {value}"))


def test_a_tag_on_a_runners_command_is_refused_on_both_machines(tmp_path, machine):
    """T601, in the other list-of-maps block."""
    root = _profile_of(tmp_path, 'scope: repo\nrunners:\n  - name: "local"\n'
                                 "    command: !!str agent\n")
    with pytest.raises(P.ProfileError, match="'command' is a YAML tag"):
        P.runners_declared(root)


def test_an_inline_vcs_and_an_adopters_own_flow_mapping_stay_readable(tmp_path, machine):
    """T601's control: `{` is read in an entry - a component's inline `vcs:` - and an
    adopter's own key may hold one; `[` is an inline list."""
    root = _one_api(tmp_path, "vcs: {deny_raw_git: true}", "extras: {a: 1}",
                    'known_failures: ["test_a"]')
    api = P.components(root)[0]
    assert api["vcs"] == {"deny_raw_git": True} and api["known_failures"] == ["test_a"]


@pytest.mark.parametrize("spelling, says, remedy", [
    ("{deny_raw_git:true}", "a space after each colon", "{deny_raw_git: true}"),
    ("{deny_raw_git:\ttrue}", "write spaces, not a tab", "{deny_raw_git: true}"),
    ("{deny_raw_git: true, , branch_pattern: x}", "an empty item",
     "{deny_raw_git: true, branch_pattern: x}"),
])
def test_an_inline_vcs_yaml_reads_otherwise_is_refused_and_its_remedy_read(
        tmp_path, machine, spelling, says, remedy):
    """T560. The inline `vcs:` reader read three spellings YAML does not: no space after
    a colon (one key, `deny_raw_git:true`, to PyYAML - the reader invented `true`), a
    tab after one (which PyYAML cannot read at all), and an empty item. Each is refused,
    saying what to write - and written so, it reads."""
    with pytest.raises(P.ProfileError, match=says):
        P.components(_one_api(tmp_path, f"vcs: {spelling}"))
    fixed = _one_api(tmp_path / "fixed", f"vcs: {remedy}")
    assert P.components(fixed)[0]["vcs"]["deny_raw_git"] is True


@pytest.mark.parametrize("spelling", ["{deny_raw_git: true,}",
                                      "{deny_raw_git: true, notes:}",
                                      '{"deny_raw_git":true}',
                                      '{deny_raw_git: true, "a:b": c}'])
def test_what_yaml_reads_in_an_inline_vcs_stays_readable(tmp_path, machine, spelling):
    """T560's control: a trailing comma, a key with no value, a quoted key with no
    space after its colon, and a colon inside a quoted key are all YAML - PyYAML reads
    each - so none is refused."""
    assert P.components(_one_api(tmp_path, f"vcs: {spelling}"))[0]["vcs"][
        "deny_raw_git"] is True


@pytest.mark.parametrize("spelling", ["{deny_raw_git\t: true}", "{deny_raw_git: \ttrue}",
                                      "{deny_raw_git: true\t}", "{\tdeny_raw_git: true}",
                                      "{deny_raw_git:\t}", '{"deny_raw_git"\t: true}',
                                      "{deny_raw_git: true,\tnotes: x}"])
def test_a_tab_outside_quotes_in_an_inline_vcs_is_refused(tmp_path, machine, spelling):
    """Review B13-3. PyYAML reads no inline mapping with a tab outside quotes, wherever
    it stands, and T560 refused only a tab right after a colon - the reader invented a
    value for the rest, and said of a quoted key's tab what YAML does not do. Each is
    refused, saying to write spaces."""
    with pytest.raises(P.ProfileError, match="a tab outside quotes .* write spaces, not"):
        P.components(_one_api(tmp_path, f"vcs: {spelling}"))


@pytest.mark.parametrize("between", ["\t", " \t", "\t ", "\t\t"])
def test_a_tab_between_vcs_and_its_inline_mapping_is_refused(tmp_path, machine, between):
    """Review B13-12: the tab rule read the value stripped of its edges, so a tab
    between `vcs:` and the `{` - which PyYAML cannot read, measured - went unseen and
    the mapping was read. The rule reads the value as written now."""
    with pytest.raises(P.ProfileError, match="a tab outside quotes .* write spaces, not"):
        P.components(_one_api(tmp_path, f"vcs:{between}{{deny_raw_git: true}}"))


def test_a_tab_inside_a_quoted_value_in_an_inline_vcs_still_reads(tmp_path, machine):
    """B13-3's control: inside quotes a tab is content, and PyYAML reads it so."""
    root = _one_api(tmp_path, 'vcs: {deny_raw_git: true, notes: "a\tb"}')
    assert P.components(root)[0]["vcs"] == {"deny_raw_git": True, "notes": "a\tb"}


@pytest.mark.parametrize("blank", ['" "', "' '", '"   "'])
def test_a_quoted_blank_vcs_is_refused_as_not_a_mapping(tmp_path, machine, blank):
    """T561. Whitespace was removed before the empty spellings were matched, so a quoted
    blank read as no overrides, where every other scalar is refused as not a mapping."""
    with pytest.raises(P.ProfileError, match="which is not a mapping"):
        P.components(_one_api(tmp_path, f"vcs: {blank}"))


@pytest.mark.parametrize("path_line", ["path:", 'path: ""', "path: ''", 'path: "  "',
                                       None])
def test_a_component_whose_path_reads_empty_is_refused(tmp_path, machine, path_line):
    """T562. A component whose path read empty - a bare `path:`, an empty or blank
    string, or no `path:` at all - was rooted at the workspace root by every consumer,
    so P5 ran its suite there. Refused by entry, as a nameless one is; following the
    remedy, `"."` names the workspace root itself, and reads."""
    head = 'scope: estate\ngate_profile: team\ncomponents:\n  - name: "api"\n'
    body = "" if path_line is None else f"    {path_line}\n"
    with pytest.raises(P.ProfileError, match="components entry 1: `path:` is missing or "
                                             "empty"):
        P.components(_profile_of(tmp_path, head + body + '    test_command: "t"\n'))
    fixed = _profile_of(tmp_path / "fixed", head + '    path: "."\n    test_command: "t"\n')
    assert P.components(fixed)[0]["path"] == "."


@pytest.mark.parametrize("where", ["block", "inline", "top"])
@pytest.mark.parametrize("value", ['"true"', '"false"', '"yes"', '"no"', "'on'"])
def test_a_quoted_deny_raw_git_is_refused_on_both_machines(tmp_path, machine, value,
                                                          where):
    """T563 (the owner's ruling A, 2026-10-01). Quoted booleans got three answers: with
    PyYAML, `"true"` and `"false"` were read and `"yes"` and `"no"` refused; with no
    PyYAML, all four were read. A quoted value is refused on both machines - in a
    component's block or inline `vcs:` and at the top level - and the refusal names
    what to write (T564)."""
    if where == "top":
        root = _profile_of(tmp_path, f"scope: repo\nvcs:\n  deny_raw_git: {value}\n")
        with pytest.raises(P.ProfileError, match="write true or false, unquoted") as no:
            P.top_vcs(root)
    else:
        lines = ((f"vcs: {{deny_raw_git: {value}}}",) if where == "inline"
                 else ("vcs:", f"  deny_raw_git: {value}"))
        with pytest.raises(P.ProfileError, match="write true or false, unquoted") as no:
            P.components(_one_api(tmp_path, *lines))
    assert "deny_raw_git" in str(no.value), no.value


@pytest.mark.parametrize("where", ["block", "inline", "top"])
def test_a_quoted_boolean_is_refused_as_quoted(tmp_path, machine, where):
    """T563: the refusal says the value is quoted - the one thing to change - wherever
    the reader is the one that refuses. (With PyYAML, `"yes"` is refused first by the
    crosscheck, which reads it as text; its refusal names what to write too.)"""
    if where == "top":
        root = _profile_of(tmp_path, 'scope: repo\nvcs:\n  deny_raw_git: "true"\n')
        with pytest.raises(P.ProfileError, match=r"`vcs.deny_raw_git` is quoted \(\"true\""):
            P.top_vcs(root)
    else:
        lines = (('vcs: {deny_raw_git: "true"}',) if where == "inline"
                 else ("vcs:", '  deny_raw_git: "true"'))
        with pytest.raises(P.ProfileError, match=r"components entry 1: `vcs.deny_raw_git` "
                                                 r"is quoted \(\"true\""):
            P.components(_one_api(tmp_path, *lines))


@pytest.mark.parametrize("value", ['"true"', '"false"', '"on"', "'off'"])
def test_a_quoted_model_routing_is_refused_on_both_machines(tmp_path, machine, value):
    """T563 for the other key the readers type as boolean."""
    from tools.sdlc import models as M

    root = _profile_of(tmp_path, f"scope: repo\nmodel_routing: {value}\n")
    with pytest.raises((P.ProfileError, M.ModelError),
                       match="write true or false, unquoted") as refused:
        M.model_routing(root)
    assert "model_routing" in str(refused.value), refused.value


def test_a_typed_booleans_refusal_names_its_own_keys_spellings():
    """Review B13-7: the spellings a refusal names are its own key's - `model_routing`
    takes no yes/no - never `deny_raw_git`'s for every key routed through it."""
    with pytest.raises(P.ProfileError) as refused:
        P._typed_boolean('"x"', "`model_routing`", key="model_routing")
    assert P.BOOLEAN_SPELLINGS["model_routing"] in str(refused.value), refused.value
    assert "yes/no" not in str(refused.value), refused.value


def test_a_routing_spelling_pyyaml_takes_is_refused_in_the_persons_own_word(tmp_path):
    """T605 (review B13-15): `model_routing: yes` - a spelling PyYAML reads as a boolean that
    the routing reader does not take - was refused at the door as reading 'true' to PyYAML,
    the person's own word nowhere in the sentence. The word written is kept, and the sentence
    says yes and no are not taken."""
    root = _profile_of(tmp_path, "scope: repo\nmodel_routing: yes\n")
    with pytest.raises(P.ProfileError) as refused:
        P._profile_lines(root)
    said = str(refused.value)
    assert "(written 'yes')" in said and "(yes and no included)" in said, said


@pytest.mark.parametrize("spelling", ["TRUE", "On", "ON", "FALSE", "Off", "OFF"])
def test_a_routing_refusal_names_the_spellings_it_takes(tmp_path, spelling):
    """Review B19-5: the routing refusal said `on/off read the same` and that only yes and
    no were not taken - and `On`, `ON`, `Off`, `OFF`, `TRUE` and `FALSE` are refused too, so a
    person who wrote `ON` was told it reads the same. It names the spellings it takes."""
    root = _profile_of(tmp_path, f"scope: repo\nmodel_routing: {spelling}\n")
    with pytest.raises(P.ProfileError) as refused:
        P._profile_lines(root)
    said = str(refused.value)
    assert "the spellings it takes are true, True, on, false, False and off" in said, said
    assert "read the same" not in said, said


def test_every_spelling_a_typed_reader_takes_reads_alike_to_pyyaml():
    """T605 (review B13-19): the door's typed-key sentence says the reader refuses the value,
    which holds only while every spelling a typed key's reader TAKES reads alike to PyYAML -
    and nothing pinned that: adding `y` to `_YES` would have made it false with the suite
    green. An empty routing value is the key written with no value, read as unset (false),
    which PyYAML reads as null - so it is not a spelling to compare."""
    for spelling in (*P._YES, *P.ROUTING_TRUE):
        assert yaml.safe_load(f"k: {spelling}")["k"] is True, spelling
    for spelling in (*P._NO, *(s for s in P.ROUTING_FALSE if s)):
        assert yaml.safe_load(f"k: {spelling}")["k"] is False, spelling
    for spelling in P._NULLS:
        assert yaml.safe_load(f"k: {spelling}")["k"] is None, spelling


def test_a_typed_keys_sentence_is_handed_its_key_not_read_off_its_label():
    """T605 (review B13-20): `_not_a_boolean` recovered its key from the label's wording -
    the text after its last "'s " - so a label worded any other way named no spellings, or
    another key's. It is handed the key."""
    said = P._not_a_boolean("the routing switch", "model_routing", True, "yes")
    assert said.endswith(P.BOOLEAN_SPELLINGS["model_routing"]), said


def test_model_routing_reads_the_profile_once(tmp_path, monkeypatch):
    """Review B13-8: `model_routing` went through the door twice - once for the value
    as written, once decoded - reading the file and running every rule twice."""
    from tools.sdlc import models as M

    root = _profile_of(tmp_path, "scope: repo\nmodel_routing: on\n")
    calls: list[Path] = []
    real = P._profile_lines
    monkeypatch.setattr(P, "_profile_lines",
                        lambda target: calls.append(target) or real(target))
    assert M.model_routing(root) is True
    assert len(calls) == 1, calls


@pytest.mark.parametrize("value", ['"yes"', "maybe", "1"])
def test_a_components_unreadable_boolean_is_refused_at_the_door(tmp_path, value):
    """Review B13-1. A component's `deny_raw_git` that is not a boolean was refused at
    the door on `main` - by the crosscheck, for every reader - and T563's refusal,
    raised inside the crosscheck and swallowed there, opened it: `policy.py
    --validate` said OK. The crosscheck reads it as the readers did before, so the
    door refuses it again, naming what to write."""
    root = _one_api(tmp_path, "vcs:", f"  deny_raw_git: {value}")
    with pytest.raises(P.ProfileError) as refused:
        P._profile_lines(root)
    said = str(refused.value)
    assert ("components entry 1's vcs.deny_raw_git reads " in said and " to PyYAML and is "
            "not a boolean as this reader reads it - write true or false, unquoted" in said), said
    # Review B13-13: never the crosscheck's own lax reading, which no reader performs.
    assert "here and" not in said, said


@pytest.mark.parametrize("nested", ["note: &n hello", "note: |", "n: !!int 3"])
def test_an_unreadable_shape_in_an_adopters_own_nested_key_is_refused(tmp_path, machine,
                                                                      nested):
    """Review B13-4, recorded as the behaviour chosen: the shape rule refuses what this
    reader cannot read wherever it stands - an adopter's own key nested in an entry
    included, though the entry reader would leave it alone - as it already did for an
    adopter's own key at the top level."""
    lines = ["extras:", f"  {nested}", *(["    line one"] if nested.endswith("|") else [])]
    with pytest.raises(P.ProfileError, match="YAML (anchor|block scalar|tag)"):
        P.components(_one_api(tmp_path, *lines))


@pytest.mark.parametrize("value", ["true", "yes", "on", "false", "no", "off", "", "~"])
def test_an_unquoted_boolean_spelling_still_reads(tmp_path, machine, value):
    """T563's control: every unquoted spelling YAML calls a boolean, and none at all
    (false), still reads - in a component and at the top level."""
    expected = value in ("true", "yes", "on")
    root = _one_api(tmp_path, "vcs:", f"  deny_raw_git: {value}")
    assert P.components(root)[0]["vcs"]["deny_raw_git"] is expected
    top = _profile_of(tmp_path / "top", f"scope: repo\nvcs:\n  deny_raw_git: {value}\n")
    assert P.top_vcs(top)["deny_raw_git"] is expected


def test_a_typed_boolean_disagreement_names_what_to_write(tmp_path, machine):
    """T564. The typed-boolean refusal said `reads 'false' here and 'maybe' to PyYAML`
    and nothing more - and on the zero-dependency machine `maybe` was read as False, raw
    git allowed. It is refused on both now, and each refusal names what is read."""
    root = _profile_of(tmp_path, "scope: repo\nvcs:\n  deny_raw_git: maybe\n")
    with pytest.raises(P.ProfileError, match="write true or false, unquoted"):
        P.top_vcs(root)


def test_the_schema_reads_whitespace_as_python_strips_it():
    """T558's anchor: the schema's padding class is every character `str.strip()`
    removes, which is what the reader strips - built by code point, never `\\s`, which
    JSON would write as the doubled backslash the leak guard reads as a UNC path. Each
    character is a single JSON escape instead."""
    stripped = {chr(c) for c in range(0x110000) if chr(c).isspace()}
    assert set(SCHEMA.WHITESPACE) == stripped
    pattern = SCHEMA.policy_schema()["properties"]["worktrees_root"]["pattern"]
    assert "\\" not in pattern and "\\\\" not in json.dumps(pattern), json.dumps(pattern)


@pytest.mark.parametrize("padded", ["\ttrees", "trees\t", "trees\n", " trees",
                                    chr(0xA0) + "trees", "trees" + chr(0x3000)])
def test_the_schema_refuses_the_worktrees_root_padding_the_reader_refuses(padded):
    """T558. The schema's pattern tested for spaces where the reader strips any
    whitespace, so a tab-padded root passed the schema and was refused by the reader.
    They agree about every whitespace character now."""
    pattern = SCHEMA.policy_schema()["properties"]["worktrees_root"]["pattern"]
    assert P.worktrees_root_problem(padded)
    assert re.search(pattern, padded) is None, padded


def test_the_worktrees_root_pattern_takes_linear_time():
    """Review B13-2. `(?:.|[ws])*` let `.` and the class both take a space, so a value
    holding k spaces cost 2^k paths - 21 s at 28 characters - in the committed schema
    an adopter's editor evaluates. The alternatives are disjoint now; timed on that
    file, with a value the pattern accepts."""
    schema_file = (Path(__file__).resolve().parents[2] / "sdlc_templates" / "schemas"
                   / "policy.schema.json")
    pattern = json.loads(schema_file.read_text(encoding="utf-8"))[
        "properties"]["worktrees_root"]["pattern"]
    started = time.perf_counter()
    assert re.search(pattern, "x" + " " * 24 + "y")
    assert time.perf_counter() - started < 0.25


def test_the_template_states_the_worktrees_root_rule_the_reader_enforces():
    """T555. The template's comment said only that the root is relative to the
    repository, while `policy.validate` refuses blank, `.`, absolute, `..` and any
    spelling but the one with `/` - and the schema sends a reader to that comment."""
    template = (Path(__file__).resolve().parents[2] / "sdlc_templates"
                / "policy.yml").read_text(encoding="utf-8")
    comment = template.split("\nworktrees_root:")[0].rsplit("\n\n", 1)[-1]
    for rule in ("inside the repository", "spelled with `/`", "absolute", "`..`",
                 "padding"):
        assert rule in comment, (rule, comment)
