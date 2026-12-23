"""Thin async wrapper around the Canva Connect REST API (SOP SS5).

One CanvaClient = one httpx.AsyncClient, created once per tool call and reused
for every outbound Canva request that single tool call makes (e.g.
canva_get_design calls two endpoints) -- never a new client per HTTP call, and
never a client shared across requests (that would share connection state
across tenants).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
import time
from types import TracebackType

import httpx

from canva_mcp.errors import CanvaAPIError

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 30.0
# SOP SS5: single tool call, including retries, must stay under 120s.
CALL_BUDGET_SECONDS = 110.0
MAX_RETRIES = 4
BACKOFF_BASE_SECONDS = 1.0


class CanvaClient:
    def __init__(self, token: str, base_url: str, transport: httpx.AsyncBaseTransport | None = None):
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT, write=READ_TIMEOUT, pool=READ_TIMEOUT),
            transport=transport,
        )
        self._deadline = time.monotonic() + CALL_BUDGET_SECONDS

    async def __aenter__(self) -> "CanvaClient":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _time_left(self) -> float:
        return self._deadline - time.monotonic()

    async def request(self, method: str, path: str, *, retry_unsafe: bool = True, write: bool = False, **kwargs) -> dict:
        """Issue one logical Canva call with bounded retry+backoff on 429/5xx.
        Raises CanvaAPIError for any non-2xx response or transport failure.
        retry_unsafe=False (spec-generated tools): a non-GET call is retried only on 429.
        write=True (spec-generated writes): sent exactly once; the error says whether Canva ran it (outcome)."""
        attempt = 0
        last_exc: CanvaAPIError | None = None
        basic = kwargs.pop("basic_auth", None)  # (client id, client secret) for the OAuth endpoints, sent instead of the bearer token
        headers = {**(kwargs.pop("headers_extra", None) or {}), **self._headers()}
        if basic:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        while True:
            if self._time_left() <= 0:
                raise last_exc or CanvaAPIError("Canva call exceeded its time budget", status_code=None)

            retry_after: float | None = None
            try:
                resp = await self._client.request(method, path, headers=headers, **kwargs)
            except httpx.TimeoutException as e:
                last_exc = CanvaAPIError(f"Timed out calling Canva: {e}", status_code=None)
                if write:
                    last_exc.outcome = "unknown"
                    raise last_exc
                if not retry_unsafe and method != "GET":
                    raise last_exc
            except httpx.TransportError as e:
                last_exc = CanvaAPIError(f"Network error calling Canva: {e}", status_code=None)
                if write:
                    last_exc.outcome = "unknown"
                    raise last_exc
                if not retry_unsafe and method != "GET":
                    raise last_exc
            else:
                if write:
                    _check_write(resp)
                if resp.status_code < 400:
                    if not resp.content:
                        return {}
                    return resp.json()
                last_exc = CanvaAPIError(_summarize(resp), status_code=resp.status_code)
                last_exc.detail = _detail(resp)
                if write:
                    raise last_exc  # a write is never sent twice, a 429 included
                if resp.status_code != 429 and (resp.status_code < 500 or (not retry_unsafe and method != "GET")):
                    # 4xx other than 429 is not retryable (nor is a 5xx on a generated write).
                    raise last_exc
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))

            attempt += 1
            if attempt > MAX_RETRIES:
                raise last_exc
            delay = retry_after if retry_after else BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
            delay = min(delay, max(self._time_left(), 0))
            if delay <= 0:
                raise last_exc
            await asyncio.sleep(delay)

    async def get(self, path: str, params: dict | None = None) -> dict:
        return await self.request("GET", path, params=_clean(params))

    async def post(self, path: str, json_body: dict | None = None) -> dict:
        return await self.request("POST", path, json=_clean(json_body))


def _clean(d: dict | None) -> dict | None:
    if d is None:
        return None
    return {k: v for k, v in d.items() if v is not None}


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _summarize(resp: httpx.Response) -> str:
    # Never forward Canva's raw body verbatim (SOP SS4.2: no sensitive data in
    # message) -- just enough to debug which call failed and why.
    return f"Canva {resp.request.method} {resp.request.url.path} returned {resp.status_code}"


def _detail(resp: httpx.Response) -> str | None:
    """Canva's own reason for an error answer ({"code", "message"}), short and without markup."""
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    parts = [str(body[k]) for k in ("code", "message", "error", "error_description") if isinstance(body.get(k), (str, int))]
    return (": ".join(parts))[:300] or None


def _check_write(resp: httpx.Response) -> None:
    """A write is sent once and redirects are not followed; an error that may follow a run, a redirect or an empty
    answer leaves the result unclear, and 429 is the only answer that says nothing ran."""
    st = resp.status_code
    unclear = None
    if 300 <= st < 400:
        unclear = f"Canva answered with a redirect (HTTP {st})."
    elif st < 300 and st != 204 and not resp.content.strip():
        unclear = f"Canva answered with an empty response (HTTP {st})."
    elif st >= 500 or st in (408, 425):
        unclear = _summarize(resp)
    if unclear:
        exc = CanvaAPIError(unclear, status_code=st)
        exc.outcome = "unknown"
        raise exc


class GeneratedClient:
    """Adapter for spec-generated tools: spec paths (/v1/...) onto the client's base URL (which already ends in /v1);
    one CanvaClient (one connection pool) per call; writes are sent once."""

    def __init__(self, factory) -> None:
        self._factory = factory

    async def request(self, method: str, path: str, *, params=None, json_body=None, headers=None,
                      form_body=None, read=None, content=None, content_type=None, **_unused) -> dict:
        if not path.startswith("/v1/"):
            raise CanvaAPIError("Invalid path", status_code=400)
        kw: dict = {}
        if path.startswith("/v1/oauth/") and isinstance(form_body, dict):
            form_body = {k: v for k, v in form_body.items() if v is not None}
            cid, secret = form_body.pop("client_id", None), form_body.pop("client_secret", None)
            if not cid or not secret:
                raise CanvaAPIError("client_id and client_secret are required", status_code=400)
            kw["basic_auth"] = (str(cid), str(secret))
        if content is not None:  # binary upload: the tool takes the file as base64
            try:
                kw["content"] = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError, TypeError):
                raise CanvaAPIError("The file content is not valid base64", status_code=400) from None
            headers = {**(headers or {}), "Content-Type": content_type or "application/octet-stream"}
        if params:
            kw["params"] = _clean(params)
        if json_body is not None:
            kw["json"] = json_body
        if form_body is not None:
            kw["data"] = form_body
        if headers:
            kw["headers_extra"] = headers
        client = self._factory()
        write = not read if read is not None else method != "GET"
        async with client:
            try:
                data = await client.request(method, path[len("/v1"):], retry_unsafe=False, write=write, **kw)
            except CanvaAPIError as exc:
                detail = getattr(exc, "detail", None)
                if path.startswith("/v1/oauth/"):  # only the RFC 6749 error code is shown; free text could echo what was sent
                    first = (detail or "").split(": ")[0]
                    detail = first if re.fullmatch(r"[a-z_]{3,40}", first) else None
                if detail and exc.status_code is not None and 400 <= exc.status_code < 500:
                    exc.message = f"{exc.message}: {detail}"
                    exc.args = (exc.message,)
                if write and exc.status_code == 429:
                    exc.outcome = "refused"
                raise
            return None if write and not data else data
