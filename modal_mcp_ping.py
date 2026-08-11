"""Slice 1: minimal Modal Streamable HTTP MCP server with ping + API-key auth.

Unofficial companion to analytics-selfhosted-mcp.

Deploy:
  modal deploy modal_mcp_ping.py

Test:
  modal run modal_mcp_ping.py::test_tool

URL (after deploy): https://<workspace>--analytics-mcp-ping-web.modal.run/mcp
Auth header: x-api-key or Authorization: Bearer <MCP_API_KEY>
"""

from __future__ import annotations

import os

import modal

app = modal.App("analytics-mcp-ping")

image = modal.Image.debian_slim(python_version="3.12").uv_pip_install(
    "fastapi==0.115.14",
    "fastmcp==2.10.6",
    "pydantic==2.11.10",
)

secrets = [modal.Secret.from_name("analytics-mcp-creds")]


def make_mcp_server():
    from fastmcp import FastMCP

    mcp = FastMCP("Analytics MCP Ping (Slice 1)")

    @mcp.tool()
    async def ping() -> str:
        """Health-check tool for validating remote MCP connectivity from ClickUp."""
        return "pong"

    return mcp


def _extract_api_key(request) -> str | None:
    """Accept both x-api-key and Authorization: Bearer styles."""
    x_api_key = request.headers.get("x-api-key")
    if x_api_key:
        return x_api_key.strip()

    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


@app.function(image=image, secrets=secrets, timeout=120)
@modal.asgi_app()
def web():
    """Web gateway for the MCP server (Streamable HTTP, stateless)."""
    from fastapi import FastAPI, Request, Response
    from starlette.middleware.base import BaseHTTPMiddleware

    class ApiKeyMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            expected = os.environ.get("MCP_API_KEY")
            if not expected:
                return Response(
                    "MCP_API_KEY not configured on server",
                    status_code=500,
                )
            # Allow unauthenticated health probes if any; MCP is under /mcp/
            if request.url.path in ("/", "/healthz"):
                return await call_next(request)

            got = _extract_api_key(request)
            if got != expected:
                return Response("Unauthorized", status_code=401)
            return await call_next(request)

    mcp = make_mcp_server()
    mcp_app = mcp.http_app(transport="streamable-http", stateless_http=True)

    fastapi_app = FastAPI(lifespan=mcp_app.router.lifespan_context)
    fastapi_app.add_middleware(ApiKeyMiddleware)

    @fastapi_app.get("/healthz")
    async def healthz():
        return {"status": "ok", "slice": 1}

    fastapi_app.mount("/", mcp_app, "mcp")
    return fastapi_app


@app.function(image=image, secrets=secrets, timeout=120)
async def test_tool(tool_name: str | None = None):
    """Call the deployed/serving web endpoint and exercise list_tools + ping."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    if tool_name is None:
        tool_name = "ping"

    api_key = os.environ["MCP_API_KEY"]
    url = f"{web.get_web_url()}/mcp/"
    print(f"Connecting to {url}")

    transport = StreamableHttpTransport(
        url=url,
        headers={"x-api-key": api_key},
    )
    client = Client(transport)

    async with client:
        tools = await client.list_tools()
        print("tools:", [t.name for t in tools])
        for tool in tools:
            if tool.name == tool_name:
                result = await client.call_tool(tool_name)
                print("result:", result.data if hasattr(result, "data") else result)
                return

    raise Exception(f"could not find tool {tool_name}")
