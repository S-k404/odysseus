"""The MCP bridge's ask_agent must not approve gated tools on the caller's behalf."""

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from mcp_servers import odysseus_bridge_server as bridge  # noqa: E402


def _run(monkeypatch, chunks):
    seen = {}

    async def fake_loop(**kwargs):
        seen.update(kwargs)
        for chunk in chunks:
            yield chunk

    import src.agent_loop

    monkeypatch.setattr(src.agent_loop, "stream_agent_loop", fake_loop)
    monkeypatch.setattr(bridge, "_default_route", lambda: ("http://127.0.0.1:12436/v1", "small-model"))
    result = asyncio.run(bridge._handle_ask_agent({"prompt": "do it"}))
    return seen, result[0].text


def _data(event):
    return f"data: {json.dumps(event)}\n\n"


def test_no_approval_is_pre_granted(monkeypatch):
    seen, text = _run(monkeypatch, [_data({"delta": "ok"}), "data: [DONE]\n\n"])
    assert seen["messages"] == [{"role": "user", "content": "do it"}]
    assert seen["endpoint_url"].endswith("/v1/chat/completions")
    assert seen["model"] == "small-model"
    assert text == "ok"


def test_approval_request_is_reported_not_run(monkeypatch):
    ask = {"type": "ask_user", "data": {"kind": "tool_approval", "action": {"tool": "bash", "content": "rm x"}}}
    _, text = _run(monkeypatch, [_data(ask), "data: [DONE]\n\n"])
    assert "`bash`" in text and "approval" in text


def test_model_error_is_reported(monkeypatch):
    chunk = 'event: error\ndata: {"error": "not enough free memory"}\n\n'
    _, text = _run(monkeypatch, [chunk])
    assert "not enough free memory" in text
