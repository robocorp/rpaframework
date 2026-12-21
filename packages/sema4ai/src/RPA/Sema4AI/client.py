"""HTTP client for the project-scoped REST API of a Sema4.ai deployment.

The API is described by the OpenAPI document the platform serves at
``/api/v1/project-api/openapi.json``. Requests are authenticated with a project
API key, created in the project's settings and sent as
``Authorization: Bearer bppk_...``.

Only the standard library is used, so the package stays free of dependencies.
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

from .errors import ApiError, NotFoundError, Sema4AIError

PROJECT_ID_ENV = "SEMA4AI_PROJECT_ID"
API_KEY_ENV = "SEMA4AI_API_KEY"
BASE_URL_ENV = "SEMA4AI_BASE_URL"

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

Query = dict[str, Any]

logger = logging.getLogger(__name__)


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Stop at a redirect instead of following it.

    ``urllib`` repeats the request headers, the ``Authorization`` header with the
    API key among them, at whatever address a redirect names. The project API
    answers at the address it was asked at, so a redirect is treated as an error.
    """

    def redirect_request(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


OPENER = urllib.request.build_opener(RefuseRedirects)


def redirect_target(location: str | None) -> str:
    """Return the scheme and host of a redirect target, without path or query."""
    parsed = urllib.parse.urlsplit(location or "")
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.hostname or ''}"
    return "another path on the same host" if location else "an unnamed address"


def check_settings(base_url: str, project_id: str, api_key: str) -> None:
    """Refuse blank settings and a base URL that would send the key in the clear."""
    for name, value in (
        ("base_url", base_url),
        ("project_id", project_id),
        ("api_key", api_key),
    ):
        if not isinstance(value, str) or not value.strip():
            raise Sema4AIError(f"A {name} is required to reach a Sema4.ai project")
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise Sema4AIError(f"Base URL {base_url!r} is not an http(s) address")
    if parsed.scheme != "https" and parsed.hostname not in LOCAL_HOSTS:
        # The API key must not travel unencrypted.
        raise Sema4AIError(f"Base URL {base_url!r} must use https")


def encode_query(query: Query | None) -> str:
    """Encode query parameters, dropping ``None`` and spelling booleans the API way."""
    if not query:
        return ""
    items: list[tuple[str, str]] = []
    for key, value in query.items():
        if value is None:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if isinstance(item, bool):
                item = "true" if item else "false"
            items.append((key, str(item)))
    return urllib.parse.urlencode(items)


class ProjectApiClient:
    """Authenticated requests to one project of a Sema4.ai deployment."""

    def __init__(
        self, base_url: str, project_id: str, api_key: str, timeout: float = 60.0
    ):
        """
        :param base_url: Address of the Sema4.ai deployment, for example
            ``https://us3.sema4.ai``.
        :param project_id: ID of the project.
        :param api_key: Project API key.
        :param timeout: Seconds to wait for a connection or a response.
        """
        check_settings(base_url, project_id, api_key)
        self.base_url = base_url.strip().rstrip("/")
        self.project_id = project_id.strip()
        self.timeout = timeout
        self._api_key = api_key.strip()

    def __repr__(self) -> str:
        return f"ProjectApiClient({self.project_url!r})"

    @property
    def project_url(self) -> str:
        """Address of the project in the REST API."""
        project = urllib.parse.quote(self.project_id, safe="")
        return f"{self.base_url}/api/v1/project-api/projects/{project}"

    def request(
        self,
        method: str,
        path: str,
        query: Query | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> bytes:
        """Send one request and return the raw response body.

        :param method: HTTP method.
        :param path: Path below the project, for example ``vfs/files`` or
            ``workflows/<id>``. Identifiers in it must already be URL-quoted.
        :param query: Query parameters; ``None`` values are left out.
        :param body: Request body.
        :param content_type: Content type of the body.
        :raises ApiError: The platform answered with an error status.
        :raises Sema4AIError: The platform could not be reached.
        """
        url = f"{self.project_url}/{path}"
        encoded = encode_query(query)
        if encoded:
            url += "?" + encoded
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Authorization", f"Bearer {self._api_key}")
        request.add_header("Accept", "application/json, application/octet-stream")
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            # The scheme was checked in check_settings, so only http(s) is opened.
            with OPENER.open(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                target = redirect_target(exc.headers.get("Location"))
                raise Sema4AIError(
                    f"{method} {path} was answered with a redirect ({exc.code}) to "
                    f"{target}. Redirects are not followed, so that the API key is "
                    f"sent only to {self.base_url}; check the base URL"
                ) from None
            raise self._error(method, path, exc) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise Sema4AIError(f"Could not reach {self.base_url}: {reason}") from None

    def _error(self, method: str, path: str, exc: urllib.error.HTTPError) -> ApiError:
        code, message, request_id = "", "", ""
        details: list[Any] = []
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                code = str(payload.get("code") or "")
                message = str(payload.get("message") or "")
                request_id = str(payload.get("request_id") or "")
                if isinstance(payload.get("details"), list):
                    details = payload["details"]
        except (ValueError, OSError):
            pass
        detail = f"{exc.code} {code}".strip()
        text = f"{method} {path} failed: {detail}"
        if message:
            text += f": {message}"
        if request_id:
            text += f" (request {request_id})"
        if exc.code in (401, 403):
            text += (
                ". Check the project API key and that it belongs to project "
                f"{self.project_id}"
            )
        kind = NotFoundError if exc.code == 404 else ApiError
        return kind(text, exc.code, code, request_id, details)

    def json(
        self,
        method: str,
        path: str,
        query: Query | None = None,
        payload: Any = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        """Send one request and return its JSON object response.

        :param payload: Value to send as a JSON body. Use ``body`` and
            ``content_type`` instead for anything else.
        """
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        raw = self.request(method, path, query, body, content_type)
        try:
            result = json.loads(raw)
        except ValueError as exc:
            raise Sema4AIError(
                "The platform returned a response that is not JSON"
            ) from exc
        if not isinstance(result, dict):
            raise Sema4AIError("The platform returned an unexpected response")
        return result

    def pages(
        self,
        path: str,
        key: str,
        query: Query | None = None,
        page_size: int = 100,
        max_offset: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield the items of a listing, following its ``limit``/``offset`` pages.

        A listing that reports ``has_more`` ends when it says so; one that does
        not ends at the first page shorter than ``page_size``.

        :param max_offset: Largest offset the API accepts. The listing stops
            there, with a warning, when more items would have followed.
        """
        offset = 0
        while True:
            page = self.json(
                "GET", path, {**(query or {}), "limit": page_size, "offset": offset}
            )
            items = [item for item in page.get(key) or [] if isinstance(item, dict)]
            yield from items
            has_more = page.get("has_more")
            if has_more is None:
                has_more = len(items) >= page_size
            if not has_more or not items:
                return
            offset += len(items)
            if max_offset is not None and offset > max_offset:
                logger.warning(
                    "Listing %s stopped at %d items: the API does not page further",
                    path,
                    offset,
                )
                return
