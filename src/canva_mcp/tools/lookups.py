"""Additional GET operations with fixed paths and minimal result fields."""

from typing import Annotated

from pydantic import Field

from canva_mcp import errors
from canva_mcp.serialize import to_json

ResourceId = Annotated[str, Field(pattern="^[a-zA-Z0-9_-]{1,256}$")]


def register(mcp, client_factory):
    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
        },
        meta={
            "category": "folders",
            "tags": ["canva", "folders"],
            "requiresExplicitGrant": False,
        },
    )
    async def canva_get_folder(folder_id: ResourceId) -> str:
        """Get a folder ID and name without thumbnails or sharing links."""
        client = client_factory()
        if client is None:
            return errors.not_configured("Missing Canva access token")
        async with client:
            try:
                data = await client.get(f"/folders/{folder_id}", {})
                folder = data["folder"]
                if folder.get("id") != folder_id or type(folder.get("name")) is not str:
                    raise ValueError
                return to_json({"id": folder_id, "name": folder["name"]})
            except errors.CanvaAPIError as exc:
                return errors.envelope(
                    errors.code_for_status(exc.status_code), "Canva lookup failed"
                )
            except (ValueError, TypeError, KeyError, AttributeError):
                return errors.envelope(errors.UPSTREAM_ERROR, "Unexpected response")
