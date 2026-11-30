"""src/host_forward.py: the container's loopback-to-host port forwarder."""

import asyncio

from src import host_forward


def test_parse_ports_ignores_junk_and_duplicates():
    assert host_forward.parse_ports("11434, 12436,abc,,99999,11434") == [11434, 12436]
    assert host_forward.parse_ports("") == []


def test_forward_relays_both_ways():
    async def run():
        async def echo(reader, writer):
            writer.write(b"got " + await reader.read(100))
            await writer.drain()
            writer.close()

        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        target_port = target.sockets[0].getsockname()[1]
        relay = await host_forward.forward("127.0.0.1", target_port, 0)
        relay_port = relay.sockets[0].getsockname()[1]

        reader, writer = await asyncio.open_connection("127.0.0.1", relay_port)
        writer.write(b"hello")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        relay.close()
        target.close()
        return reply

    assert asyncio.run(run()) == b"got hello"
