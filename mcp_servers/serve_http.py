"""Serve one of the stdio MCP servers over HTTP, so every agent shares one process.

    python mcp_servers/serve_http.py <server.py> --port 8811

The server file is not changed and still works over stdio. It must define a
module-level `server` (mcp.server.Server). Clients use
http://127.0.0.1:<port>/mcp (streamable HTTP, stateless).

Binds 127.0.0.1 only. Requests whose Host or Origin is not local are refused, so
a web page cannot reach the tools through DNS rebinding. Any program running on
this Mac can still call them, as it could by starting the stdio server itself.
"""

import argparse
import contextlib
import importlib.util
import sys
from pathlib import Path

LOCAL_NAMES = ("127.0.0.1", "localhost")
# A Docker container that forwards or calls through to the Mac may send this Host.
EXTRA_HOST_NAMES = ("host.docker.internal",)


def load_server(path: Path):
    """Import a server file the way running it would, and return its `server`."""
    path = path.resolve()
    sys.path[0] = str(path.parent)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.server


def build_app(server, port: int):
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.routing import Route

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{name}:{port}" for name in LOCAL_NAMES + EXTRA_HOST_NAMES],
        allowed_origins=[f"http://{name}:{port}" for name in LOCAL_NAMES],
    )
    manager = StreamableHTTPSessionManager(app=server, stateless=True, security_settings=security)

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    return Starlette(routes=[Route("/mcp", endpoint=Endpoint())], lifespan=lifespan)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("server_file", type=Path)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    import uvicorn

    app = build_app(load_server(args.server_file), args.port)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
