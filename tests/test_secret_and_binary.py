"""Token exchange (the one tool that returns tokens), OAuth client-credential calls and base64 uploads. Offline."""
import base64
import json

import httpx
import pytest

from canva_mcp.client import CanvaClient, GeneratedClient
from canva_mcp.generated_tools import generated as G, generated_page
from canva_mcp.generated_tools.generated_ops import OPS

BY = {o["name"]: o for o in OPS}
LONG = "A" * 3000


def _run(name, args, handler):
    async def go():
        factory = lambda: GeneratedClient(lambda: CanvaClient("bearer-tok", "https://api.canva.com/rest/v1", transport=httpx.MockTransport(handler)))
        fn = G._build_fn(BY[name], factory, lambda n: True, generated_page.guard, generated_page.shape)
        return await fn(**args)
    import asyncio
    return asyncio.run(go())


def test_exchange_returns_whole_tokens_only_here():
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(200, json={"access_token": LONG, "refresh_token": "r" * 700, "token_type": "Bearer", "expires_in": 14400, "extra": "x"})

    out = json.loads(_run("canva_exchange_access_token", {"body": {"grant_type": "refresh_token", "refresh_token": "old", "client_id": "cid", "client_secret": "sec"}}, h))
    assert out["access_token"] == LONG and out["refresh_token"] == "r" * 700 and "extra" not in out
    req = seen[0]
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"cid:sec").decode()
    assert b"sec" not in req.content and b"bearer-tok" not in json.dumps(dict(req.headers)).encode()
    # every other tool withholds token fields
    assert "access_token" not in G.render({"access_token": "x", "refresh_token": "y", "id": 1})


def test_exchange_description_and_class():
    op = BY["canva_exchange_access_token"]
    assert op["cls"] == "high_risk" and op["summary"].startswith("Returns a password / secret in plain text")
    others = [o for o in OPS if o["name"] != op["name"]]
    assert not any("plain text" in o["summary"] for o in others)


def test_exchange_error_has_no_secret():
    def h(req):
        return httpx.Response(400, json={"code": "invalid_grant", "message": "bad refresh token"})

    out = _run("canva_exchange_access_token", {"body": {"grant_type": "refresh_token", "refresh_token": "RT-SECRET", "client_id": "cid", "client_secret": "CS-SECRET"}}, h)
    assert "RT-SECRET" not in out and "CS-SECRET" not in out and "invalid_grant" in out and json.loads(out)["error"]["retryable"] is False


def test_exchange_missing_credentials_not_sent():
    sent = []
    out = _run("canva_exchange_access_token", {"body": {"grant_type": "refresh_token", "refresh_token": "r"}}, lambda r: sent.append(r) or httpx.Response(200, json={}))
    assert not sent and json.loads(out)["error"]["code"] == "invalid_argument"


def test_exchange_unknown_outcome_not_retryable():
    out = json.loads(_run("canva_exchange_access_token", {"body": {"grant_type": "x", "client_id": "a", "client_secret": "b"}}, lambda r: httpx.Response(502)))
    assert out["error"]["retryable"] is False and "may already" in out["error"]["message"]


def test_exchange_429_retryable():
    out = json.loads(_run("canva_revoke_tokens", {"body": {"client_id": "a", "client_secret": "b", "token": "t"}}, lambda r: httpx.Response(429)))
    assert out["error"]["retryable"] is True and "Nothing was changed" in out["error"]["message"]


def test_introspect_basic_auth_and_no_token_echo():
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(200, json={"active": True, "scope": "design:meta:read", "exp": 1, "client_id": "cid"})

    out = json.loads(_run("canva_introspect_token", {"body": {"client_id": "cid", "client_secret": "sec", "token": "T"}}, h))
    assert out["active"] is True and seen[0].headers["authorization"].startswith("Basic ")
    assert dict(httpx.QueryParams(seen[0].content.decode())) == {"token": "T"}


def test_upload_sends_decoded_bytes():
    seen = []
    meta = json.dumps({"name_base64": base64.b64encode(b"n").decode()})
    raw = bytes(range(256))
    out = _run("canva_create_asset_upload_job", {"asset_upload_metadata": meta, "body": base64.b64encode(raw).decode()},
               lambda r: seen.append(r) or httpx.Response(200, json={"job": {"id": "j1", "status": "in_progress"}}))
    r = seen[0]
    assert r.content == raw and r.headers["content-type"] == "application/octet-stream"
    assert r.headers["asset-upload-metadata"] == meta and r.headers["authorization"] == "Bearer bearer-tok"
    assert "j1" in out


def test_upload_bad_base64_not_sent():
    sent = []
    out = json.loads(_run("canva_create_design_import_job", {"import_metadata": "{}", "body": "***"}, lambda r: sent.append(r) or httpx.Response(200, json={})))
    assert not sent and out["error"]["code"] == "invalid_argument"


def test_oauth_error_reason_shown_without_echoing_secrets():
    def h(req):
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "code RT-SECRET-123 is expired"})

    out = _run("canva_exchange_access_token", {"body": {"grant_type": "authorization_code", "code": "RT-SECRET-123", "client_id": "cid", "client_secret": "CS-SECRET"}}, h)
    assert "invalid_grant" in out and "RT-SECRET-123" not in out and "expired" not in out


@pytest.mark.asyncio
async def test_bad_body_type_does_not_echo_secrets():
    from mcp.server.fastmcp import FastMCP
    app = FastMCP("t")
    G.register(app, lambda: None, check_grant=lambda n: True)
    try:
        res = await app.call_tool("canva_exchange_access_token", {"body": "client_secret=SEKRET&refresh_token=RTOK"})
        text = json.dumps(res, default=str)
    except Exception as exc:
        text = str(exc)
    assert "SEKRET" not in text and "RTOK" not in text
