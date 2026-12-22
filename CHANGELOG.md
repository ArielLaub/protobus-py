# Changelog

All notable changes to **protobus-py** are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.1.0] - 2026-12-22

### Security

- **protobuf >= 5.29.6 (5.x) or >= 6.33.5 (6.x)**, was `>=5.26,<7`. The old
  floor let a resolver pick releases with two advisories, both found by
  `pip-audit` against the floor: CVE-2025-4565 / GHSA-8qvm-5x2c-j2w7
  (unbounded recursion in the pure-Python backend's parser, fixed in 5.29.5 /
  6.31.1) and CVE-2026-0994 / GHSA-7gcm-g887-7qv7 (`json_format.ParseDict`'s
  recursion limit bypassed through nested `Any`, fixed in 5.29.6 / 6.33.5).
  Every version the new specifier admits audits clean; the unit suite passes
  on 5.29.6, 6.33.5 and 6.33.6.

### Added

- **`queue_type="quorum" | "classic"` for a service's queues.** On
  `MessageServiceOptions` (and so on `RunnableService.start()` / `launch()`),
  or process-wide through `PROTOBUS_QUEUE_TYPE` (the option wins). Set, every
  durable named queue the service declares (`<Service>`, `<Service>.Events`,
  and the `.Retry` / `.DLQ` of each) is declared with that `x-queue-type`,
  including the redeclares after a reconnection. Without it, a service could
  not restart against quorum queues on a vhost whose default type is classic:
  RabbitMQ compares a type-less declare with the vhost default and refuses it
  with 406 "inequivalent arg 'x-queue-type'". Anonymous (exclusive) queues
  never carry it. Unset, the declarations are byte-identical to 2.0.0.
  `queue_type="quorum"` together with `max_priority` raises the new
  `InvalidQueueTypeError` (a `ValueError`) at construction (quorum queues have
  no `x-max-priority`, and RabbitMQ 4.x rejects it on them; their built-in
  high level is priority >= 5), as does an unknown value in the option or the
  environment. Mirrors `queueType` in TypeScript protobus 2.7.0. See
  [Queue Type](docs/guide/queue-type.md).

### Changed

- `docker-compose.yml` runs RabbitMQ 4.2 (was 3), the version the queue-type
  integration test was verified on. CI keeps testing against RabbitMQ 3.

## [2.0.0] - 2026-10-04

A ground-up rewrite of the core, bringing the Python port to behavioural parity
with [protobus](https://github.com/ArielLaub/protobus) 2.4 (TypeScript). It
responds to an external audit of 1.5.0 that found the two ports diverging in
every reliability guarantee that matters: acknowledgement, persistence, retries,
schema loading, event interoperability, shutdown and stream cancellation.
Every finding is closed below, and the parity is now asserted by a test suite
ported from the TypeScript one: 565 unit tests, an integration suite against a
live broker, and a cross-language suite run in **both** directions.

Prepared on 2026-09-08 and published only now: this file dated it, but it was
never tagged, so PyPI stayed on 1.5.0. It is verified against TypeScript
protobus **2.5.0**, and protobus-go 2.0.0's CI exercises it against both other
ports.

A major, because the wire and the API both change. The migration guide is
[`docs/migration.md`](docs/migration.md).

### Changed: the transport

- **`aiormq` replaces `aio-pika`.** aio-pika's robust connection ran its own
  reconnection underneath ours; the two fought over one socket, which is how
  1.4.x leaked channels and announced itself ready with no consumers.
  Reconnection is now the library's own: generation-numbered, single-flight,
  and coordinated with every component's *restorer*, so `reconnected` fires
  only once every queue, binding and consumer is back. `Connection.when_ready()`
  parks a publisher through an outage; `is_ready` says whether traffic flows.
- **Publishes are confirmed.** `Connection.publish()` returns only once the
  broker has confirmed the message, and every other outcome is typed:
  `PublishNackedError`, `UnroutableError` (a request nothing is bound to fails
  in milliseconds, not after the RPC timeout), and the two *ambiguous*
  outcomes `PublishConfirmTimeoutError` and `ChannelClosedError`. Outstanding
  confirms are bounded per channel (`MAX_OUTSTANDING_CONFIRMS`).
- **Requests and events are persistent** (`delivery_mode=2`) on every
  high-level path. 1.5 published them transient onto durable queues.
- **Every message carries a stable `message_id`**, preserved unchanged across
  every retry hop and DLQ copy and exposed to handlers, so a consumer can
  deduplicate after an ambiguous publish. `CallOptions(message_id=...)` lets a
  caller choose it; blank ids are refused.
- A publish whose channel dies underneath it *because the connection dropped*
  is repeated once on the restored channel under the same `message_id`, with
  the reply slot re-armed and the reply queue re-read.

### Changed: consuming

- **Late ack with a bounded prefetch is the default.** 1.5 auto-acked unless
  `max_concurrent` was set, so a worker dying mid-request lost the message.
  `MessageServiceOptions(late_ack=False)` is the explicit at-most-once mode.
- **The retry ladder matches the TypeScript port.** An unhandled handler
  error goes to `<Service>.Retry` **through `<Service>.Retry.Exchange`**, so
  the original `REQUEST.<Service>.<method>` routing key survives the TTL /
  DLX round-trip and a mixed-language pair of workers agree on what a retried
  delivery looks like. After `max_retries` hops the message lands on
  `<Service>.DLQ` (the queue the listener declares, not one named after the
  routing key) with `x-retry-count`, `x-original-routing-key`,
  `x-original-queue`, `x-first-failure-time`, `x-dlq-time` and a
  non-disclosing `x-last-error`. Retry options actually reach the consumer;
  in 1.5 they were computed and dropped.
- The caller is **answered** on every terminal path: the pre-encoded error
  reply is published before the DLQ handoff, and a reply that fails to
  publish never prevents the message being settled. A `HandledError` is
  answered immediately and never retried.
- **The processing timeout is enforced** (`MESSAGE_PROCESSING_TIMEOUT`,
  `processing_timeout_ms`): the handler is cancelled, its `context.signal`
  aborts, and the delivery climbs the retry ladder. Unlike the TypeScript
  port, the caller is told (`PROCESSING_TIMEOUT`) rather than left to its own
  deadline.
- **Graceful shutdown** does what the docs promised: `stop_consuming()`,
  `drain_in_flight(budget)` (`SHUTDOWN_DRAIN_TIMEOUT_MS`), `cleanup()`,
  disconnect. A drain counts handlers still running after their timeout, not
  just settled deliveries. A shutdown that lands while the broker is away is
  not undone by the reconnection.
- Every service method receives a fourth argument when it declares one:
  `MessageHandlerContext(signal, routing_key, message_id, redelivered)`.

### Changed: schema and wire

- **No `protoc`.** `.proto` files are parsed at runtime by the library
  (`protobus.proto_parser`) into protobuf's own `DescriptorPool`, as the
  TypeScript port does with protobufjs. `MessageFactory.parse()` registers a
  schema; `init(paths)` loads directories recursively, in dependency order,
  and reports a missing import or a syntax error instead of falling back.
- **JSON mode is gone.** A service without a schema is a `MissingProto` at
  `init()`, not a service that quietly speaks a different format.
- **Events are typed on the wire** and interoperate with TypeScript. 1.5
  put JSON in the event payload both ways.
- **Decoded values are native Python and complete.** Proto3 scalar defaults
  are materialised (`{'a': 0}` no longer decodes as `{}`), 64-bit integers
  are `int` (not decimal strings), `bytes` are `bytes`, enums are their value
  names, an unset message field is `None`, a `oneof` / proto3 `optional`
  field is present only when set.
- **Custom types are selected by the field's declared type**, not by its
  name: `timestamp created_at = 1;` is a timestamp, `string timestamp = 2;` is
  a string. The wrapper message is the one protobufjs generates, so
  `bigint` (unsigned 256-bit, `int`) and `timestamp` (milliseconds,
  timezone-aware UTC `datetime`) are byte-compatible with the TypeScript port,
  in maps and nested messages included. Re-registration is idempotent; a
  conflicting `wire_type` is `CustomTypeConflictError`.
- The proxy no longer guesses that a response with a `data` key is a legacy
  wrapper. `{'data': 'payload', 'label': 'keep'}` is returned as it is.
- **Instance names.** `Combat.Player.player6` serves the contract
  `Combat.Player`, resolved by trimming; `ServiceProxy` routes to the instance
  and names the contract in the envelope, and a request is dispatched only if
  its body method agrees with the routing key the broker delivered on.

### Changed: API

- `Context.init(url, proto_locations, options)`; `Context.close()`.
  `MessageFactory.init()` is synchronous.
- Event handlers take `(event, type, topic)`; two- and one-argument handlers
  are still called with what they declare.
- `MessageServiceOptions(max_concurrent, retry, late_ack, processing_timeout_ms,
  max_priority, event_retry)`; keyword options are accepted directly
  (`MyService(context, max_concurrent=4)`).
- `RunnableService.start()` runs until shutdown as before; `launch()` returns
  the running service without blocking; `shutdown()` is public.
- `ServiceProxy` raises `RemoteError(message, code, method)` for a remote
  error and re-raises delivery errors with their identity intact. Streaming
  methods return an iterator that is also an async context manager;
  **closing it is what cancels the server-side producer**.
- `Config.rpc_call_timeout_ms()` defaults to 600 000 ms, as in the TypeScript
  port (1.5 had shortened it to 30 s).
- New: `Log` (structured records with a fixed safe field set),
  `set_log_level` / `LogLevel` (debug is off by default), `redact_url`,
  `set_diagnostics_serializer`, `EventRetryOptions`, `CancelListener`,
  `AbortController` / `AbortSignal`, `StreamOptions(signal=...)`,
  `Connection.drain_in_flight()`, `Connection.cancel_stream()`,
  `ProtoParseError`, `RetryQueueMismatchError`, `InternalServiceError`,
  `PROTOBUS_EXPOSE_INTERNAL_ERRORS`.

### Added

- **Stream cancellation reaches the producer.** Closing a streaming call
  (`async with`, `aclose()`, or an `AbortSignal` in `StreamOptions`) publishes
  a cancel notice on `proto.bus.cancel`; the service's `context.signal`
  aborts and its generator is closed. Streams are bounded by chunks, bytes
  per call and bytes across all calls; a duplicate chunk is dropped and a gap
  is `StreamSequenceError`.
- **Opt-in event retry** (`MessageServiceOptions(event_retry=...)`): a
  failing event handler climbs `<Service>.Events.Retry` and dead-letters to
  `<Service>.Events.DLQ`, redelivered only to the subscriber that failed.
- **`protobus generate`** emits `TypedDict`s, `Literal` enums and a
  `Protocol` per service whose signatures are exactly what `ServiceProxy`
  installs; **`protobus generate:service`** builds its stub from the parsed
  schema and refuses names that would escape the output directory.
- The `tokenStream` sample: an LLM-shaped token stream with three ways of
  stopping it, and a server-side count proving the producer stopped.
- CI: unit tests on Python 3.10–3.13, the integration suite against
  RabbitMQ, the combat sample, the cross-language suite, and a
  build-and-install smoke test, all gating the publish workflow.
- A `LICENSE` file; the README referenced one that was not there.
- One shutdown signal stops every `RunnableService` inside `run()` in the
  process: asyncio keeps one handler per signal, so a second service's
  `run()` used to displace the first service's shutdown.
- A streaming consumer whose task is cancelled closes the stream and tells the
  server to stop, as `aclose()` does.
- `protobus generate` keeps the package in generated names when the services
  exported span several packages, so two packages each declaring `Service`
  and `Request` no longer collapse onto the same classes.

### Fixed in the release candidate

- **The built-in scalars refuse input they cannot represent**, as TypeScript
  protobus 2.5.0 now does ([protobus#25](https://github.com/ArielLaub/protobus/issues/25)).
  `encode_timestamp` truncated a fractional millisecond through `int()`, raised
  `OverflowError` rather than `ValueError` for infinity, and accepted values
  beyond the ±8.64e15 ms a JavaScript `Date` holds, which a TypeScript peer
  could not decode. `bigint_to_bytes` accepted a `float` above 2**53, whose
  precision is already gone, and encoded the wrong amount. Each now raises a
  `ValueError` saying what to pass instead.
- **A streaming handler that raises before returning its iterator** is
  answered like a unary raise: a `HandledError` reaches the caller at once,
  anything else goes through the retry ladder with its terminal reply. This
  port always did so; a regression test now holds it, for parity with the
  fix in TypeScript protobus 2.5.0 ([protobus#29](https://github.com/ArielLaub/protobus/issues/29)).

Findings from the pre-release review of `0f3ad45`, each with a regression
test; the reviewer's probe script now reports the fixed behaviour on every
item.

- **A publisher no longer depends on a subscriber having started first.**
  The message and event dispatchers declare `proto.bus`, `proto.bus.events`
  and `proto.bus.cancel` on their own channel, with the one set of options
  every listener uses, at init and on restoration. Publishing an event on an
  empty vhost (the case that failed in CI) confirms; a request to a
  service nobody runs is `UnroutableError`, not a closed channel.
- **A cooperatively cancelled delivery is settled.** A producer that raises
  through `signal.throw_if_aborted()` after the caller cancelled is
  acknowledged as cancelled work, not left unacknowledged holding the
  worker's prefetch. Cancellation of the consumer task itself still
  propagates.
- **Stream lifecycle.** A stream closed before its request went out is
  withdrawn: nothing is published, no notice is sent; a stream closed
  mid-send holds its notice until the send settles, so it cannot overtake the
  request. A consumer task cancelled while the request is still publishing
  cleans up like one cancelled while waiting for a chunk. A buffer bound or
  a sequence gap stops the producer and releases the slot immediately, not on
  the consumer's next pull; the error is still what that pull raises. A
  publish failure releases the slot without a pull. A reply object dropped
  without being closed is released by a finalizer.
- **The encoding wrapper closes the handler's iterator** in a `finally`, so
  an upstream resource (an HTTP stream to a model provider) is released
  when the stream is cancelled, not when the generator is collected.
- **The RPC deadline bounds the whole call**: readiness, the broker confirm
  and the reply. A stalled confirm no longer extends a 5 ms budget to the
  30 s confirm timeout; nothing is republished after the deadline; the reply
  slot is released and its future's exception retrieved on every exit, so a
  late nack never surfaces as "Future exception was never retrieved".
  `RpcTimeoutError.published` reports how far the call got (`False` never
  left, `True` confirmed, `None` ambiguous).
- **A failed settlement no longer occupies the worker.** When the retry or
  DLQ publish fails, the original is returned to the queue after a one-second
  pause rather than left unacknowledged on an open channel. The retry and
  DLQ copies are published `mandatory`, so a missing destination fails the
  settlement instead of confirming into nothing. A channel the broker closes
  on a live connection (a 404 on a deleted retry exchange) is rebuilt by its
  listener (queue, bindings, retry topology, consumer) and the
  connection's restoration re-declares retry/DLQ objects and bindings
  before consuming resumes. Both verified against a live broker on a fresh
  vhost.
- **Validation errors never carry the value.** `FieldTypeError` and
  `FieldValueError` name the field and the value's type; the codec's or
  protobuf's own text, which may quote the value, is chained on
  `__cause__` for the caller's process only. Every sink at every level is
  covered by a test with synthetic secrets in every field kind.
- **`protobus generate` handles legal protobuf names Python cannot.** A
  keyword field (`from`) uses the functional `TypedDict` form, keeping the
  wire key; a keyword message or enum name gets a trailing underscore; two
  protobuf names that would flatten onto one Python name, and an rpc named
  by a keyword, fail with `GenerationError` before any output is written.
- CI pins the TypeScript checkout to the 2.4.0 release commit, and the
  cross-language cancellation test asserts on the TypeScript producer's own
  counter that it stopped.
- **Completed streams are collectable.** The entry the dispatcher and the
  reply's finalizer hold now refers to the reply only weakly, and the
  finalizer is detached on every ordinary release, so consumed, closed,
  failed, timed-out, aborted and abandoned streams all become unreachable
  once the application drops them (pinned with weak references and a full
  collection).
- **A stalled send no longer holds the caller.** The idle deadline, a close
  or an abort ends a pull that was waiting for the request to publish; the
  send settles in the background without overwriting the outcome, and its
  notice still follows the request.
- **Ambiguous sends are cancelled.** A confirm timeout or a closed channel
  may have reached a producer, so a notice is sent; only a nack or an
  unroutable return (the server never saw the request) goes without one.
- A stream that timed out, was closed or was aborted *before* its first
  pull, or after a pull already reported the outcome, no longer waits for
  a stalled send on the next pull.
- **A `None` map entry skips that entry only.** The encoding refactor had
  turned the skip into a return, dropping every entry after it.

### Removed

- JSON payload mode and the `protoc` fallback.
- `PublishMessageError` as a distinct type (kept as an alias of
  `PublishError`, so an existing `except` still compiles).
- The 1.x `ServiceCluster.use()` parsing of `service.Proto` (services register
  their own schema at `init()`).

### Documentation

The documentation is rewritten around the 2.0 behaviour and mirrors the
TypeScript port's structure: guides, concepts, reference and operations. It
no longer claims identical functionality or guaranteed delivery; the
[delivery guarantees](docs/concepts/delivery-guarantees.md) page says what
is guaranteed, what is at-least-once, and what is best effort.

---

## [1.5.0] - 2026-09-01

Two independent bodies of work land in this release: **opt-in message
priority**, and a **parity pass against the two audits already merged into
the TypeScript port**. They are listed separately below because they share
nothing but a version number.

The two meet in exactly one place: the retry and
DLQ paths *re-publish* rather than relying on the broker to dead-letter, so
any property not copied there is lost. The audit rewrote where those
re-publishes are addressed; the priority copy rides on the corrected
publish. Both fixes are live: a retried message reaches the retry queue,
and it arrives at the priority it had.

---

## Message priority

- **Message priority.** A service can opt its queue into RabbitMQ priority
  ordering so control traffic jumps a bulk backlog sitting on the same queue:
  the case where a control RPC fans out thousands of messages onto its own
  queue and the next control RPC then waits behind all of them. One queue, no
  extra service. See [`docs/advanced/message-priority.md`](docs/advanced/message-priority.md).
  - `MessageServiceOptions(max_priority=...)` → the queue's `x-max-priority`.
    Also on `MessageListener` and `BaseListener` as a `max_priority` argument.
  - Keyword-only `priority` on every `ServiceProxy` unary method, threaded
    through `Context.publish_message` and `MessageDispatcher.publish`, and
    available as a `priority` key in `Connection.publish`'s `properties`.
  - `Config.PRIORITY_NORMAL` (0), `Config.PRIORITY_HIGH` (1),
    `Config.PRIORITY_CONTROL` (2), `Config.RECOMMENDED_MAX_PRIORITY` (2).
    Three rungs deliberately: RabbitMQ builds internal structures per priority
    level, so a large ceiling costs real memory and throughput.
  - New error `InvalidPriorityError` (a `ValueError`) and the validators
    `validate_max_priority` / `validate_message_priority`.

### Notes

- **This is opt-in and backward compatible in both directions.** A listener
  that does not pass `max_priority` declares its queue with the identical
  argument set as before, with no `x-max-priority` key at all. Publishing a
  priority to a queue that has no `x-max-priority` is accepted and ignored by
  the broker, so a new client is safe against an old service, and an old
  client is safe against a new one.

- ⚠️ **Enabling priority on a queue that already exists needs a one-time
  operator migration: drain, delete, recreate.** RabbitMQ answers a re-declare
  that adds `x-max-priority` with a `406 PRECONDITION_FAILED`, which closes the
  channel it was made on. Other listeners on the same connection survive that
  (verified), but the declare happens inside `init()`, so the listener never
  starts and `MessageService.init()` raises: the service fails to boot.
  Re-declaring with the *same* `x-max-priority` is idempotent, so restarts
  after the migration are fine.
  Only the service queue needs it; `.retry` and `.DLQ` are deliberately left
  alone, because ordering there is by TTL expiry rather than priority.

- **Retries and DLQ now carry the message's priority.**
  `Connection._retry_message` re-publishes rather than relying on the broker's
  dead-lettering, so it was silently dropping `priority`: a control message
  that failed once came back at priority 0 and queued behind the whole bulk
  backlog, which is the exact failure priority exists to prevent and is only
  visible after something has already gone wrong. `_send_to_dlq` copies it too:
  no ordering value on a plain queue, but a DLQ exists to preserve what the
  message was. Anywhere protobus re-publishes instead of letting the broker
  move a message, priority has to be carried by hand.

- **Priority reorders the queue, not the consumers' prefetch buffers.** With
  prefetch `N` across `R` replicas, up to `N × R` messages can still sit ahead
  of a high-priority one. It shrinks the window by orders of magnitude; it does
  not eliminate it.

  **While the consumer is saturated** (every prefetch slot occupied by an
  in-flight handler) the relationship is an exact equality. Measured on one
  replica with a 50-message backlog and only the prefetch varying:
  `max_concurrent` of 1/5/20 puts the control message at index 1/5/20, and
  `max_concurrent=100` puts it at index 50: the whole backlog was prefetched
  and **priority is inert**. So `max_concurrent` is not an independent
  throughput dial once priority is in play: raising it widens the window
  priority cannot see into by exactly the amount you raise it.

  The saturation condition is load-bearing and is stated in the docs, because
  protobus does not serialise deliveries; a free prefetch slot keeps pulling
  from the queue while other handlers run. With a **fast** handler the backlog
  drains itself and there is nothing left to jump: same setup holding only the
  first delivery, prefetch 5 and 20 both consumed all 50 bulk messages before
  the control message was published. That measures the drain rate, not the
  prefetch window. The test asserts peak in-flight == prefetch so the
  precondition is checked by the test.

- **`max_priority` requires `max_concurrent` (and `late_ack`), and is refused
  without them.** With no prefetch bound the broker pushes the whole queue into
  the consumer's buffer and priority does nothing whatsoever. Measured: 300
  bulk messages arriving while the consumer is already draining, then one
  control message: `max_concurrent=1, late_ack=True` handled it at position 92
  of 301; `max_concurrent=1, late_ack=False` and `max_concurrent=None` both
  handled it at position 300 of 301. `late_ack` matters because RabbitMQ
  ignores QoS prefetch for auto-ack consumers. This raises
  `InvalidPriorityError` at construction rather than warning, because the
  failure is otherwise invisible: the queue is correctly declared, the operator
  has done the migration, and the feature is inert. Via
  `MessageServiceOptions` only `max_concurrent` is needed; `MessageService`
  sets `late_ack` itself.

- **Port parity, verified across the wire.** The TypeScript port gains the same
  feature in the same release, with the same concepts and wire behaviour
  (`maxPriority` / `priority`, the same three constants, the same validation
  range). The TS port's integration harness drove a Python server from a TS
  client against a live broker and confirmed both halves that matter: a TS
  `priority` is honoured by a Python `max_priority` queue (control message
  handled at index 1 of 21, with the consumer already draining), and the two
  ports emit an **identical queue argument set**: a TS service re-declares a
  Python-created priority queue with no 406, while the negative control (a TS
  service without `maxPriority`) is correctly rejected. The reverse direction,
  Python publisher → TS consumer, was then run too: control handled at index 1
  of 21, identical to the forward direction. Both directions verified.

  Three deliberate divergences, all behaviourally invisible because RabbitMQ
  cannot distinguish an absent priority from an explicit `0`: amqplib omits the
  property when unset whereas aio-pika normalizes it to `0` (as it always has,
  before this change); an explicit `priority=0` is forwarded by TS but folded
  into the default path by Python, where the bytes are identical either way and
  folding preserves compatibility with a third-party `IContext` predating the
  parameter; and TS defaults its prefetch so it need only reject
  `lateAck: false`, whereas Python has no default prefetch and rejects both.
  See `docs/advanced/message-priority.md`.

- Validation exists because neither underlying failure is usable as-is:
  aio-pika applies `int()` to a priority, so `1.5` would be silently stored as
  `1`; an out-of-range value surfaces as a raw `struct.error` from the encoder;
  and an out-of-range `x-max-priority` is a channel-killing 406.

- Tests: 118/118 pass (55 existing + 63 priority). The broker-backed ones need
  a live RabbitMQ (`docker-compose up -d`).

---

## Audit parity with the TypeScript port

Parity pass against the two audits already merged into the TypeScript port
(`ArielLaub/protobus` v1.5.0, v2.0.0 and PR #24 / audit-2.0.1), plus the
Python-only defects those audits' questions turned up. Scope was deliberately
limited to **silent data corruption or loss** and **hangs and leaks**;
cross-port divergences and lower-severity items are listed as known debt in
the pull request rather than half-fixed here.

### Fixed: message loss

- **Every retry destroyed its message.** `_retry_message` built its message with
  `expiration=str(retry_delay_ms)`, and aio-pika's `encode_expiration` is a
  `singledispatch` registered for `int`, `float`, `timedelta` and `datetime`,
  not `str`. It raised `ValueError` at publish time on every aio-pika ≥ 9; the
  surrounding bare `except` logged it, and the delivery was acked regardless.
  Any message whose handler raised a non-`HandledError` was destroyed on its
  first retry, on every install. `expiration` is now a number of seconds.
- **The retry publish was addressed to nothing.** It published to the topic bus
  exchange with the key `"<delivery routing key>.retry"` (four segments
  against the three-segment binding a service declares) while the retry queue
  is named after the *consumer's queue* and is bound to nothing. Verified
  against a real broker: the broker returns the message as unroutable. Retries
  now go to the retry queue by name through the default exchange, the technique
  `_send_to_dlq` already used.
- **An unroutable publish was dropped in silence.** aio-pika sends `mandatory`
  but reports the broker's `basic.return` in the *return value*, not by
  raising: a routed publish resolves to `Basic.Ack`, an unroutable one to a
  `DeliveredMessage` wrapping `Basic.Return`. Nothing here ever looked. This is
  what made a request to a service with no consumers look like a timeout rather
  than an error. Requests now raise `UnroutableError`; events stay
  non-mandatory, because having no subscribers is normal for an event.
- **A failed retry/DLQ handoff still acked the delivery.** The handoff is now
  confirmed before the ack, and a failure requeues instead of dropping.
- **A second subscriber to a topic silently replaced the first.** Each trie node
  held one `value` slot and registration assigned into it, so only the last
  subscriber was ever called while the binding stayed in place and the broker
  kept delivering. Nodes now hold a list.

### Fixed: silent data corruption

- **`bigint` reshaped values it could not represent.** A negative was
  two's-complemented into 256 bits and read back by the unsigned decoder as a
  vast positive (`-5` round-tripped to `2**256 - 5`); anything wider than 32
  bytes was truncated to its low 32 (`2**256 + 7` round-tripped to `7`). Both
  now raise `ValueError`, matching the TS port's `RangeError`. Decoding is
  bounded at the 32-byte wire width.
- **An undecodable payload was handed to the handler as `{}`.** The
  protobuf→JSON→`return {}` ladder made a payload the service could not read
  indistinguishable from a genuinely empty one. It now raises `ProtocolError`.
- **An unencodable payload was silently downgraded to JSON.** When a protobuf
  type *is* declared, falling back to `json.dumps` puts JSON bytes into a field
  the peer decodes against that type. It now raises `InvalidRequestError`.
  Unknown fields are ignored rather than rejected, matching protobufjs.
- **An error reply with no method decoded as a success.** `decode_response`
  required a non-empty `error.method`, so an error raised before the method was
  known (the reply to a request that did not decode) fell through to the
  result path and reached the caller as an empty successful result.
- **A truncated stream looked like a finished one.** Losing the connection
  mid-stream pushed the same `_STREAM_END` sentinel a *complete* stream ends
  with, so the caller's `async for` ended normally and the prefix was treated
  as the whole answer. (The docstring claimed `StreamTimeoutError` would be
  raised; it never was.) It now raises `DisconnectedError`.
- **Streaming sequence gaps were never checked.** `x-protobus-seq` was written
  and never read, so a lost chunk was delivered as a shorter but apparently
  complete stream. Gaps now raise `StreamSequenceError`.

### Fixed: security

- **The message body chose the method.** The handler was resolved as
  `getattr(self, request.method.split(".")[-1])` with nothing checked against
  the `.proto`, the owning service, or the routing key. `getattr` walks the
  whole MRO, so a publisher holding no more than the ordinary right to call the
  service could name `init`, `publish_event`, `cleanup` or `_on_message` and
  reach them; append a segment to redirect dispatch; or name another service's
  method to have the payload parsed under a foreign schema. Dispatch is now
  bound to the service's own contract: the body's method must name this
  service, must agree with the routing key RabbitMQ authorised, must be
  declared in the `.proto` when one is loaded, and must resolve to a member the
  subclass itself implements; the walk stops at `MessageService`.
- Connection URLs are redacted before they reach a log.

### Fixed: hangs

- **A unary RPC used the server's handler budget as the caller's deadline.**
  `MESSAGE_PROCESSING_TIMEOUT` defaults to 600 000 ms, so a call to a service
  that was scaled to zero blocked its caller for ten minutes. Added
  `RPC_CALL_TIMEOUT_MS` (default 30 000 ms) and `RpcTimeoutError`.
- **An undecodable request was retried instead of answered.** `decode_request`
  ran outside any `try`, so a body that did not parse raised a plain exception:
  `is_handled_error()` said `False` and the delivery went through the full
  retry ladder and a DLQ publish while the caller waited out its timeout for a
  reply the retries were never going to produce. It is now answered at once.
  `ProtocolError` and `InvalidMethodError` are `HandledError`s.
- **No AMQP heartbeat was negotiated**, so the interval was whatever RabbitMQ
  proposed (60 s), and a peer that vanished without closing its socket went
  unnoticed for around two minutes while the connection reported itself
  healthy. `AMQP_HEARTBEAT_SECONDS` defaults to 30. A heartbeat already in the
  URL is left alone, `heartbeat=0` included; the rest of the URL is preserved
  byte for byte so a percent-encoded vhost is not re-encoded.
- **The streaming chunk buffer was unbounded.** `StreamBackpressureError` had
  existed since streaming shipped without ever being raised. Bounded by
  `STREAM_MAX_BUFFERED_CHUNKS` (default 256).
- **A broken `.proto` came up looking healthy.** `RunnableService.start` wrapped
  schema registration in a bare `except Exception` and registered an empty
  schema on any failure. Only a genuinely missing `.proto` (the JSON-mode case)
  is tolerated now.

### Added

- Errors: `ProtocolError`, `RpcTimeoutError`, `PublishError`, `UnroutableError`,
  `StreamSequenceError`.
- Config: `RPC_CALL_TIMEOUT_MS`, `AMQP_HEARTBEAT_SECONDS`,
  `STREAM_MAX_BUFFERED_CHUNKS`.
- `Connection.publish()` takes `mandatory` (default `True`).

### Changed

- `MessageHandler` may declare an optional fourth positional parameter and
  receive the routing key the delivery arrived on. Handlers that do not declare
  it are called exactly as before; the arity is resolved once per consumer.
- `InvalidMethodError` is now a `HandledError`, so an unknown method is
  answered rather than retried.
- Tests read their broker URL from `PROTOBUS_TEST_AMQP_URL`. Hardcoding
  `localhost:5672` is a live hazard: anything else bound to loopback 5672 (a
  `kubectl port-forward` to a cluster broker is the usual one) silently takes
  precedence over the local docker-compose container, and the suite then
  declares queues and publishes on shared infrastructure while reporting a
  clean pass.

### Notes

- Tests: 135 pass (55 pre-existing + 80 new), against a real RabbitMQ. Every
  new fix was mutation-checked: the fix was reverted one at a time and the test
  naming it confirmed to fail, 18/18. Two of those reverts stayed green on the
  first attempt and exposed real gaps: the dispatch boundary had to move from
  MessageService to the whole protobus package, and several refusal assertions
  were being satisfied by an incidental TypeError rather than by the guard.
- Routing, publisher confirms, `basic.return` and heartbeat negotiation are
  verified against a real broker in `tests/test_audit_broker.py`; they cannot
  be established with mocks.

## [1.4.1] - 2026-08-19

### Fixed

- **Reconnection leaked AMQP resources without bound.** Every `reconnected`
  event made each listener and dispatcher open a *fresh* channel and drop the
  previous one without closing it, `MessageDispatcher` additionally built a
  brand-new `CallbackListener` (channel + exclusive queue + consumer) per
  reconnect, and nothing ever unregistered a component's connection event
  handlers, so discarded components kept opening channels forever and the
  growth compounded to O(N²) in the number of reconnects. On top of that,
  `Connection._reconnect()` replaced the underlying connection without closing
  the old one or detaching from it; since aio-pika's robust connections
  re-establish themselves, each abandoned connection came back with its
  channels and consumers attached and could start yet another reconnect loop.
  Two Python services drove a shared broker to repeated OOMKills this way
  (199 connections / 30,037 channels, climbing ~260 channels/sec, while the
  broker was flapping). Eight forced disconnects of a single process now hold
  steady at 2 connections / 6 channels / 4 consumers; before this fix the same
  eight reached 100 / 3,002 / 775 and were still climbing.
- **An anonymous queue could not be restored after a reconnect.** Re-setup
  re-declared the queue by its previous broker-generated `amq.gen-*` name,
  which the broker refuses (reserved prefix). Anonymous listeners now always
  ask for a fresh queue, named listeners keep their configured name, and
  direct-exchange listeners re-derive their self-binding, so a callback queue
  survives a reconnect instead of only working because the dispatcher happened
  to rebuild it.

- **Reconnection could deadlock itself under a flapping broker.** `_emit`
  dispatches handlers with `create_task`, so a second `reconnected` arriving
  while the first re-setup was still awaiting a round-trip ran concurrently on
  the same object; interleaved, the two re-setups each left the other's channel
  and consumer behind. Channel setup is now serialised per component.
- **A dispatcher whose callback listener failed to restore reported success.**
  `is_initialized` stays `True` once set, so the dispatcher skipped re-init
  while the callback queue was gone, and every later RPC published `reply_to`
  at a deleted queue and timed out forever. The dispatcher now gates on a new
  `BaseListener.is_ready` and re-drives the listener's `restore()`;
  `publish()` / `publish_streaming()` check readiness too.
- **A hung channel close could block recovery permanently.** Releases run on
  the restore path and are now bounded by `RELEASE_TIMEOUT_S` (5s).
- `close()` now fails pending RPCs and streams instead of leaving callers to
  wait out the full timeout; it detaches the handler that used to do that.
- `_emit` iterates a copy of the handler list, so a handler that unsubscribes
  itself no longer causes the next one to be skipped.
- Handler tasks created by `_emit` are strongly referenced, for the same reason
  the cleanup tasks are: asyncio holds only a weak reference to a running task.
- A connection that was opened but then failed to wire up is released rather
  than abandoned.
- `init()` after `close()` raises instead of silently doing nothing.

### Added

- `Connection.off(event, callback)` (alias `remove_listener`, matching TS
  `protobus`); there was previously no way to unregister an event handler.
  Handlers are detached through `detach_listener()`, which tolerates an
  `IConnection` implemented against 1.4.0 that has no `off()`, so upgrading
  stays drop-in.
- `BaseListener.is_ready` (does it hold usable AMQP objects *right now*, as
  opposed to `is_initialized`) and `BaseListener.restore()`.
- `MessageDispatcher.close()` and `EventDispatcher.close()`, mirroring TS
  v1.1.2. `Context.close()` now calls them before closing the connection.
- `release_amqp_resources()` / `schedule_amqp_release()` in `protobus.connection`:
  best-effort, never-raising release of a channel and its consumer, shared by
  every component that re-creates its channel on reconnection.

### Changed

- **`max_reconnect_attempts` is now an escalation threshold, not a give-up
  point.** The reconnect loop keeps retrying at `max_reconnect_delay_ms` and
  emits the `error` event exactly once when the budget is exhausted. Before
  this release the loop stopped there, which was survivable only because the
  abandoned connection healed itself, i.e. because of the leak. With that leak
  fixed, giving up would leave the process permanently mute after any outage
  longer than the budget (under three minutes on the defaults). Verified
  against a real broker: a 12s outage with a 2-attempt budget never recovered
  before, and recovers now.
- `BaseListener.init()`, `MessageDispatcher.init()` and `EventDispatcher.init()`
  are idempotent, and `_on_reconnected()` is a no-op for a component that was
  never initialized or has been closed (TS parity).

### Notes

- Tests: 82/82 pass (55 existing + 27 new reconnection-leak regression tests).
  The new tests use a counting fake connection and need no broker.
- Version stays in the 1.4.x line deliberately. This is a bug fix; the port has
  not had the security-and-stability audit that TS `protobus` 2.0 represents, so
  a 2.0 here would misrepresent it.
- The Onit services install this from PyPI (`protobus>=1.4.0`), so the fix only
  reaches running pods once 1.4.1 is published.

## [1.4.0] - 2026-06-04

### Added

- **Server-streaming RPC.** Methods declared `rpc foo (Req) returns (stream Chunk)`
  in `.proto` return an `AsyncIterator[Chunk]` on the client (consumed with
  `async for`) and accept an async-generator handler on the server. End-of-stream
  is signaled via the `x-protobus-final` AMQP header, with no `ResponseContainer`
  schema change. See [`docs/advanced/streaming.md`](docs/advanced/streaming.md).
- **Cross-language compatibility.** A TS client (`protobus@1.4.0`) drives a
  Python streaming server identically to a Python client. The chat-path
  topology (API in TS → ChatAgent in Python) is the motivating case and is
  verified by `protobus`'s `test/integration/cross-language.test.ts`.
- New errors: `StreamingError`, `StreamTimeoutError`, `StreamBackpressureError`,
  `StreamClosedError`.
- New config: `STREAM_IDLE_TIMEOUT_MS` env var (default `60000` ms): idle
  timeout between streaming chunks. Streaming calls do NOT use
  `MESSAGE_PROCESSING_TIMEOUT`; a stream may legitimately take far longer
  than any single chunk gap.
- New public API: `Context.publish_streaming_message()`,
  `MessageDispatcher.publish_streaming()`, `MessageFactory.is_streaming_method()`.

### Fixed

- **Version drift between `pyproject.toml` and `protobus/__init__.py`.**
  These had silently disagreed (1.3.2 vs 1.2.1) since an earlier release.
  Both are now aligned at 1.4.0; release scripts should keep them in lockstep.

### Changed

- `MessageHandler` type alias gained an optional `headers` parameter:
  `Callable[[bytes, str, dict], Awaitable[Any]]`. Existing handlers with the
  old 2-arg signature keep working; `headers` has a default value where the
  framework calls handlers.
- Handlers may now return an `AsyncIterator[bytes]` (in addition to
  `Optional[bytes]`) to drive a streaming reply.

### Notes

- Tests: 55/55 pass (44 existing + 11 streaming).
- Requires `protoc` on PATH for descriptor-pool loading (unchanged from prior
  releases). The Homebrew package `protobuf` provides this on macOS.
