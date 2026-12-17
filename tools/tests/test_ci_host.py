"""T729 - the installer picks the repository's CI host instead of assuming GitHub.

The ledger check used to be written only as `.github/workflows/sdlc-ledger.yml`, and only
where a `.github/` directory was found. A GitLab, Bitbucket or Azure DevOps repository got
no merge check, and the reason it was given ("create .github/") was the wrong remedy.

The host is placed from two signals - the `origin` remote's address and the CI files the
repository already has - or named with `--ci-host`. What this file defends:

| the shape                                     | what must happen                       |
|-----------------------------------------------|----------------------------------------|
| only a `.github/` directory                   | exactly as before (the gate)           |
| an address and CI files that disagree         | no ledger check, both named            |
| an address no rule knows, no CI file          | no ledger check, today's reason + flag |
| a self-managed server's CI files              | not guessed: `--ci-host` declares it   |
| Bitbucket Data Center                         | the check, no CI file, the command     |
| `--ci-host` given once                        | recorded, so the next run applies it   |

Every installer test here SPAWNS `sdlc-init.py`: what a person sees is a process's output
and exit code. Every `origin` is set with `git remote add` and never contacted.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.tests import _project  # noqa: E402

INSTALLER = ROOT / "sdlc-init.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("sdlc_init_ci_host", INSTALLER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sdlc_init_ci_host"] = mod
    spec.loader.exec_module(mod)
    return mod


si = load_installer()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout


def make_repo(where: Path, origin: str | None = None, files: tuple[str, ...] = (),
              dirs: tuple[str, ...] = ()) -> Path:
    """A git repository with `origin` set (never contacted) and the CI files named."""
    where.mkdir(parents=True)
    _git(where, "init", "-q")
    if origin is not None:
        _git(where, "remote", "add", "origin", origin)
    for rel in dirs:
        (where / rel).mkdir(parents=True, exist_ok=True)
    for rel in files:
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        (where / rel).write_text("# the team's own\n", encoding="utf-8")
    return where


def install(root: Path, *args: str) -> subprocess.CompletedProcess:
    _project.seed(root)
    return subprocess.run([sys.executable, str(INSTALLER), "--target", str(root),
                           "--no-graph", "--tools", "claude", *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=600)


# -- the address --------------------------------------------------------------


@pytest.mark.parametrize("url,host", [
    ("https://github.com/acme/app.git", "github"),
    ("git@github.com:acme/app.git", "github"),
    ("ssh://git@ssh.github.com:443/acme/app.git", "github"),
    ("https://gitlab.com/acme/group/app.git", "gitlab"),
    ("git@gitlab.com:acme/app.git", "gitlab"),
    ("https://user@bitbucket.org/acme/app.git", "bitbucket"),
    ("git@bitbucket.org:acme/app.git", "bitbucket"),
    ("https://dev.azure.com/acme/proj/_git/app", "azure"),
    ("git@ssh.dev.azure.com:v3/acme/proj/app", "azure"),
    ("https://acme.visualstudio.com/proj/_git/app", "azure"),
    ("acme@vs-ssh.visualstudio.com:v3/acme/proj/app", "azure"),
    ("HTTPS://GitLab.COM/acme/app", "gitlab"),
])
def test_a_known_host_is_placed_by_its_address(url, host):
    assert si.ci_host_of_address(url) == host


@pytest.mark.parametrize("url", [
    "https://gitlab.acme.internal/team/app.git",     # self-managed: declared, never guessed
    "git@git.acme.com:team/app.git",
    "https://bitbucket.acme.com/scm/PROJ/app.git",   # Data Center
    "https://github.com.evil.example/acme/app.git",  # a suffix is not the host
    "https://evil.example/github.com/acme/app.git",  # nor is a path
    "https://notgitlab.com/acme/app.git",
])
def test_an_address_no_rule_knows_is_unknown_never_a_guess(url):
    assert si.ci_host_of_address(url) == si.UNKNOWN_HOST


#: A drive letter, joined at run time: a literal drive path in a tracked file is what
#: `test_no_private_coordinates.py` refuses.
DRIVE = "C" + ":"


@pytest.mark.parametrize("url", [
    "/srv/git/app.git", "../app.git", "file:///srv/git/app.git", DRIVE + "\\git\\app.git",
    DRIVE + "/git/app.git",
])
def test_a_local_path_says_nothing_about_a_host(url):
    assert si.ci_host_of_address(url) is None


# -- the decision, in-process ---------------------------------------------------


def test_only_a_github_dir_is_github_as_before(tmp_path):
    root = make_repo(tmp_path / "r", dirs=(".github",))
    ci = si.decide_ci_host(root)
    assert ci.host == "github" and ci.reason is None


def test_a_github_dir_this_run_creates_is_github_as_before(tmp_path):
    root = make_repo(tmp_path / "r")
    assert si.decide_ci_host(root, github_planned=True).host == "github"


def test_nothing_at_all_places_no_host(tmp_path):
    root = make_repo(tmp_path / "r")
    ci = si.decide_ci_host(root)
    assert ci.host is None and ci.reason is None


def test_a_gitlab_address_is_gitlab(tmp_path):
    root = make_repo(tmp_path / "r", "git@gitlab.com:acme/app.git")
    ci = si.decide_ci_host(root)
    assert ci.host == "gitlab" and "gitlab.com" in ci.how


def test_gitlab_ci_files_without_an_address_are_gitlab(tmp_path):
    root = make_repo(tmp_path / "r", files=(".gitlab-ci.yml",))
    ci = si.decide_ci_host(root)
    assert ci.host == "gitlab" and ".gitlab-ci.yml" in ci.how


def test_an_address_and_files_that_disagree_place_nothing_and_name_both(tmp_path):
    root = make_repo(tmp_path / "r", "https://gitlab.com/acme/app.git",
                     dirs=(".github/workflows",))
    ci = si.decide_ci_host(root)
    assert ci.host is None
    assert "gitlab.com" in ci.reason and ".github/workflows" in ci.reason
    assert "--ci-host" in ci.reason


def test_two_hosts_ci_files_place_nothing(tmp_path):
    root = make_repo(tmp_path / "r", files=("bitbucket-pipelines.yml",
                                            "azure-pipelines.yml"))
    ci = si.decide_ci_host(root)
    assert ci.host is None
    assert "bitbucket-pipelines.yml" in ci.reason and "azure-pipelines.yml" in ci.reason


def test_a_self_managed_servers_files_are_not_guessed(tmp_path):
    root = make_repo(tmp_path / "r", "https://gitlab.acme.internal/team/app.git",
                     files=(".gitlab-ci.yml",))
    ci = si.decide_ci_host(root)
    assert ci.host is None
    assert "gitlab.acme.internal" in ci.reason and "--ci-host gitlab" in ci.reason


def test_a_github_dir_on_an_unknown_server_is_github_as_before(tmp_path):
    """GitHub Enterprise Server (and the forges that read `.github/workflows`) got the
    gate before this change; an address no rule knows must not take it away."""
    root = make_repo(tmp_path / "r", "https://git.acme.com/team/app.git",
                     dirs=(".github/workflows",))
    assert si.decide_ci_host(root).host == "github"


def test_a_github_address_with_no_github_dir_is_as_before(tmp_path):
    """Before this change a github.com repository with no `.github/` got no gate and
    the reason to create one. The address alone does not change that."""
    root = make_repo(tmp_path / "r", "https://github.com/acme/app.git")
    reason = si.no_ledger_gate_reason(root)
    assert reason and "has no .github/" in reason


def test_an_explicit_host_wins_over_disagreeing_signals(tmp_path):
    root = make_repo(tmp_path / "r", "https://gitlab.com/acme/app.git",
                     dirs=(".github/workflows",))
    ci = si.decide_ci_host(root, explicit="github")
    assert ci.host == "github" and "--ci-host" in ci.how


def test_explicit_none_places_no_host_and_says_so(tmp_path):
    root = make_repo(tmp_path / "r", dirs=(".github",))
    ci = si.decide_ci_host(root, explicit="none")
    assert ci.host is None and "--ci-host none" in ci.reason


def test_a_target_that_is_no_git_repository_reads_no_parents_origin(tmp_path):
    """A target inside another repository is not that repository: its `origin` is
    not this target's address."""
    outer = make_repo(tmp_path / "outer", "https://gitlab.com/acme/outer.git")
    inner = outer / "sub"
    inner.mkdir()
    assert si.decide_ci_host(inner).host is None


# -- the installer, spawned -------------------------------------------------------


def test_a_github_repo_still_gets_the_gate_and_is_told_the_host(tmp_path):
    root = make_repo(tmp_path / "gh", "https://github.com/acme/app.git",
                     dirs=(".github",))
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    assert (root / si.LEDGER_WORKFLOW_REL).is_file()
    assert "CI host: GitHub" in run.stdout, run.stdout


def test_disagreeing_signals_install_no_check_and_say_why(tmp_path):
    root = make_repo(tmp_path / "mixed", "https://gitlab.com/acme/app.git",
                     dirs=(".github/workflows",))
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (root / si.LEDGER_WORKFLOW_REL).exists()
    assert not (root / si.LEDGER_CHECK_REL).exists()
    assert "no CI ledger gate" in run.stdout
    assert "CI host: not placed" in run.stdout, run.stdout
    assert "--ci-host" in run.stdout


def test_an_unknown_server_with_no_ci_file_gets_todays_reason_and_the_flag(tmp_path):
    root = make_repo(tmp_path / "plain", "https://git.acme.com/team/app.git")
    run = install(root)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "has no .github/" in run.stdout and "--ci-host" in run.stdout
    assert not (root / ".github").exists()


def test_explicit_github_writes_the_gate_where_there_was_no_github_dir(tmp_path):
    root = make_repo(tmp_path / "declared")
    run = install(root, "--ci-host", "github")
    assert run.returncode == 0, run.stdout + run.stderr
    assert (root / si.LEDGER_WORKFLOW_REL).is_file()
    assert "CI host: GitHub - named with --ci-host" in run.stdout, run.stdout


def test_explicit_none_writes_no_check(tmp_path):
    root = make_repo(tmp_path / "none", "https://github.com/acme/app.git",
                     dirs=(".github",))
    run = install(root, "--ci-host", "none")
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (root / si.LEDGER_WORKFLOW_REL).exists()
    assert "--ci-host none" in run.stdout


def test_an_unknown_ci_host_is_a_usage_error(tmp_path):
    root = make_repo(tmp_path / "bad")
    run = install(root, "--ci-host", "jenkins")
    assert run.returncode == 2
    assert "--ci-host" in run.stderr


def test_bitbucket_data_center_gets_the_check_no_ci_file_and_the_command(tmp_path):
    root = make_repo(tmp_path / "dc", "https://bitbucket.acme.com/scm/PROJ/app.git")
    run = install(root, "--ci-host", "bitbucket-dc")
    assert run.returncode == 0, run.stdout + run.stderr
    assert (root / si.LEDGER_CHECK_REL).is_file()
    assert not (root / ".github").exists()
    assert not (root / "bitbucket-pipelines.yml").exists()
    out = " ".join(run.stdout.split())
    assert "Bitbucket Data Center has no CI of its own" in out, out
    assert "Jenkins or Bamboo" in out
    assert "python .sdlc/ledger_check.py --ledger --target ." in out


def test_the_named_host_is_recorded_and_the_next_run_applies_it(tmp_path):
    root = make_repo(tmp_path / "rec")
    first = install(root, "--ci-host", "github")
    assert first.returncode == 0, first.stdout + first.stderr
    record = (root / si.INSTALL_OPTIONS_REL).read_text(encoding="utf-8")
    assert 'ci-host = "github"' in record, record
    second = install(root)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "--ci-host github" in second.stdout, second.stdout
    assert "CI host: GitHub - named with --ci-host" in second.stdout


def test_a_recorded_host_this_installer_does_not_know_is_refused(tmp_path):
    root = make_repo(tmp_path / "badrec")
    (root / ".sdlc").mkdir()
    (root / si.INSTALL_OPTIONS_REL).write_text('ci-host = "jenkins"\n', encoding="utf-8")
    run = install(root)
    assert run.returncode == 1, run.stdout + run.stderr
    assert "ci-host" in run.stderr and "line 1" in run.stderr


def test_a_dry_run_names_the_host_and_how(tmp_path):
    root = make_repo(tmp_path / "dry", "git@gitlab.com:acme/app.git")
    run = install(root, "--dry-run")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "CI host: GitLab - from the origin remote's address (gitlab.com)" \
        in run.stdout, run.stdout


# -- the Z4 review's fixes ----------------------------------------------------------


@pytest.mark.parametrize("env", [
    {"GIT_DIR": "@other/.git"},
    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "remote.origin.url",
     "GIT_CONFIG_VALUE_0": "https://gitlab.com/acme/other.git"},
])
def test_an_inherited_git_environment_does_not_place_another_repositorys_host(
        tmp_path, monkeypatch, env):
    """Review M3: every git hook and `git rebase -x` sets GIT_DIR, and `git -C` does not
    override it - the installer then read ANOTHER repository's origin and wrote that
    host's CI files. The target's own origin is the only address that places it."""
    root = make_repo(tmp_path / "r", "https://bitbucket.org/acme/app.git")
    other = make_repo(tmp_path / "other", "https://gitlab.com/acme/other.git")
    for name, value in env.items():
        monkeypatch.setenv(name, value.replace("@other", str(other)))
    ci = si.decide_ci_host(root)
    assert ci.host == "bitbucket", ci
    assert "bitbucket.org" in ci.how


@pytest.mark.parametrize("url", ["C:git/app.git", "c:app"])
def test_a_drive_letter_without_a_slash_is_a_path_as_git_reads_it(url):
    """Review M10: git takes one letter before the colon as a Windows drive, never an
    scp host - the rule `tools/sdlc/hosts.py` applies to the same question."""
    assert si.address_host(url) is None


def test_a_host_with_no_scheduled_job_names_no_github_path(tmp_path):
    """Review M4: a Bitbucket Data Center repository was told that
    `.github/workflows/sdlc-corpus-replay.yml` "was not written" - a path it will never
    have, the wrong remedy T729 exists to stop giving."""
    root = make_repo(tmp_path / "dc", "https://bitbucket.acme.com/scm/PROJ/app.git")
    run = install(root, "--ci-host", "bitbucket-dc", "--corpus-replay",
                  "--snapshot-cadence")
    assert run.returncode == 0, run.stdout + run.stderr
    out = " ".join(run.stdout.split())
    assert "no nightly replay template for Bitbucket Data Center" in out, out
    assert "no weekly snapshot template for Bitbucket Data Center" in out, out
    assert ".github/" not in run.stdout, run.stdout


def test_the_manifest_names_no_github_path_for_another_host(tmp_path):
    """Review M4: `--manifest` listed the GitHub workflow paths under `missing` for a
    repository placed on another host."""
    import json
    root = make_repo(tmp_path / "dcm", "https://bitbucket.acme.com/scm/PROJ/app.git")
    assert install(root, "--ci-host", "bitbucket-dc").returncode == 0
    proc = subprocess.run([sys.executable, str(INSTALLER), "--target", str(root),
                           "--manifest"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    named = [*data["missing"], *data["files"], *data["unreadable"]]
    assert not [rel for rel in named if rel.startswith(".github/workflows/")], data
    assert si.LEDGER_CHECK_REL in data["files"]


def test_a_target_with_no_host_still_lists_the_github_gate_as_missing(tmp_path):
    """The other side of M4: a target no host is placed for is described as every
    release before T729 described it."""
    root = make_repo(tmp_path / "plain")
    owned, _ = si.owned_ops(root)
    assert si.LEDGER_WORKFLOW_REL in owned


def test_disagreeing_signals_name_a_gate_already_installed(tmp_path):
    """Review M6: a repository that already had the GitHub gate and then gained a GitLab
    origin stopped having it refreshed in silence. The reason says it is there and how
    to keep it."""
    root = make_repo(tmp_path / "moved", "https://gitlab.com/acme/app.git",
                     dirs=(".github/workflows",))
    (root / si.LEDGER_WORKFLOW_REL).write_text("# installed earlier\n", encoding="utf-8")
    ci = si.decide_ci_host(root)
    assert ci.host is None
    assert f"{si.LEDGER_WORKFLOW_REL} is already installed here" in ci.reason, ci.reason
    assert "--ci-host github" in ci.reason


def test_the_host_line_for_a_host_with_no_ci_says_no_ci_file_is_written():
    """Review M10: Bitbucket Data Center gets no CI file, so "its CI files are not yet run
    against a live host" described files that do not exist."""
    line = si.ci_host_line(si.CiDecision("bitbucket-dc", "named with --ci-host", None,
                                         True))
    assert "its CI files" not in line, line
    assert "no CI file is written" in line, line
