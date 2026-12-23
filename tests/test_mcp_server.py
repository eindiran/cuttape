"""
The MCP server: an in-process client against the fakes, and the real command over stdio.
"""

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp import Client

from cuttape.config import Config
from cuttape.mcp_server import build as build_server
from fakes import (
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    FakeWeb,
    answer,
    dk_details,
)

Build = Callable[[Config], Any]


def _call(available: Any, tool: str, arguments: dict[str, Any]) -> Any:
    async def main() -> Any:
        async with Client(build_server(available)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(main())


def test_only_two_read_only_tools(build: Build, config: Config) -> None:
    async def main() -> Any:
        async with Client(build_server(build(config))) as client:
            return await client.list_tools()

    tools = asyncio.run(main()).tools
    assert {t.name for t in tools} == {"search_parts", "get_part"}
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    assert all(t.input_schema["additionalProperties"] is False for t in tools)


def test_get_part(web: FakeWeb, build: Build, config: Config) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    result = _call(build(config), "get_part", {"part_number": "REG1117-33"})
    assert not result.is_error
    assert result.structured_content["status"] == "found"
    document = json.loads(result.content[0].text)
    assert (document["distributor"], document["currency"]) == ("digikey", "USD")
    assert document["parts"][0]["offers"][1]["price_breaks"] == [[1, 0.55], [10, 0.482]]


def test_search_parts_reports_failure(web: FakeWeb, build: Build, config: Config) -> None:
    web.on(DK_KEYWORD_PATH, answer({}, 500))
    result = _call(build(config), "search_parts", {"keywords": "regulator", "limit": 5})
    assert result.structured_content["status"] == "failed"
    assert result.structured_content["error"]["code"] == "unavailable"


def test_unknown_arguments_are_refused(web: FakeWeb, build: Build, config: Config) -> None:
    result = _call(build(config), "search_parts", {"keywords": "x", "offset": 10})
    assert result.is_error
    assert "no argument offset" in result.content[0].text
    assert web.requests == []


def test_bad_arguments_are_tool_errors(web: FakeWeb, build: Build, config: Config) -> None:
    assert _call(build(config), "search_parts", {"keywords": "x", "limit": 51}).is_error
    assert _call(build(config), "get_part", {"part_number": "  "}).is_error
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
