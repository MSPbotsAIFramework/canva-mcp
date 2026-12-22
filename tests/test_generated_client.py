import httpx
import pytest

from canva_mcp.client import CanvaClient, GeneratedClient
from canva_mcp.errors import CanvaAPIError


def _gc(handler):
    return GeneratedClient(lambda: CanvaClient("tok", "https://api.canva.com/rest/v1", transport=httpx.MockTransport(handler)))


async def test_generated_client_maps_spec_path_and_sends_bearer():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={"ok": 1})

    out = await _gc(handler).request("GET", "/v1/designs/d1", params={"limit": 5, "x": None})
    assert out == {"ok": 1}
    assert seen["url"] == "https://api.canva.com/rest/v1/designs/d1?limit=5"
    assert seen["auth"] == "Bearer tok"


async def test_generated_write_not_retried_on_5xx():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, json={})

    with pytest.raises(CanvaAPIError):
        await _gc(handler).request("POST", "/v1/folders", json_body={"name": "n"})
    assert len(calls) == 1


async def test_generated_write_retried_on_429(monkeypatch):
    import canva_mcp.client as c

    async def nosleep(_):
        return None

    monkeypatch.setattr(c.asyncio, "sleep", nosleep)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429 if len(calls) == 1 else 200, json={"id": "f"})

    assert await _gc(handler).request("POST", "/v1/folders", json_body={}) == {"id": "f"}
    assert len(calls) == 2


async def test_generated_client_rejects_non_v1_path():
    with pytest.raises(CanvaAPIError):
        await _gc(lambda r: httpx.Response(200, json={})).request("GET", "/designs")
