## 1. Regression

- [x] 1.1 Add failing worker tests with a synthetic memory server for a failed setup followed by a memory call, a failed save, and unscoped update, delete and filterless read.

## 2. Implementation

- [x] 2.1 Keep allowed memory tools callable after a failed setup, reconnecting on call and otherwise reporting memory as unavailable.
- [x] 2.2 Report a failed or timed-out save as not saved.
- [x] 2.3 Scope every memory tool to the speaking person and refuse what cannot be scoped.
- [x] 2.4 Update the prompt sentence about unavailable memory and failed saves.
- [x] 2.5 Run `ruff check` and `pytest` for the voice worker.
- [x] 2.6 Close a connection that opened but could not list its tools before the next setup attempt, with a test where the first connection's listing keeps failing.
- [x] 2.7 Start the cooldown when a call fails in transit again on a connection set up after an earlier in-transit failure, reset by any answer, with tests for the cooldown, the reset, a single transient failure and a save during the cooldown.
- [x] 2.8 Count a call's in-transit failure or answer only for the connection it was made on, so a late failure on a replaced connection neither marks the new one stale nor starts the cooldown, with tests for that late failure before and after the new connection's call is answered and for an error answer resetting the count.

## 3. Review

- [x] 3.1 Independently verify the implementation and tests against every scenario.

## 4. Manual

- [ ] 4.1 With the real memory provider on a Companion voice session, save a synthetic fact, recall it in a new session, and confirm a second person cannot.

## Verification

All evidence is local, from 2026-12-10. None is from CI, and the hosted memory provider was not contacted.

Verification was done by agents separate from the implementer, against a synthetic memory server.

- `ruff check .` passes and `pytest -q` gives 136 passed for the voice worker, on the stock agents SDK and on a copy with `patches/agents-7542-mcp.patch` applied. `tests/test_personal_memory.py` gives 48 passed on both.
- The new tests fail on the code before each fix and pass after it. Reverting any one fix makes at least one test fail.
- Over a real streamable-HTTP connection to a local memory server, with the real clock and the 30 second cooldown, on both SDKs:
  - With the server down at session start, all five allowed tools are listed and each call reports memory as unavailable. A later call reconnects.
  - With the server stopped mid-session, the next call reports memory as unavailable, a call inside the cooldown sends nothing, and a call after the cooldown succeeds.
  - A connection that opens but cannot list its tools is closed and replaced.
  - When calls keep timing out, five calls in a row took 20, 20, 0, 0 and 0 seconds and two reached the server. One more attempt was made after 30 seconds.
  - One transient failure recovers on the next call with no wait. An error answer from the server resets the count.
  - A save answered with an error body, and a save during the cooldown, both report "The memory was NOT saved".
  - A second person cannot find, update or delete the first person's memory. A person can update and delete their own. A `user_id` supplied by the model is dropped. Rows without `user_id` are refused for update and delete.
  - A late failure on a replaced connection reaches its caller as unavailable and neither marks the new connection stale nor starts the cooldown.
- A real `HomeAssistantAgent` session with a fake model offers all five memory tools whether the memory server is up or down at start.
- `openspec validate reliable-personal-memory --strict` passes.

Not verified:

- The hosted provider's tool schemas, response shapes, filter behaviour and pagination. Task 4.1 covers this.
- A real model calling the tools, Home Assistant, the voice path and the Docker build.
- A late successful answer on a replaced connection over HTTP. Only the unit tests cover it.

Known limits, left as follow-ups:

- A call that times out on the current connection marks it stale even if a later call on it succeeds, which costs one extra reconnect.
- A reconnect made through `setup()` mid-session does not count as a new connection for late failures.
- Error bodies shaped as lists, empty results and `update_memory` error bodies are not treated as failures.
- The unavailable message can carry raw exception text.
- After the server answers a call with HTTP 500, closing the toolset re-raises the SDK's transport error.
- The first call after an outage begins waits the full 20 second timeout.
