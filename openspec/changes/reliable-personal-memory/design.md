## Context

All sessions build their tools through `mcp_clients.toolsets(user_id)`. The agent SDK swallows a toolset's setup failure, which leaves the memory toolset empty for the session while the prompt and replayed history still name its tools.

## Decisions

- **Placeholders for missing tools.** The per-person memory toolset catches a failed `setup()` and exposes one placeholder per name in `allowed_tools`, with the schema described under Placeholder schemas. A placeholder call retries setup once. On success it swaps in the real pinned tools and forwards the call. On failure it raises a `ToolError` that says memory is unavailable and that nothing was saved or looked up. This keeps the fix inside the worker and needs no SDK patch. The alternative of removing memory text from the prompt does not help replayed history and gives no recovery.
- **Truthful save failure.** The `add_memory` wrapper converts any exception, including a timeout, into a `ToolError` that begins with "The memory was NOT saved".
- **Scope.** `add_memory` gets `user_id`. A read with a `filters` property gets an `AND` with the person's id. Any other tool that is neither `add_memory`, a filtered read, nor an ownership-checked write is refused. `update_memory` and `delete_memory` first confirm ownership through the provider's own person-filtered read, and refuse when ownership cannot be confirmed. The implementer verifies the provider's current tool schemas from its documentation and records what was and was not verifiable.
- **Prompt.** One sentence tells the assistant to say so when a memory tool reports that memory is unavailable or a save failed.
- **Outages after a good start.** Every pinned memory call first makes sure of the connection. A timeout or lost connection on a call is reported as memory unavailable (a save as not saved) and marks the connection stale, so the next call closes it and sets up again even though the SDK still counts the toolset as set up. Update and delete report an outage as memory unavailable, and refuse only when the provider answered and ownership was not confirmed.
- **Half-open connections.** A connection can open and then fail to list its tools, at session start or during a reconnect. The SDK keeps such a connection and would reuse it on every later setup, so every reconnect first closes any open connection, bounded to 5 seconds, whether or not its tools were listed. A later attempt then gets a fresh connection.
- **Backoff.** After a failed reconnect, memory calls fail at once for 30 seconds without a new attempt. The same cooldown starts when a call fails in transit on a connection that was set up again because an earlier call failed in transit, and no call has been answered on it since. In other words, the second in-transit failure in a row starts the cooldown, and any answer from the provider, an error result included, resets the count. A failure or answer counts only for the connection it happened on, so a call that was still in flight on a connection a reconnect replaced, and fails late, is reported as unavailable to its caller but neither marks the new connection for replacement nor starts the cooldown. We chose this rule because it is the one that says "reconnecting did not help". A single timeout still recovers on the next call with no wait, and a provider that connects and lists its tools but never answers a call costs one reconnect and one call timeout per 30 seconds instead of about 25 seconds of silence on every turn. A save made during the cooldown is reported as not saved. Concurrent callers wait on one attempt. A failure at session start does not start the cooldown, so the first call after it still reconnects. A tool held after the toolset is closed fails as unavailable and does not reconnect.
- **Placeholder schemas.** Placeholders carry the documented arguments of the five allowed tools, without the scope arguments, and a generic one-argument schema for any other name.
- **Error bodies.** A save whose result is JSON with a top-level `error`, `success: false` or a `status` of 400 or more is reported as not saved.
- **Arguments.** A call keeps only the arguments in the tool's pinned schema, so scope arguments and any other way of naming someone's memories are dropped.

## Provider schema verification

Checked against documentation only. The hosted server at `mcp.mem0.ai` was not contacted.

Verified:

- Tool names offered by the hosted server, from Mem0's platform documentation (docs.mem0.ai/platform/mem0-mcp): `add_memory`, `search_memories`, `get_memories`, `get_memory`, `update_memory`, `delete_memory`, `delete_all_memories`, `delete_entities`, `list_entities`, `list_events`, `get_event_status`.
- From the open-source `mem0ai/mem0-mcp` server source: `add_memory` takes `text`, `messages`, `user_id`, `agent_id`, `app_id`, `run_id`, `metadata`, `enable_graph`. `search_memories` takes `query`, `filters`, `limit`, `enable_graph`, and filters have the form `{"AND": [{"user_id": ...}]}`. `get_memory` takes `memory_id`.
- From the platform API documentation: a listing has the shape `{"results": [{"id", "memory", "user_id", ...}], "next": ...}`.

Not verified:

- The live tool schemas of the hosted server, which may differ from the open-source server.
- The exact arguments of `update_memory`, `delete_memory` (assumed `memory_id`, and `text` for update) and `get_memories` (assumed `filters`, `page`, `page_size`).
- That the hosted `get_memories` returns the platform API's JSON shape, and that each row carries `user_id`.

Where an assumption is wrong the adapter refuses instead of running unscoped: an update or delete is refused when there is no filtered `get_memories`, no `memory_id` argument, a listing that is not JSON with a `results` list, an id that is not listed within 20 pages, or a row whose `user_id` is missing or someone else's. Manual task 4.1 should include one update and one delete of the person's own memory to confirm these assumptions against the real provider.

## Risks

The hosted provider's tool names and schemas can change. Tests pin the adapter's behavior against a synthetic MCP server, and the real provider is covered only by manual verification.
