"""Inside the Docker container, forward chosen loopback ports to the Docker host.

The data directory is shared with the native Mac app, which saves model and MCP
addresses such as http://127.0.0.1:12436/v1. In the container that address is the
container itself. Forwarding these ports makes one saved address work in both.

Opt in with ODYSSEUS_HOST_FORWARD="11434,12436" (comma separated ports). The
entrypoint starts this only when that is set. Listens on the container's
127.0.0.1 only; a port already in use inside the container is left alone.
"""

import asyncio
import logging
import os
import sys

logger = logging.getLogger("host_forward")


def parse_ports(spec: str) -> list:
    ports = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part.isdigit() and 0 < int(part) < 65536 and int(part) not in ports:
            ports.append(int(part))
    return ports


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def forward(target_host: str, target_port: int, listen_port: int) -> asyncio.AbstractServer:
    """Start listening on 127.0.0.1:listen_port and relay to target_host:target_port."""

    async def handle(client_reader, client_writer):
        upstream_writer = None
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(target_host, target_port)
            await asyncio.gather(
                _pipe(client_reader, upstream_writer),
                _pipe(upstream_reader, client_writer),
            )
        except OSError as e:
            logger.debug("forward %s -> %s:%s failed: %s", listen_port, target_host, target_port, e)
        finally:
            for writer in (client_writer, upstream_writer):
                if writer is not None:
                    writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", listen_port)


async def main() -> int:
    target = os.getenv("ODYSSEUS_HOST_FORWARD_TARGET", "host.docker.internal")
    servers = []
    for port in parse_ports(os.getenv("ODYSSEUS_HOST_FORWARD", "")):
        try:
            servers.append(await forward(target, port, port))
        except OSError as e:
            print(f"host_forward: not forwarding port {port}: {e}", file=sys.stderr, flush=True)
    if not servers:
        return 0
    ports = ",".join(str(s.sockets[0].getsockname()[1]) for s in servers)
    print(f"host_forward: 127.0.0.1 ports {ports} -> {target}", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
