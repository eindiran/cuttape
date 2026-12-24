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
from mcp.types import TextContent

from cuttape.config import Config
from cuttape.errors import ConfigError
from cuttape.mcp_server import build
from cuttape.suppliers import Connect, digikey
from cuttape.transport import Effect, Response
from fakes import (
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    FakeWeb,
    answer,
    dk_details,
    dk_keyword,
    dk_link,
    dk_product,
)
from test_mouser import found, product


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


def test_only_some_tools_change_anything(config: Config, connect: Connect) -> None:
    allowed: list[Any] = []

    def spy(config: Config, name: str, allow: Any = ()) -> Any:
        allowed.append(tuple(allow))
        return connect(config, name, allow)

    tools = _tools(config, spy)
    assert set(tools) == {
        "search_parts",
        "get_part",
        "find_related",
        "list_files",
        "download_file",
        "plan_order",
        "create_cart",
        "show_cart",
        "order_choices",
        "preview_order",
        "place_order",
        "order_status",
        "list_orders",
        "read_barcode",
    }
    assert set(allowed) == {(Effect.READ,)}
    assert all(t.input_schema["additionalProperties"] is False for t in tools.values())
    changing = {n for n, t in tools.items() if not t.annotations.read_only_hint}
    assert changing == {"download_file", "create_cart", "place_order"}
    assert [n for n, t in tools.items() if t.annotations.destructive_hint] == ["place_order"]


def test_mcmaster_is_offered_once_it_is_set_up(config: Config, connect: Connect) -> None:
    # Its certificate is missing.
    assert "mcmaster" not in json.dumps(_tools(config, connect)["get_part"].input_schema)
    for name in ("mcmaster_certificate.pem", "mcmaster_certificate_password"):
        path = config.config_dir / name
        path.write_text("x", encoding="utf-8")
        path.chmod(0o600)
    assert "mcmaster" in json.dumps(_tools(config, connect)["get_part"].input_schema)


def test_agents_learn_the_ranking_and_what_is_off(config: Config, connect: Connect) -> None:
    unranked = build(config, connect).instructions or ""
    assert "The user has not said which to prefer." in unranked
    assert "with the better offer" in unranked
    chosen = dataclasses.replace(
        config, suppliers=("lcsc", "digikey"), ranked=True, disabled=("mouser",)
    )
    instructions = build(chosen, connect).instructions or ""
    assert "prefers lcsc, then digikey. Also here: automationdirect." in instructions
    assert "the supplier the user prefers" in instructions
    assert "Not here: mouser. Turned off by the user." in instructions
    schema = json.dumps(_tools(chosen, connect)["get_part"].input_schema)
    assert "mouser" not in schema
    assert "Default: lcsc, digikey." in schema
    only = json.dumps(
        _tools(dataclasses.replace(config, only=True), connect)["get_part"].input_schema
    )
    assert "digikey" in only
    assert "lcsc" not in only
    with pytest.raises(ConfigError):
        build(dataclasses.replace(config, only=True, disabled=("digikey",)), connect)


def test_no_text_is_so_long_that_clients_cut_it(config: Config, connect: Connect) -> None:
    (config.config_dir / "lcsc_api_key").unlink()
    every_line = dataclasses.replace(
        config,
        suppliers=("automationdirect", "digikey"),
        ranked=True,
        disabled=("mouser",),
    )
    instructions = build(every_line, connect).instructions or ""
    assert "Keys are missing" in instructions
    assert len(instructions) < 2048
    assert all(len(t.description) < 2048 for t in _tools(config, connect).values())


def test_agents_learn_why_a_supplier_is_not_there(config: Config, connect: Connect) -> None:
    (config.config_dir / "lcsc_api_key").unlink()
    without = dataclasses.replace(config, disabled=("mouser",))
    instructions = build(without, connect).instructions or ""
    assert "Not here: lcsc, mcmaster. Keys are missing" in instructions
    for tool, arguments, reason in (
        ("get_part", {"part_number": "x", "suppliers": ["digikey", "lcsc"]}, "Keys are missing"),
        ("list_files", {"part_number": "x", "supplier": "mouser"}, "Turned off by the user"),
    ):
        result = _call(without, connect, tool, arguments)
        assert result.is_error
        assert reason in result.content[0].text


def test_a_supplier_without_search_is_only_offered_for_part_numbers(
    config: Config, connect: Connect
) -> None:
    assert "for get_part only: automationdirect." in (build(config, connect).instructions or "")
    tools = _tools(config, connect)
    offers = {n for n, t in tools.items() if "automationdirect" in json.dumps(t.input_schema)}
    assert offers == {"get_part"}
    only = dataclasses.replace(config, suppliers=("automationdirect",), only=True)
    assert set(_tools(only, connect)) == {"get_part"}


def test_get_part(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    result = _call(config, connect, "get_part", {"part_number": "REG1117-33"})
    assert not result.is_error
    document = json.loads(result.content[0].text)
    (entry,) = document["results"]
    assert (document["status"], entry["supplier"], entry["currency"]) == ("found", "digikey", "USD")
    assert entry["parts"][0]["offers"][1]["price_breaks"] == [[1, 0.55], [10, 0.482]]
    other = {"part_number": "REG1117-33", "manufacturer": "Other Co"}
    document = _call(config, connect, "get_part", other).structured_content
    assert document["status"] == "no_match"


def test_searches_are_brief_unless_offers_are_asked_for(
    web: FakeWeb, config: Config, connect: Connect
) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), total=1))
    for more, key in (({}, "smallest_order"), ({"offers": True}, "offers")):
        arguments = {"keywords": "reg1117", **more}
        document = _call(config, connect, "search_parts", arguments).structured_content
        assert key in document["results"][0]["parts"][0]


def test_partial_failure(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on(DK_KEYWORD_PATH, answer({}, 500))
    web.on("/api/v1/search/keyword", found(product()))
    arguments = {"keywords": "regulator", "suppliers": ["digikey", "mouser"]}
    document = _call(config, connect, "search_parts", arguments).structured_content
    assert document["status"] == "partial"
    assert document["results"][0]["error"]["code"] == "unavailable"
    assert document["results"][1]["parts"]


def test_plan_order(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on("/api/v1/search/partnumber", found(product()))
    parts = [{"part_number": "REG1117-33", "quantity": 10}]
    arguments = {"parts": parts, "suppliers": ["digikey", "mouser"]}
    document = _call(config, connect, "plan_order", arguments).structured_content
    assert document["status"] == "found"
    assert [[o["supplier"] for o in p["orders"]] for p in document["plans"]] == [
        ["digikey"],
        ["mouser"],
    ]
    for bad in (
        {"parts": []},
        {"parts": [{**parts[0], "quantity": 0}]},
        {"parts": [{**parts[0], "maker": "x"}]},
        {"parts": parts, "suppliers": ["automationdirect"]},
        {"parts": parts, "suppliers": [["digikey"]]},
    ):
        assert _call(config, connect, "plan_order", bad).is_error
    unplanned = {"parts": parts, "suppliers": ["automationdirect"]}
    refused = _call(config, connect, "plan_order", unplanned)
    assert "prices can be for packs" in refused.content[0].text


def test_plan_order_reports_progress_over_mcp(
    web: FakeWeb, config: Config, connect: Connect
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on("/api/v1/search/partnumber", found(product()))
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, total, message))

    async def main() -> None:
        async with Client(build(config, connect)) as client:
            result = await client.call_tool(
                "plan_order",
                {
                    "parts": [{"part_number": "REG1117-33", "quantity": 10}],
                    "suppliers": ["digikey", "mouser"],
                },
                progress_callback=on_progress,
            )
            assert not result.is_error

    asyncio.run(main())
    assert [p for p, _, _ in seen] == [1.0, 2.0]
    assert all(total == 2.0 for _, total, _ in seen)
    assert {msg for _, _, msg in seen} == {"digikey: REG1117-33", "mouser: REG1117-33"}


def test_no_planner_without_a_supplier_for_it(config: Config, connect: Connect) -> None:
    only = dataclasses.replace(config, suppliers=("automationdirect",), only=True)
    assert "plan_order" not in _tools(only, connect)


def test_find_related(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on("/substitutions", answer({"ProductSubstitutes": [dk_link("LM358", "1-ND")]}))
    asked = {"part_number": "REG1117-33", "kind": "substitutes"}
    document = _call(config, connect, "find_related", asked).structured_content
    assert (document["status"], document["error"]) == ("found", None)
    assert document["parts"][0]["manufacturer_part_number"] == "LM358"
    web.on("/substitutions", answer({}, 400))
    document = _call(config, connect, "find_related", asked).structured_content
    assert (document["status"], document["error"]["code"]) == ("failed", "rejected")
    assert "find_related" not in _tools(dataclasses.replace(config, disabled=("digikey",)), connect)


def test_download_file(
    web: FakeWeb,
    config: Config,
    connect: Connect,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    monkeypatch.setattr(digikey, "fetch_public", lambda _: Response(200, {}, b"%PDF-1.7"))
    asked = {"part_number": "REG1117-33", "supplier": "digikey"}
    listed = _call(config, connect, "list_files", asked).structured_content
    assert [f["kind"] for f in listed["files"]] == ["datasheet"]
    wanted = {**asked, "kind": "datasheet", "directory": str(tmp_path)}
    document = _call(config, connect, "download_file", wanted).structured_content
    assert Path(document["path"]).read_bytes() == b"%PDF-1.7"
    again = _call(config, connect, "download_file", wanted).structured_content
    assert again["error"]["code"] == "local_state"
    assert _call(config, connect, "download_file", {**wanted, "directory": "here"}).is_error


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


def test_config_changes_apply_without_restarting_the_server(
    web: FakeWeb, config: Config, connect: Connect
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on("/api/v1/search/partnumber", found(product()))
    config_file = config.config_dir / "config.toml"
    config_file.write_text('suppliers = ["digikey"]\n', encoding="utf-8")

    async def main() -> None:
        async with Client(build(config, connect)) as client:
            ok = await client.call_tool(
                "get_part", {"part_number": "REG1117-33", "suppliers": ["mouser"]}
            )
            assert not ok.is_error
            config_file.write_text('disabled = ["mouser", "lcsc"]\n', encoding="utf-8")
            refused = await client.call_tool(
                "get_part", {"part_number": "REG1117-33", "suppliers": ["mouser"]}
            )
            assert refused.is_error
            assert isinstance(refused.content[0], TextContent)
            assert "Turned off by the user" in refused.content[0].text
            planned = await client.call_tool(
                "plan_order", {"parts": [{"part_number": "REG1117-33", "quantity": 10}]}
            )
            assert planned.structured_content is not None
            assert [s["supplier"] for s in planned.structured_content["suppliers"]] == ["digikey"]
            config_file.write_text('disabled = ["digikey"]\n', encoding="utf-8")
            related = await client.call_tool(
                "find_related", {"part_number": "REG1117-33", "kind": "substitutes"}
            )
            assert related.is_error
            assert isinstance(related.content[0], TextContent)
            assert "Turned off by the user" in related.content[0].text
            fallback = await client.call_tool("get_part", {"part_number": "REG1117-33"})
            assert fallback.structured_content is not None
            assert fallback.structured_content["results"][0]["supplier"] == "mouser"
            config_file.write_text('[digikey]\ncurrency = "EUR"\n', encoding="utf-8")
            await client.call_tool("get_part", {"part_number": "REG1117-33"})
            assert web.sent_to(DK_DETAILS_PATH)[-1].headers["X-DIGIKEY-Locale-Currency"] == "EUR"

    asyncio.run(main())
