"""T730 - the ledger check (and GitLab's two scheduled jobs) on GitLab, Bitbucket and Azure.

The GitHub workflows are pinned by `test_ledger_gate.py`, `test_corpus_schedule.py` and
`test_actions_are_pinned.py`. This file asks the same of each other host's files: the same
job and status names, the whole history, every pull request, an image pinned by digest,
the holes said plainly - and, because a CI file nobody has run is the riskiest thing this
installer ships, the one part that CAN run here does: each host's script is executed with
`sh` against real git repositories, with only the host's documented variables set, and the
arguments it hands the check are read back. None of these files has run on a live host;
each says so, and `fixtures/ci-hosts/shapes.md` holds every vendor fact they use.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tests import _project  # noqa: E402

INSTALLER = ROOT / "sdlc-init.py"
TEMPLATES = ROOT / "sdlc_templates"
SHAPES = ROOT / "tools" / "tests" / "fixtures" / "ci-hosts" / "shapes.md"
IMAGE = ("ghcr.io/astral-sh/uv:0.12.1-python3.12-trixie@sha256:"
         "f99e4b4328b336749b2371a6b998bfaec35d058f314f906a0d3100313c397a48")
HOSTS = ("gitlab", "bitbucket", "azure")


def load_installer():
    spec = importlib.util.spec_from_file_location("sdlc_init_ci_tpl", INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sdlc_init_ci_tpl"] = mod
    spec.loader.exec_module(mod)
    return mod


si = load_installer()


def text(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def gh(name: str) -> dict:
    return yaml.safe_load(text(name))


GH_LEDGER_JOB = gh("ledger-check.yml")["jobs"]["ledger"]["name"]
GH_REPLAY_JOB = gh("corpus-replay.yml")["jobs"]["replay"]["name"]
GH_SNAPSHOT_JOB = gh("snapshot-publish.yml")["jobs"]["snapshot"]["name"]


def host_files(host: str) -> list[str]:
    """Every template a host's row names, read off the installer's table."""
    spec = si.CI_HOSTS[host]
    jobs = [j for j in (spec.replay, spec.snapshot) if j]
    return [name for _, name in (*(spec.ledger or ()), *jobs)]


# -- the table and the templates agree ------------------------------------------


@pytest.mark.parametrize("host", HOSTS)
def test_every_host_has_a_ledger_check_and_every_template_is_bundled(host):
    names = host_files(host)
    assert names, f"{host} has no ledger template"
    bundled = set(si._loaded_template_names())
    for name in names:
        assert (TEMPLATES / name).is_file(), name
        assert name in bundled, f"{name} would be missing from a bundle"


@pytest.mark.parametrize("host", HOSTS)
def test_every_template_says_it_has_not_run_on_a_live_host(host):
    for name in host_files(host):
        assert "not yet run against a live host" in text(name).lower(), name
    assert not si.CI_HOSTS[host].run_live


def test_the_same_job_and_status_names_on_every_host():
    gitlab = yaml.safe_load(text("gitlab/sdlc-ledger.yml"))
    assert list(gitlab) == [GH_LEDGER_JOB]
    step = yaml.safe_load(text("bitbucket/bitbucket-pipelines.yml"))[
        "pipelines"]["pull-requests"]["**"][0]["step"]
    assert step["name"] == GH_LEDGER_JOB
    job = yaml.safe_load(text("azure/sdlc-ledger.yml"))["jobs"][0]
    assert job["displayName"] == GH_LEDGER_JOB
    assert job["steps"][-1]["displayName"] == GH_LEDGER_JOB
    assert GH_LEDGER_JOB in text("azure/sdlc-ledger.yml").split("--display-name")[1]
    assert list(yaml.safe_load(text("gitlab/sdlc-corpus-replay.yml"))) == [GH_REPLAY_JOB]
    assert list(yaml.safe_load(text("gitlab/sdlc-graph-snapshot.yml"))) == [GH_SNAPSHOT_JOB]


@pytest.mark.parametrize("name", ["gitlab/sdlc-ledger.yml", "gitlab/sdlc-corpus-replay.yml",
                                  "gitlab/sdlc-graph-snapshot.yml",
                                  "bitbucket/bitbucket-pipelines.yml",
                                  "azure/sdlc-ledger.yml"])
def test_every_image_is_pinned_by_digest_and_is_the_one_the_agents_templates_use(name):
    images = re.findall(r"^\s*(?:image|container):\s*(\S+)", text(name), re.M)
    assert images, f"{name} names no image"
    for image in images:
        assert re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image), image
        assert image == IMAGE, image


def test_every_host_fetches_the_whole_history():
    gitlab = yaml.safe_load(text("gitlab/sdlc-ledger.yml"))[GH_LEDGER_JOB]
    assert gitlab["variables"]["GIT_DEPTH"] == "0"
    step = yaml.safe_load(text("bitbucket/bitbucket-pipelines.yml"))[
        "pipelines"]["pull-requests"]["**"][0]["step"]
    assert step["clone"]["depth"] == "full"
    checkout = yaml.safe_load(text("azure/sdlc-ledger.yml"))["jobs"][0]["steps"][0]
    assert checkout["checkout"] == "self" and checkout["fetchDepth"] == 0
    assert checkout["persistCredentials"] is True
    for host in HOSTS:                       # and a shallow clone is deepened
        assert "--unshallow" in text(f"{host}/sdlc-ledger.sh")


def test_every_host_runs_on_every_pull_request_not_only_sdlc_branches():
    gitlab = yaml.safe_load(text("gitlab/sdlc-ledger.yml"))[GH_LEDGER_JOB]
    assert gitlab["rules"] == [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]
    prs = yaml.safe_load(text("bitbucket/bitbucket-pipelines.yml"))["pipelines"][
        "pull-requests"]
    assert list(prs) == ["**"]
    job = yaml.safe_load(text("azure/sdlc-ledger.yml"))["jobs"][0]
    assert job["condition"] == "eq(variables['Build.Reason'], 'PullRequest')"
    for host in HOSTS:
        assert "sdlc/*" not in text(f"{host}/sdlc-ledger.sh").split("set -eu", 1)[1]


@pytest.mark.parametrize("host", HOSTS)
def test_every_flag_the_script_uses_exists_in_the_shipped_cli(host):
    src = (ROOT / "tools" / "sdlc" / "validate.py").read_text(encoding="utf-8")
    line = next(l for l in text(f"{host}/sdlc-ledger.sh").splitlines()
                if "ledger_check.py" in l and not l.startswith("#"))
    flags = {token for token in line.split() if token.startswith("--")}
    assert flags == {"--ledger", "--target", "--base", "--branch"}
    for flag in flags:
        assert f'"{flag}"' in src, flag


@pytest.mark.parametrize("name,required", [
    ("gitlab/sdlc-ledger.yml", "Pipelines must succeed"),
    ("bitbucket/bitbucket-pipelines.yml", "Minimum number of successful"),
    ("azure/sdlc-ledger.yml", "Build validation"),
])
def test_every_host_says_how_to_make_it_required_and_the_hole_it_cannot_close(name,
                                                                             required):
    body = " ".join(line.lstrip("#").strip() for line in text(name).splitlines())
    body = " ".join(body.split())
    assert required in body
    assert "ON THE BRANCH" in body or "of the merge it checks" in body
    assert "CODEOWNERS" in body or "Automatically included reviewers" in body
    assert si.LEDGER_CHECK_REL in body


def test_gitlab_never_asks_to_edit_the_teams_file_but_says_what_to_include():
    for name in ("gitlab/sdlc-ledger.yml", "gitlab/sdlc-corpus-replay.yml",
                 "gitlab/sdlc-graph-snapshot.yml"):
        rel = next(r for r, n in (*si.CI_HOSTS["gitlab"].ledger, si.CI_HOSTS["gitlab"].replay,
                                  si.CI_HOSTS["gitlab"].snapshot) if n == name)
        assert f"- local: /{rel}" in text(name), name


@pytest.mark.parametrize("name", ["gitlab/sdlc-corpus-replay.yml",
                                  "gitlab/sdlc-graph-snapshot.yml"])
def test_the_scheduled_jobs_push_without_a_token_in_a_url_or_argv(name):
    body = text(name)
    job = next(iter(yaml.safe_load(body).values()))
    assert all("schedule" in r["if"] or "web" in r["if"] for r in job["rules"])
    assert all("$SDLC_JOB ==" in r["if"] for r in job["rules"])
    script = job["script"][0]
    assert "@$SDLC_PUSH_TOKEN" not in script and "${SDLC_PUSH_TOKEN}@" not in script
    assert "password=$SDLC_PUSH_TOKEN" in script      # inside the helper, read at run time
    assert "write_repository" in body and "Pipeline schedules" in body
    assert job["resource_group"]


def test_the_shapes_note_is_dated_and_cites_each_vendor():
    note = SHAPES.read_text(encoding="utf-8")
    assert "2026-12-17" in note
    for source in ("https://docs.gitlab.com/", "https://support.atlassian.com/bitbucket-cloud/",
                   "https://learn.microsoft.com/en-us/azure/devops/"):
        assert source in note
    assert IMAGE.split("@")[1] in note
    assert "not yet run against a live host" in note


# -- each host's script, run --------------------------------------------------------

SH = shutil.which("sh")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), "-c", "user.email=ci@example.invalid",
                           "-c", "user.name=CI", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


#: Stands in for the generated check: prints the arguments the host's script handed it.
STUB = "import sys\nprint('ARGS ' + ' '.join(sys.argv[1:]))\n"


@pytest.fixture()
def pipeline(tmp_path):
    """An `origin` (a local bare repository, never a host) with `main` and a branch
    `sdlc/run-alpha` cut from it; `main` then moves on. Returns (the CI clone, the fork
    point, main's head), the clone checked out at the branch's head."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / ".sdlc").mkdir()
    (seed / ".sdlc" / "ledger_check.py").write_text(STUB, encoding="utf-8")
    (seed / "a.txt").write_text("a\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "base")
    fork = _git(seed, "rev-parse", "HEAD")
    _git(seed, "switch", "-qc", "sdlc/run-alpha")
    (seed / "b.txt").write_text("b\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "change")
    _git(seed, "switch", "-q", "main")
    (seed / "c.txt").write_text("c\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "main moves on")
    main_head = _git(seed, "rev-parse", "HEAD")
    bare = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    ci = tmp_path / "ci"
    _git(tmp_path, "clone", "-q", "--branch", "sdlc/run-alpha", str(bare), str(ci))
    return ci, fork, main_head


ENVS = {
    "gitlab": {"CI_PIPELINE_SOURCE": "merge_request_event",
               "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
               "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "sdlc/run-alpha"},
    "bitbucket": {"BITBUCKET_PR_DESTINATION_BRANCH": "main",
                  "BITBUCKET_BRANCH": "sdlc/run-alpha"},
    "azure": {"BUILD_REASON": "PullRequest",
              "SYSTEM_PULLREQUEST_TARGETBRANCH": "refs/heads/main",
              "SYSTEM_PULLREQUEST_SOURCEBRANCH": "refs/heads/sdlc/run-alpha"},
}
#: The variables a host names its pull request by, cleared from the inherited
#: environment so a run here never reads this machine's.
_HOST_VARS = {key for env in ENVS.values() for key in env}


def run_script(host: str, ci: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    script = ci / "ci-script.sh"
    script.write_text(text(f"{host}/sdlc-ledger.sh"), encoding="utf-8", newline="\n")
    base = {k: v for k, v in os.environ.items() if k not in _HOST_VARS}
    # `python` in the script is this interpreter: put its folder first.
    base["PATH"] = str(Path(sys.executable).parent) + os.pathsep + base.get("PATH", "")
    return subprocess.run([SH, str(script)], cwd=str(ci), env={**base, **env},
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120)


needs_sh = pytest.mark.skipif(SH is None, reason="no sh on PATH")


@needs_sh
def test_gitlab_on_the_source_branch_alone_is_judged_from_the_fork_point(pipeline):
    """A GitLab merge request pipeline runs on the source branch's head. Judged against
    main's head it would read main's newer runs as deleted; the fork point is the base."""
    ci, fork, main_head = pipeline
    run = run_script("gitlab", ci, ENVS["gitlab"])
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == (f"ARGS --ledger --target . --base {fork} "
                                  f"--branch sdlc/run-alpha"), run.stdout
    assert fork != main_head


@needs_sh
@pytest.mark.parametrize("host", ["bitbucket", "azure"])
def test_a_pipeline_on_the_merge_is_judged_from_the_targets_head(pipeline, host):
    """Bitbucket and Azure run on the merge of the two branches; the base is then the
    target's head, as GitHub's `pull_request.base.sha` is."""
    ci, _, main_head = pipeline
    _git(ci, "fetch", "-q", "origin", "main")
    _git(ci, "merge", "-q", "--no-edit", "FETCH_HEAD")
    run = run_script(host, ci, ENVS[host])
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == (f"ARGS --ledger --target . --base {main_head} "
                                  f"--branch sdlc/run-alpha"), run.stdout


@needs_sh
@pytest.mark.parametrize("host", HOSTS)
def test_a_shallow_clone_is_deepened_not_judged_on_nothing(pipeline, tmp_path, host):
    ci, fork, _ = pipeline
    shallow = tmp_path / "shallow"
    origin = _git(ci, "remote", "get-url", "origin")
    _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "sdlc/run-alpha",
         "file://" + Path(origin).as_posix(), str(shallow))
    assert _git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    run = run_script(host, shallow, ENVS[host])
    assert run.returncode == 0, run.stderr
    assert "--base " in run.stdout


@needs_sh
@pytest.mark.parametrize("host", HOSTS)
def test_a_pipeline_that_is_not_a_pull_requests_is_an_error_never_a_pass(pipeline, host):
    ci, _, _ = pipeline
    env = dict(ENVS[host])
    env.pop(next(k for k in env if "TARGET" in k or "DESTINATION" in k))
    run = run_script(host, ci, env)
    assert run.returncode == 2, run.stdout + run.stderr
    assert "ERROR" in run.stderr and "ARGS" not in run.stdout


@needs_sh
@pytest.mark.parametrize("host", HOSTS)
def test_a_target_branch_that_cannot_be_fetched_is_an_error(pipeline, host):
    ci, _, _ = pipeline
    env = {k: (v.replace("main", "no-such-branch") if ("TARGET" in k or "DESTINATION" in k)
               else v) for k, v in ENVS[host].items()}
    run = run_script(host, ci, env)
    assert run.returncode == 2, run.stdout + run.stderr
    assert "could not be fetched" in run.stderr


@needs_sh
def test_a_branch_name_is_data_not_code(pipeline):
    ci, _, _ = pipeline
    env = dict(ENVS["gitlab"], CI_MERGE_REQUEST_SOURCE_BRANCH_NAME='x"; echo PWNED; "')
    run = run_script("gitlab", ci, env)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        run.stdout.splitlines()[0]], run.stdout          # one line: nothing else ran
    assert run.stdout.strip().endswith('--branch x"; echo PWNED; "'), run.stdout


# -- the installer, spawned, on a repository of each host -------------------------------


def make_repo(where: Path, origin: str, files: dict[str, str] | None = None) -> Path:
    where.mkdir(parents=True)
    _git(where, "init", "-q")
    _git(where, "remote", "add", "origin", origin)        # set, never contacted
    for rel, body in (files or {}).items():
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        (where / rel).write_text(body, encoding="utf-8")
    return _project.seed(where)


def with_workspace(root: Path) -> Path:
    """A workspace file inside `root` naming one component, `svc`, a repository."""
    (root / "svc").mkdir()
    _git(root / "svc", "init", "-q")
    ws = root / "sdlc-workspace.toml"
    ws.write_text("schema_version = 1\nroot = '.'\n", encoding="utf-8")
    return ws


def install(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(INSTALLER), "--target", str(root),
                           "--no-graph", "--tools", "claude", *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=600)


def flat(out: str) -> str:
    return " ".join(out.split())


def written_as_templates(root: Path, host: str) -> None:
    for rel, name in si.CI_HOSTS[host].ledger:
        assert (root / rel).read_text(encoding="utf-8") == text(name), rel


def test_a_gitlab_repository_gets_its_files_under_gitlab_and_its_own_file_untouched(
        tmp_path):
    own = "stages: [build, test]\nbuild:\n  script: [make]\n"
    root = make_repo(tmp_path / "gl", "git@gitlab.com:acme/app.git",
                     {".gitlab-ci.yml": own})
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    written_as_templates(root, "gitlab")
    assert (root / ".gitlab-ci.yml").read_text(encoding="utf-8") == own
    assert not (root / ".github").exists()
    out = flat(run.stdout)
    assert "CI host: GitLab - from the origin remote's address (gitlab.com)" in out
    assert "not yet run against a live host" in out
    assert "include: - local: /.gitlab/ci/sdlc-ledger.yml" in out, out
    assert "Pipelines must succeed" in out
    again = install(root)
    for rel, _ in si.CI_HOSTS["gitlab"].ledger:
        assert any(l.split()[:2] == ["=", "unchanged"] and l.endswith(rel)
                   for l in again.stdout.splitlines()), again.stdout


def test_a_gitlab_repository_gets_the_scheduled_jobs_with_no_placeholder(tmp_path):
    root = make_repo(tmp_path / "glc", "https://gitlab.com/acme/app.git")
    run = install(root, "--corpus-replay", "--snapshot-cadence",
                  "--workspace", str(with_workspace(root)))
    jobs = (".gitlab/ci/sdlc-corpus-replay.yml", ".gitlab/ci/sdlc-graph-snapshot.yml")
    for rel in jobs:
        assert (root / rel).is_file(), run.stdout + run.stderr
        body = (root / rel).read_text(encoding="utf-8")
        assert "@@" not in body
        assert f"https://github.com/{si.harness_repo_slug()}.git" in body
    out = flat(run.stdout)
    for rel in jobs:
        assert f"- local: /{rel}" in out, out
    assert not (root / ".github").exists()


def test_a_bitbucket_repository_with_no_pipelines_file_gets_one(tmp_path):
    root = make_repo(tmp_path / "bb", "git@bitbucket.org:acme/app.git")
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    written_as_templates(root, "bitbucket")
    out = flat(run.stdout)
    assert "CI host: Bitbucket Cloud" in out and "Merge checks" in out
    again = install(root)
    assert any(l.split()[:2] == ["=", "unchanged"] and l.endswith("bitbucket-pipelines.yml")
               for l in again.stdout.splitlines()), again.stdout


def test_a_bitbucket_repositorys_own_pipelines_file_is_never_overwritten(tmp_path):
    own = "pipelines:\n  default:\n    - step:\n        script:\n          - make test\n"
    root = make_repo(tmp_path / "bbo", "https://bitbucket.org/acme/app.git",
                     {"bitbucket-pipelines.yml": own})
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    assert (root / "bitbucket-pipelines.yml").read_text(encoding="utf-8") == own
    assert (root / ".bitbucket" / "sdlc-ledger.sh").is_file()
    out = flat(run.stdout)
    assert "bitbucket-pipelines.yml is the repository's own" in out, out
    assert "name: approval ledger" in out and "sh .bitbucket/sdlc-ledger.sh" in out
    assert "#" not in out.split("Merge this into it", 1)[1].split("NOTE:", 1)[0]


def test_a_bitbucket_file_the_installer_wrote_is_kept_in_step(tmp_path):
    root = make_repo(tmp_path / "bbs", "https://bitbucket.org/acme/app.git")
    assert install(root).returncode == 0
    # an older template, as the installer wrote it: the recorded digest still matches
    path = root / "bitbucket-pipelines.yml"
    old = path.read_text(encoding="utf-8").replace("name: approval ledger",
                                                   "name: approval ledger  ")
    digests = root / ".sdlc" / ".installed-digests"
    recorded = digests.read_text(encoding="utf-8")
    assert "bitbucket-pipelines.yml" in recorded, recorded
    path.write_text(old, encoding="utf-8")
    recorded_new = re.sub(r"(bitbucket-pipelines\.yml\t)[0-9a-f]{64}",
                          lambda m: m.group(1) + si._content_digest(old), recorded)
    assert recorded_new != recorded
    digests.write_text(recorded_new, encoding="utf-8")
    run = install(root)
    assert path.read_text(encoding="utf-8") == text("bitbucket/bitbucket-pipelines.yml"), \
        run.stdout


def test_bitbucket_gets_no_scheduled_job_and_says_which_hosts_do(tmp_path):
    root = make_repo(tmp_path / "bbc", "https://bitbucket.org/acme/app.git")
    run = install(root, "--corpus-replay", "--workspace", str(with_workspace(root)))
    out = flat(run.stdout)
    assert "no nightly replay template for Bitbucket Cloud" in out, out
    assert "GitHub and GitLab only" in out


def test_an_azure_repository_gets_its_pipeline_and_the_policy_step(tmp_path):
    root = make_repo(tmp_path / "az", "https://dev.azure.com/acme/proj/_git/app")
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    written_as_templates(root, "azure")
    assert not (root / "azure-pipelines.yml").exists()
    out = flat(run.stdout)
    assert "CI host: Azure DevOps" in out
    assert "Build validation" in out and '"approval ledger"' in out


def test_the_check_the_installer_writes_for_gitlab_runs(tmp_path):
    """The written script, not the template: it finds the check where the installer put
    it. A real check, in a repository with no run: clean."""
    if SH is None:
        pytest.skip("no sh on PATH")
    root = make_repo(tmp_path / "glrun", "git@gitlab.com:acme/app.git")
    assert install(root).returncode == 0
    _git(root, "switch", "-qc", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "install")
    bare = tmp_path / "o.git"
    _git(tmp_path, "clone", "-q", "--bare", str(root), str(bare))
    _git(root, "remote", "set-url", "origin", str(bare))
    _git(root, "switch", "-qc", "feature")
    env = {k: v for k, v in os.environ.items() if k not in _HOST_VARS}
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env.update(CI_PIPELINE_SOURCE="merge_request_event",
               CI_MERGE_REQUEST_TARGET_BRANCH_NAME="main",
               CI_MERGE_REQUEST_SOURCE_BRANCH_NAME="feature")
    run = subprocess.run([SH, ".gitlab/ci/sdlc-ledger.sh"], cwd=str(root), env=env,
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=300)
    assert run.returncode == 0, run.stdout + run.stderr


# -- the Z4 review's fixes ----------------------------------------------------------


def test_a_bitbucket_repository_with_its_own_pipelines_file_is_told_nothing_runs_it(
        tmp_path):
    """Review I1: the step was BLOCKED, and the run's closing NOTE still said the gate
    "is installed but not yet REQUIRED" - an adopter following it turns on Merge checks
    for a build nothing ever queues."""
    own = "pipelines:\n  default:\n    - step:\n        script:\n          - make test\n"
    root = make_repo(tmp_path / "bbi", "https://bitbucket.org/acme/app.git",
                     {"bitbucket-pipelines.yml": own})
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    out = flat(run.stdout)
    assert "installed but not yet REQUIRED" not in out, out
    assert "nothing runs it yet" in out, out
    assert "bitbucket-pipelines.yml is your own" in out


def test_a_bitbucket_pipelines_file_the_installer_writes_gets_the_required_note(tmp_path):
    """The other side of I1: the two notes never both appear."""
    root = make_repo(tmp_path / "bbn", "https://bitbucket.org/acme/app.git")
    out = flat(install(root).stdout)
    assert "installed but not yet REQUIRED" in out
    assert "nothing runs it yet" not in out


def _manifest(root: Path) -> dict:
    import json
    proc = subprocess.run([sys.executable, str(INSTALLER), "--target", str(root),
                           "--manifest"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_the_manifest_never_publishes_a_teams_own_pipelines_file(tmp_path):
    """Review M5: `files` is "a digest per owned path present", which a fleet roll-up
    compares; the adopter's own `bitbucket-pipelines.yml` was listed there."""
    own = "pipelines:\n  default:\n    - step:\n        script:\n          - make test\n"
    root = make_repo(tmp_path / "bbm", "https://bitbucket.org/acme/app.git",
                     {"bitbucket-pipelines.yml": own})
    assert install(root).returncode == 0
    data = _manifest(root)
    for key in ("files", "per_repo", "missing", "unreadable"):
        assert "bitbucket-pipelines.yml" not in data[key], data
    assert ".bitbucket/sdlc-ledger.sh" in data["files"]


def test_the_manifest_still_lists_a_pipelines_file_the_installer_wrote(tmp_path):
    root = make_repo(tmp_path / "bbw", "https://bitbucket.org/acme/app.git")
    assert install(root).returncode == 0
    assert "bitbucket-pipelines.yml" in _manifest(root)["files"]


def test_the_include_note_is_never_an_empty_list():
    """Review M7: with the job's `.yml` blocked (a failed write) the NOTE printed
    "Add to its `include:`" followed by nothing."""
    ops = [{"rel": rel, "status": "blocked", "cause": si.BLOCKED_UNWRITABLE}
           for rel, _ in si.CI_HOSTS["gitlab"].ledger]
    note = si.ci_installed_note("gitlab", ops)
    assert "- local: /.gitlab/ci/sdlc-ledger.yml" in note, note


def test_every_new_job_has_a_timeout_as_githubs_does():
    """Review M8: GitHub's job stops after 5 minutes; a hung job on another host left a
    REQUIRED check pending for ever, blocking every merge."""
    ledger = yaml.safe_load(text("gitlab/sdlc-ledger.yml"))[GH_LEDGER_JOB]
    assert ledger["timeout"] == "10 minutes"
    for name in ("gitlab/sdlc-corpus-replay.yml", "gitlab/sdlc-graph-snapshot.yml"):
        job = next(iter(yaml.safe_load(text(name)).values()))
        assert job["timeout"] == "1 hour", name
    assert yaml.safe_load(text("azure/sdlc-ledger.yml"))["jobs"][0][
        "timeoutInMinutes"] == 10


@pytest.mark.parametrize("host,folder", [("gitlab", ".gitlab/ci"),
                                         ("bitbucket", ".bitbucket"),
                                         ("azure", ".azure-pipelines")])
def test_the_scripts_reach_a_linux_runner_with_lf_endings(tmp_path, host, folder):
    """Suspected S1, settled: `dash` reads a CR as part of a word, so a script checked
    out with CRLF fails on a Linux runner. A clone with `core.autocrlf=true` (a Windows
    adopter's default) and a root `.gitattributes` asking for CRLF still gets LF."""
    url = {"gitlab": "https://gitlab.com/acme/app.git",
           "bitbucket": "https://bitbucket.org/acme/app.git",
           "azure": "https://dev.azure.com/acme/proj/_git/app"}[host]
    root = make_repo(tmp_path / "lf", url, {".gitattributes": "* text eol=crlf\n"})
    assert install(root).returncode == 0
    _git(root, "-c", "core.autocrlf=true", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=true", "commit", "-qm", "install")
    clone = tmp_path / "clone"
    _git(tmp_path, "-c", "core.autocrlf=true", "clone", "-q", str(root), str(clone))
    script = clone / folder / "sdlc-ledger.sh"
    assert b"\r" not in script.read_bytes(), script


def test_the_shapes_note_says_what_is_documented_about_fetching_inside_a_job():
    """Suspected S2 and S3: the scripts fetch from `origin`; what each vendor documents
    about that credential, and Azure's whole container list, are in the note."""
    note = " ".join(SHAPES.read_text(encoding="utf-8").split())
    assert "FF_GIT_URLS_WITHOUT_TOKENS" in note
    assert "persistCredentials" in note
    assert "a later `git fetch` in a step is authenticated: not documented" in note
    for need in ("groupadd", "Node.js", "glibc", "ENTRYPOINT"):
        assert need in note, need
    assert "timeoutInMinutes" in note and "`timeout`" in note
