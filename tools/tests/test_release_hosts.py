"""P8 on git hosts beyond GitHub (T731, item 4 HO3).

`release.py` found, opened and read the checks of a pull request only through
`gh`, so a run on GitLab, Bitbucket or Azure DevOps could not be released at
all. These tests stand in a local stdlib HTTP server per host, answering with
the shapes in `fixtures/hosts/shapes-2026-12-17.md` (copied from each vendor's
documentation), so no binary and no network is needed.

The properties worth more than the rest:

* **Only green passes, on every host.** Each host's words are translated at the
  boundary into the words `release.verdict` already reads; a word nobody
  documented never becomes a pass.
* **A host the remote does not name is refused, never taken for GitHub.**
* **The token goes in a request header only**, never in the address, argv or
  output, and never follows a redirect.
* **No merge**: no host's code can send anything but a read, or the one POST
  that opens a pull request.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.sdlc import hosts as H  # noqa: E402
from tools.sdlc import release as R  # noqa: E402

TOKEN = "fake" * 6  # an expression, so no scanner reads it as a secret
SHA = "a91957a858320c0e17f3a0eca7cfacbff50ea29a"
SHAPES = ROOT / "tools" / "tests" / "fixtures" / "hosts" / "shapes-2026-12-17.md"


# ── a fake host: answers what the shapes note documents, records what it was asked ──


class Fake:
    """A loopback HTTP server. `routes` maps (METHOD, path) to an answer; the
    query is matched only when the route's key carries one."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], tuple[int, object, dict]] = {}
        self.seen: list[dict] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest's output clean
                pass

            def _answer(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                parts = urlsplit(self.path)
                fake.seen.append({"method": self.command, "path": parts.path,
                                  "query": parse_qs(parts.query), "raw": self.path,
                                  "headers": dict(self.headers.items()),
                                  "body": json.loads(body) if body else None})
                found = (fake.routes.get((self.command, self.path))
                         or fake.routes.get((self.command, parts.path)))
                if found is None:
                    status, payload, headers = 404, {"message": "404 Not found"}, {}
                else:
                    status, payload, headers = found
                data = (payload if isinstance(payload, bytes)
                        else json.dumps(payload).encode("utf-8"))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value.replace("{base}", fake.base))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def on(self, method: str, path: str, payload: object, status: int = 200,
           headers: dict | None = None) -> None:
        self.routes[(method, path)] = (status, payload, headers or {})

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    server = Fake()
    yield server
    server.close()


@pytest.fixture
def tokens(monkeypatch):
    for name in H.TOKEN_VARIABLES.values():
        monkeypatch.setenv(name, TOKEN)


def _repo(tmp_path: Path, url: str) -> Path:
    r = tmp_path / "repo with space"
    r.mkdir()
    subprocess.run(["git", "-C", str(r), "init", "-q"], check=True,
                   capture_output=True, timeout=120)
    subprocess.run(["git", "-C", str(r), "remote", "add", "origin", url],
                   check=True, capture_output=True, timeout=120)
    return r


def _bb_place(base: str) -> H.Place:
    """Bitbucket Cloud aimed at a loopback fake. Built directly: `place` refuses an
    `--api-url` for Bitbucket Cloud (review M2), whose API is one address."""
    return H.Place("bitbucket", "bitbucket.org", ("ws", "app"), base + "/2.0")


def _token_never_leaves_the_header(fake: Fake) -> None:
    assert fake.seen, "the fake was never asked anything"
    for seen in fake.seen:
        assert TOKEN not in seen["raw"], seen["raw"]
        assert TOKEN not in json.dumps(seen["body"] or {})


# ── where the host comes from ───────────────────────────────────────────────


@pytest.mark.parametrize("url, kind, path", [
    ("https://github.com/acme/app.git", "github", ("acme", "app")),
    ("git@github.com:acme/app.git", "github", ("acme", "app")),
    ("https://gitlab.com/group/sub/app.git", "gitlab", ("group", "sub", "app")),
    ("git@gitlab.com:group/app.git", "gitlab", ("group", "app")),
    ("https://bitbucket.org/ws/app.git", "bitbucket", ("ws", "app")),
    ("git@bitbucket.org:ws/app.git", "bitbucket", ("ws", "app")),
    ("https://acme@dev.azure.com/acme/Fabrikam/_git/app", "azure", ("Fabrikam", "app")),
    ("git@ssh.dev.azure.com:v3/acme/Fabrikam/app", "azure", ("Fabrikam", "app")),
    ("https://acme.visualstudio.com/DefaultCollection/Fabrikam/_git/app", "azure",
     ("Fabrikam", "app")),
    ("https://dev.azure.com/acme/_git/app", "azure", ("app", "app")),
])
def test_a_public_host_is_placed_from_its_address(url, kind, path):
    placed = H.place(url)
    assert placed.kind == kind
    assert placed.path == path


def test_azure_cloud_addresses_all_reach_one_api_root():
    for url in ("https://dev.azure.com/acme/Fabrikam/_git/app",
                "git@ssh.dev.azure.com:v3/acme/Fabrikam/app",
                "https://acme.visualstudio.com/Fabrikam/_git/app"):
        assert H.place(url).api_url == "https://dev.azure.com/acme"


@pytest.mark.parametrize("url", [
    "https://git.acme.internal/group/app.git",
    "git@scm.acme.internal:7999/PROJ/app.git",
    "/some/local/path",
    "",
])
def test_an_address_nobody_can_place_is_refused_not_taken_for_github(url):
    with pytest.raises(H.HostError) as exc:
        H.place(url)
    said = str(exc.value)
    assert "never treated as GitHub" in said or "cannot place" in said


def test_a_self_managed_server_is_placed_by_the_kind_a_person_gives():
    gl = H.place("https://git.acme.internal/gitlab/group/app.git", "gitlab",
                 "https://git.acme.internal/gitlab/api/v4")
    assert gl.path == ("group", "app"), "the server's sub-path is not the project's"
    assert gl.api_url == "https://git.acme.internal/gitlab/api/v4"
    assert H.place("https://git.acme.internal/group/app.git",
                   "gitlab").api_url == "https://git.acme.internal/api/v4"
    dc = H.place("https://scm.acme.internal/bb/scm/PROJ/app.git", "bitbucket-dc")
    assert (dc.path, dc.api_url) == (("PROJ", "app"), "https://scm.acme.internal/bb/rest")
    assert H.place("ssh://git@scm.acme.internal:7999/proj/app.git",
                   "bitbucket-dc").path == ("proj", "app")
    az = H.place("https://tfs.acme.internal/tfs/Main/Fabrikam/_git/app", "azure")
    assert (az.path, az.api_url) == (("Fabrikam", "app"), "https://tfs.acme.internal/tfs/Main")


def test_bitbucket_cloud_is_never_declared_for_another_server():
    """Its API is api.bitbucket.org whatever the remote says, so a server an
    organisation runs would send its token to a third party (Agents' item 4 I1)."""
    with pytest.raises(H.HostError) as exc:
        H.place("https://scm.acme.internal/scm/PROJ/app.git", "bitbucket")
    assert "bitbucket-dc" in str(exc.value)


def test_a_kind_that_contradicts_a_public_host_is_refused():
    with pytest.raises(H.HostError):
        H.place("https://gitlab.com/group/app.git", "azure")


@pytest.mark.parametrize("api", ["http://gitlab.acme.internal/api/v4",
                                 "ftp://127.0.0.1/api/v4",
                                 "https://user:pw@gitlab.acme.internal/api/v4",
                                 "https://gitlab.acme.internal/api/v4?private_token=x"])
def test_only_https_carries_a_token_except_a_loopback_test_server(api):
    with pytest.raises(H.HostError):
        H.place("https://gitlab.com/group/app.git", "", api)
    assert H.place("https://gitlab.com/group/app.git", "",
                   "http://127.0.0.1:9/api/v4").api_url == "http://127.0.0.1:9/api/v4"


def test_the_token_names_and_the_live_label_are_documented():
    assert H.TOKEN_VARIABLES == {"gitlab": "AGENTIC_GITLAB_TOKEN",
                                 "bitbucket": "AGENTIC_BITBUCKET_TOKEN",
                                 "bitbucket-dc": "AGENTIC_BITBUCKET_DC_TOKEN",
                                 "azure": "AGENTIC_AZURE_DEVOPS_TOKEN"}
    module = (ROOT / "tools" / "sdlc" / "hosts.py").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in (module, readme, R.__doc__ or ""):
        assert H.UNTRIED in text
    for name in H.TOKEN_VARIABLES.values():
        assert name in readme
    assert SHAPES.is_file()


# ── the token ───────────────────────────────────────────────────────────────


def test_no_token_is_could_not_look_and_names_the_variable(monkeypatch, fake):
    monkeypatch.delenv("AGENTIC_GITLAB_TOKEN", raising=False)
    placed = H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4")
    with pytest.raises(H.HostError) as exc:
        H.connect(placed).checks(1)
    assert "AGENTIC_GITLAB_TOKEN" in str(exc.value)
    assert fake.seen == [], "nothing is asked without a token"


def test_a_token_with_a_line_break_is_refused(monkeypatch, fake):
    monkeypatch.setenv("AGENTIC_GITLAB_TOKEN", "abc\r\nX-Injected: 1")
    placed = H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4")
    with pytest.raises(H.HostError):
        H.connect(placed).checks(1)
    assert fake.seen == []


def test_each_host_sends_the_token_in_its_documented_header(tokens, fake):
    import base64

    fake.on("GET", "/api/v4/projects/group%2Fapp/merge_requests", [])
    fake.on("GET", "/2.0/repositories/ws/app/pullrequests", {"values": []})
    fake.on("GET", "/rest/api/latest/projects/PROJ/repos/app/pull-requests",
            {"values": [], "isLastPage": True})
    fake.on("GET", "/acme/Fabrikam/_apis/git/repositories/app/pullrequests",
            {"value": [], "count": 0})
    cases = [
        (H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4"),
         ("PRIVATE-TOKEN", TOKEN)),
        (_bb_place(fake.base),
         ("Authorization", f"Bearer {TOKEN}")),
        (H.place("https://scm.acme.internal/scm/PROJ/app.git", "bitbucket-dc",
                 fake.base + "/rest"), ("Authorization", f"Bearer {TOKEN}")),
        (H.place("https://dev.azure.com/acme/Fabrikam/_git/app", "",
                 fake.base + "/acme"),
         ("Authorization",
          "Basic " + base64.b64encode(f":{TOKEN}".encode()).decode())),
    ]
    for placed, (header, value) in cases:
        fake.seen.clear()
        assert H.connect(placed).find_pr("sdlc/r1") is None
        got = {k.lower(): v for k, v in fake.seen[-1]["headers"].items()}
        assert got.get(header.lower()) == value, placed.kind
        _token_never_leaves_the_header(fake)


def test_a_redirect_is_not_followed_so_the_token_goes_nowhere_else(tokens, fake):
    fake.on("GET", "/api/v4/projects/group%2Fapp/merge_requests", {}, status=302,
            headers={"Location": "https://elsewhere.invalid/steal"})
    placed = H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4")
    with pytest.raises(H.HostError) as exc:
        H.connect(placed).find_pr("sdlc/r1")
    assert "redirect" in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_a_next_page_on_another_origin_is_refused(tokens, fake):
    fake.on("GET", "/2.0/repositories/ws/app/pullrequests",
            {"values": [], "next": "https://evil.invalid/2.0/page2"})
    placed = _bb_place(fake.base)
    with pytest.raises(H.HostError) as exc:
        H.connect(placed).find_pr("sdlc/r1")
    assert "next page" in str(exc.value)


def test_an_error_answer_never_echoes_the_token(tokens, fake):
    fake.on("GET", "/api/v4/projects/group%2Fapp/merge_requests",
            {"message": f"bad token {TOKEN}"}, status=401)
    placed = H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4")
    with pytest.raises(H.HostError) as exc:
        H.connect(placed).find_pr("sdlc/r1")
    assert "401" in str(exc.value) and "AGENTIC_GITLAB_TOKEN" in str(exc.value)
    assert TOKEN not in str(exc.value)


# ── no merge, on any host ───────────────────────────────────────────────────


def test_no_host_can_send_anything_but_a_read_or_the_one_open(tokens, fake):
    """Enforced at the one door every request goes through, not promised."""
    for url, kind, api in (("https://gitlab.com/g/app.git", "", "/api/v4"),
                           ("https://bitbucket.org/ws/app.git", "", "/2.0"),
                           ("https://scm.acme.internal/scm/P/app.git", "bitbucket-dc", "/rest"),
                           ("https://dev.azure.com/acme/F/_git/app", "", "/acme")):
        host = H.connect(_bb_place(fake.base) if "bitbucket.org" in url
                         else H.place(url, kind, fake.base + api))
        for method, path in (("PUT", host.create_path + "/1/merge"),
                             ("POST", host.create_path + "/1/merge"),
                             ("PATCH", host.create_path + "/1"),
                             ("DELETE", host.create_path + "/1"),
                             ("POST", host.create_path + "/1/approve")):
            with pytest.raises(H.HostError) as exc:
                host.api.call(method, path)
            assert "never merges" in str(exc.value)
    assert fake.seen == [], "a refused call reached the host"


def test_no_merge_complete_or_accept_literal_exists_in_the_host_code():
    """The AST sweep `test_release.py` makes of `release.py`, for the REST hosts:
    a merge is a path segment `merge` (GitLab, both Bitbuckets) or a status
    `completed` (Azure); approvals are `approve`/`accept`."""
    src = (ROOT / "tools" / "sdlc" / "hosts.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)):
            first = (node.body or [None])[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                skip.add(id(first.value))
    literals = [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and id(n) not in skip]
    banned_segments = {"merge", "approve", "accept", "decline", "complete",
                       "unapprove", "bulk_publish"}
    for text in literals:
        segments = {s for part in text.replace("?", "/").split("/") for s in [part]}
        assert not (segments & banned_segments), text
        assert text not in {"completed", "completionOptions", "autoCompleteSetBy",
                            "PUT", "PATCH", "DELETE"}, text
    assert "GET" in literals and "POST" in literals, "the sweep is not looking"


# ── GitLab ──────────────────────────────────────────────────────────────────


def _gitlab(fake: Fake) -> H.Host:
    return H.connect(H.place("https://gitlab.com/group/app.git", "", fake.base + "/api/v4"))


P_GL = "/api/v4/projects/group%2Fapp"


def _gitlab_mr(fake: Fake, jobs: list[dict], pipeline_status: str = "success",
               pipelines: list[dict] | None = None) -> None:
    fake.on("GET", f"{P_GL}/merge_requests/1",
            {"iid": 1, "source_branch": "sdlc/r1", "target_branch": "main", "sha": SHA,
             "source_project_id": 3, "target_project_id": 3,
             "web_url": "https://gitlab.com/group/app/-/merge_requests/1"})
    fake.on("GET", f"{P_GL}/repository/branches/sdlc%2Fr1", {"name": "sdlc/r1",
                                                            "commit": {"id": SHA}})
    fake.on("GET", f"{P_GL}/pipelines", pipelines if pipelines is not None else [
        {"id": 47, "project_id": 3, "status": pipeline_status, "source": "push",
         "ref": "sdlc/r1", "sha": SHA, "web_url": "https://gitlab.com/p/47"}])
    fake.on("GET", f"{P_GL}/merge_requests/1/pipelines", [])
    fake.on("GET", f"{P_GL}/pipelines/47/jobs", jobs)


def _job(name: str, status: str, allow_failure: bool = False, id_: int = 7) -> dict:
    return {"id": id_, "name": name, "status": status, "allow_failure": allow_failure,
            "web_url": f"https://gitlab.com/p/-/jobs/{id_}"}


def test_gitlab_finds_the_open_merge_request_of_this_branch_not_a_forks(tokens, fake):
    fake.on("GET", f"{P_GL}/merge_requests", [
        {"iid": 9, "source_branch": "sdlc/r1", "source_project_id": 5,
         "target_project_id": 3, "web_url": "https://gitlab.com/x/9"},
        {"iid": 4, "source_branch": "sdlc/r1", "source_project_id": 3,
         "target_project_id": 3, "web_url": "https://gitlab.com/group/app/-/merge_requests/4"},
    ])
    found = _gitlab(fake).find_pr("sdlc/r1")
    assert found == {"number": 4, "url": "https://gitlab.com/group/app/-/merge_requests/4",
                     "headRefName": "sdlc/r1"}
    asked = fake.seen[-1]["query"]
    assert asked["state"] == ["opened"] and asked["source_branch"] == ["sdlc/r1"]


def test_gitlab_opens_a_merge_request_onto_the_default_branch(tokens, fake):
    fake.on("GET", P_GL, {"id": 3, "default_branch": "trunk"})
    fake.on("POST", f"{P_GL}/merge_requests",
            {"iid": 5, "web_url": "https://gitlab.com/group/app/-/merge_requests/5"}, 201)
    got = _gitlab(fake).open_pr("sdlc/r1", "Title", "Body")
    assert got == {"url": "https://gitlab.com/group/app/-/merge_requests/5"}
    sent = fake.seen[-1]
    assert sent["method"] == "POST"
    assert sent["body"] == {"source_branch": "sdlc/r1", "target_branch": "trunk",
                            "title": "Title", "description": "Body"}


@pytest.mark.parametrize("jobs, pipeline, state", [
    ([_job("test", "success")], "success", R.GREEN),
    ([_job("test", "failed")], "failed", R.RED),
    ([_job("test", "running")], "running", R.PENDING),
    ([_job("test", "skipped")], "skipped", R.PENDING),
    ([_job("test", "manual")], "manual", R.PENDING),
    ([_job("test", "canceled")], "canceled", R.RED),
    ([_job("test", "failed", allow_failure=True)], "success", R.PENDING),
    ([_job("test", "teleported")], "success", R.UNKNOWN),
    ([], "failed", R.RED),  # a pipeline whose CI file is wrong has no job
])
def test_gitlab_job_words_keep_their_meaning(tokens, fake, jobs, pipeline, state):
    _gitlab_mr(fake, jobs, pipeline)
    found = R.verdict(_gitlab(fake).checks(1))
    assert found["state"] == state, found


def test_gitlab_with_no_pipeline_is_none_not_green(tokens, fake):
    _gitlab_mr(fake, [], pipelines=[])
    assert R.verdict(_gitlab(fake).checks(1))["state"] == R.NONE


def test_gitlab_ignores_an_older_pushs_pipeline_but_not_a_merged_result(tokens, fake):
    """A merge-request pipeline on another commit counts only when that commit is
    a merge of this head; one GitLab no longer has cannot be told: unknown."""
    _gitlab_mr(fake, [_job("test", "success")])
    fake.on("GET", f"{P_GL}/merge_requests/1/pipelines", [
        {"id": 60, "sha": "b" * 40, "ref": "refs/merge-requests/1/head", "status": "failed",
         "source": "merge_request_event"},
        {"id": 61, "sha": "c" * 40, "ref": "refs/merge-requests/1/train", "status": "failed",
         "source": "merge_request_event"},
    ])
    fake.on("GET", f"{P_GL}/repository/commits/{'b' * 40}", {"id": "b" * 40,
                                                             "parent_ids": ["d" * 40]})
    found = R.verdict(_gitlab(fake).checks(1))
    assert found["state"] == R.UNKNOWN, found
    assert any("cannot be told" in u for u in found["unknown"])


def test_gitlab_reads_a_failing_jobs_log(tokens, fake):
    _gitlab_mr(fake, [_job("test", "failed", id_=77)], "failed")
    fake.on("GET", f"{P_GL}/jobs/77/trace", b"line 1\nAssertionError: boom\n")
    host = _gitlab(fake)
    rows = host.checks(1)
    bad = [r for r in rows if r["name"] == "test"][0]
    assert "AssertionError: boom" in host.log(bad)


# ── Bitbucket Cloud ─────────────────────────────────────────────────────────


R_BB = "/2.0/repositories/ws/app"


def _bitbucket(fake: Fake) -> H.Host:
    return H.connect(_bb_place(fake.base))


def _bb_pr(fake: Fake, statuses: list[dict]) -> None:
    fake.on("GET", f"{R_BB}/pullrequests/3",
            {"id": 3, "source": {"branch": {"name": "sdlc/r1"}, "commit": {"hash": "a9195"}}})
    fake.on("GET", f"{R_BB}/refs/branches/sdlc%2Fr1",
            {"name": "sdlc/r1", "target": {"hash": SHA}})
    fake.on("GET", f"{R_BB}/commit/{SHA}/statuses", {"values": statuses, "page": 1})


def test_bitbucket_finds_by_source_branch_and_skips_a_fork(tokens, fake):
    same = {"full_name": "ws/app"}
    fake.on("GET", f"{R_BB}/pullrequests", {"values": [
        {"id": 8, "source": {"branch": {"name": "sdlc/r1"},
                             "repository": {"full_name": "other/app"}},
         "destination": {"repository": same}, "links": {"html": {"href": "x"}}},
        {"id": 3, "source": {"branch": {"name": "sdlc/r1"}, "repository": same},
         "destination": {"repository": same},
         "links": {"html": {"href": "https://bitbucket.org/ws/app/pull-requests/3"}}},
    ]})
    found = _bitbucket(fake).find_pr("sdlc/r1")
    assert found == {"number": 3, "url": "https://bitbucket.org/ws/app/pull-requests/3",
                     "headRefName": "sdlc/r1"}
    assert fake.seen[-1]["query"]["q"] == ['source.branch.name="sdlc/r1"']


def test_bitbucket_refuses_a_branch_it_cannot_quote_in_a_query(tokens, fake):
    with pytest.raises(H.HostError):
        _bitbucket(fake).find_pr('sdlc/"r1')
    assert fake.seen == []


def test_bitbucket_opens_onto_the_main_branch(tokens, fake):
    fake.on("GET", R_BB, {"full_name": "ws/app", "mainbranch": {"name": "main"}})
    fake.on("POST", f"{R_BB}/pullrequests",
            {"id": 4, "links": {"html": {"href": "https://bitbucket.org/ws/app/pull-requests/4"}}},
            201)
    assert _bitbucket(fake).open_pr("sdlc/r1", "T", "B") == {
        "url": "https://bitbucket.org/ws/app/pull-requests/4"}
    assert fake.seen[-1]["body"] == {"title": "T", "description": "B",
                                     "source": {"branch": {"name": "sdlc/r1"}},
                                     "destination": {"branch": {"name": "main"}}}


@pytest.mark.parametrize("words, state", [
    (["SUCCESSFUL"], R.GREEN),
    (["SUCCESSFUL", "FAILED"], R.RED),
    (["INPROGRESS"], R.PENDING),
    (["STOPPED"], R.RED),
    (["PAUSED"], R.UNKNOWN),
    ([], R.NONE),
])
def test_bitbucket_build_states_keep_their_meaning(tokens, fake, words, state):
    _bb_pr(fake, [{"key": f"K{i}", "name": f"build {i}", "state": w,
                   "url": "https://ci.example/1"} for i, w in enumerate(words)])
    assert R.verdict(_bitbucket(fake).checks(3))["state"] == state


def test_bitbucket_cloud_has_no_log_to_read_and_says_so(tokens, fake):
    host = _bitbucket(fake)
    assert not host.has_logs
    with pytest.raises(H.HostError) as exc:
        host.log({"name": "build", "link": "https://ci.example/1"})
    assert "Bitbucket Cloud" in str(exc.value)


# ── Bitbucket Data Center ───────────────────────────────────────────────────


R_DC = "/rest/api/latest/projects/PROJ/repos/app"


def _dc(fake: Fake) -> H.Host:
    return H.connect(H.place("https://scm.acme.internal/scm/PROJ/app.git", "bitbucket-dc",
                             fake.base + "/rest"))


def _dc_pr(fake: Fake, builds: list[dict]) -> None:
    repo = {"slug": "app", "project": {"key": "PROJ"}}
    fake.on("GET", f"{R_DC}/pull-requests/101",
            {"id": 101, "state": "OPEN",
             "fromRef": {"id": "refs/heads/sdlc/r1", "displayId": "sdlc/r1",
                         "latestCommit": "e" * 40, "repository": repo},
             "toRef": {"id": "refs/heads/main", "repository": repo}})
    fake.on("GET", f"{R_DC}/branches", {"values": [
        {"id": "refs/heads/sdlc/r1-old", "latestCommit": "f" * 40},
        {"id": "refs/heads/sdlc/r1", "displayId": "sdlc/r1", "latestCommit": SHA}],
        "isLastPage": True})
    fake.on("GET", f"/rest/build-status/latest/commits/{SHA}",
            {"values": builds, "isLastPage": True})


def _build(state: str, project: str | None = "PROJ", slug: str | None = "app") -> dict:
    row = {"key": f"K-{state}", "name": f"build {state}", "state": state,
           "url": "https://ci.acme.internal/1"}
    if project is not None:
        row["projectKey"] = project
    if slug is not None:
        row["repositorySlug"] = slug
    return row


def test_bitbucket_dc_finds_an_outgoing_pull_request(tokens, fake):
    repo = {"slug": "app", "project": {"key": "PROJ"}}
    fake.on("GET", f"{R_DC}/pull-requests", {"values": [
        {"id": 101, "state": "OPEN", "fromRef": {"displayId": "sdlc/r1", "repository": repo},
         "toRef": {"repository": repo}, "links": {"self": [{"href": "https://scm/pr/101"}]}}],
        "isLastPage": True})
    assert _dc(fake).find_pr("sdlc/r1") == {"number": 101, "url": "https://scm/pr/101",
                                            "headRefName": "sdlc/r1"}
    q = fake.seen[-1]["query"]
    assert q["at"] == ["refs/heads/sdlc/r1"] and q["direction"] == ["OUTGOING"]


def test_bitbucket_dc_opens_onto_the_default_branch(tokens, fake):
    fake.on("GET", f"{R_DC}/default-branch", {"id": "refs/heads/master", "displayId": "master"})
    fake.on("POST", f"{R_DC}/pull-requests",
            {"id": 102, "links": {"self": [{"href": "https://scm/pr/102"}]}}, 201)
    assert _dc(fake).open_pr("sdlc/r1", "T", "B") == {"url": "https://scm/pr/102"}
    body = fake.seen[-1]["body"]
    assert body["fromRef"]["id"] == "refs/heads/sdlc/r1"
    assert body["toRef"]["id"] == "refs/heads/master"


@pytest.mark.parametrize("builds, state", [
    ([_build("SUCCESSFUL")], R.GREEN),
    ([_build("FAILED")], R.RED),
    ([_build("INPROGRESS")], R.PENDING),
    ([_build("CANCELLED")], R.RED),
    ([_build("UNKNOWN")], R.UNKNOWN),
    ([], R.NONE),
    # a build that does not name its repository is never a pass (the commit may
    # be in another repository too); one naming another repository is not ours
    ([_build("SUCCESSFUL", project=None)], R.UNKNOWN),
    ([_build("SUCCESSFUL", slug=None)], R.UNKNOWN),
    ([_build("FAILED", slug="other"), _build("SUCCESSFUL")], R.GREEN),
])
def test_bitbucket_dc_build_statuses_keep_their_meaning(tokens, fake, builds, state):
    _dc_pr(fake, builds)
    found = R.verdict(_dc(fake).checks(101))
    assert found["state"] == state, found


def test_bitbucket_dc_reads_the_branch_head_not_a_stale_one(tokens, fake):
    _dc_pr(fake, [_build("SUCCESSFUL")])
    _dc(fake).checks(101)
    assert any(s["path"] == f"/rest/build-status/latest/commits/{SHA}" for s in fake.seen)


def test_bitbucket_dc_refuses_a_build_list_that_may_be_cut(tokens, fake):
    _dc_pr(fake, [_build("SUCCESSFUL") for _ in range(100)])
    with pytest.raises(H.HostError) as exc:
        _dc(fake).checks(101)
    assert "100" in str(exc.value)


def test_bitbucket_dc_has_no_ci_and_no_log(tokens, fake):
    with pytest.raises(H.HostError) as exc:
        _dc(fake).log({"name": "b", "link": ""})
    assert "Bitbucket Data Center" in str(exc.value)


# ── Azure DevOps ────────────────────────────────────────────────────────────


R_AZ = "/acme/Fabrikam/_apis/git/repositories/app"


def _azure(fake: Fake) -> H.Host:
    return H.connect(H.place("https://dev.azure.com/acme/Fabrikam/_git/app", "",
                             fake.base + "/acme"))


def _az_pr(fake: Fake, statuses: list[dict]) -> None:
    fake.on("GET", f"{R_AZ}/pullrequests/22",
            {"pullRequestId": 22, "status": "active", "sourceRefName": "refs/heads/sdlc/r1",
             "lastMergeSourceCommit": {"commitId": "e" * 40}})
    fake.on("GET", f"{R_AZ}/refs", {"value": [
        {"name": "refs/heads/sdlc/r1", "objectId": SHA}], "count": 1})
    fake.on("GET", f"{R_AZ}/commits/{SHA}/statuses",
            {"count": len(statuses), "value": statuses})


def test_azure_finds_an_active_pull_request_and_every_call_names_its_version(tokens, fake):
    fake.on("GET", f"{R_AZ}/pullrequests", {"value": [
        {"pullRequestId": 23, "sourceRefName": "refs/heads/sdlc/r1",
         "forkSource": {"repository": {"name": "x"}}},
        {"pullRequestId": 22, "sourceRefName": "refs/heads/sdlc/r1"}], "count": 2})
    found = _azure(fake).find_pr("sdlc/r1")
    assert found["number"] == 22
    assert found["url"].endswith("/acme/Fabrikam/_git/app/pullrequest/22")
    q = fake.seen[-1]["query"]
    assert q["api-version"] == ["7.0"]
    assert q["searchCriteria.sourceRefName"] == ["refs/heads/sdlc/r1"]
    assert q["searchCriteria.status"] == ["active"]


def test_azure_opens_onto_the_default_branch(tokens, fake):
    fake.on("GET", R_AZ, {"id": "5feb", "defaultBranch": "refs/heads/master"})
    fake.on("POST", f"{R_AZ}/pullrequests", {"pullRequestId": 24}, 201)
    got = _azure(fake).open_pr("sdlc/r1", "T", "B")
    assert got["url"].endswith("/_git/app/pullrequest/24")
    assert fake.seen[-1]["body"] == {"sourceRefName": "refs/heads/sdlc/r1",
                                     "targetRefName": "refs/heads/master",
                                     "title": "T", "description": "B"}


def test_azure_refuses_a_description_over_its_documented_limit(tokens, fake):
    fake.on("GET", R_AZ, {"id": "5feb", "defaultBranch": "refs/heads/master"})
    with pytest.raises(H.HostError) as exc:
        _azure(fake).open_pr("sdlc/r1", "T", "x" * 4001)
    assert "4000" in str(exc.value) or "4,000" in str(exc.value)
    assert not any(s["method"] == "POST" for s in fake.seen)


@pytest.mark.parametrize("words, state", [
    (["succeeded"], R.GREEN),
    (["succeeded", "failed"], R.RED),
    (["error"], R.RED),
    (["pending"], R.PENDING),
    (["notApplicable"], R.PENDING),
    (["notSet"], R.UNKNOWN),
    (["pass"], R.UNKNOWN),  # an undocumented word that spells a gh bucket is not a pass
    ([], R.NONE),
])
def test_azure_status_states_keep_their_meaning(tokens, fake, words, state):
    _az_pr(fake, [{"state": w, "context": {"name": f"b{i}", "genre": "ci"},
                   "targetUrl": "https://ci/1"} for i, w in enumerate(words)])
    found = R.verdict(_azure(fake).checks(22))
    assert found["state"] == state, found


def test_azure_has_no_documented_log_and_says_so(tokens, fake):
    with pytest.raises(H.HostError) as exc:
        _azure(fake).log({"name": "b", "link": ""})
    assert "Azure DevOps" in str(exc.value)


# ── release.py through the seam ─────────────────────────────────────────────


def test_release_routes_a_gitlab_remote_to_the_rest_host(tokens, fake, tmp_path):
    repo = _repo(tmp_path, "https://gitlab.com/group/app.git")
    _gitlab_mr(fake, [_job("test", "success")])
    rows = R.check_rows(repo, 1, "origin", host="", api_url=fake.base + "/api/v4")
    assert R.verdict(rows)["state"] == R.GREEN


def test_release_never_reaches_gh_for_a_remote_it_cannot_place(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://git.acme.internal/group/app.git")
    monkeypatch.setattr(R, "_gh", lambda *a, **k: pytest.fail("gh was asked"))
    with pytest.raises(R.ReleaseError) as exc:
        R.find_pr(repo, "sdlc/r1")
    assert "--host-kind" in str(exc.value)


def _spawn(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    full = {**os.environ, **(env or {}), "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, str(ROOT / "tools" / "sdlc" / "release.py"),
                           "--target", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=full, timeout=120)


def test_the_cli_on_a_gitlab_remote_shows_a_person_the_verdict(fake, tmp_path):
    repo = _repo(tmp_path, "git@gitlab.com:group/app.git")
    _gitlab_mr(fake, [_job("unit tests", "failed")], "failed")
    proc = _spawn(repo, "--checks", "--pr", "1", "--api-url", fake.base + "/api/v4",
                  env={"AGENTIC_GITLAB_TOKEN": TOKEN})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "CI: red" in proc.stdout and "unit tests" in proc.stdout
    assert "GitLab" in proc.stdout and H.UNTRIED in proc.stdout
    assert TOKEN not in proc.stdout + proc.stderr


def test_the_cli_without_a_token_says_which_variable_and_exits_could_not_look(tmp_path):
    repo = _repo(tmp_path, "https://bitbucket.org/ws/app.git")
    env = {name: "" for name in H.TOKEN_VARIABLES.values()}
    proc = _spawn(repo, "--checks", "--pr", "3", env=env)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "AGENTIC_BITBUCKET_TOKEN" in proc.stdout + proc.stderr


def test_the_cli_refuses_an_address_it_cannot_place(tmp_path):
    repo = _repo(tmp_path, "https://git.acme.internal/group/app.git")
    proc = _spawn(repo, "--checks", "--pr", "1")
    assert proc.returncode == 3, proc.stdout + proc.stderr
    said = proc.stdout + proc.stderr
    assert "git.acme.internal" in said and "--host-kind" in said


def test_the_cli_refuses_logs_where_the_host_has_none_before_asking_it(tmp_path):
    repo = _repo(tmp_path, "https://bitbucket.org/ws/app.git")
    proc = _spawn(repo, "--checks", "--logs", "--pr", "3",
                  env={"AGENTIC_BITBUCKET_TOKEN": TOKEN})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "Bitbucket Cloud" in proc.stderr and "--logs" in proc.stderr


def test_the_cli_help_names_the_hosts_and_says_they_are_untried(tmp_path):
    proc = _spawn(tmp_path, "--help")
    assert proc.returncode == 0
    flat = " ".join(proc.stdout.split())
    for word in ("GitLab", "Bitbucket Cloud", "Bitbucket Data Center", "Azure DevOps",
                 "--host-kind", "--api-url", H.UNTRIED):
        assert word in flat, word


# ── the Z4 review's fixes ───────────────────────────────────────────────────


@pytest.mark.parametrize("number", ["\u00b2", "\u0661\u0662", "\u096a", "1\u00b2"])
def test_a_digit_int_cannot_read_is_not_a_pull_request_number(tokens, number):
    """Review M1: `str.isdigit()` is true for a superscript or an Arabic-Indic digit, so
    `int()` then raised - an internal error - or sent a number the host never used."""
    host = H.connect(H.place("https://gitlab.com/group/app.git", "",
                             "http://127.0.0.1:9/api/v4"))
    with pytest.raises(H.HostError) as exc:
        host._number(number)
    assert "is not a pull request number" in str(exc.value)


def test_the_cli_refuses_a_unicode_digit_pr_as_a_usage_error(tmp_path):
    """Review M1, as a person sees it: a refusal and exit 2, never a traceback's
    `ValueError` at exit 3. Refused before anything is asked of the host."""
    repo = _repo(tmp_path, "https://gitlab.com/group/app.git")
    proc = _spawn(repo, "--checks", "--pr", "\u00b2", "--api-url",
                  "http://127.0.0.1:9/api/v4", env={"AGENTIC_GITLAB_TOKEN": TOKEN})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "is not a pull request number" in proc.stderr
    assert "ValueError" not in proc.stdout + proc.stderr


def test_bitbucket_cloud_takes_no_api_url():
    """Review M2: Bitbucket Cloud's API is one address; `--api-url` sent its token to
    any https host a person (or a script) named."""
    with pytest.raises(H.HostError) as exc:
        H.place("https://bitbucket.org/ws/app.git", "", "https://evil.example/2.0")
    assert "--api-url" in str(exc.value) and H.BITBUCKET_API in str(exc.value)


@pytest.mark.parametrize("url", ["https://notgithub.com/acme/app.git",
                                 "git@evilgithub.com:acme/app.git"])
def test_a_name_that_merely_ends_in_github_com_is_not_github(url):
    """Review M10: a new module carried `release.repo_of`'s suffix rule, so
    `notgithub.com` was placed as GitHub. github.com, or a name under it, only."""
    with pytest.raises(H.HostError):
        H.place(url)
    assert H.place("ssh://git@ssh.github.com:443/acme/app.git").kind == "github"


def test_checks_with_logs_asks_the_host_for_the_checks_once(fake, tmp_path):
    """Review M10: `--checks --logs` read the checks twice - double the traffic, and a
    check that changed state between the two reads lost its log in silence."""
    repo = _repo(tmp_path, "https://gitlab.com/group/app.git")
    _gitlab_mr(fake, [_job("test", "failed", id_=77)], "failed")
    fake.on("GET", f"{P_GL}/jobs/77/trace", b"AssertionError: boom\n")
    proc = _spawn(repo, "--checks", "--logs", "--pr", "1", "--api-url",
                  fake.base + "/api/v4", env={"AGENTIC_GITLAB_TOKEN": TOKEN})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "AssertionError: boom" in proc.stdout
    asked = [s for s in fake.seen if s["path"] == f"{P_GL}/pipelines/47/jobs"]
    assert len(asked) == 1, [s["path"] for s in fake.seen]


def test_the_written_verdict_says_the_host_is_untried(fake, tmp_path):
    """Review M10: `80-ci.json`, which `stage.verify` reads, and `--json` said nothing
    of "not yet run against a live host"; only the printed line did."""
    repo = _repo(tmp_path, "https://gitlab.com/group/app.git")
    _gitlab_mr(fake, [_job("test", "success")])
    out = tmp_path / "out"
    proc = _spawn(repo, "--checks", "--json", "--pr", "1", "--out", str(out),
                  "--api-url", fake.base + "/api/v4", env={"AGENTIC_GITLAB_TOKEN": TOKEN})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    written = json.loads((out / R.RESULT).read_text(encoding="utf-8"))
    printed = json.loads(proc.stdout[proc.stdout.index("{"):])
    for found in (written, printed):
        assert found["host"] == {"kind": "gitlab", "label": "GitLab", "live": False,
                                 "note": H.UNTRIED}, found


def test_a_failed_open_on_bitbucket_says_the_hosts_refusal(tokens, fake):
    """Review M10: the "is there one already" look after a failed POST raised its own
    refusal for a branch it cannot quote, hiding why the host refused the POST."""
    fake.on("GET", R_BB, {"full_name": "ws/app", "mainbranch": {"name": "main"}})
    fake.on("POST", f"{R_BB}/pullrequests", {"error": {"message": "branch not found"}},
            400)
    with pytest.raises(H.HostError) as exc:
        _bitbucket(fake).open_pr('sdlc/"r1', "T", "B")
    assert "400" in str(exc.value), str(exc.value)
    assert "cannot be looked for" not in str(exc.value)


def test_the_p8_procedure_names_the_host_flags():
    """Review M9: the SOP a run follows gave only GitHub's command, which a self-managed
    GitLab refuses."""
    sop = " ".join((ROOT / "sdlc" / "stages" / "P8-release.md")
                   .read_text(encoding="utf-8").split())
    assert "--host-kind" in sop and "--api-url" in sop
    assert H.UNTRIED in sop
