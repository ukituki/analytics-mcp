"""Modal Streamable HTTP MCP for Google Analytics (unofficial host).

Project: analytics-selfhosted-mcp
Upstream tools: https://github.com/googleanalytics/google-analytics-mcp

Full upstream tool parity (analytics-mcp) plus token-efficient report compaction.

Deploy:
  modal deploy modal_ga_mcp.py

Test:
  modal run modal_ga_mcp.py::test_account_summaries
  modal run modal_ga_mcp.py::test_run_report --property-id=<GA4_PROPERTY_ID>

MCP URL (after deploy): https://<workspace>--analytics-mcp-ga-web.modal.run/mcp
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import modal

app = modal.App("analytics-mcp-ga")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(
        # 2.10.6 breaks on pydantic>=2.12 (Field default + default_factory).
        # 2.14.x allows mcp>=1.24 (required by analytics-mcp) and keeps http_app().
        "fastmcp==2.14.5",
        # 0.7.0 on PyPI includes all 9 upstream tools (incl. list_property_annotations).
        "analytics-mcp==0.7.0",
    )
    .add_local_file(
        local_path=str(Path(__file__).parent / "report_compact.py"),
        remote_path="/root/report_compact.py",
    )
)

secrets = [modal.Secret.from_name("analytics-mcp-creds")]

# Server-side cache for full GA report payloads (keeps large JSON out of the
# model context until explicitly paged). Survives across containers in the app.
report_cache = modal.Dict.from_name(
    "analytics-mcp-report-cache", create_if_missing=True
)


def bootstrap_google_creds() -> None:
    """Write secret JSON to a file and point ADC at it."""
    raw = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS_JSON")
    if not raw:
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS_JSON is not set")
    path = Path("/tmp/google_adc.json")
    path.write_text(raw)
    if not path.read_text().strip().startswith("{"):
        raise RuntimeError(
            "GOOGLE_APPLICATION_CREDENTIALS_JSON must be the JSON body of a "
            "service-account or authorized-user credentials file"
        )
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(path)
    if "GOOGLE_PROJECT_ID" in os.environ:
        os.environ.setdefault(
            "GOOGLE_CLOUD_PROJECT", os.environ["GOOGLE_PROJECT_ID"]
        )


def _extract_api_key_from_headers(header_map: dict[str, str]) -> str | None:
    """Accept x-api-key, Bearer tokens, or raw Authorization value (ClickUp)."""
    x_api_key = header_map.get("x-api-key")
    if x_api_key:
        return x_api_key.strip()
    auth = (header_map.get("authorization") or "").strip()
    if not auth:
        return None
    token = auth
    while token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token or None


def make_mcp_server():
    """Register all official GA tools + host utilities over FastMCP HTTP."""
    import sys

    from fastmcp import FastMCP
    from analytics_mcp.tools.admin.info import (
        get_account_summaries,
        get_property_details,
        list_google_ads_links,
        list_property_annotations,
    )
    from analytics_mcp.tools.reporting.conversions import (
        _run_conversions_report_description,
        run_conversions_report,
    )
    from analytics_mcp.tools.reporting.core import (
        _run_report_description,
        run_report,
    )
    from analytics_mcp.tools.reporting.funnel import (
        _run_funnel_report_description,
        run_funnel_report,
    )
    from analytics_mcp.tools.reporting.metadata import (
        get_custom_dimensions_and_metrics,
    )
    from analytics_mcp.tools.reporting.realtime import (
        _run_realtime_report_description,
        run_realtime_report,
    )

    # Mounted into the image at /root/report_compact.py
    if "/root" not in sys.path:
        sys.path.insert(0, "/root")
    import report_compact as rc

    bootstrap_google_creds()

    mcp = FastMCP("Google Analytics MCP (Modal)")

    @mcp.tool()
    async def ping() -> str:
        """Health-check tool for validating remote MCP connectivity."""
        return "pong"

    # Official analytics-mcp tools (parity with upstream coordinator.tool_map)
    mcp.tool()(get_account_summaries)
    mcp.tool()(list_google_ads_links)
    mcp.tool()(get_property_details)
    mcp.tool()(list_property_annotations)
    mcp.tool()(get_custom_dimensions_and_metrics)
    mcp.tool(description=_run_report_description())(run_report)
    mcp.tool(description=_run_realtime_report_description())(run_realtime_report)
    mcp.tool(description=_run_funnel_report_description())(run_funnel_report)
    mcp.tool(description=_run_conversions_report_description())(
        run_conversions_report
    )

    @mcp.tool()
    async def run_report_compact(
        property_id: str,
        date_ranges: list,
        dimensions: list,
        metrics: list,
        dimension_filter: dict | None = None,
        metric_filter: dict | None = None,
        order_bys: list | None = None,
        limit: int | None = None,
        offset: int | None = None,
        currency_code: str | None = None,
        return_property_quota: bool | None = None,
        sample_rows: int = 5,
    ) -> dict:
        """Run a GA4 report, store the full payload server-side, return a small summary.

        Prefer this over `run_report` when results may be large. The summary includes
        row counts, headers, totals (if any), and a few sample rows — not the full
        row set. Use `get_report_rows` to page through stored data by `report_id`.
        """
        # run_report from analytics-mcp is sync-capable via the ADK wrapper;
        # calling the underlying async path through the registered function.
        kwargs = {
            "property_id": property_id,
            "date_ranges": date_ranges,
            "dimensions": dimensions,
            "metrics": metrics,
        }
        if dimension_filter is not None:
            kwargs["dimension_filter"] = dimension_filter
        if metric_filter is not None:
            kwargs["metric_filter"] = metric_filter
        if order_bys is not None:
            kwargs["order_bys"] = order_bys
        if limit is not None:
            kwargs["limit"] = limit
        if offset is not None:
            kwargs["offset"] = offset
        if currency_code is not None:
            kwargs["currency_code"] = currency_code
        if return_property_quota is not None:
            kwargs["return_property_quota"] = return_property_quota

        result = await run_report(**kwargs)
        if not isinstance(result, dict):
            result = {"raw": result}

        report_id = rc.new_report_id()
        summary = rc.summarize_report(
            result, sample_rows=sample_rows, report_id=report_id
        )
        report_cache[report_id] = rc.cache_entry(result, summary)
        return summary

    @mcp.tool()
    async def get_report_rows(
        report_id: str,
        offset: int = 0,
        limit: int = 50,
    ) -> dict:
        """Return a page of flattened rows from a report stored by `run_report_compact`."""
        if report_id not in report_cache:
            return {
                "error": "report_id not found",
                "report_id": report_id,
                "hint": "Call run_report_compact first, or the cache entry expired.",
            }
        entry = report_cache[report_id]
        report = entry.get("report") or {}
        _dims, _mets, flat = rc.flatten_rows(report)
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        page = flat[offset : offset + limit]
        return {
            "report_id": report_id,
            "offset": offset,
            "limit": limit,
            "row_count": len(flat),
            "returned": len(page),
            "has_more": offset + limit < len(flat),
            "rows": page,
            "approx_page_json_bytes": rc.estimate_json_bytes(page),
        }

    @mcp.tool()
    async def get_report_summary(report_id: str, sample_rows: int = 5) -> dict:
        """Re-summarize a stored report without returning all rows."""
        if report_id not in report_cache:
            return {"error": "report_id not found", "report_id": report_id}
        entry = report_cache[report_id]
        report = entry.get("report") or {}
        return rc.summarize_report(
            report, sample_rows=sample_rows, report_id=report_id
        )

    @mcp.tool()
    async def get_report_full(report_id: str, confirm: bool = False) -> dict:
        """Return the full stored GA report JSON (can be very large — fills context).

        Set confirm=true to acknowledge you want the entire payload. Prefer
        get_report_rows for token-efficient access.
        """
        if not confirm:
            return {
                "error": "confirmation_required",
                "hint": "Pass confirm=true only if you need the entire report in-context. "
                "Prefer get_report_rows(report_id, offset, limit).",
                "report_id": report_id,
            }
        if report_id not in report_cache:
            return {"error": "report_id not found", "report_id": report_id}
        entry = report_cache[report_id]
        report = entry.get("report") or {}
        return {
            "report_id": report_id,
            "approx_json_bytes": rc.estimate_json_bytes(report),
            "report": report,
        }

    @mcp.tool()
    async def discard_report(report_id: str) -> dict:
        """Delete a stored report from the server-side cache."""
        if report_id in report_cache:
            del report_cache[report_id]
            return {"ok": True, "discarded": report_id}
        return {"ok": False, "error": "report_id not found", "report_id": report_id}

    return mcp


@app.function(
    image=image,
    secrets=secrets,
    timeout=300,
    min_containers=1,
)
@modal.asgi_app()
def web():
    from fastapi import FastAPI, Response
    from starlette.middleware.cors import CORSMiddleware
    from starlette.types import ASGIApp, Receive, Scope, Send

    class ApiKeyMiddleware:
        """Pure ASGI auth — BaseHTTPMiddleware deadlocks on SSE GET streams."""

        def __init__(self, app: ASGIApp):
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            path = scope.get("path", "")
            if path in ("/", "/healthz"):
                await self.app(scope, receive, send)
                return

            header_map = {
                k.decode().lower(): v.decode(errors="replace")
                for k, v in scope.get("headers", [])
            }
            expected = os.environ.get("MCP_API_KEY") or os.environ.get(
                "ANALYTICS_MCP_API_KEY"
            )
            if not expected:
                response = Response(
                    "MCP_API_KEY not configured on server", status_code=500
                )
                await response(scope, receive, send)
                return

            got = _extract_api_key_from_headers(header_map)
            if got != expected:
                response = Response("Unauthorized", status_code=401)
                await response(scope, receive, send)
                return

            await self.app(scope, receive, send)

    class ClickUpCompatMiddleware:
        """ClickUp + Cursor compatibility for Modal's stateless MCP.

        - Rewrite `/mcp/` → `/mcp` (FastMCP 2.14+ path; avoid 307 slash loops)
        - POST Accept → application/json (avoid SSE-framed POST bodies)
        - GET Accept keeps event-stream (Cursor SSE)
        - Mint/echo mcp-session-id (ClickUp requires it; FastMCP stateless
          does not emit one)
        - Strip inbound session ids before FastMCP (unknown id → 404)
        - On GET SSE, emit tools/list_changed so clients that wait for it
          will follow up with tools/list
        """

        LIST_CHANGED_SSE = (
            b"event: message\n"
            b'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
        )

        def __init__(self, app: ASGIApp):
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            scope = dict(scope)
            path = scope.get("path", "")
            # FastMCP >=2.14 serves streamable HTTP at `/mcp` (no trailing slash).
            # Rewriting the other way caused a 307 loop with redirect_slashes.
            if path == "/mcp/":
                scope["path"] = "/mcp"
            method = (scope.get("method") or "GET").upper()

            inbound_sid = ""
            new_headers: list[tuple[bytes, bytes]] = []
            replaced_accept = False
            for key, value in scope.get("headers", []):
                kl = key.lower()
                if kl == b"mcp-session-id":
                    inbound_sid = value.decode(errors="replace")
                    continue  # strip before FastMCP
                if kl == b"accept":
                    if method == "GET":
                        new_headers.append(
                            (
                                b"accept",
                                b"application/json, text/event-stream",
                            )
                        )
                    else:
                        new_headers.append((b"accept", b"application/json"))
                    replaced_accept = True
                else:
                    new_headers.append((key, value))
            if not replaced_accept:
                if method == "GET":
                    new_headers.append(
                        (b"accept", b"application/json, text/event-stream")
                    )
                else:
                    new_headers.append((b"accept", b"application/json"))
            scope["headers"] = new_headers

            body = b""
            body_delivered = False

            async def receive_fn():
                nonlocal body, body_delivered
                if body_delivered:
                    return await receive()
                while True:
                    message = await receive()
                    if message["type"] != "http.request":
                        return message
                    body += message.get("body", b"")
                    if not message.get("more_body"):
                        break
                body_delivered = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }

            if method != "POST":
                receive_fn = receive  # type: ignore[assignment]

            state: dict[str, object] = {
                "sid": inbound_sid or "",
                "is_sse": False,
                "list_changed_sent": False,
            }

            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    content_type = ""
                    has_sid = False
                    cleaned: list[tuple[bytes, bytes]] = []
                    for hk, hv in headers:
                        if hk.lower() == b"content-type":
                            content_type = hv.decode(errors="replace").lower()
                        if hk.lower() == b"mcp-session-id":
                            has_sid = True
                            state["sid"] = hv.decode(errors="replace")
                        cleaned.append((hk, hv))

                    if method == "POST" and body:
                        try:
                            payload = json.loads(body.decode("utf-8"))
                            if (
                                isinstance(payload, dict)
                                and payload.get("method") == "initialize"
                            ):
                                if not state["sid"]:
                                    state["sid"] = uuid.uuid4().hex
                        except Exception:
                            pass

                    if state["sid"] and not has_sid:
                        cleaned.append(
                            (
                                b"mcp-session-id",
                                str(state["sid"]).encode("ascii"),
                            )
                        )
                    elif not state["sid"] and method == "GET" and inbound_sid:
                        state["sid"] = inbound_sid
                        cleaned.append(
                            (b"mcp-session-id", inbound_sid.encode("ascii"))
                        )

                    state["is_sse"] = "text/event-stream" in content_type
                    message = {**message, "headers": cleaned}
                    await send(message)

                    if state["is_sse"] and not state["list_changed_sent"]:
                        state["list_changed_sent"] = True
                        await send(
                            {
                                "type": "http.response.body",
                                "body": self.LIST_CHANGED_SSE,
                                "more_body": True,
                            }
                        )
                    return

                await send(message)

            await self.app(scope, receive_fn, send_wrapper)

    class RequestLogMiddleware:
        """Log method/path/status + RPC method for ClickUp debugging."""

        def __init__(self, app: ASGIApp):
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return

            method = scope.get("method", "?")
            path = scope.get("path", "?")
            header_map = {
                k.decode().lower(): v.decode(errors="replace")
                for k, v in scope.get("headers", [])
            }
            auth = header_map.get("authorization", "")
            token = auth
            bearer_count = 0
            while token.lower().startswith("bearer "):
                bearer_count += 1
                token = token[7:].strip()
            if auth:
                auth_shape = (
                    f"present(bearers={bearer_count},token_len={len(token)})"
                )
            else:
                auth_shape = "missing"
            expected = (
                os.environ.get("MCP_API_KEY")
                or os.environ.get("ANALYTICS_MCP_API_KEY")
                or ""
            )
            match = "yes" if token and token == expected else "no"
            x_api = header_map.get("x-api-key")
            x_api_shape = f"present(len={len(x_api)})" if x_api else "missing"
            accept = header_map.get("accept", "")
            content_type = header_map.get("content-type", "")
            user_agent = header_map.get("user-agent", "")[:160]
            header_names = sorted(
                {k.decode().lower() for k, _ in scope.get("headers", [])}
            )
            sid = header_map.get("mcp-session-id", "")
            status_box: dict[str, int | str] = {
                "code": 0,
                "sid": "",
                "rpc": "",
            }

            body = b""

            async def receive_wrapper():
                nonlocal body
                message = await receive()
                if message["type"] == "http.request":
                    body += message.get("body", b"")
                    if not message.get("more_body") and not status_box["rpc"] and body:
                        try:
                            payload = json.loads(body.decode("utf-8"))
                            if isinstance(payload, dict):
                                status_box["rpc"] = str(
                                    payload.get("method")
                                    or f"id={payload.get('id')}"
                                )
                            elif isinstance(payload, list) and payload:
                                methods = [
                                    str(p.get("method"))
                                    for p in payload
                                    if isinstance(p, dict) and p.get("method")
                                ]
                                status_box["rpc"] = ",".join(methods)[:120]
                        except Exception:
                            status_box["rpc"] = "unparsed"
                return message

            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    status_box["code"] = int(message.get("status", 0))
                    for hk, hv in message.get("headers", []):
                        if hk.lower() == b"mcp-session-id":
                            status_box["sid"] = hv.decode(errors="replace")
                await send(message)

            print(
                f"[mcp-req] {method} {path} "
                f"accept={accept!r} content_type={content_type!r} "
                f"authorization={auth_shape} auth_match={match} "
                f"expected_len={len(expected)} x-api-key={x_api_shape} "
                f"req_sid={sid!r} headers={header_names} ua={user_agent!r}",
                flush=True,
            )
            try:
                await self.app(scope, receive_wrapper, send_wrapper)
            finally:
                print(
                    f"[mcp-res] {method} {path} -> {status_box['code']} "
                    f"rpc={status_box['rpc']!r} res_sid={status_box['sid']!r}",
                    flush=True,
                )

    mcp = make_mcp_server()
    # Stateless is required on Modal. Stateful + long SSE GET wedged the
    # single container even with pure ASGI auth. ClickUpCompatMiddleware
    # synthesizes session ids and nudges tools discovery via SSE.
    mcp_app = mcp.http_app(
        transport="streamable-http",
        path="/mcp",
        stateless_http=True,
        json_response=True,
    )

    fastapi_app = FastAPI(
        lifespan=mcp_app.lifespan,
        redirect_slashes=False,
    )
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "mcp-session-id",
            "mcp-protocol-version",
            "Mcp-Session-Id",
            "Mcp-Protocol-Version",
        ],
    )

    @fastapi_app.get("/healthz")
    async def healthz():
        return {"status": "ok", "app": "analytics-mcp-ga"}

    fastapi_app.mount("/", mcp_app, "mcp")
    return RequestLogMiddleware(
        ClickUpCompatMiddleware(ApiKeyMiddleware(fastapi_app))
    )


def _mcp_client(url: str | None = None):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    api_key = os.environ.get("MCP_API_KEY") or os.environ["ANALYTICS_MCP_API_KEY"]
    if url is None:
        url = f"{web.get_web_url()}/mcp"
    print(f"Connecting to {url}")
    transport = StreamableHttpTransport(
        url=url,
        headers={"x-api-key": api_key},
    )
    return Client(transport)


def _result_text(result) -> str:
    """Normalize FastMCP CallToolResult into printable JSON/text."""
    import json as _json

    if hasattr(result, "content") and result.content:
        parts = []
        for block in result.content:
            text = getattr(block, "text", None)
            if text is not None:
                parts.append(text)
            else:
                parts.append(str(block))
        return "\n".join(parts)
    if hasattr(result, "data"):
        try:
            return _json.dumps(result.data, default=str)[:4000]
        except TypeError:
            return str(result.data)[:4000]
    return str(result)[:4000]


def _deployed_mcp_url() -> str:
    """Prefer MODAL_MCP_URL; fall back to this deployment's web URL."""
    return os.environ.get("MODAL_MCP_URL") or f"{web.get_web_url()}/mcp"


UPSTREAM_TOOLS = [
    "get_account_summaries",
    "list_google_ads_links",
    "get_property_details",
    "list_property_annotations",
    "get_custom_dimensions_and_metrics",
    "run_report",
    "run_realtime_report",
    "run_funnel_report",
    "run_conversions_report",
]

HOST_TOOLS = [
    "ping",
    "run_report_compact",
    "get_report_rows",
    "get_report_summary",
    "get_report_full",
    "discard_report",
]


@app.function(image=image, secrets=secrets, timeout=300)
async def test_account_summaries():
    """Slice 2: list tools and call get_account_summaries."""
    client = _mcp_client(_deployed_mcp_url())
    async with client:
        tools = await client.list_tools()
        names = [t.name for t in tools]
        print("tools:", names)
        missing = [n for n in UPSTREAM_TOOLS + HOST_TOOLS if n not in names]
        assert not missing, f"missing tools: {missing}; got {names}"
        result = await client.call_tool("get_account_summaries")
        text = _result_text(result)
        print("account_summaries preview:", text[:2000])
        if "error" in text.lower() and "account" not in text.lower():
            raise RuntimeError(text[:500])
        if text.strip() in ("", "[]", "null"):
            raise RuntimeError("empty account summaries")
        return {"ok": True, "chars": len(text), "tools": names}


@app.function(image=image, secrets=secrets, timeout=300)
async def test_run_report(property_id: str = ""):
    """Slice 3: minimal last-7-days sessions report."""
    if not property_id:
        raise RuntimeError(
            "Pass --property-id=<GA4 property id>, e.g. "
            "modal run modal_ga_mcp.py::test_run_report --property-id=123456789"
        )
    client = _mcp_client(_deployed_mcp_url())
    async with client:
        tools = await client.list_tools()
        names = [t.name for t in tools]
        print("tools:", names)
        assert "run_report" in names, names
        result = await client.call_tool(
            "run_report",
            {
                "property_id": property_id,
                "date_ranges": [{"start_date": "7daysAgo", "end_date": "today"}],
                "dimensions": ["date"],
                "metrics": ["sessions", "totalUsers"],
            },
        )
        text = _result_text(result)
        print("run_report preview:", text[:2000])
        if '"error"' in text.lower() or text.strip().startswith('{"error"'):
            raise RuntimeError(text[:800])
        return {"ok": True, "chars": len(text), "property_id": property_id}


@app.function(image=image, secrets=secrets, timeout=300)
async def test_run_report_compact(property_id: str = ""):
    """Compaction path: store full report, return summary, page rows."""
    if not property_id:
        raise RuntimeError(
            "Pass --property-id=<GA4 property id>, e.g. "
            "modal run modal_ga_mcp.py::test_run_report_compact --property-id=123456789"
        )
    client = _mcp_client(_deployed_mcp_url())
    async with client:
        compact = await client.call_tool(
            "run_report_compact",
            {
                "property_id": property_id,
                "date_ranges": [{"start_date": "7daysAgo", "end_date": "today"}],
                "dimensions": ["date"],
                "metrics": ["sessions", "totalUsers"],
                "sample_rows": 3,
            },
        )
        summary_text = _result_text(compact)
        print("compact summary:", summary_text[:2000])
        summary = json.loads(summary_text) if summary_text.strip().startswith("{") else {}
        # FastMCP may wrap structured content; try data attr too
        if not summary and hasattr(compact, "data") and isinstance(compact.data, dict):
            summary = compact.data
        report_id = summary.get("report_id")
        assert report_id, f"no report_id in summary: {summary_text[:500]}"
        rows = await client.call_tool(
            "get_report_rows",
            {"report_id": report_id, "offset": 0, "limit": 10},
        )
        rows_text = _result_text(rows)
        print("rows page:", rows_text[:1500])
        discarded = await client.call_tool("discard_report", {"report_id": report_id})
        print("discard:", _result_text(discarded)[:500])
        return {"ok": True, "report_id": report_id, "summary_chars": len(summary_text)}

