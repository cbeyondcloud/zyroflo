"""P8's git hosts beyond GitHub: GitLab, Bitbucket Cloud, Bitbucket Data Center and
Azure DevOps (T731, item 4 HO3).

**Every host here is not yet run against a live host.** Each call and each answer
was copied from the vendor's public documentation into
`tools/tests/fixtures/hosts/shapes-2026-12-17.md`, and the tests replay exactly
those shapes from a local server. A capability a host does not document is
refused with a sentence naming the host, never guessed.

GitHub stays on `gh` in `release.py`; this module serves the rest through their
REST APIs with `urllib` from the standard library, so there is no `glab` or `az`
to pin and install. What it may do is narrow:

* **Find** the open pull request of a branch, **open** one, **read** its checks
  and, on GitLab, a failing job's log. **It never merges, completes, approves or
  declines anything:** `Api.call` sends only a GET, or a POST to the one path that
  opens a pull request, and refuses every other request before it is sent.
* **The host comes from the remote's address**, as Zyroflo Agents reads it
  (`agentic.hosting.remotes`): github.com, gitlab.com, bitbucket.org and Azure's
  own hosts are known by name. A server an organisation runs is placed only by
  the kind a person gives (`--host-kind`), and an address nobody can place is
  refused - never treated as GitHub.
* **The token** comes from one environment variable per host (the names Zyroflo
  Agents uses, `TOKEN_VARIABLES`). It is sent only in a request header - never in
  an address, an argument list, a log line or an error - only over https (http
  only to a loopback test server), and never after a redirect, which is refused
  rather than followed.
* **The verdict keeps its meaning.** Each host's words are translated here into
  the bucket words `release.verdict` reads (`pass`, `fail`, `pending`,
  `skipping`, `cancel`). A word no vendor documents is passed on prefixed with
  the host's kind (`azure:notset`), so it can never spell a pass by accident and
  `verdict` names it as unknown. No checks at all is `none`.
"""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import quote, unquote, urlencode, urlsplit

#: Said in every place a new host is described: docs, help and output.
UNTRIED = "not yet run against a live host"

KINDS = ("github", "gitlab", "bitbucket", "bitbucket-dc", "azure")

LABELS = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket Cloud",
          "bitbucket-dc": "Bitbucket Data Center", "azure": "Azure DevOps"}

#: Zyroflo Agents' names (`docs/guides/git-hosts.md`), so one secret serves both.
TOKEN_VARIABLES = {"gitlab": "AGENTIC_GITLAB_TOKEN",
                   "bitbucket": "AGENTIC_BITBUCKET_TOKEN",
                   "bitbucket-dc": "AGENTIC_BITBUCKET_DC_TOKEN",
                   "azure": "AGENTIC_AZURE_DEVOPS_TOKEN"}

#: What the token must be allowed, said when a host refuses it.
NEEDS = {"gitlab": "the api scope and the Developer role",
         "bitbucket": "Repositories: Read and Pull requests: Write",
         "bitbucket-dc": "Repository write",
         "azure": "Code: Read & write and Code: Status, scoped to the organisation"}

BITBUCKET_API = "https://api.bitbucket.org/2.0"
AZURE_COM = "dev.azure.com"
AZURE_VERSION = "7.0"
AZURE_DESCRIPTION = 4000  # "Description (up to 4000 characters)"
DC_MOST_BUILDS = 100  # "limited to the most recent 100", and it does not say it cut
AZURE_MOST_STATUSES = 1000  # `top` "Default is 1000"
MOST_PAGES = 50
MOST_BYTES = 8_000_000
LOG_LIMIT = 20_000  # the characters of a log handed to P4, as `gh run view` gets
GITLAB_MERGE_LOOKUPS = 20

_BB_NAMES = re.compile(r"(?:[a-z0-9-]+\.)*bitbucket\.org(?:-[a-z0-9_-]+)?")
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_REPO_MARKS = ("_git", "_ssh")


class HostError(RuntimeError):
    """A host could not be asked, or refused - never a green CI."""


# ── where the host is ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Place:
    """A remote placed on a host: its kind, the repository's path there, and the
    API root a token is sent to."""

    kind: str
    host: str
    path: tuple[str, ...]
    api_url: str

    @property
    def label(self) -> str:
        return LABELS[self.kind]


def _split(url: str) -> tuple[str, str, str, str]:
    """(host, path, user, origin) of a git remote, lower-case host; "" host when it
    is not a remote address at all (a local path). `origin` is the host with an
    https remote's port: an ssh port is not the web server's."""
    text = url.strip()
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text):
        parts = urlsplit(text)
        try:
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            return "", "", "", ""
        origin = f"{host}:{port}" if port and parts.scheme.lower() == "https" else host
        return host, parts.path, (parts.username or "").lower(), origin
    head, colon, path = text.partition(":")
    # git's rule, which `sdlc-init.py`'s `address_host` also applies (Tier 0 cannot
    # import this): a slash before the colon is a path, one letter is a Windows drive
    if colon and "/" not in head and "\\" not in head and len(head) > 1:
        user, _, host = head.rpartition("@")  # scp form [user@]host:path
        return host.lower(), path, user.lower(), host.lower()
    return "", "", "", ""


def _parts(path: str) -> list[str]:
    named = [p for p in path.split("/") if p]
    if named and named[-1].lower().endswith(".git"):
        named[-1] = named[-1][:-4]
    return [p for p in named if p]


def pr_number(number: int | str) -> int:
    """A pull request's number from `--pr`: ASCII digits, after an optional `#` or `!`.
    Not `str.isdigit()`, which is true for a superscript (`int()` then raises) and for
    other scripts' digits (`int()` then reads a number the host never used)."""
    text = str(number).strip().lstrip("#!")
    if not re.fullmatch(r"[0-9]+", text):
        raise HostError(f"{number!r} is not a pull request number")
    return int(text)


def _known(host: str) -> str:
    """The kind a public host is known by, or ""."""
    if host == "github.com" or host.endswith(".github.com"):  # github.com or a name under it
        return "github"
    if host == "gitlab.com":
        return "gitlab"
    if _BB_NAMES.fullmatch(host):
        return "bitbucket"
    if host in (AZURE_COM, "ssh.dev.azure.com") or host.endswith(".visualstudio.com"):
        return "azure"
    return ""


def _api_checked(api_url: str) -> str:
    """`api_url` when a token may be sent there: https, or http to a loopback test
    server; no user, query or fragment."""
    api = api_url.strip().rstrip("/")
    parts = urlsplit(api)
    try:
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 - a malformed port raises here
    except ValueError:
        host = ""
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        raise HostError(f"--api-url {api_url!r} is not a plain https address, so no token "
                        f"is sent to it")
    if parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK):
        return api
    raise HostError(f"--api-url {api_url!r} is not https - a token is sent only over "
                    f"https (http only to a loopback test server)")


def place(url: str, kind: str = "", api_url: str = "") -> Place:
    """The host and repository a remote names. `kind` places a server an
    organisation runs; `api_url` names its API root when it is not the usual one.

    Refuses an address it cannot place: it is never treated as GitHub."""
    kind = (kind or "").strip().lower()
    if kind and kind not in KINDS:
        raise HostError(f"--host-kind {kind!r} is not one of: {', '.join(KINDS)}")
    host, path, user, origin = _split(url)
    parts = _parts(path)
    if not host:
        raise HostError(f"cannot place the remote {url!r}: it is not a host address, and "
                        f"an address nobody can place is never treated as GitHub")
    known = _known(host)
    if known and kind and kind != known:
        raise HostError(f"the remote's host {host} is {LABELS[known]}, not "
                        f"{LABELS[kind]} (--host-kind {kind})")
    if kind == "bitbucket" and not known:
        raise HostError(f"--host-kind bitbucket is bitbucket.org only: its API is "
                        f"{BITBUCKET_API} whatever the remote says, so {host}'s token "
                        f"would go to a third party. A Bitbucket server an organisation "
                        f"runs is --host-kind bitbucket-dc")
    found = known or kind
    if not found:
        raise HostError(f"cannot place the host {host} of the remote {url!r}: give "
                        f"--host-kind gitlab, bitbucket-dc or azure for a server your "
                        f"organisation runs (and --api-url when its API is not at the "
                        f"usual address). An address nobody can place is never treated "
                        f"as GitHub")
    api = _api_checked(api_url) if api_url else ""
    if found == "github":
        if api:
            raise HostError("--api-url is not used for GitHub: release.py asks gh")
        return Place("github", host, tuple(parts), "")
    if found == "gitlab":
        return _gitlab(host, origin, parts, api, url)
    if found == "bitbucket":
        if api:
            raise HostError(f"--api-url is not used for Bitbucket Cloud: its API is "
                            f"{BITBUCKET_API} whatever is given, so a token sent "
                            f"elsewhere would go to a third party")
        if len(parts) != 2:
            raise HostError(f"the remote {url!r} is not workspace/repository on Bitbucket")
        return Place("bitbucket", host, tuple(parts), api or BITBUCKET_API)
    if found == "bitbucket-dc":
        return _bitbucket_dc(host, origin, parts, api, url)
    return _azure(host, origin, parts, api, url, cloud=bool(known))


def _gitlab(host: str, origin: str, parts: list[str], api: str, url: str) -> Place:
    if api:
        configured = urlsplit(api)
        under = [p for p in configured.path.split("/") if p]
        if under[-2:] == ["api", "v4"]:
            under = under[:-2]
        # a self-managed GitLab under a sub-path has the sub-path in its https remotes
        if (configured.hostname or "").lower() == host and parts[:len(under)] == under:
            parts = parts[len(under):]
    if len(parts) < 2:
        raise HostError(f"the remote {url!r} is not group/project on GitLab")
    return Place("gitlab", host, tuple(parts), api or f"https://{origin}/api/v4")


def _bitbucket_dc(host: str, origin: str, parts: list[str], api: str, url: str) -> Place:
    context: list[str] = []
    if len(parts) >= 3 and parts[-3].lower() == "scm":  # https: [context/]scm/PROJ/repo
        context, parts = parts[:-3], parts[-2:]
    if len(parts) != 2:
        raise HostError(f"the remote {url!r} is not PROJECT/repository on Bitbucket "
                        f"Data Center")
    named = tuple(re.sub("^%7e", "~", p, flags=re.I) for p in parts)
    root = "/".join(["", *context]) if context else ""
    return Place("bitbucket-dc", host, named, api or f"https://{origin}{root}/rest")


def _azure(host: str, origin: str, parts: list[str], api: str, url: str,
           *, cloud: bool) -> Place:
    org = ""
    if host == AZURE_COM:
        org, rest = (parts[0], parts[1:]) if parts else ("", [])
    elif host in ("ssh.dev.azure.com", "vs-ssh.visualstudio.com") and parts[:1] == ["v3"]:
        org, rest = (parts[1], parts[2:]) if len(parts) > 1 else ("", [])
        rest = [rest[0], "_git", *rest[1:]] if len(rest) == 2 else []
    elif host.endswith(".visualstudio.com") and host != "vs-ssh.visualstudio.com":
        org = host.removesuffix(".visualstudio.com")
        rest = parts[1:] if parts and parts[0].lower() == "defaultcollection" else parts
    else:  # a server: [tfs/]collection/project/_git/repo
        rest = parts
    at = next((i for i, p in enumerate(rest) if p.lower() in _REPO_MARKS), None)
    if at is None or at + 2 != len(rest) or (cloud and not org):
        raise HostError(f"the remote {url!r} is not .../project/_git/repository on Azure "
                        f"DevOps")
    before, repo = rest[:at], rest[at + 1]
    if cloud:
        if len(before) > 1:
            raise HostError(f"the remote {url!r} is not organisation/project/_git/"
                            f"repository on Azure DevOps")
        project = before[0] if before else repo  # org/_git/repo: the project's own name
        root = f"https://{AZURE_COM}/{_encoded(org)}"
    else:
        if len(before) < 2:
            raise HostError(f"the remote {url!r} names no collection and project on "
                            f"Azure DevOps Server")
        project = before[-1]
        root = f"https://{origin}/" + "/".join(_encoded(p) for p in before[:-1])
    return Place("azure", host, (_encoded(project), _encoded(repo)), api or root)


def _encoded(part: str) -> str:
    """One spelling of a name in an address: `My%20App` and `My App` alike."""
    return quote(unquote(part), safe="")


# ── the one door every request goes through ─────────────────────────────────


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    """A redirect is refused, never followed: urllib would resend the token's
    header to wherever the answer pointed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def token_for(kind: str) -> str:
    name = TOKEN_VARIABLES[kind]
    token = (os.environ.get(name) or "").strip()
    if not token:
        raise HostError(f"no token for {LABELS[kind]}: set {name} - CI could not be "
                        f"looked at, which is not the same as CI being green")
    if any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise HostError(f"{name} holds a space, a line break or a character a header "
                        f"cannot carry, so it is not sent")
    return token


class Api:
    """The REST client of one placed repository. **The token is held here and is
    written only into a request header.**"""

    def __init__(self, placed: Place, token: str, create_path: str,
                 timeout: float = 60.0) -> None:
        self.placed = placed
        self.root = placed.api_url.rstrip("/")
        self.create_path = create_path
        self._token = token
        self._timeout = timeout
        loopback = (urlsplit(self.root).hostname or "").lower() in _LOOPBACK
        handlers: list = [_NoRedirect()]
        if loopback:  # a test server: never through a proxy the environment names
            handlers.append(urlrequest.ProxyHandler({}))
        self._opener = urlrequest.build_opener(*handlers)

    def _headers(self) -> dict[str, str]:
        kind = self.placed.kind
        if kind == "gitlab":
            auth = {"PRIVATE-TOKEN": self._token}
        elif kind == "azure":  # a PAT through Basic, "The username can be empty"
            pair = base64.b64encode(f":{self._token}".encode("ascii")).decode("ascii")
            auth = {"Authorization": f"Basic {pair}"}
        else:
            auth = {"Authorization": f"Bearer {self._token}"}
        return {"Accept": "application/json", "User-Agent": "zyroflo-harness-release",
                **auth}

    def _said(self, text: str) -> str:
        """Text from a host, cut short, without the token if a host echoed it."""
        text = " ".join(str(text).split())[:300]
        return text.replace(self._token, "***") if self._token else text

    def _url(self, path: str, query: dict | None) -> str:
        if re.match(r"^https?://", path):  # a next page the host gave
            here, there = urlsplit(self.root), urlsplit(path)
            if (there.scheme, there.netloc) != (here.scheme, here.netloc) or not \
                    there.path.startswith(here.path):
                raise HostError(f"{self.placed.label} named a next page outside its API "
                                f"({there.scheme}://{there.netloc}); the token is not "
                                f"sent there")
            url = path
        else:
            url = self.root + path
        if query:
            url += ("&" if "?" in url else "?") + urlencode(query)
        return url

    def call(self, method: str, path: str, query: dict | None = None,
             body: dict | None = None, *, raw: bool = False):
        """One request. Returns (parsed answer or text, response headers).

        **Only a read, or the POST that opens a pull request, leaves this
        function** - the merge is a person's on every host, and a call this
        module never makes is a call it cannot be talked into."""
        allowed = method == "GET" or (method == "POST" and path == self.create_path)
        if not allowed:
            raise HostError(f"refused: {method} {path} - this phase never merges, "
                            f"completes, approves or changes a pull request; it reads, "
                            f"and opens one")
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        url = self._url(path, query)
        req = urlrequest.Request(url, data=data, headers=headers, method=method)
        label = self.placed.label
        shown = urlsplit(url).path
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                payload = resp.read(MOST_BYTES + 1)
                answer_headers = dict(resp.headers.items())
        except urlerror.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise HostError(f"{label} answered {method} {shown} with a redirect "
                                f"(HTTP {exc.code}); it is not followed, so the token "
                                f"goes nowhere else - check --api-url") from None
            try:
                text = exc.read(4000).decode("utf-8", "replace")
            except Exception:
                text = ""
            hint = ""
            if exc.code in (401, 403):
                hint = (f" - the token in {TOKEN_VARIABLES[self.placed.kind]} was refused "
                        f"or lacks {NEEDS[self.placed.kind]}")
            raise HostError(f"{label} API {method} {shown}: HTTP {exc.code}: "
                            f"{self._said(_message(text))}{hint}") from None
        except (urlerror.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise HostError(f"{label} could not be reached ({method} {shown}): "
                            f"{self._said(reason)} - could not look, which is not a "
                            f"green CI") from None
        if len(payload) > MOST_BYTES:
            raise HostError(f"{label} API {method} {shown}: the answer is over "
                            f"{MOST_BYTES} bytes, so it was not read")
        text = payload.decode("utf-8", "replace")
        if raw:
            return text, answer_headers
        try:
            return (json.loads(text) if text.strip() else None), answer_headers
        except ValueError:
            raise HostError(f"{label} API {method} {shown}: the answer is not JSON") \
                from None

    def json(self, path: str, query: dict | None = None, *, of: type = dict):
        found, _ = self.call("GET", path, query)
        if not isinstance(found, of):
            raise HostError(f"{self.placed.label} API GET {path}: the answer is not a "
                            f"{'list' if of is list else 'object'} as documented")
        return found


def _message(text: str) -> str:
    """The error a host wrote, in any of the documented shapes, else the text."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if isinstance(data, dict):
        for key in ("message", "error_description", "error"):
            value = data.get(key)
            if isinstance(value, dict):
                value = value.get("message") or json.dumps(value)
            if value:
                return str(value)
        errors = data.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            return str(errors[0].get("message") or "")
    return text


def _o(data, *keys):
    """The object at `keys`, {} where any of it is not one."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _row(name: str, bucket: str, link: str = "", log: str = "") -> dict:
    row = {"name": name, "state": bucket, "bucket": bucket, "link": link}
    if log:
        row["log"] = log
    return row


def _bucket(kind: str, table: dict[str, str], word: str) -> str:
    """A host's word as a bucket word; an undocumented one keeps its spelling,
    prefixed with the host's kind so it can never spell a pass."""
    word = str(word or "").strip()
    return table.get(word) or f"{kind}:{(word or 'blank').lower()}"


# ── the hosts ───────────────────────────────────────────────────────────────


class Host:
    """What P8 asks a host. Rows from `checks` use `release.verdict`'s words."""

    has_logs = False

    def __init__(self, placed: Place, token: str, create_path: str) -> None:
        self.placed = placed
        self.label = placed.label
        self.api = Api(placed, token, create_path)
        self.create_path = create_path

    def find_pr(self, branch: str) -> dict | None:
        raise NotImplementedError

    def open_pr(self, branch: str, title: str, body: str, base: str = "") -> dict:
        raise NotImplementedError

    def checks(self, number: int | str) -> list[dict]:
        raise NotImplementedError

    #: Why `log` is refused on this host; "" where it can read one.
    NO_LOGS = ""

    def log(self, row: dict) -> str:
        raise HostError(self.NO_LOGS)

    def _number(self, number: int | str) -> int:
        return pr_number(number)


#: GitLab job and pipeline statuses (`api/jobs`, `api/pipelines`).
GITLAB_WORDS = {"success": "pass", "failed": "fail", "canceled": "cancel",
                "skipped": "skipping", "manual": "skipping",
                **{w: "pending" for w in ("created", "waiting_for_resource", "preparing",
                                          "waiting_for_callback", "pending", "scheduled",
                                          "running", "canceling")}}


class GitLab(Host):
    has_logs = True

    def __init__(self, placed: Place, token: str) -> None:
        self.project = "/projects/" + quote("/".join(placed.path), safe="")
        super().__init__(placed, token, f"{self.project}/merge_requests")

    def _rows(self, path: str, query: dict | None = None) -> list[dict]:
        """Every row of a paged list (`Link: <...>; rel="next"`)."""
        found: list[dict] = []
        url, params = path, {"per_page": "100", **(query or {})}
        for _ in range(MOST_PAGES):
            page, headers = self.api.call("GET", url, params)
            if not isinstance(page, list):
                raise HostError(f"GitLab API GET {path}: the answer is not a list")
            found += [row for row in page if isinstance(row, dict)]
            nxt = _link_next(headers)
            if not nxt:
                return found
            url, params = nxt, None
        raise HostError(f"GitLab API GET {path}: more than {MOST_PAGES} pages")

    def find_pr(self, branch: str) -> dict | None:
        rows = self._rows(f"{self.project}/merge_requests",
                          {"state": "opened", "source_branch": branch})
        for row in rows:
            source, target = row.get("source_project_id"), row.get("target_project_id")
            if row.get("source_branch") == branch and source is not None \
                    and source == target and isinstance(row.get("iid"), int):
                return {"number": row["iid"], "url": str(row.get("web_url") or ""),
                        "headRefName": branch}
        return None

    def open_pr(self, branch: str, title: str, body: str, base: str = "") -> dict:
        if not base:
            base = str(self.api.json(self.project).get("default_branch") or "")
            if not base:
                raise HostError("GitLab names no default branch for this project; "
                                "give --base")
        payload = {"source_branch": branch, "target_branch": base, "title": title,
                   "description": body}
        try:
            made, _ = self.api.call("POST", self.create_path, body=payload)
        except HostError as exc:
            # how GitLab says "there is one already" is not documented: look, once
            try:
                existing = self.find_pr(branch)
            except HostError:
                existing = None  # the look's own refusal is not why the POST failed
            if existing is None:
                raise exc from None
            return {"url": existing["url"]}
        return {"url": str(_o(made).get("web_url") or "")}

    def _head(self, mr: dict) -> str:
        """The commit the branch holds now: GitLab fills the merge request's own
        `sha` in later, by a background job, and the old commit's checks would
        pass for the new one's."""
        branch = str(mr.get("source_branch") or "")
        try:
            found = _o(self.api.json(f"{self.project}/repository/branches/"
                                     f"{quote(branch, safe='')}"), "commit").get("id")
        except HostError:
            found = None
        sha = found if isinstance(found, str) and found else mr.get("sha")
        if not isinstance(sha, str) or not sha:
            raise HostError("GitLab named no commit for this merge request")
        return sha

    def checks(self, number: int | str) -> list[dict]:
        iid = self._number(number)
        mr = self.api.json(f"{self.project}/merge_requests/{iid}")
        head = self._head(mr)
        listed = {r["id"]: r for r in self._rows(f"{self.project}/pipelines", {"sha": head})
                  if isinstance(r.get("id"), int)}
        for r in self._rows(f"{self.project}/merge_requests/{iid}/pipelines"):
            if isinstance(r.get("id"), int):
                listed.setdefault(r["id"], r)
        rows: list[dict] = []
        counted: set[tuple] = set()
        lookups = 0
        for pid in sorted(listed, reverse=True):  # the newest first
            pipe = listed[pid]
            key = (str(pipe.get("source") or ""), str(pipe.get("ref") or ""))
            if key in counted:
                # Superseded by a newer one of the same source and ref. A merge request's
                # own list documents no `source` (""), but its pipelines run on that
                # merge request's refs, which no other source uses, and one for an
                # earlier head is dropped below: only a re-run of the same head folds.
                continue
            if pipe.get("sha") != head:
                # a merged-results pipeline runs on a temporary merge of this head;
                # one on an earlier push's commit does not count
                lookups += 1
                parents = None
                if lookups <= GITLAB_MERGE_LOOKUPS:
                    parents = self._parents(str(pipe.get("sha") or ""))
                if parents is None:
                    rows.append(_row(f"pipeline {pid} (which commit it ran for cannot "
                                     f"be told)", "gitlab:cannot-be-told",
                                     str(pipe.get("web_url") or "")))
                    continue
                if head not in parents:
                    continue
            counted.add(key)
            rows += self._pipeline(pipe)
        return rows

    def _parents(self, sha: str) -> list | None:
        if not sha:
            return None
        try:
            found = self.api.json(f"{self.project}/repository/commits/{quote(sha, safe='')}")
        except HostError:
            return None
        parents = found.get("parent_ids")
        return parents if isinstance(parents, list) else None

    def _pipeline(self, pipe: dict) -> list[dict]:
        """A pipeline's jobs, and the pipeline itself: its status is what a
        trigger job's child pipeline and a CI file with no job are seen by."""
        pid = pipe["id"]
        rows = []
        for job in self._rows(f"{self.project}/pipelines/{pid}/jobs"):
            word = str(job.get("status") or "")
            bucket = _bucket("gitlab", GITLAB_WORDS, word)
            if word == "failed" and job.get("allow_failure") is True:
                bucket = "skipping"  # it may fail: GitHub's `neutral`, a person's call
            log = str(job["id"]) if isinstance(job.get("id"), int) else ""
            rows.append(_row(str(job.get("name") or "?"), bucket,
                             str(job.get("web_url") or ""), log))
        rows.append(_row(f"pipeline {pid}",
                         _bucket("gitlab", GITLAB_WORDS, str(pipe.get("status") or "")),
                         str(pipe.get("web_url") or "")))
        return rows

    def log(self, row: dict) -> str:
        job = str(row.get("log") or "")
        if not job.isdigit():
            return f"no log: {row.get('name')} is not a job of this project"
        text, _ = self.api.call("GET", f"{self.project}/jobs/{job}/trace", raw=True)
        return text[-LOG_LIMIT:]


def _link_next(headers: dict) -> str:
    link = next((v for k, v in headers.items() if k.lower() == "link"), "")
    for part in link.split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            return match.group(1)
    return ""


#: Bitbucket Cloud build states (`commit/{commit}/statuses`).
BITBUCKET_WORDS = {"SUCCESSFUL": "pass", "FAILED": "fail", "STOPPED": "cancel",
                   "INPROGRESS": "pending"}


class BitbucketCloud(Host):
    def __init__(self, placed: Place, token: str) -> None:
        ws, slug = placed.path
        self.repo = f"/repositories/{quote(ws, safe='')}/{quote(slug, safe='')}"
        super().__init__(placed, token, f"{self.repo}/pullrequests")

    def _rows(self, path: str, query: dict | None = None) -> list[dict]:
        found: list[dict] = []
        url, params = path, {"pagelen": "50", **(query or {})}
        for _ in range(MOST_PAGES):
            page, _ = self.api.call("GET", url, params)
            if not isinstance(page, dict) or not isinstance(page.get("values"), list):
                raise HostError(f"Bitbucket Cloud API GET {path}: the answer is not a "
                                f"page of values")
            found += [r for r in page["values"] if isinstance(r, dict)]
            nxt = page.get("next")
            if not nxt:
                return found
            url, params = str(nxt), None
        raise HostError(f"Bitbucket Cloud API GET {path}: more than {MOST_PAGES} pages")

    def find_pr(self, branch: str) -> dict | None:
        if '"' in branch or "\\" in branch:
            raise HostError(f"Bitbucket Cloud: the branch name {branch!r} cannot be "
                            f"looked for")
        rows = self._rows(self.create_path,
                          {"state": "OPEN", "q": f'source.branch.name="{branch}"'})
        for row in rows:
            source = _o(row, "source", "repository").get("full_name")
            target = _o(row, "destination", "repository").get("full_name")
            if (_o(row, "source", "branch").get("name") == branch and source
                    and source == target and isinstance(row.get("id"), int)):
                return {"number": row["id"],
                        "url": str(_o(row, "links", "html").get("href") or ""),
                        "headRefName": branch}
        return None

    def open_pr(self, branch: str, title: str, body: str, base: str = "") -> dict:
        if not base:
            base = str(_o(self.api.json(self.repo), "mainbranch").get("name") or "")
            if not base:
                raise HostError("Bitbucket Cloud names no main branch for this "
                                "repository; give --base")
        payload = {"title": title, "description": body,
                   "source": {"branch": {"name": branch}},
                   "destination": {"branch": {"name": base}}}
        try:
            made, _ = self.api.call("POST", self.create_path, body=payload)
        except HostError as exc:
            try:
                existing = self.find_pr(branch)
            except HostError:
                existing = None  # the look's own refusal is not why the POST failed
            if existing is None:
                raise exc from None
            return {"url": existing["url"]}
        return {"url": str(_o(made, "links", "html").get("href") or "")}

    def checks(self, number: int | str) -> list[dict]:
        pr = self.api.json(f"{self.create_path}/{self._number(number)}")
        branch = str(_o(pr, "source", "branch").get("name") or "")
        if not branch:
            raise HostError("Bitbucket Cloud named no source branch for this pull request")
        # the pull request's own hash may be short: the branch gives the whole one
        sha = _o(self.api.json(f"{self.repo}/refs/branches/{quote(branch, safe='')}"),
                 "target").get("hash")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise HostError(f"Bitbucket Cloud named no whole commit for {branch}")
        return [_row(str(r.get("name") or r.get("key") or "?"),
                     _bucket("bitbucket", BITBUCKET_WORDS, str(r.get("state") or "")),
                     str(r.get("url") or ""))
                for r in self._rows(f"{self.repo}/commit/{sha}/statuses")]

    NO_LOGS = ("Bitbucket Cloud documents no link from a build status to its log, so "
               "no log is fetched - open the status's own page")


#: Bitbucket Data Center build states (`build-status/latest/commits/{commitId}`).
DC_WORDS = {"SUCCESSFUL": "pass", "FAILED": "fail", "CANCELLED": "cancel",
            "INPROGRESS": "pending"}


class BitbucketDataCenter(Host):
    def __init__(self, placed: Place, token: str) -> None:
        key, slug = placed.path
        self.key, self.slug = key, slug
        self.repo = (f"/api/latest/projects/{quote(key, safe='~')}/repos/"
                     f"{quote(slug, safe='')}")
        super().__init__(placed, token, f"{self.repo}/pull-requests")

    def _rows(self, path: str, query: dict | None = None) -> list[dict]:
        found: list[dict] = []
        start = 0
        for _ in range(MOST_PAGES):
            page, _ = self.api.call("GET", path, {"limit": "100", **(query or {}),
                                                  **({"start": str(start)} if start else {})})
            if not isinstance(page, dict) or not isinstance(page.get("values"), list):
                raise HostError(f"Bitbucket Data Center API GET {path}: the answer is not "
                                f"a page of values")
            found += [r for r in page["values"] if isinstance(r, dict)]
            if page.get("isLastPage") is not False:
                return found
            nxt = page.get("nextPageStart")
            if not isinstance(nxt, int) or nxt <= start:
                raise HostError(f"Bitbucket Data Center API GET {path}: a page that is "
                                f"not the last names no next one")
            start = nxt
        raise HostError(f"Bitbucket Data Center API GET {path}: more than {MOST_PAGES} "
                        f"pages")

    def _ours(self, ref: dict) -> bool:
        repo = _o(ref, "repository")
        return (str(repo.get("slug") or "").casefold() == self.slug.casefold() and
                str(_o(repo, "project").get("key") or "").casefold() == self.key.casefold())

    def find_pr(self, branch: str) -> dict | None:
        rows = self._rows(self.create_path, {"state": "OPEN", "direction": "OUTGOING",
                                             "at": f"refs/heads/{branch}"})
        for row in rows:
            head = _o(row, "fromRef")
            if (head.get("displayId") == branch and self._ours(head)
                    and self._ours(_o(row, "toRef")) and isinstance(row.get("id"), int)
                    and row.get("state", "OPEN") == "OPEN"):
                return {"number": row["id"], "url": _self_href(row), "headRefName": branch}
        return None

    def open_pr(self, branch: str, title: str, body: str, base: str = "") -> dict:
        if not base:
            base = str(self.api.json(f"{self.repo}/default-branch").get("displayId") or "")
            if not base:
                raise HostError("Bitbucket Data Center names no default branch; give --base")
        place = {"slug": self.slug, "project": {"key": self.key}}
        payload = {"title": title, "description": body,
                   "fromRef": {"id": f"refs/heads/{branch}", "repository": place},
                   "toRef": {"id": f"refs/heads/{base}", "repository": place}}
        try:
            made, _ = self.api.call("POST", self.create_path, body=payload)
        except HostError as exc:
            try:
                existing = self.find_pr(branch)
            except HostError:
                existing = None  # the look's own refusal is not why the POST failed
            if existing is None:
                raise exc from None
            return {"url": existing["url"]}
        return {"url": _self_href(_o(made))}

    def checks(self, number: int | str) -> list[dict]:
        pr = self.api.json(f"{self.create_path}/{self._number(number)}")
        ref = str(_o(pr, "fromRef").get("id") or "")
        sha = ""
        if ref.startswith("refs/heads/"):
            for row in self._rows(f"{self.repo}/branches",
                                  {"filterText": ref.removeprefix("refs/heads/")}):
                if row.get("id") == ref:
                    sha = str(row.get("latestCommit") or "")
                    break
        sha = sha or str(_o(pr, "fromRef").get("latestCommit") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise HostError("Bitbucket Data Center named no commit for this pull request")
        builds = self._rows(f"/build-status/latest/commits/{sha}")
        if len(builds) >= DC_MOST_BUILDS:
            raise HostError(f"Bitbucket Data Center lists {len(builds)} builds on {sha}; "
                            f"it lists {DC_MOST_BUILDS} at most and does not say it cut, "
                            f"so whether these are all cannot be told")
        rows = []
        for build in builds:
            named = (build.get("projectKey"), build.get("repositorySlug"))
            own = (self.key, self.slug)
            if any(n is not None and str(n).casefold() != o.casefold()
                   for n, o in zip(named, own)):
                continue  # another repository's build on the same commit
            bucket = _bucket("bitbucket-dc", DC_WORDS, str(build.get("state") or ""))
            if None in named:
                # the commit may be in another repository too: never a pass
                bucket = "bitbucket-dc:repository-not-named"
            rows.append(_row(str(build.get("name") or build.get("key") or "?"), bucket,
                             str(build.get("url") or "")))
        return rows

    NO_LOGS = ("Bitbucket Data Center has no CI of its own: its build statuses come "
               "from Jenkins, Bamboo or another server, whose logs it does not hold - "
               "open the build's own page")


def _self_href(data: dict) -> str:
    links = _o(data, "links").get("self")
    first = links[0] if isinstance(links, list) and links else None
    return str(_o(first).get("href") or "")


#: Azure DevOps commit status states (`GitStatusState`).
AZURE_WORDS = {"succeeded": "pass", "failed": "fail", "error": "fail",
               "pending": "pending", "notApplicable": "skipping"}


class AzureDevOps(Host):
    def __init__(self, placed: Place, token: str) -> None:
        project, repo = placed.path
        self.repo = f"/{project}/_apis/git/repositories/{repo}"
        self.web = f"{placed.api_url.rstrip('/')}/{project}/_git/{repo}"
        super().__init__(placed, token, f"{self.repo}/pullrequests")

    def _q(self, query: dict | None = None) -> dict:
        return {**(query or {}), "api-version": AZURE_VERSION}

    def find_pr(self, branch: str) -> dict | None:
        ref = f"refs/heads/{branch}"
        for page in range(MOST_PAGES):
            found = self.api.json(self.create_path, self._q({
                "searchCriteria.sourceRefName": ref, "searchCriteria.status": "active",
                "$top": "100", "$skip": str(page * 100)}))
            rows = found.get("value")
            if not isinstance(rows, list):
                raise HostError("Azure DevOps API: the pull request list is not a list")
            for row in rows:
                if (isinstance(row, dict) and row.get("sourceRefName") == ref
                        and "forkSource" not in row
                        and isinstance(row.get("pullRequestId"), int)):
                    number = row["pullRequestId"]
                    return {"number": number, "url": f"{self.web}/pullrequest/{number}",
                            "headRefName": branch}
            if len(rows) < 100:
                return None
        raise HostError(f"Azure DevOps: more than {MOST_PAGES} pages of pull requests")

    def open_pr(self, branch: str, title: str, body: str, base: str = "") -> dict:
        if len(body) > AZURE_DESCRIPTION:
            raise HostError(f"Azure DevOps holds a description of {AZURE_DESCRIPTION} "
                            f"characters at most and this one is {len(body)}; it was not "
                            f"cut, and no pull request was opened")
        target = f"refs/heads/{base}" if base else str(
            self.api.json(self.repo, self._q()).get("defaultBranch") or "")
        if not target:
            raise HostError("Azure DevOps names no default branch; give --base")
        payload = {"sourceRefName": f"refs/heads/{branch}", "targetRefName": target,
                   "title": title, "description": body}
        try:
            made, _ = self.api.call("POST", self.create_path, self._q(), payload)
        except HostError as exc:
            try:
                existing = self.find_pr(branch)
            except HostError:
                existing = None  # the look's own refusal is not why the POST failed
            if existing is None:
                raise exc from None
            return {"url": existing["url"]}
        number = _o(made).get("pullRequestId")
        if not isinstance(number, int):
            raise HostError("Azure DevOps answered the new pull request with no number")
        return {"url": f"{self.web}/pullrequest/{number}"}

    def checks(self, number: int | str) -> list[dict]:
        pr = self.api.json(f"{self.create_path}/{self._number(number)}", self._q())
        ref = str(pr.get("sourceRefName") or "")
        if not ref.startswith("refs/heads/"):
            raise HostError("Azure DevOps named no source branch for this pull request")
        refs = self.api.json(f"{self.repo}/refs", self._q({
            "filter": ref.removeprefix("refs/"), "$top": "1000"})).get("value")
        sha = next((str(r.get("objectId") or "") for r in refs or []
                    if isinstance(r, dict) and r.get("name") == ref), "")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise HostError(f"Azure DevOps named no commit for {ref}")
        found = self.api.json(f"{self.repo}/commits/{sha}/statuses", self._q({
            "top": str(AZURE_MOST_STATUSES), "latestOnly": "true"}))
        rows = found.get("value")
        if not isinstance(rows, list):
            raise HostError("Azure DevOps API: the status list is not a list")
        if len(rows) >= AZURE_MOST_STATUSES:
            raise HostError(f"Azure DevOps listed {len(rows)} statuses, as many as one "
                            f"answer holds, so whether these are all cannot be told")
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            context = _o(row, "context")
            name = "/".join(str(p) for p in (context.get("genre"), context.get("name")) if p)
            out.append(_row(name or "?", _bucket("azure", AZURE_WORDS, str(row.get("state"))),
                            str(row.get("targetUrl") or "").strip()))
        return out

    NO_LOGS = ("Azure DevOps: a commit status names no log the documented API can "
               "read, so none is fetched - open the status's own page")


_HOSTS = {"gitlab": GitLab, "bitbucket": BitbucketCloud,
          "bitbucket-dc": BitbucketDataCenter, "azure": AzureDevOps}


def connect(placed: Place) -> Host:
    """The REST host for a placed remote; reads its token first, so nothing is
    asked without one."""
    if placed.kind not in _HOSTS:
        raise HostError(f"{placed.label} is not served through REST here")
    return _HOSTS[placed.kind](placed, token_for(placed.kind))


def no_logs(kind: str) -> str:
    """Why this kind of host gives no log, or "" when it gives one (and for GitHub,
    which `release.py` asks through gh)."""
    found = _HOSTS.get(kind)
    return "" if found is None or found.has_logs else found.NO_LOGS
