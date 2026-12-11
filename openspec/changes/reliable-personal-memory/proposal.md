## Why

A new session can start without its memory tools and then answer a recall request with `Unknown function: search_memories`, and a failed save can pass without the person being told. See [GitHub issue #39](https://github.com/taylorsegell/backend-butler/issues/39).

## What Changes

- Keep the memory tools callable for the whole session. When the memory server cannot be reached at session start, a later call reconnects, and otherwise returns a clear "memory is unavailable" result instead of an unknown function.
- Report a failed or timed-out save as not saved, in words the assistant must relay.
- Apply the person's scope to every memory tool. Reads that cannot be scoped and updates or deletes of a memory the person does not own are refused.

Out of scope: replacing the hosted memory provider, memory in the configuration app, and the shared scope used by sessions that speak for no one.

## Capabilities

### New Capabilities

- `personal-memory`: Saving and recalling a person's lasting preferences across conversations, with truthful failure reporting.

### Modified Capabilities

None.

## Impact

Voice worker MCP client (`apps/voice-worker/src/mcp_clients.py`), one sentence in its prompt (`apps/voice-worker/prompt.yaml`), a comment in `apps/voice-worker/mcp.yaml` (no setting changes), and new worker unit tests (`apps/voice-worker/tests/test_personal_memory.py`). Voice, typed and Companion native sessions share this code. Physical Companion verification with the real memory provider remains manual.
