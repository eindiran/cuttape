"""
The MCP server: an in-process client against the fakes, and the real command over stdio.
"""

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from cuttape.config import Config
from cuttape.errors import ConfigError
from cuttape.mcp_server import build
from cuttape.suppliers import Connect
from cuttape.transport import Effect
from fakes import (
    DK_DETAILS_PATH,
    FakeWeb,
    dk_details,
)


def _call(config: Config, connect: Connect, tool: str, arguments: dict[str, Any]) -> Any:
    async def main() -> Any:
        async with Client(build(config, connect)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(main())


def _tools(config: Config, connect: Connect) -> dict[str, Any]:
    async def main() -> Any:
        async with Client(build(config, connect)) as client:
            return await client.list_tools()

    return {tool.name: tool for tool in asyncio.run(main()).tools}


def test_no_tool_changes_anything_at_a_supplier(config: Config, connect: Connect) -> None:
    allowed: list[Any] = []

    def spy(config: Config, name: str, allow: Any = ()) -> Any:
        allowed.append(tuple(allow))
        return connect(config, name, allow)

    tools = _tools(config, spy)
    assert set(tools) == {
        "search_parts",
        "get_part",
    }
    assert set(allowed) == {(Effect.READ,)}
    assert all(t.input_schema["additionalProperties"] is False for t in tools.values())
    assert all(t.annotations.read_only_hint for t in tools.values())


def test_agents_learn_what_the_user_prefers(config: Config, connect: Connect) -> None:
    unranked = build(config, connect).instructions or ""
    assert "The user has not said which to prefer." in unranked
    assert "with the better offer" in unranked
    ranked = build(dataclasses.replace(config, ranked=True), connect).instructions or ""
    assert "prefers digikey." in ranked
    assert "the supplier the user prefers" in ranked
    with pytest.raises(ConfigError):
        build(dataclasses.replace(config, disabled=("digikey",)), connect)


def test_no_text_is_so_long_that_clients_cut_it(config: Config, connect: Connect) -> None:
    every_line = dataclasses.replace(config, ranked=True)
    instructions = build(every_line, connect).instructions or ""
    assert len(instructions) < 2048
    assert all(len(t.description) < 2048 for t in _tools(config, connect).values())


def test_get_part(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    result = _call(config, connect, "get_part", {"part_number": "REG1117-33"})
    assert not result.is_error
    document = json.loads(result.content[0].text)
    (entry,) = document["results"]
    assert (document["status"], entry["supplier"], entry["currency"]) == ("found", "digikey", "USD")
    assert entry["parts"][0]["offers"][1]["price_breaks"] == [[1, 0.55], [10, 0.482]]


def test_bad_arguments_are_tool_errors(web: FakeWeb, config: Config, connect: Connect) -> None:
    for tool, arguments in (
        ("search_parts", {"keywords": "x", "limit": 51}),
        ("search_parts", {"keywords": "x", "suppliers": ["amazon"]}),
        ("search_parts", {"keywords": "x", "suppliers": []}),
        ("get_part", {"part_number": "  "}),
    ):
        assert _call(config, connect, tool, arguments).is_error
    result = _call(config, connect, "search_parts", {"keywords": "x", "offset": 10})
    assert "no argument offset" in result.content[0].text
    assert web.requests == []


def test_stdio_server_answers_without_credentials(tmp_path: Path) -> None:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_part", "arguments": {"part_number": "REG1117-33"}},
        },
    ]
    environment = {k: v for k, v in os.environ.items() if not k.startswith("CUTTAPE_")}
    process = subprocess.Popen(
        [Path(sys.executable).with_name("cuttape"), "mcp"],
        env={**environment, "HOME": str(tmp_path)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    with process:
        assert process.stdin
        assert process.stdout
        process.stdin.write("".join(f"{json.dumps(m)}\n" for m in messages))
        process.stdin.flush()
        replies = [json.loads(process.stdout.readline()) for _ in range(2)]
        process.stdin.close()
    assert replies[0]["result"]["serverInfo"]["name"] == "cuttape"
    assert replies[1]["result"]["structuredContent"]["status"] == "failed"
