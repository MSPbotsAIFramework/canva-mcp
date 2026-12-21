import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from canva_mcp.client import CanvaClient
from canva_mcp.tools import lookups


@pytest.mark.parametrize("returned", ["folder", "other"])
def test_folder(returned):
    def reply(req):
        assert req.url.path == "/rest/v1/folders/folder"
        return httpx.Response(
            200, json={"folder": {"id": returned, "name": "Label", "url": "hidden"}}
        )

    def factory():
        return CanvaClient(
            "fixture",
            "https://fixture.invalid/rest/v1",
            transport=httpx.MockTransport(reply),
        )

    async def test():
        mcp = FastMCP("test")
        lookups.register(mcp, factory)
        result = await mcp.call_tool("canva_get_folder", {"folder_id": "folder"})
        if isinstance(result, tuple):
            result = result[0]
        data = json.loads(result[0].text)
        assert (
            "error" in data
            if returned == "other"
            else data == {"id": "folder", "name": "Label"}
        )

    asyncio.run(test())
