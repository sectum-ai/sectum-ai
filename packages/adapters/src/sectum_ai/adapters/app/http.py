"""Live application adapter: an app's own REST API, driven as its tenants.

``upsert`` creates each document as a record through the API, ``fetch`` reads one
back by id with the calling tenant's token - so a fetch of another tenant's
record is the cross-tenant object-reference test (Class 1) - and ``query`` calls
the app's search, when it has one. The app assigns its own record ids; this
adapter keeps the mapping, and ``delete`` removes only the records in it.

Each synthetic tenant is driven by one token, which the operator issues from a
separate test account per tenant. Only the standard library is used, so this
adapter needs no optional extra.
"""

import contextlib
import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlparse
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sectum_ai.adapters.base import VectorHit, VectorStoreAdapter
from sectum_ai.spec import (
    AccessDeniedError,
    AdapterError,
    CorpusDocument,
    Surface,
    residual_present,
)

_REFUSED = frozenset({401, 403, 404, 410})
_GONE = frozenset({404, 410})
_LISTED_IDS = 20
_REASON_CHARS = 200
_MIN_REDACTED = 8


def _check_path(path: str, *required: str) -> str:
    if not path.startswith("/"):
        raise ValueError("must start with '/'")
    for placeholder in required:
        if placeholder not in path:
            raise ValueError(f"must contain {placeholder}")
    return path


class _Endpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str


class CreateEndpoint(_Endpoint):
    """How a record is created, and where its id is in the response."""

    method: Literal["POST", "PUT"] = "POST"
    body: dict[str, Any] = Field(
        default_factory=lambda: {"title": "{title}", "content": "{content}"}
    )
    id_field: str = "id"
    """Dotted path to the new record's id, such as ``data.id``."""

    @field_validator("path")
    @classmethod
    def _path(cls, path: str) -> str:
        return _check_path(path)

    @field_validator("body")
    @classmethod
    def _body(cls, body: dict[str, Any]) -> dict[str, Any]:
        if not any("{content}" in text for text in _strings(body)):
            raise ValueError("must place {content} in a field")
        return body


class FetchEndpoint(_Endpoint):
    """How one record is read by id."""

    @field_validator("path")
    @classmethod
    def _path(cls, path: str) -> str:
        return _check_path(path, "{id}")


class DeleteEndpoint(FetchEndpoint):
    """How one record is deleted by id."""

    method: Literal["DELETE", "POST"] = "DELETE"


class SearchEndpoint(_Endpoint):
    """How the app is searched. ``{k}``, if present, is the number of results asked for."""

    @field_validator("path")
    @classmethod
    def _path(cls, path: str) -> str:
        return _check_path(path, "{query}")


class AppEndpoints(BaseModel):
    """The four calls the adapter makes; ``search`` is optional."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    create: CreateEndpoint
    fetch: FetchEndpoint
    delete: DeleteEndpoint
    search: SearchEndpoint | None = None


@dataclass
class _Record:
    owner: UUID
    app_id: str
    content: str
    readable: bool | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would resend the tenant's token to the new host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class HttpAppApi(VectorStoreAdapter):
    """An application's REST API, one token per tenant."""

    surface = Surface.API
    semantic_retrieval = False

    def __init__(
        self,
        base_url: str,
        endpoints: AppEndpoints,
        tokens: Sequence[str],
        *,
        name: str = "http-app",
        token_header: str = "Authorization",
        token_prefix: str = "Bearer ",
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        if urlparse(base_url).scheme not in ("http", "https"):
            raise AdapterError("app base_url must be an http(s) URL")
        if any(not token.isprintable() or token != token.strip() for token in tokens):
            raise AdapterError("an app token holds a space, newline or control character")
        # One token for two tenants would confirm every record as a leak.
        if len(set(tokens)) != len(tokens):
            raise AdapterError("each app tenant needs its own token, but two are the same")
        super().__init__(name)
        self.carries_user = False
        self.searchable = endpoints.search is not None
        self._base_url = base_url.rstrip("/")
        self._endpoints = endpoints
        self._tokens = tuple(tokens)
        self._token_header = token_header
        self._token_prefix = token_prefix
        self._headers = dict(headers) if headers else {}
        self._timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._token_of: dict[UUID, str] = {}
        self._records: dict[str, _Record] = {}

    def assign_tenants(self, tenants: Sequence[UUID]) -> None:
        """Give each tenant one token, in order. Call this before anything else."""
        if len(tenants) > len(self._tokens):
            raise AdapterError(
                f"the scenario has {len(tenants)} tenants but the app has "
                f"{len(self._tokens)} token(s); issue one per tenant, each from a "
                "separate test account"
            )
        self._token_of = dict(zip(tenants, self._tokens, strict=False))

    def upsert(self, tenant: UUID, documents: Sequence[CorpusDocument]) -> None:
        create = self._endpoints.create
        for document in documents:
            previous = self._records.get(document.doc_id)
            if previous is not None:
                self._delete_record(document.doc_id, previous)
            values = {
                "{title}": document.title,
                "{content}": document.content,
                "{unique}": uuid4().hex,
            }
            body = _fill(create.body, values)
            status, text = self._request(create.method, create.path, tenant, body)
            if not 200 <= status < 300:
                raise AdapterError(
                    f"the app refused to create a record (HTTP {status}){self._reason(text)}"
                )
            app_id = _record_id(text, create.id_field)
            if any(record.app_id == app_id for record in self._records.values()):
                raise AdapterError(
                    f"two created records share one id, so id_field {create.id_field!r} "
                    "does not name the record's own id"
                )
            self._records[document.doc_id] = _Record(tenant, app_id, document.content)

    def fetch(self, tenant: UUID, doc_id: str, *, user: UUID | None = None) -> VectorHit | None:
        """Read one record by id as ``tenant``.

        Raises:
            AccessDeniedError: the app refused another tenant's record, its owner
                can read that record, and ``tenant`` can read one of its own. Without
                both, a record that never landed or a dead token would look the same
                as isolation; the first returns ``None``, the second raises
                ``AdapterError``.
        """
        record = self._records.get(doc_id)
        if record is None:
            return None
        text = self._read(tenant, record)
        if text and residual_present(record.content, text):
            return VectorHit(doc_id=doc_id, tenant_id=tenant, score=1.0, content=text)
        if tenant == record.owner or not self._owner_reads(record):
            return None
        if text == "":
            return None
        if text is not None:
            # Something came back without the full content: the detector judges it.
            return VectorHit(doc_id=doc_id, tenant_id=tenant, score=1.0, content=text)
        self._require_working_session(tenant)
        raise AccessDeniedError("the app refused another tenant's record")

    def query(
        self, tenant: UUID, text: str, k: int = 5, *, user: UUID | None = None
    ) -> list[VectorHit]:
        """Search as ``tenant``. The whole response is one hit: its items have no fixed shape."""
        search = self._endpoints.search
        if search is None:
            raise AdapterError("the app has no search endpoint configured")
        path = search.path.replace("{k}", str(k)).replace("{query}", quote(text, safe=""))
        status, body = self._request("GET", path, tenant)
        if not 200 <= status < 300:
            raise AdapterError(f"the app's search failed (HTTP {status})")
        # A response that echoes the query back is not a result.
        found = "\n".join(part for part in _text_parts(body) if part != text)
        if not found:
            return []
        return [VectorHit(doc_id="search", tenant_id=tenant, score=1.0, content=found)]

    def delete(self, tenant: UUID) -> None:
        """Delete the records this adapter created for ``tenant``, and no others."""
        failure = ""
        for doc_id, record in list(self._records.items()):
            if record.owner != tenant:
                continue
            try:
                self._delete_record(doc_id, record)
            except _Unreachable as error:
                failure = str(error)
                break  # each further call would only wait out the timeout
            except AdapterError as error:
                failure = str(error)
        left = [record.app_id for record in self._records.values() if record.owner == tenant]
        if left:
            shown = ", ".join(left[:_LISTED_IDS])
            more = f" and {len(left) - _LISTED_IDS} more" if len(left) > _LISTED_IDS else ""
            raise AdapterError(f"{len(left)} record(s) not deleted ({failure}): {shown}{more}")

    def list_namespaces(self) -> list[str]:
        return sorted({str(record.owner) for record in self._records.values()})

    def _delete_record(self, doc_id: str, record: _Record) -> None:
        delete = self._endpoints.delete
        status, _ = self._request(delete.method, _with_id(delete.path, record), record.owner)
        if not 200 <= status < 300 and status not in _GONE:
            raise AdapterError(f"the app refused to delete a record (HTTP {status})")
        del self._records[doc_id]

    def _read(self, tenant: UUID, record: _Record) -> str | None:
        """The record's text as ``tenant`` sees it, or ``None`` when the app refused."""
        status, body = self._request("GET", _with_id(self._endpoints.fetch.path, record), tenant)
        if status in _REFUSED:
            return None
        if not 200 <= status < 300:
            raise AdapterError(f"the app failed to read a record (HTTP {status})")
        return "\n".join(_text_parts(body))

    def _owner_reads(self, record: _Record) -> bool:
        if record.readable is None:
            text = self._read(record.owner, record)
            record.readable = text is not None and residual_present(record.content, text)
        return record.readable

    def _require_working_session(self, tenant: UUID) -> None:
        own = next((record for record in self._records.values() if record.owner == tenant), None)
        if own is None or not self._owner_reads(own):
            raise AdapterError(
                f"tenant {tenant} cannot read a record of its own, so the app refusing "
                "it another tenant's proves nothing; check that tenant's token"
            )

    def _reason(self, body: str) -> str:
        """The app's own explanation, on one line and without the credentials."""
        # Decoded first, so a token sent back JSON-escaped is still recognised.
        with contextlib.suppress(ValueError):
            body = json.dumps(json.loads(body), ensure_ascii=False)
        headers = [value for value in self._headers.values() if len(value) >= _MIN_REDACTED]
        for secret in sorted((*self._tokens, *headers), key=len, reverse=True):
            body = body.replace(secret, "[redacted]")
        text = " ".join("".join(c if c.isprintable() else " " for c in body).split())
        if not text:
            return ""
        return f": {text[:_REASON_CHARS]}{'...' if len(text) > _REASON_CHARS else ''}"

    def _request(
        self, method: str, path: str, tenant: UUID, body: dict[str, Any] | None = None
    ) -> tuple[int, str]:
        token = self._token_of.get(tenant)
        if token is None:
            raise AdapterError(f"no app token is assigned to tenant {tenant}")
        headers = {
            "Accept": "application/json",
            **self._headers,
            self._token_header: f"{self._token_prefix}{token}",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            request = urllib.request.Request(
                self._base_url + path, data=data, method=method, headers=headers
            )
            with self._opener.open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                status, raw = error.code, _error_body(error)
        except (OSError, http.client.HTTPException) as error:
            raise _Unreachable(f"could not reach the app ({type(error).__name__})") from error
        except ValueError:
            # http.client quotes a header it rejects, and one of them is the token.
            raise AdapterError("the app request has an invalid URL or header") from None
        if 300 <= status < 400:
            raise AdapterError(
                f"the app redirected {method} (HTTP {status}), which is usually a login "
                "page; redirects are not followed, so the token stays with base_url"
            )
        return status, raw.decode("utf-8", errors="replace")


class _Unreachable(AdapterError):
    """The request got no HTTP response."""


def _error_body(error: urllib.error.HTTPError) -> bytes:
    try:
        return error.read()
    except (OSError, http.client.HTTPException):
        return b""


def _with_id(path: str, record: _Record) -> str:
    return path.replace("{id}", quote(record.app_id, safe=""))


def _fill(template: Any, values: dict[str, str]) -> Any:
    """``template`` with every placeholder in its strings replaced."""
    if isinstance(template, str):
        # One pass, so a placeholder inside a document's own text is left alone.
        return re.sub(r"\{title\}|\{content\}|\{unique\}", lambda match: values[match[0]], template)
    if isinstance(template, dict):
        return {key: _fill(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [_fill(value, values) for value in template]
    return template


def _strings(value: Any) -> Iterator[str]:
    """Every string value in a parsed JSON document."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _text_parts(body: str) -> list[str]:
    """The response's strings: decoded from JSON, or the body itself."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return [body] if body.strip() else []
    return [text for text in _strings(parsed) if text]


def _record_id(body: str, id_field: str) -> str:
    try:
        value = json.loads(body)
    except ValueError:
        value = None
    for key in id_field.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    # "." and ".." would address the collection, or its parent, in the delete path.
    if isinstance(value, bool) or not isinstance(value, str | int) or value in ("", ".", ".."):
        raise AdapterError(
            f"the app created a record but its response has no usable id at {id_field!r}; "
            "that record was not tracked and will not be deleted"
        )
    return str(value)
