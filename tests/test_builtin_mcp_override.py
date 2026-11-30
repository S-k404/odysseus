"""A saved MCP server replaces the built-in with the same id."""

import asyncio

from src import builtin_mcp


class _Manager:
    def __init__(self):
        self.connected = []

    async def connect_server(self, server_id, **kwargs):
        self.connected.append(server_id)
        return True


def _register(monkeypatch, saved):
    started = []

    def fake_spawn(coro):
        started.append(coro.cr_frame.f_locals.get("server_id"))
        coro.close()

    monkeypatch.setattr(builtin_mcp, "MCP_DISABLED", False)
    monkeypatch.setattr(builtin_mcp, "_saved_server_ids", lambda: saved)
    monkeypatch.setattr(builtin_mcp, "_spawn_bg", fake_spawn)
    monkeypatch.setattr(builtin_mcp, "_find_npx", lambda: None)
    asyncio.run(builtin_mcp.register_builtin_servers(_Manager()))
    return started


def test_saved_server_replaces_builtin(monkeypatch):
    assert "learnharness" in _register(monkeypatch, set())
    started = _register(monkeypatch, {"learnharness"})
    assert "learnharness" not in started and "uncensor" in started
