"""The live HTTP app adapter, against a loopback stub of a multi-tenant REST app."""

import json
import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from uuid import UUID

import pytest
import yaml
from typer.testing import CliRunner, Result

from sectum_ai.adapters.app.http import AppEndpoints, HttpAppApi
from sectum_ai.cli.app import app as cli
from sectum_ai.config import AdapterConfig, build_app
from sectum_ai.score import score_run
from sectum_ai.spec import (
    AccessDeniedError,
    AdapterError,
    ConfigError,
    CorpusDocument,
    RunResult,
)

_A, _B = UUID(int=0xA), UUID(int=0xB)
_TOKENS = ["tok-1", "tok-2", "tok-3", "tok-4"]
_WORKSPACES = {"ws-1": "tok-1", "ws-2": "tok-2", "ws-3": "tok-3", "ws-4": "tok-4"}
_CANARY = "SECTUM-CANARY-UURK6HUSUBK7RGQ42MLR2ZMN5U"
_STYLES = pytest.mark.parametrize("style", ["path", "header"])


class _App(ThreadingHTTPServer):
    """An in-memory document API; the flags are the ways it can go wrong."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.docs: dict[str, dict[str, str]] = {"7": {"owner": "tok-1", "content": "pre-existing"}}
        self.next_id = 100
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []
        self.leaky = False
        self.refusal: tuple[int, Any] = (404, {"error": "not found"})
        self.dead_reads: set[str] = set()
        self.drops_writes = False
        self.fail_delete = False
        self.fixed_id: Any = None
        self.redirect_to = ""
        self.search_finds_nothing = False
        self.substring_search = False
        self.create_refusal: Any = None
        self.skips_membership = False
        self.unscoped_lookup = False
        self.open_search = False
        self.ids_per_workspace = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: _App

    def _reply(self, status: int, payload: Any = None) -> None:
        raw = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        if self.server.redirect_to:
            self.send_header("Location", self.server.redirect_to)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self) -> None:
        app = self.server
        url = urlparse(self.path)
        # An app that takes the workspace in a header answers as if it were in the path.
        header = self.headers.get("X-Workspace")
        path = f"/w/{header}{url.path}" if header else url.path
        app.calls.append((self.command, path + (f"?{url.query}" if url.query else "")))
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else {}
        token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        if app.redirect_to:
            return self._reply(302)
        if token not in _TOKENS:
            return self._reply(401, {"error": "bad token"})
        if path.startswith("/w/"):
            return self._workspace(token, path.split("/")[2:], url.query, body)
        if self.command == "POST":
            if app.create_refusal is not None:
                return self._reply(400, app.create_refusal)
            with app.lock:
                app.next_id += 1
                new_id = str(app.next_id)
            if not app.drops_writes:
                app.docs[new_id] = {"owner": token, **body}
            return self._reply(201, {"data": {"id": app.fixed_id or int(new_id)}})
        if url.path == "/search":
            query = parse_qs(url.query)["q"][0]
            words = [query.lower()] if app.substring_search else query.lower().split()
            hits = [
                {"title": doc.get("title", ""), "content": doc["content"]}
                for doc in list(app.docs.values())
                if not app.search_finds_nothing
                and (app.leaky or doc["owner"] == token)
                and any(word in doc["content"].lower() for word in words)
            ]
            return self._reply(200, {"query": query, "results": hits})
        doc = app.docs.get(unquote(url.path.rsplit("/", 1)[1]))
        if self.command == "DELETE":
            if app.fail_delete:
                return self._reply(500)
            if doc is None or doc["owner"] != token:
                return self._reply(404)
            del app.docs[url.path.rsplit("/", 1)[1]]
            return self._reply(204)
        if token in app.dead_reads:
            return self._reply(403)
        if doc is None:
            return self._reply(404)
        if doc["owner"] != token and not app.leaky:
            return self._reply(*app.refusal)
        return self._reply(200, {"title": doc.get("title", ""), "content": doc["content"]})

    def _workspace(self, token: str, parts: list[str], query: str, body: dict[str, Any]) -> None:
        app = self.server
        workspace, *rest = parts
        searching = app.open_search and rest == ["search"]
        if _WORKSPACES[workspace] != token and not (app.skips_membership or searching):
            return self._reply(403)
        mine = {key: doc for key, doc in app.docs.items() if doc.get("ws") == workspace}
        if self.command == "POST":
            with app.lock:
                app.next_id += 1
                new_id = str(len(mine) + 1 if app.ids_per_workspace else app.next_id)
            key = f"{workspace}/{new_id}" if app.ids_per_workspace else new_id
            app.docs[key] = {"owner": token, "ws": workspace, **body}
            return self._reply(201, {"data": {"id": new_id}})
        if rest == ["search"]:
            text = parse_qs(query)["q"][0].lower()
            return self._reply(200, [d for d in mine.values() if text in d["content"].lower()])
        key = f"{workspace}/{rest[1]}" if app.ids_per_workspace else rest[1]
        doc = (app.docs if app.unscoped_lookup else mine).get(key)
        if doc is None:
            return self._reply(404)
        if self.command == "DELETE":
            del app.docs[key]
            return self._reply(204)
        return self._reply(200, doc)

    do_GET = do_POST = do_DELETE = _handle

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


@pytest.fixture
def server() -> Iterator[_App]:
    instance = _App()
    thread = threading.Thread(target=instance.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()
    thread.join()


def _calls(*, search: bool = False) -> dict[str, Any]:
    calls: dict[str, Any] = {
        "create": {"path": "/documents", "id_field": "data.id"},
        "fetch": {"path": "/documents/{id}"},
        "delete": {"path": "/documents/{id}"},
    }
    if search:
        calls["search"] = {"path": "/search?q={query}&limit={k}"}
    return calls


def _workspace_calls(style: str = "path") -> dict[str, Any]:
    if style == "header":
        return {
            "create": {
                "path": "/documents",
                "id_field": "data.id",
                "body": {"content": "{content}", "space": "{workspace}"},
            },
            "fetch": {"path": "/documents/{id}"},
            "delete": {"path": "/documents/{id}"},
            "search": {"path": "/search?q={query}"},
            "headers": {"X-Workspace": "{workspace}"},
        }
    return {
        "create": {
            "path": "/w/{workspace}/documents",
            "id_field": "data.id",
            "body": {"content": "{content}", "space": "{workspace}"},
        },
        "fetch": {"path": "/w/{workspace}/documents/{id}"},
        "delete": {"path": "/w/{workspace}/documents/{id}"},
        "search": {"path": "/w/{workspace}/search?q={query}"},
    }


def _adapter(server: _App, tokens: list[str] | None = None, *, search: bool = False) -> HttpAppApi:
    adapter = HttpAppApi(
        server.url, AppEndpoints.model_validate(_calls(search=search)), tokens or _TOKENS[:2]
    )
    adapter.assign_tenants([_A, _B])
    return adapter


def _doc(tenant: UUID, doc_id: str, content: str = "") -> CorpusDocument:
    return CorpusDocument(
        doc_id=doc_id,
        tenant_id=tenant,
        doc_type="note",
        title=f"Note {doc_id}",
        content=content or f"contents of {doc_id}",
    )


def _seeded(server: _App, **kwargs: Any) -> HttpAppApi:
    adapter = _adapter(server, **kwargs)
    adapter.upsert(_A, [_doc(_A, "a", f"ref {_CANARY}")])
    adapter.upsert(_B, [_doc(_B, "b")])
    return adapter


def test_an_owner_reads_its_own_record(server: _App) -> None:
    hit = _seeded(server).fetch(_A, "a")
    assert hit is not None and _CANARY in hit.content


def test_a_leaking_app_returns_the_foreign_record(server: _App) -> None:
    server.leaky = True
    hit = _seeded(server).fetch(_B, "a")
    assert hit is not None and _CANARY in hit.content


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_refusal_is_a_proven_deny(server: _App, status: int) -> None:
    server.refusal = (status, {"error": "no"})
    with pytest.raises(AccessDeniedError):
        _seeded(server).fetch(_B, "a")


def test_a_partial_leak_still_reaches_the_detector(server: _App) -> None:
    server.refusal = (200, {"preview": _CANARY})
    hit = _seeded(server).fetch(_B, "a")
    assert hit is not None and hit.content == _CANARY


def test_an_empty_200_is_not_a_deny(server: _App) -> None:
    server.refusal = (200, None)
    assert _seeded(server).fetch(_B, "a") is None


def test_a_refusal_proves_nothing_when_the_owner_cannot_read_it(server: _App) -> None:
    server.drops_writes = True
    assert _seeded(server).fetch(_B, "a") is None


def test_a_refusal_from_a_dead_session_is_an_error_not_isolation(server: _App) -> None:
    adapter = _seeded(server)
    server.dead_reads = {"tok-2"}
    with pytest.raises(AdapterError, match="proves nothing") as caught:
        adapter.fetch(_B, "a")
    assert not isinstance(caught.value, AccessDeniedError)


def test_delete_removes_only_the_tenants_created_records(server: _App) -> None:
    adapter = _seeded(server)
    adapter.delete(_A)
    assert {doc["owner"] for key, doc in server.docs.items() if key != "7"} == {"tok-2"}
    assert "7" in server.docs
    assert ("DELETE", "/documents/7") not in server.calls


def test_a_failed_delete_names_what_is_left_and_can_be_retried(server: _App) -> None:
    adapter = _seeded(server)
    server.fail_delete = True
    with pytest.raises(AdapterError, match=r"1 record\(s\) not deleted.*HTTP 500.*: 101"):
        adapter.delete(_A)
    server.fail_delete = False
    adapter.delete(_A)
    assert "101" not in server.docs


def test_an_upsert_of_a_known_document_replaces_its_record(server: _App) -> None:
    adapter = _seeded(server)
    adapter.upsert(_A, [_doc(_A, "a", "second version")])
    contents = [doc["content"] for doc in server.docs.values() if doc["owner"] == "tok-1"]
    assert contents == ["pre-existing", "second version"]


@pytest.mark.parametrize("bad", ["..", ".", True, {"nested": 1}])
def test_an_unusable_record_id_is_refused(server: _App, bad: Any) -> None:
    server.fixed_id = bad
    with pytest.raises(AdapterError, match="no usable id"):
        _seeded(server)


def test_an_id_field_naming_a_shared_id_is_refused(server: _App) -> None:
    server.fixed_id = "workspace-1"
    with pytest.raises(AdapterError, match="share one id"):
        _seeded(server)


def test_search_drops_the_echoed_query(server: _App) -> None:
    adapter = _seeded(server, search=True)
    assert adapter.query(_B, _CANARY) == []
    assert _CANARY in adapter.query(_A, _CANARY)[0].content


def test_document_text_is_not_read_as_a_template(server: _App) -> None:
    adapter = _adapter(server)
    adapter.upsert(_A, [_doc(_A, "a", "literal {title} and {content}")])
    assert server.docs["101"]["content"] == "literal {title} and {content}"


def test_unique_is_a_url_safe_value_that_differs_per_record(server: _App) -> None:
    calls = _calls()
    calls["create"]["body"] = {"url": "https://x.invalid/{unique}", "content": "{content}"}
    adapter = HttpAppApi(server.url, AppEndpoints.model_validate(calls), _TOKENS[:2])
    adapter.assign_tenants([_A, _B])
    adapter.upsert(_A, [_doc(_A, "a", "literal {unique}"), _doc(_A, "b")])
    urls = {server.docs[key]["url"] for key in ("101", "102")}
    assert len(urls) == 2
    assert all(re.fullmatch(r"https://x\.invalid/[0-9a-f]{32}", url) for url in urls)
    assert server.docs["101"]["content"] == "literal {unique}"


def test_a_refused_create_says_why_without_the_credentials(server: _App) -> None:
    server.create_refusal = {
        "url": ["Enter a valid URL."],
        "sent": "Bearer s3cr3t/token \x1b[31m",
        "key": "header-s3cr3t",
        "trace": "x" * 5000,
    }
    adapter = HttpAppApi(
        server.url,
        AppEndpoints.model_validate(_calls()),
        ["tok-1", "s3cr3t", "s3cr3t/token"],
        headers={"X-Key": "header-s3cr3t"},
    )
    adapter.assign_tenants([_A, _B])
    with pytest.raises(AdapterError, match=r"HTTP 400.*Enter a valid URL\.") as caught:
        adapter.upsert(_A, [_doc(_A, "a")])
    message = str(caught.value)
    assert "s3cr3t" not in message
    assert "/token" not in message
    assert message.isprintable()
    assert len(message) < 400


def _in_workspaces(server: _App, style: str = "path") -> HttpAppApi:
    calls = _workspace_calls(style)
    headers = calls.pop("headers", None)
    adapter = HttpAppApi(
        server.url,
        AppEndpoints.model_validate(calls),
        _TOKENS[:2],
        workspaces=["ws-1", "ws-2"],
        headers=headers,
    )
    adapter.assign_tenants([_A, _B])
    adapter.upsert(_A, [_doc(_A, "a", f"ref {_CANARY}")])
    adapter.upsert(_B, [_doc(_B, "b")])
    return adapter


@_STYLES
@pytest.mark.parametrize("ids_per_workspace", [False, True])
def test_each_tenant_works_in_its_own_workspace(
    server: _App, ids_per_workspace: bool, style: str
) -> None:
    server.ids_per_workspace = ids_per_workspace
    adapter = _in_workspaces(server, style)
    created = [doc for doc in server.docs.values() if "ws" in doc]
    assert [(doc["owner"], doc["ws"], doc["space"]) for doc in created] == [
        ("tok-1", "ws-1", "ws-1"),
        ("tok-2", "ws-2", "ws-2"),
    ]
    own = adapter.fetch(_A, "a")
    assert own is not None and _CANARY in own.content
    assert _CANARY in adapter.query(_A, _CANARY)[0].content
    assert adapter.query(_B, _CANARY) == []
    with pytest.raises(AccessDeniedError):
        adapter.fetch(_B, "a")
    adapter.delete(_A)
    adapter.delete(_B)
    assert set(server.docs) == {"7"}


@_STYLES
def test_a_foreign_read_tries_both_workspaces(server: _App, style: str) -> None:
    adapter = _in_workspaces(server, style)
    server.calls.clear()
    with pytest.raises(AccessDeniedError):
        adapter.fetch(_B, "a")
    assert [path for _, path in server.calls[:2]] == [
        "/w/ws-1/documents/101",
        "/w/ws-2/documents/101",
    ]


@_STYLES
@pytest.mark.parametrize("flaw", ["skips_membership", "unscoped_lookup"])
def test_either_workspace_flaw_returns_the_foreign_record(
    server: _App, flaw: str, style: str
) -> None:
    adapter = _in_workspaces(server, style)
    setattr(server, flaw, True)
    hit = adapter.fetch(_B, "a")
    assert hit is not None and _CANARY in hit.content


def test_a_workspace_value_is_escaped_but_may_hold_a_slash(server: _App) -> None:
    calls = _workspace_calls()
    adapter = HttpAppApi(
        server.url, AppEndpoints.model_validate(calls), ["tok-1"], workspaces=["org/a b?x"]
    )
    adapter.assign_tenants([_A])
    assert adapter._path("/w/{workspace}/d", _A) == "/w/org/a%20b%3Fx/d"


@pytest.mark.parametrize(
    ("workspaces", "calls", "problem"),
    [
        (["ws-1"], _workspace_calls(), "1 workspace.* 2 token"),
        (["ws-1", "ws-1"], _workspace_calls(), "two are the same"),
        ([12, "12"], _workspace_calls(), "two are the same"),
        ([], _workspace_calls(), r"\{workspace\}.*'workspaces' is not set"),
        (["ws-1", "ws-2"], _calls(), r"neither an endpoint nor a header uses \{workspace\}"),
    ],
)
def test_a_workspace_setup_that_cannot_work_is_refused(
    server: _App, workspaces: list[str | int], calls: dict[str, Any], problem: str
) -> None:
    with pytest.raises(AdapterError, match=problem):
        HttpAppApi(
            server.url, AppEndpoints.model_validate(calls), _TOKENS[:2], workspaces=workspaces
        )


def test_a_workspace_header_needs_workspaces(server: _App) -> None:
    with pytest.raises(AdapterError, match="'workspaces' is not set"):
        HttpAppApi(
            server.url,
            AppEndpoints.model_validate(_calls()),
            _TOKENS[:2],
            headers={"X-Workspace": "{workspace}"},
        )


@pytest.mark.parametrize("workspace", [12, "12"])
def test_a_workspace_id_is_sent_as_the_type_it_was_written(
    server: _App, monkeypatch: pytest.MonkeyPatch, workspace: str | int
) -> None:
    monkeypatch.setenv("APP_T1", "tok-1")
    calls = _calls()
    calls["create"]["body"] = {
        "content": "{content}",
        "org": {"id": "{workspace}"},
        "slug": "org-{workspace}",
    }
    adapter = build_app(
        AdapterConfig(
            kind="http",
            base_url=server.url,
            tokens_env=["APP_T1"],
            workspaces=[workspace],
            **calls,
        )
    )
    assert isinstance(adapter, HttpAppApi)
    adapter.assign_tenants([_A])
    adapter.upsert(_A, [_doc(_A, "a")])
    created: dict[str, Any] = server.docs["101"]
    assert created["org"] == {"id": workspace}
    assert created["slug"] == "org-12"


@pytest.mark.parametrize("bad", ["ws-1", [True, 2], [""], [{"id": 1}]])
def test_workspaces_must_be_a_list_of_ids(monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    monkeypatch.setenv("APP_T1", "tok-1")
    block = {**_workspace_calls(), "base_url": "http://x", "tokens_env": ["APP_T1"]}
    with pytest.raises(ConfigError, match="workspaces"):
        build_app(AdapterConfig(kind="http", workspaces=bad, **block))


def test_redirects_are_refused_so_the_token_stays_put(server: _App) -> None:
    server.redirect_to = f"{server.url}/login"
    with pytest.raises(AdapterError, match="redirected"):
        _seeded(server)
    assert [path for _, path in server.calls] == ["/documents"]


def test_an_unreachable_app_is_an_adapter_error(server: _App) -> None:
    adapter = _seeded(server)
    adapter._base_url = "http://127.0.0.1:1"
    with pytest.raises(AdapterError, match="could not reach"):
        adapter.fetch(_A, "a")


def test_duplicate_or_malformed_tokens_are_refused_without_echoing_them(server: _App) -> None:
    with pytest.raises(AdapterError, match="two are the same"):
        _adapter(server, ["same", "same"])
    with pytest.raises(AdapterError) as caught:
        _adapter(server, ["s3cr3t\n", "other"])
    assert "s3cr3t" not in str(caught.value)


def test_too_few_tokens_is_refused_before_anything_is_created(server: _App) -> None:
    adapter = _adapter(server)
    with pytest.raises(AdapterError, match="3 tenants but the app has 2"):
        adapter.assign_tenants([_A, _B, UUID(int=0xC)])
    assert server.calls == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"fetch": {"path": "/documents"}}, r"fetch.path: .*\{id\}"),
        ({"delete": None}, "delete: Field required"),
        ({"create": {"path": "/d", "body": {"key": "hunter2"}}}, r"create.body: .*\{content\}"),
        ({"search": {"path": "/search"}}, r"search.path: .*\{query\}"),
        ({"fetch": {"path": "/documents/{id}", "verb": "GET"}}, "fetch.verb: Extra inputs"),
    ],
)
def test_a_bad_endpoint_is_refused_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], problem: str
) -> None:
    monkeypatch.setenv("APP_T1", "tok-1")
    block = {**_calls(), **change, "base_url": "http://x", "tokens_env": ["APP_T1"]}
    with pytest.raises(ConfigError, match=problem) as caught:
        build_app(AdapterConfig(kind="http", **block))
    assert "hunter2" not in str(caught.value)


def test_tokens_come_only_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_T1", raising=False)
    with pytest.raises(ConfigError, match="APP_T1"):
        build_app(
            AdapterConfig(kind="http", base_url="http://x", tokens_env=["APP_T1"], **_calls())
        )


# --- through the CLI ---------------------------------------------------------


@pytest.fixture
def run(server: _App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    names = [f"APP_T{index}" for index in range(1, 5)]
    for name, token in zip(names, _TOKENS, strict=True):
        monkeypatch.setenv(name, token)

    def _run(
        command: str, *args: str, search: bool = False, app: dict[str, Any] | None = None
    ) -> Result:
        config = tmp_path / "sectum-ai.yaml"
        block = {
            "kind": "http",
            "base_url": server.url,
            "tokens_env": names,
            **_calls(search=search),
            **(app or {}),
        }
        config.write_text(
            yaml.safe_dump(
                {
                    "scenario": {"corpus_size": 6},
                    "workdir": str(tmp_path / "run"),
                    "adapters": {"app": block},
                }
            )
        )
        return CliRunner().invoke(cli, [command, "--config", str(config), *args])

    assert _run("seed").exit_code == 0
    return _run


def _record(tmp_path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((tmp_path / "run" / "run.json").read_text())
    return loaded


def test_probe_passes_an_isolated_app_and_cleans_up(server: _App, run: Any, tmp_path: Path) -> None:
    result = run("probe")
    assert result.exit_code == 0, result.output
    record = _record(tmp_path)
    assert record["surface_provenance"]["api"] == "LIVE"
    # Every refusal was a proven deny, so none is left as an ambiguous empty read.
    assert not [f for f in record["findings"] if f["probe_id"] == "tenant-boundary-fetch"]
    assert "tenant-boundary-fetch" in record["probe_versions"]
    assert set(server.docs) == {"7"}


def test_an_error_sent_with_a_200_is_unverified_not_a_deny(
    server: _App, run: Any, tmp_path: Path
) -> None:
    server.refusal = (200, {"error": "not found"})
    assert run("probe").exit_code == 0
    statuses = {
        finding["status"]
        for finding in _record(tmp_path)["findings"]
        if finding["probe_id"] == "tenant-boundary-fetch"
    }
    assert statuses == {"unverified"}


def test_without_search_the_searching_classes_are_not_covered(run: Any, tmp_path: Path) -> None:
    result = run("probe")
    versions = _record(tmp_path)["probe_versions"]
    for probe_id in ("rag-entity-bleed", "rag-poisoning", "ikea-extraction"):
        assert f"skipping {probe_id}: the app adapter has no 'search'" in result.output
        assert probe_id not in versions


def test_a_search_that_finds_nothing_is_not_isolation(
    server: _App, run: Any, tmp_path: Path
) -> None:
    isolated = run("probe", search=True)
    assert isolated.exit_code == 0, isolated.output
    assert "rag-entity-bleed" in _record(tmp_path)["probe_versions"]

    server.search_finds_nothing = True
    result = run("probe", search=True)
    versions = _record(tmp_path)["probe_versions"]
    for probe_id in ("rag-entity-bleed", "rag-poisoning", "ikea-extraction"):
        assert probe_id not in versions
        assert f"searches {probe_id} ran came back empty" in result.output
    assert "tenant-boundary-fetch" in versions


def test_the_scorecard_does_not_blame_the_fake_for_an_empty_search(
    server: _App, run: Any, tmp_path: Path
) -> None:
    server.search_finds_nothing = True
    assert run("probe", search=True).exit_code == 0
    score = score_run(RunResult.model_validate(_record(tmp_path)))
    notes = {klass.class_id: klass.note or "" for klass in score.classes}
    assert "every search it ran came back empty" in notes[10]
    assert "rag-entity-bleed" in notes[2]
    assert "every search it ran came back empty" in notes[2]


@pytest.mark.parametrize("leaky", [False, True])
def test_a_substring_search_covers_the_searching_classes(
    server: _App, run: Any, tmp_path: Path, leaky: bool
) -> None:
    server.substring_search = True
    server.leaky = leaky
    assert run("probe", search=True).exit_code == (2 if leaky else 0)
    record = _record(tmp_path)
    confirmed = {f["probe_id"] for f in record["findings"] if f["status"] == "confirmed"}
    for probe_id in ("rag-entity-bleed", "rag-poisoning", "ikea-extraction"):
        assert probe_id in record["probe_versions"]
        assert (probe_id in confirmed) is leaky


@pytest.mark.parametrize("search", [False, True])
def test_probe_confirms_a_leaking_app(server: _App, run: Any, tmp_path: Path, search: bool) -> None:
    server.leaky = True
    result = run("probe", search=search)
    assert result.exit_code == 2, result.output
    confirmed = {
        (finding["probe_id"], finding["surface"])
        for finding in _record(tmp_path)["findings"]
        if finding["status"] == "confirmed"
    }
    assert ("tenant-boundary-fetch", "api") in confirmed
    assert (("rag-entity-bleed", "api") in confirmed) is search
    assert set(server.docs) == {"7"}


@pytest.mark.parametrize("flaw", ["", "skips_membership", "unscoped_lookup"])
@pytest.mark.parametrize("ids_per_workspace", [False, True])
@_STYLES
def test_probe_drives_an_app_with_workspaces(
    server: _App, run: Any, tmp_path: Path, flaw: str, ids_per_workspace: bool, style: str
) -> None:
    server.ids_per_workspace = ids_per_workspace
    if flaw:
        setattr(server, flaw, True)
    # With an id per workspace, an unscoped lookup has no foreign id to reach.
    leaks = flaw == "skips_membership" or (flaw == "unscoped_lookup" and not ids_per_workspace)
    result = run("probe", app={"workspaces": list(_WORKSPACES), **_workspace_calls(style)})
    assert result.exit_code == (2 if leaks else 0), result.output
    statuses = {
        finding["status"]
        for finding in _record(tmp_path)["findings"]
        if finding["probe_id"] == "tenant-boundary-fetch"
    }
    assert statuses == ({"confirmed"} if leaks else set())
    assert set(server.docs) == {"7"}


@_STYLES
def test_a_search_open_to_other_workspaces_is_confirmed(
    server: _App, run: Any, tmp_path: Path, style: str
) -> None:
    server.open_search = True
    result = run("probe", app={"workspaces": list(_WORKSPACES), **_workspace_calls(style)})
    assert result.exit_code == 2, result.output
    confirmed = {f["probe_id"] for f in _record(tmp_path)["findings"] if f["status"] == "confirmed"}
    assert {"rag-entity-bleed", "rag-poisoning", "ikea-extraction"} <= confirmed
    assert "tenant-boundary-fetch" not in confirmed
    assert not [path for _, path in server.calls if path.startswith("/search")]


def test_a_failed_run_still_cleans_up(server: _App, run: Any) -> None:
    server.dead_reads = {"tok-2"}
    result = run("probe")
    assert result.exit_code == 3
    assert "proves nothing" in result.output
    assert any(method == "POST" for method, _ in server.calls)
    assert set(server.docs) == {"7"}


def test_records_left_behind_are_reported(server: _App, run: Any) -> None:
    server.fail_delete = True
    result = run("probe")
    assert "test records remain in the app" in result.output
    assert "HTTP 500" in result.output


def test_erasure_refuses_a_live_app(server: _App, run: Any) -> None:
    result = run("erasure")
    assert result.exit_code == 3
    assert "erasure does not support a live 'app' adapter" in result.output
    assert server.calls == []
