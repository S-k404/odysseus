"""mcp_servers/serve_http.py serves a stdio server over HTTP, local callers only."""

import pytest

pytest.importorskip("mcp")

from mcp.server import Server  # noqa: E402
from mcp.types import Tool  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from mcp_servers import serve_http  # noqa: E402

PORT = 8899
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _server():
    server = Server("demo")

    @server.list_tools()
    async def list_tools():
        return [Tool(name="ping", description="ping", inputSchema={"type": "object"})]

    return server


def _post(body, **headers):
    app = serve_http.build_app(_server(), PORT)
    with TestClient(app, base_url=f"http://127.0.0.1:{PORT}") as client:
        return client.post("/mcp", json=body, headers={**ACCEPT, **headers})


def test_initialize_and_list_tools():
    assert _post(INIT).status_code == 200
    reply = _post(LIST)
    assert reply.status_code == 200 and '"ping"' in reply.text


def test_foreign_host_is_refused():
    assert _post(INIT, Host=f"evil.example:{PORT}").status_code == 421


def test_foreign_origin_is_refused():
    assert _post(INIT, Origin="http://evil.example").status_code == 403
