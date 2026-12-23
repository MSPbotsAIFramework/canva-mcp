"""Review rules for the generated tools: withheld fields, paging, write-once, descriptions, default-off."""
import json
import re

import httpx
import pytest
from starlette.testclient import TestClient

from canva_mcp.config import Settings
from canva_mcp.generated_tools import explicit, generated as G, generated_ops as OPSMOD, generated_page as P
from canva_mcp.generated_tools.generated_ops import OPS
from canva_mcp.server import create_app

OPEN = {explicit.HEADER: "1"}
CREDS = {"X-Canva-Access-Token": "tok"}
READS = [o for o in OPS if o["cls"] == "read"]
BY = {o["name"]: o for o in OPS}


def _result(r):
    if r.headers["content-type"].startswith("text/event-stream"):
        data = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
        return json.loads(data[-1])["result"]
    return r.json()["result"]


@pytest.fixture
def rpc(monkeypatch):
    sent = []
    state = {"resp": lambda req: httpx.Response(200, json={"items": []}, request=req)}

    async def send(client, request, **kw):
        sent.append(request)
        return state["resp"](request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    with TestClient(create_app(Settings(), check_grant=explicit.opened)) as client:

        def call(method, params=None, headers=None):
            r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                            headers={"Accept": "application/json, text/event-stream", **CREDS, **(headers or {})})
            assert r.status_code == 200, r.text
            return _result(r)

        call.sent, call.state = sent, state
        yield call


def _served_names():
    return {o["name"] for o in OPS if o["name"] not in G.EXCLUDED and o["name"] not in G.NEVER_SERVED}


def test_all_classes_registered_and_default_off(rpc):
    plain = {t["name"] for t in rpc("tools/list")["tools"]}
    opened = {t["name"]: t for t in rpc("tools/list", headers=OPEN)["tools"]}
    new = _served_names()
    assert not new & plain and new <= set(opened)
    assert all(opened[n]["_meta"][explicit.MARK] is True for n in new)
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert not (G.EXCLUDED.keys() | G.NEVER_SERVED) & set(opened)
    assert not G.NEVER_SERVED and not G.EXCLUDED


@pytest.mark.parametrize("cls", ["read", "write", "high_risk", "restricted_read"])
def test_without_the_header_every_class_looks_nonexistent(rpc, cls):
    name = next(o["name"] for o in OPS if o["cls"] == cls and o["name"] in _served_names())
    got = rpc("tools/call", {"name": name, "arguments": {}})
    ghost = rpc("tools/call", {"name": "canva_no_such_tool", "arguments": {}})
    assert got["isError"] and got["content"][0]["text"].replace(name, "X") == ghost["content"][0]["text"].replace("canva_no_such_tool", "X")
    assert not rpc.sent


@pytest.mark.parametrize("name", sorted(set(G.EXCLUDED) & {o["name"] for o in OPS}))
def test_excluded_ops_unknown_even_with_the_header(rpc, name):
    got = rpc("tools/call", {"name": name, "arguments": {}}, OPEN)
    assert got["isError"] and "Unknown tool" in got["content"][0]["text"]
    assert not rpc.sent


def test_deprecated_not_generated_others_are():
    assert not any(o["path"] == "/v1/comments" and o["method"] == "POST" for o in OPS)  # deprecated createComment
    for path in ("/v1/oauth/token", "/v1/oauth/introspect", "/v1/oauth/revoke", "/v1/asset-uploads", "/v1/imports"):
        assert any(o["path"] == path and o["method"] == "POST" for o in OPS), path


def test_change_tool_annotations_and_descriptions(rpc):
    tools = {t["name"]: t for t in rpc("tools/list", headers=OPEN)["tools"]}
    for o in OPS:
        if o["name"] not in tools:
            continue
        t = tools[o["name"]]
        if o["cls"] in ("write", "high_risk"):
            assert t["annotations"]["readOnlyHint"] is False and "[not yet tested with a live account]" in t["description"]
        if o["method"] == "DELETE":
            assert t["annotations"]["destructiveHint"] is True and "trash" in t["description"] and "restored" in t["description"]
        if o["cls"] == "restricted_read":
            assert "[sensitive data" in t["description"] and "[not yet tested with a live account]" in t["description"]


def test_no_tool_has_a_confirm_parameter():
    for o in OPS:
        assert "confirm" not in {p["py"] for p in o["params"]}


def test_untested_marker_on_every_description(rpc):
    tools = rpc("tools/list", headers=OPEN)["tools"]
    new = [t for t in tools if t["name"] in _served_names()]
    assert new and all("[not yet tested with a live account]" in t["description"] for t in new)


def test_summaries_clean_and_complete():
    for o in OPS:
        assert o["summary"] and "<" not in o["summary"] and "](" not in o["summary"], o["name"]
        assert not o["summary"].startswith(o["name"]) and not re.match(r"^[a-z][A-Za-z]+\.", o["summary"]), o["name"]
        for p in o["params"]:
            assert p["desc"], (o["name"], p["py"])


@pytest.mark.parametrize("key", [
    "thumbnail_url", "thumbnailUrl", "edit-url", "view url", "editUrl", "accessToken", "access_token", "api-key", "apiKey",
    "externalLink", "external_link_x", "publishedId", "reportAccess", "requestBody", "automation params", "uriParams",
    "command", "script", "connectionString", "connection-string", "trace", "logs", "email", "emailAddress", "phone_number",
    "mobile", "userName", "username", "login", "custom_field", "customFields", "cost", "unitCost", "hourlyRate", "price",
    "margin", "revenue", "budget", "link", "links", "href", "secret", "password",
])
def test_withheld_keys_are_dropped_at_every_depth(key):
    out = json.loads(G.render({"id": "1", "a": [{"x": {key: "VALUE", "keep": 1}}]}))
    assert "VALUE" not in json.dumps(out) and out["a"][0]["x"]["keep"] == 1


@pytest.mark.parametrize("key", ["cost_centre", "costCenter", "exchange_rate", "tax_rate", "continuation", "title", "design_id", "page_count"])
def test_harmless_keys_survive(key):
    assert json.loads(G.render({key: "VALUE"})) == {key: "VALUE"}


def test_read_params_never_carry_withheld_names():
    for o in READS:
        for p in o["params"]:
            assert not OPSMOD._DROP.search(p["wire"]), (o["name"], p["wire"])


async def _guard(name, **kw):
    return await P.guard(BY[name], kw, None)


async def test_limit_above_50_refused_and_sort_steering_checked():
    assert "limit must be 50" in await _guard("canva_list_designs_ea6ea2", limit=100)
    assert await _guard("canva_list_designs_ea6ea2", limit=50) is None
    assert "not available" in await _guard("canva_list_designs_ea6ea2", sort_by="price_descending")


def test_limit_described_with_maximum():
    for o in OPS:
        for p in o["params"]:
            if p["wire"] == "limit":
                assert "Maximum 50" in p["desc"], o["name"]


def test_cut_rows_say_how_to_read_on(rpc):
    rpc.state["resp"] = lambda req: httpx.Response(200, json={"items": [{"id": str(i)} for i in range(80)], "continuation": "c2"}, request=req)
    r = rpc("tools/call", {"name": "canva_list_designs_ea6ea2", "arguments": {}}, OPEN)
    body = json.loads(r["content"][0]["text"])
    assert "continuation" in body["next_page"] and "limit=50" in body["next_page"]
    assert body["result"]["continuation"] == "c2"


def test_continuation_reaches_the_wire(rpc):
    rpc("tools/call", {"name": "canva_list_designs_ea6ea2", "arguments": {"continuation": "abc", "limit": 5}}, OPEN)
    assert rpc.sent[-1].url.params["continuation"] == "abc" and rpc.sent[-1].url.params["limit"] == "5"


# ---- write-once, through the real client and the tool wrapper ----

from canva_mcp.client import CanvaClient, GeneratedClient  # noqa: E402


async def _run_write(handler, name="canva_create_folder", args=None):
    import inspect
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("t")
    G.register(app, lambda: GeneratedClient(lambda: CanvaClient("t", "https://api.canva.com/rest/v1", transport=httpx.MockTransport(handler))),
               check_grant=lambda n: True, served=("write", "high_risk", "read"), guard=P.guard, shape=P.shape)
    res = await app.call_tool(name, args or {"body": {"name": "n", "parent_folder_id": "root"}})
    content = res[0] if isinstance(res, tuple) else res
    return json.loads(content[0].text)


async def test_write_sent_once_429_not_executed_retryable():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(429, json={"code": "rate_limit", "message": "slow"})

    err = (await _run_write(h))["error"]
    assert len(calls) == 1 and err["retryable"] is True and err["code"] == "rate_limited"
    assert "Not carried out" in err["message"] and "Nothing was changed" in err["message"]


@pytest.mark.parametrize("make", [
    lambda req: httpx.Response(500, json={}),
    lambda req: httpx.Response(503, text="x"),
    lambda req: httpx.Response(200, content=b""),
    lambda req: httpx.Response(302, headers={"location": "https://evil.example/x"}),
    lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("t")),
    lambda req: (_ for _ in ()).throw(httpx.ConnectError("c")),
])
async def test_write_unknown_outcome_not_retryable(make):
    calls = []

    def h(req):
        calls.append(req.url.host)
        return make(req)

    err = (await _run_write(h))["error"]
    assert calls == ["api.canva.com"]  # one request, redirect not followed
    assert err["retryable"] is False and "may already have been carried out" in err["message"] and "Check" in err["message"]


async def test_write_4xx_gives_vendor_reason():
    err = (await _run_write(lambda req: httpx.Response(400, json={"code": "invalid_field", "message": "name is too long"})))["error"]
    assert err["retryable"] is False and "name is too long" in err["message"] and err["http_status"] == 400


async def test_delete_204_is_success_and_empty_200_is_unknown():
    assert await _run_write(lambda req: httpx.Response(204), "canva_delete_asset", {"asset_id": "a1"}) == {"ok": True}
    err = (await _run_write(lambda req: httpx.Response(200), "canva_delete_asset", {"asset_id": "a1"}))["error"]
    assert "may already have been carried out" in err["message"]


async def test_read_post_keeps_read_handling():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(429, json={})

    err = (await _run_write(h, "canva_get_design_analytics_page_views", {"design_id": "d", "body": {}}))["error"]
    assert err["retryable"] is True and "Not carried out" not in err["message"]


def test_reads_listed_with_annotations(rpc):
    for t in rpc("tools/list", headers=OPEN)["tools"]:
        if t["name"] in {o["name"] for o in READS}:
            assert t["annotations"]["readOnlyHint"] is True
