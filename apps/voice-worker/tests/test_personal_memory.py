"""Personal memory against a synthetic Mem0: always callable, truthful, one person's."""

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from livekit.agents import llm, mcp
from livekit.agents.llm import ToolError
from mcp.types import CallToolResult, TextContent, Tool

import mcp_clients

MCP_YAML = Path(__file__).resolve().parents[1] / "mcp.yaml"
ALLOWED = {
    "add_memory",
    "search_memories",
    "get_memories",
    "update_memory",
    "delete_memory",
}
FACT = "harbor teal means RGB 0, 128, 128"

_SCOPE = {
    key: {"type": "string"} for key in ("user_id", "agent_id", "app_id", "run_id")
}
_FILTERS = {"filters": {"type": "object"}}


def _tool(name: str, required: list[str], **props: Any) -> Tool:
    schema = {"type": "object", "properties": props, "required": required}
    return Tool(name=name, description=name, inputSchema=schema)


TOOLS = [
    _tool("add_memory", ["text"], text={"type": "string"}, **_SCOPE),
    _tool("search_memories", ["query"], query={"type": "string"}, **_FILTERS),
    _tool("get_memories", [], page={"type": "integer"}, **_FILTERS),
    _tool(
        "update_memory",
        ["memory_id", "text"],
        memory_id={"type": "string"},
        text={"type": "string"},
    ),
    _tool("delete_memory", ["memory_id"], memory_id={"type": "string"}),
    # outside allowed_tools, so it must never reach the LLM
    _tool("delete_all_memories", [], **_SCOPE),
]


class FakeMem0:
    """The provider behind the MCP endpoint: memories, each under one user_id."""

    def __init__(self) -> None:
        self.tools = list(TOOLS)
        self.memories: dict[str, dict[str, str]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connect_failures = 0
        self.list_failures = 0
        # connections, from the next one opened, that connect but never list their tools
        self.broken_connections = 0
        self.fail: dict[str, Any] = {}  # tool name -> exception, or text of an isError
        self.answer: dict[
            str, str
        ] = {}  # tool name -> text of a result that is no error
        self.connect_attempts = 0
        self.down = False  # stopped: nothing connects, lists or answers
        self.drops = True  # whether a call to a stopped server ends the client too
        self.page_size: int | None = None
        self.ignores_filters = False  # lists everyone's memories, without user_id
        # tool name -> a future the next call to it waits on, on its own connection
        self.hold: dict[str, asyncio.Future[None]] = {}

    def _users(self, filters: Any) -> set[str]:
        """The user ids a filter tree names; empty when it names none."""
        if isinstance(filters, dict):
            found = {filters["user_id"]} if "user_id" in filters else set()
            for key in ("AND", "OR"):
                for clause in filters.get(key) or []:
                    found |= self._users(clause)
            return found
        return set()

    def _rows(self, args: dict[str, Any]) -> list[dict[str, str]]:
        # an AND whose first clause is the person; an unfiltered read returns everyone's
        if self.ignores_filters:
            return [{"id": m, "memory": r["memory"]} for m, r in self.memories.items()]
        top = (args.get("filters") or {}).get("AND") or []
        owner = top[0].get("user_id") if top else None
        return [
            {"id": mid, **row}
            for mid, row in self.memories.items()
            if owner is None or row["user_id"] == owner
        ]

    def _page(self, args: dict[str, Any]) -> dict[str, Any]:
        rows = self._rows(args)
        if not self.page_size:
            return {"results": rows, "next": None}
        start = (args.get("page", 1) - 1) * self.page_size
        more = start + self.page_size < len(rows)
        return {
            "results": rows[start : start + self.page_size],
            "next": "https://mem0.invalid/next" if more else None,
        }

    def call(self, name: str, args: dict[str, Any]) -> CallToolResult:
        self.calls.append((name, args))
        failure = self.fail.get(name)
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return CallToolResult(
                content=[TextContent(type="text", text=failure)], isError=True
            )
        if name in self.answer:
            return CallToolResult(
                content=[TextContent(type="text", text=self.answer[name])]
            )
        if name == "add_memory":
            mid = f"m{len(self.memories) + 1}"
            self.memories[mid] = {"memory": args["text"], "user_id": args["user_id"]}
            out: Any = {"results": [{"id": mid, "event": "ADD"}]}
        elif name == "search_memories":
            words = args["query"].lower().split()
            out = {
                "results": [
                    r for r in self._rows(args) if any(w in r["memory"] for w in words)
                ]
            }
        elif name == "get_memories":
            out = self._page(args)
        elif name == "update_memory":
            self.memories[args["memory_id"]]["memory"] = args["text"]
            out = {"message": "updated"}
        elif name == "delete_memory":
            del self.memories[args["memory_id"]]
            out = {"message": "deleted"}
        else:
            out = {"message": f"ran {name}"}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(out))])


class FakeClient:
    """Stands in for mcp.ClientSession, as the SDK uses it with and without patches/."""

    def __init__(self, server: "FakeServer", *, broken: bool = False) -> None:
        self._server = server
        self._broken = broken  # this connection's listing always fails
        self._request_id = 0  # the patched SDK reads it to cancel a call

    async def send_notification(self, notification: Any) -> None:
        pass

    async def list_tools(self) -> Any:
        provider = self._server.provider
        if provider.down:
            raise ConnectionError("memory server unreachable")
        if self._broken:
            raise TimeoutError("listing tools timed out")
        if provider.list_failures:
            provider.list_failures -= 1
            raise TimeoutError("listing tools timed out")
        return type("Listed", (), {"tools": provider.tools})()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], progress_callback: Any = None
    ) -> CallToolResult:
        provider = self._server.provider
        if (held := provider.hold.pop(name, None)) is not None:
            await held  # in flight until the test answers it, or fails it
        if provider.down:
            if provider.drops:
                await self._server.aclose()  # as when the SDK's client task ends
            raise ConnectionError("connection lost")
        return provider.call(name, arguments)


class FakeServer(mcp.MCPServerHTTP):
    """mcp.MCPServerHTTP without the network; the SDK still builds and filters tools."""

    provider: FakeMem0

    async def initialize(self) -> None:
        self.provider.connect_attempts += 1
        await asyncio.sleep(0)  # a connect takes a moment, so callers can overlap
        if self.provider.down:
            raise ConnectionError("memory server unreachable")
        if self.provider.connect_failures:
            self.provider.connect_failures -= 1
            raise ConnectionError("memory server unreachable")
        broken = self.provider.broken_connections > 0
        self.provider.broken_connections -= broken
        self._client = FakeClient(self, broken=broken)  # type: ignore[assignment]

    async def aclose(self) -> None:
        # as the SDK's client task ends: the connection and its listed tools go
        self._client = None
        self._raw_tools = None


@pytest.fixture
def mem0(monkeypatch):
    provider = FakeMem0()
    monkeypatch.setattr(
        mcp_clients.mcp,
        "MCPServerHTTP",
        type("S", (FakeServer,), {"provider": provider}),
    )
    monkeypatch.setattr(
        mcp_clients,
        "settings",
        dataclasses.replace(mcp_clients.settings, mcp_config=str(MCP_YAML)),
    )
    monkeypatch.setenv("MEM0_API_KEY", "test-mem0-key")
    return provider


def _memory(user_id: str | None = "ada"):
    return next((t for t in mcp_clients.toolsets(user_id) if t.id == "memory"), None)


async def _start(toolset):
    """Session start, where the SDK logs a toolset's setup failure and carries on."""
    try:
        await toolset.setup()
    except Exception:
        pass
    return toolset


def _tools(toolset) -> dict[str, Any]:
    """The function tools the LLM is given, as the session builds them."""
    return llm.ToolContext([toolset]).function_tools


async def _call(toolset, name: str, **args: Any) -> Any:
    return await _tools(toolset)[name](args)


def _sent(provider: FakeMem0, name: str) -> list[dict[str, Any]]:
    return [args for called, args in provider.calls if called == name]


def _clock(toolset) -> list[float]:
    """Puts the toolset on a clock the test moves; returns its one-item time."""
    now = [1000.0]
    toolset._clock = lambda: now[0]
    return now


def _unavailable(err) -> bool:
    return "memory is unavailable" in err.value.message.lower()


# -- memory tools stay callable for the whole session --


@pytest.mark.asyncio
async def test_recovers_after_failed_start(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.connect_failures = 1
    toolset = await _start(_memory())
    assert set(_tools(toolset)) == ALLOWED

    result = await _call(toolset, "search_memories", query="teal")

    assert json.loads(result)["results"][0]["memory"] == FACT
    assert _sent(mem0, "search_memories")[0]["filters"] == {"AND": [{"user_id": "ada"}]}
    # the real tools replace the placeholders, schemas included
    assert set(_tools(toolset)) == ALLOWED
    props = _tools(toolset)["search_memories"].info.raw_schema["parameters"]
    assert "query" in props["properties"]


@pytest.mark.asyncio
async def test_recovers_after_tool_listing_fails(mem0):
    mem0.list_failures = 1
    toolset = await _start(_memory())
    assert set(_tools(toolset)) == ALLOWED

    await _call(toolset, "add_memory", text=FACT)

    assert _sent(mem0, "add_memory") == [{"text": FACT, "user_id": "ada"}]


@pytest.mark.asyncio
async def test_unreachable_server_reports_memory_unavailable(mem0):
    mem0.connect_failures = 99
    toolset = await _start(_memory())
    # a tool per allowed name, so the session never answers "Unknown function"
    assert set(_tools(toolset)) == ALLOWED

    for name in sorted(ALLOWED):
        with pytest.raises(ToolError) as err:
            await _call(toolset, name, query="teal", text=FACT, memory_id="m1")
        assert "memory is unavailable" in err.value.message.lower()
        assert "unknown function" not in err.value.message.lower()
    assert mem0.calls == []
    assert set(_tools(toolset)) == ALLOWED


@pytest.mark.asyncio
async def test_unreachable_server_save_is_reported_not_saved(mem0):
    mem0.connect_failures = 99
    toolset = await _start(_memory())

    with pytest.raises(ToolError) as err:
        await _call(toolset, "add_memory", text=FACT)

    assert err.value.message.startswith("The memory was NOT saved")


def test_not_configured_offers_no_memory(mem0, monkeypatch):
    monkeypatch.delenv("MEM0_API_KEY")
    assert _memory() is None
    assert _memory(None) is None
    # the other servers are built as before
    assert "web-search" in [t.id for t in mcp_clients.toolsets("ada")]


@pytest.mark.asyncio
async def test_session_for_no_one_keeps_the_plain_server(mem0):
    toolset = _memory(None)
    assert type(toolset) is mcp.MCPToolset
    await toolset.setup()
    assert set(_tools(toolset)) == ALLOWED


# -- failed saves are reported as not saved --


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["quota exceeded", TimeoutError("timed out"), RuntimeError("connection reset")],
    ids=["error result", "timeout", "exception"],
)
async def test_failed_save_is_not_saved(mem0, failure):
    toolset = await _start(_memory())
    mem0.fail["add_memory"] = failure

    with pytest.raises(ToolError) as err:
        await _call(toolset, "add_memory", text=FACT)

    assert err.value.message.startswith("The memory was NOT saved")
    assert str(failure) in err.value.message
    assert mem0.memories == {}


@pytest.mark.asyncio
async def test_save_carries_the_person_and_returns_the_result(mem0):
    toolset = await _start(_memory())

    result = await _call(toolset, "add_memory", text=FACT)

    assert _sent(mem0, "add_memory") == [{"text": FACT, "user_id": "ada"}]
    assert result == json.dumps({"results": [{"id": "m1", "event": "ADD"}]})


# -- every operation is scoped to the speaking person --


@pytest.mark.asyncio
async def test_recall_in_a_later_session_and_not_by_someone_else(mem0):
    await _call(await _start(_memory("ada")), "add_memory", text=FACT)

    later = await _call(await _start(_memory("ada")), "search_memories", query="teal")
    other = await _call(await _start(_memory("bob")), "search_memories", query="teal")

    assert [r["memory"] for r in json.loads(later)["results"]] == [FACT]
    assert json.loads(other)["results"] == []
    ada, bob = _sent(mem0, "search_memories")
    assert ada["filters"] == {"AND": [{"user_id": "ada"}]}
    assert bob["filters"] == {"AND": [{"user_id": "bob"}]}


@pytest.mark.asyncio
async def test_models_own_filters_stay_inside_the_persons_scope(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory("bob"))
    given = {"OR": [{"user_id": "ada"}, {"user_id": "bob"}]}

    result = await _call(toolset, "search_memories", query="teal", filters=given)

    assert _sent(mem0, "search_memories")[0]["filters"] == {
        "AND": [{"user_id": "bob"}, given]
    }
    assert json.loads(result)["results"] == []


@pytest.mark.asyncio
async def test_read_without_a_filter_parameter_is_refused(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.tools = [
        _tool("search_memories", ["query"], query={"type": "string"})
        if t.name == "search_memories"
        else t
        for t in TOOLS
    ]
    toolset = await _start(_memory("bob"))

    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")

    assert "search_memories" in err.value.message
    assert _sent(mem0, "search_memories") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("update_memory", {"memory_id": "m1", "text": "mine now"}),
        ("delete_memory", {"memory_id": "m1"}),
    ],
)
async def test_write_to_someone_elses_memory_is_refused(mem0, name, args):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory("bob"))

    with pytest.raises(ToolError):
        await _call(toolset, name, **args)

    assert _sent(mem0, name) == []
    assert mem0.memories["m1"] == {"memory": FACT, "user_id": "ada"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["update_memory", "delete_memory"])
async def test_write_is_refused_when_ownership_cannot_be_confirmed(mem0, name):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory("ada"))
    mem0.fail["get_memories"] = "listing failed"

    with pytest.raises(ToolError):
        await _call(toolset, name, memory_id="m1", text="changed")

    assert _sent(mem0, name) == []


@pytest.mark.asyncio
async def test_write_is_refused_without_a_way_to_list_the_persons_memories(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.tools = [t for t in TOOLS if t.name != "get_memories"]
    toolset = await _start(_memory("ada"))

    with pytest.raises(ToolError):
        await _call(toolset, "delete_memory", memory_id="m1")

    assert _sent(mem0, "delete_memory") == []


@pytest.mark.asyncio
async def test_own_memory_can_be_updated_and_deleted(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory("ada"))

    updated = await _call(
        toolset, "update_memory", memory_id="m1", text="teal is 0, 128, 128"
    )
    assert json.loads(updated) == {"message": "updated"}
    assert _sent(mem0, "update_memory") == [
        {"memory_id": "m1", "text": "teal is 0, 128, 128"}
    ]
    # ownership was read through the provider's own person-filtered listing
    assert _sent(mem0, "get_memories")[0]["filters"] == {"AND": [{"user_id": "ada"}]}

    deleted = await _call(toolset, "delete_memory", memory_id="m1")
    assert json.loads(deleted) == {"message": "deleted"}
    assert mem0.memories == {}


@pytest.mark.asyncio
async def test_model_supplied_scope_is_discarded(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory("bob"))
    theirs = {"user_id": "ada", "agent_id": "a", "app_id": "b", "run_id": "c"}

    await _call(toolset, "add_memory", text="likes tea", **theirs)
    await _call(toolset, "search_memories", query="teal", **theirs)
    with pytest.raises(ToolError):
        await _call(toolset, "delete_memory", memory_id="m1", **theirs)

    assert _sent(mem0, "add_memory") == [{"text": "likes tea", "user_id": "bob"}]
    assert _sent(mem0, "search_memories") == [
        {"query": "teal", "filters": {"AND": [{"user_id": "bob"}]}}
    ]
    assert _sent(mem0, "delete_memory") == []
    # nor does the LLM see the scope arguments
    for tool in _tools(toolset).values():
        assert not set(theirs) & set(tool.info.raw_schema["parameters"]["properties"])


# -- outages after a good start --


@pytest.mark.asyncio
@pytest.mark.parametrize("drops", [True, False], ids=["client ended", "client kept"])
async def test_outage_after_start_is_unavailable_then_recovers(mem0, drops):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.drops = drops
    toolset = await _start(_memory())
    mem0.down = True

    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)
    # still a tool per name, with the real schemas
    assert set(_tools(toolset)) == ALLOWED

    mem0.down = False
    result = await _call(toolset, "search_memories", query="teal")
    assert json.loads(result)["results"][0]["memory"] == FACT


@pytest.mark.asyncio
async def test_save_during_outage_is_not_saved_then_recovers(mem0):
    toolset = await _start(_memory())
    mem0.down = True

    with pytest.raises(ToolError) as err:
        await _call(toolset, "add_memory", text=FACT)
    assert err.value.message.startswith("The memory was NOT saved")
    assert _unavailable(err)

    mem0.down = False
    await _call(toolset, "add_memory", text=FACT)
    assert mem0.memories == {"m1": {"memory": FACT, "user_id": "ada"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["update_memory", "delete_memory"])
async def test_write_during_outage_is_unavailable_not_a_refusal(mem0, name):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory())
    mem0.down = True

    with pytest.raises(ToolError) as err:
        await _call(toolset, name, memory_id="m1", text="changed")
    assert _unavailable(err)
    assert "confirmed" not in err.value.message

    mem0.down = False
    await _call(toolset, name, memory_id="m1", text="changed")
    assert len(_sent(mem0, name)) == 1


# -- a save whose result is an error in its body --


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"error": "quota exceeded", "status": 429},
        {"status": 500, "detail": "quota exceeded"},
        {"success": False, "error": "quota exceeded"},
    ],
    ids=["error", "status", "success false"],
)
async def test_save_answered_with_an_error_body_is_not_saved(mem0, body):
    toolset = await _start(_memory())
    mem0.answer["add_memory"] = json.dumps(body)

    with pytest.raises(ToolError) as err:
        await _call(toolset, "add_memory", text=FACT)

    assert err.value.message.startswith("The memory was NOT saved")
    assert "quota exceeded" in err.value.message


# -- placeholders --

_PLACEHOLDER_ARGS = {
    "add_memory": {"text"},
    "search_memories": {"query", "filters", "limit"},
    "get_memories": {"filters", "page", "page_size"},
    "update_memory": {"memory_id", "text"},
    "delete_memory": {"memory_id"},
}


@pytest.mark.asyncio
async def test_placeholders_name_each_tools_arguments(mem0):
    mem0.connect_failures = 1
    toolset = await _start(_memory())

    for name, expected in _PLACEHOLDER_ARGS.items():
        params = _tools(toolset)[name].info.raw_schema["parameters"]
        assert set(params["properties"]) == expected
        assert set(params.get("required", [])) <= expected


@pytest.mark.asyncio
async def test_placeholder_for_an_unknown_tool_has_a_schema(mem0):
    entry = {
        "id": "memory",
        "url": "http://mem0.invalid/mcp",
        "allowed_tools": ["list_events"],
        "per_person": "mem0",
    }
    mem0.connect_failures = 1
    toolset = await _start(mcp_clients._toolset(entry, "ada"))

    props = _tools(toolset)["list_events"].info.raw_schema["parameters"]["properties"]
    assert props
    assert not set(props) & {"user_id", "agent_id", "app_id", "run_id"}


@pytest.mark.asyncio
async def test_failed_reconnect_is_not_retried_during_the_cooldown(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.down = True
    toolset = await _start(_memory())
    now = _clock(toolset)
    assert mem0.connect_attempts == 1  # session start

    for _ in range(3):
        with pytest.raises(ToolError) as err:
            await _call(toolset, "search_memories", query="teal")
        assert _unavailable(err)
    assert mem0.connect_attempts == 2  # one retry, then fail fast

    mem0.down = False
    now[0] += 29
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    assert mem0.connect_attempts == 2

    now[0] += 2
    result = await _call(toolset, "search_memories", query="teal")
    assert json.loads(result)["results"][0]["memory"] == FACT
    assert mem0.connect_attempts == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("down", [True, False], ids=["still down", "back up"])
async def test_concurrent_callers_share_one_reconnect(mem0, down):
    mem0.down = True
    toolset = await _start(_memory())
    _clock(toolset)
    mem0.down = down

    results = await asyncio.gather(
        *(_call(toolset, "search_memories", query="teal") for _ in range(4)),
        return_exceptions=True,
    )

    assert mem0.connect_attempts == 2  # session start, then one for all four
    assert all(isinstance(r, ToolError) == down for r in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 0], ids=["placeholder", "pinned tool"])
async def test_tool_held_across_aclose_does_not_reconnect(mem0, failures):
    mem0.connect_failures = failures
    toolset = await _start(_memory())
    held = _tools(toolset)["search_memories"]
    attempts = mem0.connect_attempts

    await toolset.aclose()
    with pytest.raises(ToolError) as err:
        await held({"query": "teal"})

    assert _unavailable(err)
    assert mem0.connect_attempts == attempts
    assert not toolset._mcp_server.initialized
    assert mem0.calls == []


# -- a connection that opens but cannot list its tools --


@pytest.mark.asyncio
async def test_connection_that_cannot_list_tools_at_start_is_replaced(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.broken_connections = 1
    toolset = await _start(_memory())
    _clock(toolset)
    assert toolset._mcp_server.initialized  # open, yet its tools were never listed

    result = await _call(toolset, "search_memories", query="teal")

    assert json.loads(result)["results"][0]["memory"] == FACT
    assert mem0.connect_attempts == 2  # session start, then a fresh connection


@pytest.mark.asyncio
async def test_connection_that_cannot_list_tools_on_reconnect_is_replaced(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory())
    now = _clock(toolset)
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    del mem0.fail["search_memories"]
    mem0.broken_connections = 1

    # the reconnect opens a connection whose listing keeps failing
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)
    assert mem0.connect_attempts == 2

    now[0] += 31
    result = await _call(toolset, "search_memories", query="teal")
    assert json.loads(result)["results"][0]["memory"] == FACT
    assert mem0.connect_attempts == 3


# -- calls that keep failing on a connection that sets up --


@pytest.mark.asyncio
async def test_calls_that_keep_failing_start_the_cooldown(mem0):
    toolset = await _start(_memory())
    now = _clock(toolset)
    mem0.fail["search_memories"] = TimeoutError("timed out")

    for _ in range(5):
        with pytest.raises(ToolError) as err:
            await _call(toolset, "search_memories", query="teal")
        assert _unavailable(err)
    # the first failure reconnects once; the second failure starts the cooldown
    assert mem0.connect_attempts == 2
    assert len(_sent(mem0, "search_memories")) == 2

    now[0] += 29
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (2, 2)

    now[0] += 2  # past it, one more try, which fails and waits again
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (3, 3)


@pytest.mark.asyncio
async def test_one_failed_call_recovers_on_the_next(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory())
    _clock(toolset)  # never moves
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)

    del mem0.fail["search_memories"]
    result = await _call(toolset, "search_memories", query="teal")

    assert json.loads(result)["results"][0]["memory"] == FACT
    assert mem0.connect_attempts == 2


@pytest.mark.asyncio
async def test_an_answered_call_resets_the_count_of_failures(mem0):
    toolset = await _start(_memory())
    _clock(toolset)  # never moves
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    del mem0.fail["search_memories"]
    await _call(toolset, "search_memories", query="teal")  # reconnects and works
    mem0.fail["search_memories"] = TimeoutError("timed out")

    # one failure after the success does not start the cooldown: the next is tried
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (3, 4)

    # that second failure in a row did, so this call is not tried
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (3, 4)


@pytest.mark.asyncio
async def test_save_during_the_cooldown_is_not_saved(mem0):
    toolset = await _start(_memory())
    _clock(toolset)  # never moves
    mem0.fail["add_memory"] = TimeoutError("timed out")
    for _ in range(2):
        with pytest.raises(ToolError):
            await _call(toolset, "add_memory", text=FACT)
    del mem0.fail["add_memory"]

    with pytest.raises(ToolError) as err:
        await _call(toolset, "add_memory", text=FACT)

    assert err.value.message.startswith("The memory was NOT saved")
    assert _unavailable(err)
    assert len(_sent(mem0, "add_memory")) == 2
    assert mem0.connect_attempts == 2
    assert mem0.memories == {}


@pytest.mark.asyncio
async def test_an_error_answer_resets_the_count_of_failures(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory())
    _clock(toolset)  # never moves
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)

    # the reconnect is answered, with an error result
    mem0.fail["search_memories"] = "bad query"
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert not _unavailable(err)
    assert mem0.connect_attempts == 2

    # so this failure is the first in a row again, and starts no cooldown
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError) as err:
        await _call(toolset, "search_memories", query="teal")
    assert _unavailable(err)

    del mem0.fail["search_memories"]
    result = await _call(toolset, "search_memories", query="teal")
    assert json.loads(result)["results"][0]["memory"] == FACT
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (3, 4)


async def _in_flight(provider: FakeMem0, name: str, call: Any) -> Any:
    """``call`` as a task, once its request to ``name`` is held on its connection."""
    held = asyncio.get_running_loop().create_future()
    provider.hold[name] = held
    task = asyncio.ensure_future(call)
    for _ in range(100):
        if name not in provider.hold:
            return task, held
        await asyncio.sleep(0)
    raise AssertionError(f"{name} never reached the provider")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answered", [True, False], ids=["after the new call", "before the new call"]
)
async def test_late_failure_on_a_replaced_connection_changes_nothing(mem0, answered):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    toolset = await _start(_memory())
    now = _clock(toolset)  # never moves
    old, old_held = await _in_flight(
        mem0, "search_memories", _call(toolset, "search_memories", query="teal")
    )

    # another call fails in transit, so the next one sets up a new connection
    mem0.fail["search_memories"] = TimeoutError("timed out")
    with pytest.raises(ToolError):
        await _call(toolset, "search_memories", query="teal")
    del mem0.fail["search_memories"]
    new = _call(toolset, "search_memories", query="teal")
    if answered:
        assert json.loads(await new)["results"][0]["memory"] == FACT
    else:
        new, new_held = await _in_flight(mem0, "search_memories", new)
    assert mem0.connect_attempts == 2

    # the call on the old connection times out late, after the reconnect
    old_held.set_exception(TimeoutError("timed out"))
    with pytest.raises(ToolError) as err:
        await old
    assert _unavailable(err)
    if not answered:
        new_held.set_result(None)
        assert json.loads(await new)["results"][0]["memory"] == FACT

    # the new connection is neither stale nor cooling down: the next call is tried
    result = await _call(toolset, "search_memories", query="teal")
    assert json.loads(result)["results"][0]["memory"] == FACT
    assert (mem0.connect_attempts, len(_sent(mem0, "search_memories"))) == (2, 3)
    assert toolset._retry_at <= now[0]


# -- ownership --


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["ada", "bob"])
async def test_listing_without_user_ids_confirms_no_one(mem0, user_id):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.ignores_filters = True
    toolset = await _start(_memory(user_id))

    with pytest.raises(ToolError) as err:
        await _call(toolset, "delete_memory", memory_id="m1")

    assert "confirmed" in err.value.message
    assert _sent(mem0, "delete_memory") == []


@pytest.mark.asyncio
async def test_ownership_is_found_on_a_later_page(mem0):
    for n in range(1, 6):
        mem0.memories[f"m{n}"] = {"memory": f"fact {n}", "user_id": "ada"}
    mem0.memories["m6"] = {"memory": FACT, "user_id": "bob"}
    mem0.page_size = 2
    toolset = await _start(_memory("ada"))

    await _call(toolset, "delete_memory", memory_id="m5")
    assert [a["page"] for a in _sent(mem0, "get_memories")] == [1, 2, 3]
    assert "m5" not in mem0.memories

    with pytest.raises(ToolError):
        await _call(toolset, "delete_memory", memory_id="m6")
    assert _sent(mem0, "delete_memory") == [{"memory_id": "m5"}]


# -- arguments outside the schema --


@pytest.mark.asyncio
async def test_arguments_outside_the_schema_are_dropped(mem0):
    mem0.memories["m1"] = {"memory": FACT, "user_id": "ada"}
    mem0.memories["m2"] = {"memory": "likes tea", "user_id": "bob"}
    toolset = await _start(_memory("ada"))

    await _call(
        toolset,
        "search_memories",
        query="teal",
        org_id="o",
        project_id="p",
        userId="bob",
    )
    await _call(toolset, "add_memory", text="likes rain", metadata={"x": 1})
    await _call(toolset, "delete_memory", memory_id="m1", memory_ids=["m2"], id="m2")

    assert _sent(mem0, "search_memories") == [
        {"query": "teal", "filters": {"AND": [{"user_id": "ada"}]}}
    ]
    assert _sent(mem0, "add_memory") == [{"text": "likes rain", "user_id": "ada"}]
    assert _sent(mem0, "delete_memory") == [{"memory_id": "m1"}]
    assert "m2" in mem0.memories
