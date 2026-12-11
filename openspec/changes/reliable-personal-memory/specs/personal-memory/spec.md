## Purpose

Let a person save lasting preferences and recall them in later conversations, and keep Butler truthful when memory fails.

## ADDED Requirements

### Requirement: Memory tools stay callable for the whole session

When personal memory is configured, the assistant SHALL be able to call every allowed memory tool in every voice, typed and native session, whether or not the memory server answered at session start. A call made while the server is unreachable SHALL try to reconnect and SHALL otherwise return a result stating that memory is unavailable.

#### Scenario: Memory server recovers after a failed start
- **WHEN** the memory server fails to list its tools at session start and answers on a later attempt
- **THEN** the next memory call reconnects, runs the real tool and returns its result

#### Scenario: Memory server stays unreachable
- **WHEN** the memory server cannot be reached at session start or on a later call
- **THEN** the call returns an error saying memory is unavailable, and no unknown-function error is produced

#### Scenario: Memory is not configured
- **WHEN** the memory server's required setting is absent
- **THEN** no memory tools are offered and other tools work as before

#### Scenario: Connection opens but cannot list its tools
- **WHEN** a connection to the memory server opens and its tool listing keeps failing, at session start or during a reconnect
- **THEN** the next reconnect attempt closes that connection and opens a fresh one, and memory works again once the server answers

### Requirement: Memory calls back off while the memory server keeps failing

A reconnect that fails, and a call that fails in transit on a connection set up again after an earlier call failed in transit with no answered call between them, SHALL start a 30-second cooldown. During the cooldown a memory call SHALL fail at once as memory unavailable, without a reconnect or a request to the provider. A single in-transit failure SHALL NOT start the cooldown, and any answer from the provider SHALL reset the count. Failures and answers SHALL count only for their own connection.

#### Scenario: Calls keep timing out on a server that connects
- **WHEN** the memory server connects and lists its tools but two calls in a row fail in transit
- **THEN** later calls during the next 30 seconds fail at once as memory unavailable, with no reconnect and no provider request, and the first call after the cooldown tries again

#### Scenario: One transient failure
- **WHEN** one call fails in transit and the server answers the next
- **THEN** the next call reconnects at once and returns the real result

#### Scenario: An answer resets the count
- **WHEN** a call fails in transit, the next is answered, and a later call fails in transit
- **THEN** the call after that is still tried, and only a second failure in a row starts the cooldown

#### Scenario: A late failure on a replaced connection
- **WHEN** a call is still in flight on a connection that a reconnect has since replaced, and it fails in transit before or after the new connection's first call is answered
- **THEN** that call fails as memory unavailable, and the next call is tried on the new connection with no reconnect and no cooldown

#### Scenario: Save during the cooldown
- **WHEN** `add_memory` is called during the cooldown
- **THEN** the result states that the memory was NOT saved and that memory is unavailable

### Requirement: Failed saves are reported as not saved

A save that errors or times out SHALL return a result stating that the memory was not saved and that the person must be told.

#### Scenario: Save fails
- **WHEN** `add_memory` returns an error or times out
- **THEN** the tool result states the memory was not saved and the reason, and no success is implied

#### Scenario: Save succeeds
- **WHEN** `add_memory` succeeds for a synthetic preference such as "harbor teal means RGB 0, 128, 128"
- **THEN** the provider receives that text under the speaking person's scope and its result is returned unchanged

### Requirement: Every memory operation is scoped to the speaking person

For a session that speaks for a person, saves SHALL carry that person's id, reads SHALL be filtered to it, and updates and deletes SHALL act only on a memory that person owns. The assistant SHALL NOT be able to supply or override the scope. An operation that cannot be scoped SHALL be refused.

#### Scenario: Recall across sessions
- **WHEN** a person saves a fact in one session and searches for it in a separate session
- **THEN** the search is filtered to that person and returns the fact

#### Scenario: Another person searches
- **WHEN** a different person searches for the same fact
- **THEN** the search is filtered to the second person and the fact is not returned

#### Scenario: Read tool without a filter parameter
- **WHEN** a read tool's schema offers no way to filter by person
- **THEN** the call is refused with an explanatory error instead of running unscoped

#### Scenario: Update or delete of someone else's memory
- **WHEN** an update or delete names a memory id that is not among the speaking person's memories
- **THEN** the call is refused and the provider's update or delete is not invoked

#### Scenario: Model-supplied scope
- **WHEN** a tool call includes `user_id`, `agent_id`, `app_id` or `run_id`
- **THEN** those arguments are discarded and the session's person scope is used
