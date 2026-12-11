"""MCP clients for the servers beyond Home Assistant's, as the mcp.yaml file lists them.

Values take ``${VAR}`` or ``${VAR:-default}`` from the environment, so the file carries
no secrets. An entry whose ``requires`` variables are unset is skipped, and a header
whose variable is unset is left out.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from livekit.agents import RunContext, mcp
from livekit.agents.llm import (
    RawFunctionTool,
    ToolError,
    ToolFlag,
    Toolset,
    function_tool,
)

import auth
import ha
from config import UPDATE_PREFIX, settings
from scheduler_client import scheduler

logger = logging.getLogger("ha-mcp-agent.mcp")

_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def _expand(value: str) -> str | None:
    """``value`` with its variables filled in; None if one is unset, with no default."""
    missing = False

    def fill(m: re.Match[str]) -> str:
        nonlocal missing
        found = os.getenv(m[1]) or m[2]
        missing = missing or found is None
        return found or ""

    expanded = _VAR.sub(fill, value)
    return None if missing else expanded


# Mem0 scope arguments; a person's memory toolset sets them, so the LLM never does
_MEMORY_SCOPE = ("user_id", "agent_id", "app_id", "run_id")
# Mem0 tools that change the memory an id names
_MEMORY_WRITES = ("update_memory", "delete_memory")
# pages of a person's memories read to find one id, before giving up
_MEMORY_PAGES = 20
# seconds after a failed reconnect, or a failed call on a connection set up again after
# one, in which memory calls fail at once, untried
_MEMORY_COOLDOWN = 30.0
_FREE_FORM = {"type": "object", "additionalProperties": True}
# what a memory tool takes, as (properties, required), for a tool Mem0 has not listed
# yet; from Mem0's documentation, without the scope arguments
_MEMORY_SCHEMAS: dict[str, tuple[dict[str, Any], list[str]]] = {
    "add_memory": ({"text": {"type": "string"}}, ["text"]),
    "search_memories": (
        {
            "query": {"type": "string"},
            "filters": _FREE_FORM,
            "limit": {"type": "integer"},
        },
        ["query"],
    ),
    "get_memories": (
        {
            "filters": _FREE_FORM,
            "page": {"type": "integer"},
            "page_size": {"type": "integer"},
        },
        [],
    ),
    "update_memory": (
        {"memory_id": {"type": "string"}, "text": {"type": "string"}},
        ["memory_id", "text"],
    ),
    "delete_memory": ({"memory_id": {"type": "string"}}, ["memory_id"]),
}
_UNKNOWN_SCHEMA: tuple[dict[str, Any], list[str]] = (
    {"query": {"type": "string", "description": "What to find or do."}},
    [],
)


class _Unavailable(ToolError):
    """Mem0 could not be reached, as opposed to answering with an error."""

    def __init__(self, name: str, reason: object = "") -> None:
        why = str(reason) or (type(reason).__name__ if reason != "" else "")
        super().__init__(
            ("The memory was NOT saved. " if name == "add_memory" else "")
            + "Memory is unavailable right now"
            + (f" ({why})" if why else "")
            + ", so nothing was saved, changed or looked up. Tell the person so, and "
            "do not answer from memory."
        )


def _save_error(result: Any) -> str | None:
    """The failure a save's result carries in its body, where Mem0 can report one."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    status = data.get("status", data.get("status_code"))
    failed = (
        data.get("error")
        or data.get("success") is False
        or (isinstance(status, int) and status >= 400)
    )
    if not failed:
        return None
    return str(data.get("error") or data.get("detail") or data.get("message") or result)


class _Pinned(mcp.MCPToolset):
    """A server whose tools get arguments about the person speaking from the agent."""

    def __init__(self, *, user_id: str | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._user_id = user_id
        self._pinned: Any = None

    async def setup(self, *, reload: bool = False) -> _Pinned:
        await super().setup(reload=reload)
        # setup() is a no-op once connected; re-pin only a freshly fetched tool list
        if self._tools is not self._pinned:
            self._tools = self._pinned = [self._pin(t) for t in self._tools]
        return self

    def _pin(self, tool: Any) -> Any:
        raise NotImplementedError


class HomeAssistantTools(_Pinned):
    """HA's tools, with a script's `caller` field set to the id of the person speaking.

    A script that reports back later, e.g. once hot water is ready, sends that id in an
    `agent_update` event, which the scheduler forwards into the person's conversation.
    """

    def _pin(self, tool: Any) -> Any:
        if not isinstance(tool, RawFunctionTool):
            return tool
        schema = copy.deepcopy(tool.info.raw_schema)
        params = schema["parameters"]
        props = params.get("properties", {})
        if props.pop("caller", None) is None:
            return tool
        if "required" in params:
            params["required"] = [r for r in params["required"] if r in props]
        user_id = self._user_id

        async def call(raw_arguments: dict[str, Any]) -> Any:
            args = {k: v for k, v in raw_arguments.items() if k != "caller"}
            if user_id:
                args["caller"] = user_id
            return await tool(args)

        return function_tool(call, raw_schema=schema, flags=tool.info.flags)


class PersonalMemory(_Pinned):
    """Mem0's tools pinned to one person, so no one reaches another's memories.

    ``names`` are the tools the LLM is told about. Each stays callable for the whole
    session, whether Mem0 fails to answer at its start or later: the agent carries on
    when a setup fails, with the toolset empty, while the prompt and replayed history
    still name its functions. Every call first makes sure of the connection.
    """

    _clock = staticmethod(time.monotonic)

    def __init__(self, *, names: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._names = list(names or [])
        # Mem0's unpinned get_memories, which tells whose a memory is
        self._listing: Any = None
        self._connecting = asyncio.Lock()
        # a call failed in transit; the SDK may still count the connection as set up
        self._stale = False
        # the connection replaced a stale one, and no call has been answered on it yet
        self._retried = False
        self._retry_at = 0.0
        # counts the connections _connect sets up; a call's outcome counts for its own
        self._generation = 0
        self._closed = False

    async def setup(self, *, reload: bool = False) -> PersonalMemory:
        self._closed = False
        try:
            await super().setup(reload=reload)
            self._stale = False
        except Exception:
            logger.warning("memory server unavailable at setup", exc_info=True)
            if not self._tools:
                self._tools = [self._placeholder(name) for name in self._names]
        return self

    async def aclose(self) -> None:
        # a tool the LLM still holds must not reconnect behind a closed session
        self._closed = True
        await super().aclose()

    async def _connect(self, name: str) -> None:
        """Make sure of the connection for a call to ``name``, or fail as unavailable.

        Callers wait on one attempt, and none is made for a while after one failed, or
        after a call failed again on the connection one set up.
        """
        async with self._connecting:
            if self._closed:
                raise _Unavailable(name)
            if self._initialized and self._mcp_server.initialized and not self._stale:
                return
            if self._clock() < self._retry_at:
                raise _Unavailable(name)
            try:
                if self._initialized or self._mcp_server.initialized:
                    # the SDK reuses an open connection, even one that never listed its
                    # tools, so start it over; bounded: closing a dead connection must
                    # not hold the call up
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self._mcp_server.aclose(), 5)
                    self._initialized = False
                await _Pinned.setup(self)
                self._generation += 1
                self._retried = self._stale
                self._stale = False
            except Exception as e:
                self._retry_at = self._clock() + _MEMORY_COOLDOWN
                raise _Unavailable(name, e) from e
            if self._closed:  # closed while connecting
                await super().aclose()
                raise _Unavailable(name)

    async def _send(self, name: str, tool: Any, args: dict[str, Any]) -> Any:
        """Mem0's answer to a call; ToolError is its own error, _Unavailable is none."""
        await self._connect(name)
        # a late outcome from a connection since replaced says nothing about this one
        generation = self._generation
        try:
            result = await tool(args)
        except ToolError:
            if generation == self._generation:
                self._retried = False  # Mem0 answered
            raise
        except Exception as e:  # a timeout or a lost connection
            if generation == self._generation:
                if self._retried:
                    # setting it up again did not help, so stop paying for that
                    self._retry_at = self._clock() + _MEMORY_COOLDOWN
                self._stale = True
            raise _Unavailable(name, e) from e
        if generation == self._generation:
            self._retried = False
        return result

    def _placeholder(self, name: str) -> Any:
        """A stand-in for a tool Mem0 has not listed yet, which connects when called."""

        async def call(raw_arguments: dict[str, Any]) -> Any:
            await self._connect(name)
            for tool in self._tools:
                if isinstance(tool, RawFunctionTool) and tool.info.name == name:
                    return await tool(raw_arguments)
            # connected, but Mem0 does not list this tool
            raise _Unavailable(name)

        props, required = _MEMORY_SCHEMAS.get(name, _UNKNOWN_SCHEMA)
        schema = {
            "name": name,
            "description": "Personal memory; it reconnects when called.",
            "parameters": {
                "type": "object",
                "properties": copy.deepcopy(props),
                "required": list(required),
            },
        }
        return function_tool(call, raw_schema=schema)

    async def _owns(self, memory_id: Any) -> bool:
        """Whether Mem0 lists this id among the person's memories; False if unsure.

        Raises _Unavailable when Mem0 cannot be asked.
        """
        listing = self._listing
        if listing is None or not memory_id or not isinstance(memory_id, str):
            return False
        props = listing.info.raw_schema["parameters"].get("properties", {})
        for page in range(1, _MEMORY_PAGES + 1):
            args: dict[str, Any] = {"filters": {"AND": [{"user_id": self._user_id}]}}
            if "page" in props:
                args["page"] = page
            if "page_size" in props:
                args["page_size"] = 100
            try:
                data = json.loads(await self._send("get_memories", listing, args))
            except _Unavailable:
                raise
            except (ToolError, TypeError, ValueError):
                logger.warning("could not list memories to check ownership")
                return False
            rows = data.get("results") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                return False
            for row in rows:
                if isinstance(row, dict) and row.get("id") == memory_id:
                    # a row that names no one proves nothing, e.g. an ignored filter
                    return row.get("user_id") == self._user_id
            more = isinstance(data, dict) and data.get("next")
            if not (rows and more and "page" in props):
                return False
        return False

    def _pin(self, tool: Any) -> Any:
        if not isinstance(tool, RawFunctionTool):
            return tool
        schema = copy.deepcopy(tool.info.raw_schema)
        params = schema["parameters"]
        props = params.get("properties", {})
        for key in _MEMORY_SCOPE:
            props.pop(key, None)
        if "required" in params:
            params["required"] = [r for r in params["required"] if r in props]
        name, user_id = tool.info.name, self._user_id
        filtered = "filters" in props
        if name == "get_memories" and filtered:
            self._listing = tool

        async def call(raw_arguments: dict[str, Any]) -> Any:
            # only what the LLM was offered: no scope, and no other way to name
            # someone's memories, e.g. a list of ids
            args = {k: v for k, v in raw_arguments.items() if k in props}
            if name == "add_memory":
                args["user_id"] = user_id
                try:
                    result = await self._send(name, tool, args)
                except _Unavailable:
                    raise
                except ToolError as e:
                    raise ToolError(_not_saved(e.message)) from e
                if error := _save_error(result):
                    raise ToolError(_not_saved(error))
                return result
            if name in _MEMORY_WRITES:
                # these take a bare id, which Mem0 does not check against a person
                if "memory_id" not in props or not await self._owns(
                    args.get("memory_id")
                ):
                    raise ToolError(
                        f"Not done: {name} was refused, because that memory could not "
                        "be confirmed as the person's own. Use an id that "
                        "get_memories or search_memories returned in this conversation."
                    )
            elif filtered:
                given = args.get("filters")
                args["filters"] = {
                    "AND": [{"user_id": user_id}, *([given] if given else [])]
                }
            else:
                raise ToolError(
                    f"Not done: {name} was refused, because it cannot be limited to "
                    "the person's own memories."
                )
            return await self._send(name, tool, args)

        return function_tool(call, raw_schema=schema, flags=tool.info.flags)


def _not_saved(reason: str) -> str:
    return (
        f"The memory was NOT saved: {reason}. Tell the person it was not saved; do "
        "not say or imply that you will remember it."
    )


class Guarded(mcp.MCPToolset):
    """A server whose tools a person may not be offered, or may have to confirm.

    With ``user_id``, it connects only for a person whose Settings-tab entry lists it. A
    tool in ``confirm`` runs only when called again after the person has spoken since
    its first call, which fails with a request to ask them.
    """

    def __init__(
        self, *, user_id: str | None, confirm: list[str], **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._user_id = user_id
        self._allowed: bool | None = None if user_id else True
        self._confirm = set(confirm)
        self._guarded: Any = None
        # tool name -> the person's latest message when it was first called
        self._asked: dict[str, str] = {}

    async def setup(self, *, reload: bool = False) -> Guarded:
        if self._allowed is None:
            person = await scheduler.user(self._user_id)
            self._allowed = bool(person and self.id in (person.get("servers") or []))
        # left unconnected, the toolset has no tools, so the LLM never sees them
        if not self._allowed:
            return self
        await super().setup(reload=reload)
        # setup() is a no-op once connected; wrap only a freshly fetched tool list
        if self._confirm and self._tools is not self._guarded:
            self._tools = self._guarded = [self._guard(t) for t in self._tools]
        return self

    def _guard(self, tool: Any) -> Any:
        if not isinstance(tool, RawFunctionTool) or tool.info.name not in self._confirm:
            return tool
        name = tool.info.name
        # a tool that reports progress takes the run context before its arguments
        takes_ctx = len(inspect.signature(tool).parameters) > 1

        async def call(ctx: RunContext, raw_arguments: dict[str, Any]) -> Any:
            # only something the person typed or said can be their yes, not a
            # webhook's update or a scheduled task's instruction
            said = next(
                (
                    i.id
                    for i in reversed(ctx.session.history.items)
                    if i.type == "message"
                    and i.role == "user"
                    and not (i.text_content or "").startswith(_NOT_SAID)
                ),
                "",
            )
            if self._asked.get(name, said) != said:
                self._asked.pop(name)
                return await (
                    tool(ctx, raw_arguments) if takes_ctx else tool(raw_arguments)
                )
            self._asked[name] = said
            # an error, so the call reads as not done rather than as a success
            raise ToolError(
                f"Not done yet: {name} needs the person's yes first. Say what it will "
                "do and ask them. If they agree in their next message, call it again."
            )

        return function_tool(
            call, raw_schema=tool.info.raw_schema, flags=tool.info.flags
        )


# user-role messages the person did not write: the scheduler's (ha-notify-scheduler's
# runner.py) and a webhook's (text_chat/routes.py)
_NOT_SAID = (UPDATE_PREFIX, "[Scheduled task due:")

# per-person adapters an entry's ``per_person`` names
_PER_PERSON = {"mem0": PersonalMemory}


def _url(entry: dict[str, Any]) -> str | None:
    """The entry's endpoint; None when it is not configured, so it is skipped."""
    if any(not os.getenv(var) for var in entry.get("requires") or []):
        return None
    return _expand(entry["url"]) or None


def _toolset(entry: dict[str, Any], user_id: str | None) -> Toolset | None:
    server_id = entry["id"]
    if not (url := _url(entry)):
        return None
    restricted = bool(entry.get("restricted"))
    if restricted and user_id is None:
        return None
    headers = {}
    for name, value in (entry.get("headers") or {}).items():
        if (expanded := _expand(str(value))) is not None:
            headers[name] = expanded
    base = settings.callback_base_url.rstrip("/")
    if entry.get("callback") and user_id and base and settings.text_api_token:
        headers["X-Callback-Url"] = f"{base}/chat/events?user={quote(user_id)}"
        # bound to this person and to /chat/events, not the master token
        headers["X-Callback-Token"] = auth.callback_token(user_id)
    kwargs: dict[str, Any] = {
        "id": server_id,
        "mcp_server": mcp.MCPServerHTTP(
            url=url,
            headers=headers or None,
            client_session_timeout_seconds=float(entry.get("timeout", 5)),
            allowed_tools=entry.get("allowed_tools"),
            tool_result_resolver=ha.text_result_resolver,
        ),
        # a tool that reports progress runs on in the background, where a force stop
        # is the only thing that ends it
        "tool_options": {
            name: mcp.MCPToolOptions(report_progress=True, flags=ToolFlag.CANCELLABLE)
            for name in entry.get("report_progress") or []
        },
    }
    adapter = entry.get("per_person")
    if adapter and adapter not in _PER_PERSON:
        raise ValueError(f"mcp server {server_id!r}: unknown per_person {adapter!r}")
    confirm = list(entry.get("confirm") or [])
    if adapter and (restricted or confirm):
        raise ValueError(
            f"mcp server {server_id!r}: per_person cannot be restricted or confirmed"
        )
    # no one in particular gets the plain server, e.g. Mem0's default user scope
    if adapter and user_id:
        return _PER_PERSON[adapter](
            user_id=user_id, names=entry.get("allowed_tools"), **kwargs
        )
    if restricted or confirm:
        return Guarded(
            user_id=user_id if restricted else None, confirm=confirm, **kwargs
        )
    return mcp.MCPToolset(**kwargs)


def _entries() -> list[dict[str, Any]]:
    path = Path(settings.mcp_config)
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("servers") or []


def toolsets(user_id: str | None) -> list[Toolset]:
    """The configured servers this session gets; none without a config file."""
    found = [_toolset(entry, user_id) for entry in _entries()]
    return [t for t in found if t is not None]


def restricted() -> list[dict[str, str]]:
    """The configured servers a person gets only when their settings list them."""
    return [
        {"id": entry["id"], "title": entry.get("title") or entry["id"]}
        for entry in _entries()
        if entry.get("restricted") and _url(entry)
    ]
