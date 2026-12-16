# Architecture

## Wire contracts

The typed model holds ordered content parts, correlation IDs, optional function definitions, a JSON Schema output format, generation controls, and portable text history. Encoders map this data to one caller API. Adding a canonical input field requires each encoder to map or explicitly reject it. Anthropic puts leading system blocks at the top level and requires a token cap. OpenAI Chat stores function arguments in a JSON string. Responses splits calls and results into typed items. The Anthropic schema adapter uses the schema itself and has no wire field for the canonical schema label.

Decoders preserve native finish reasons alongside canonical reasons and normalize usage. SSE parsing handles multi-line data, missing terminators, event errors, indexed tool delta assembly, and Responses output-item registration and terminal consistency. The runner checks a fixture trace independently of the ingress encoder. The trace endpoint stores up to 512 correlations and 20 upstream requests per correlation in process memory. Only fixtures expose this endpoint. Each run uses fresh marker IDs. Fixture data is synthetic.

Schema validation establishes conformance to the contract exercised by a case. Model reasoning, intent, and semantic equivalence are outside that measurement.

## Sessions and compaction

Redis stores a session's revision, fixed TTL, canonical history, metadata, and an operator-supplied map of previous response IDs scoped to deployment. Use a key such as `openai/staging/responses/model-alias` for provider-owned IDs. The API accepts revisions and an idempotency key on updates. Redis WATCH and MULTI commit the session and replay snapshot together. The same key and body return the original operation result while the session exists. A new operation against a stale revision receives HTTP 409. A restarted process recovers state from Redis. Durable recovery after Redis restarts depends on AOF and its filesystem.

The fallback keeps leading instruction content, recent user turns, associated calls and results, and outstanding calls. A long-running unresolved tool exchange can force a larger window. The API rejects histories above its hard size limits. The fallback deliberately drops older text, so facts in that text may be unavailable to following requests. The caller supplies the resulting transcript for replay and explicitly chooses between that transcript and a provider-owned previous-response chain. The lab stores the scoped IDs and leaves native continuation decisions to the caller.

OpenAI standalone compaction replays the entire returned window including opaque encrypted content. Anthropic on-demand compaction replays the signed block using the same beta header. The application-level history trimmer makes zero provider calls. [OpenAI compaction](https://developers.openai.com/api/docs/guides/compaction), [Anthropic on-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)

## Runs and application batches

PostgreSQL stores reports and batches under an Alembic-managed schema. Redis sends bounded worker wakeups. The database is authoritative, and periodic polling recovers jobs after a missed wakeup or Redis failure. A worker claims queued or lease-expired jobs with `FOR UPDATE SKIP LOCKED`. Each item is checkpointed with a claim token and renews the lease. A stale worker cannot overwrite a newer claim. A recovered worker skips checkpointed items. A probe may be sent twice if the process dies after making the call and before checkpointing it. Claims are retried up to three times.

Batch submissions use a unique idempotency key and request fingerprint. Cancellation fences the worker durably and preserves checkpointed results. An already submitted provider request may continue until its deadline. Items use caller-supplied IDs, and batch retrieval returns an entry for each completed check or per-item validation error. Native batches are a separate probe client and use provider-managed job IDs and statuses.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Lab API
    participant P as PostgreSQL
    participant Q as Redis
    participant W as Worker
    C->>A: Submit batch with idempotency key
    A->>P: Store queued batch
    A->>Q: Publish wakeup
    A-->>C: Batch ID
    Q-->>W: Wake worker
    W->>P: Claim with expiring token
    W->>W: Execute case against LiteLLM
    W->>P: Checkpoint item if token is current
    C->>A: Poll batch
    A->>P: Read status and results
    A-->>C: Correlated observations
```

## Reliability and metrics

Requests use bounded probe concurrency, an end-to-end attempt deadline, and configurable retry counts and capped delays. The default is one attempt. With retries enabled, attempts can repeat provider work. SDK retries apply to reads and replayable writes with idempotency keys. A per-provider-route circuit breaker is available for programmatic transport use. The default fixture configuration exercises LiteLLM's configured fallback independently.

The API exposes Prometheus counters for attempts, compatibility outcomes, token usage, and Redis lookup results, plus an end-to-end probe histogram. The benchmark reports measured percentiles using paired direct and gateway requests. Telemetered labels are bounded, and structured probe logs include request ID, case, duration, and outcome. The API uses a single Lab key and is intended as a loopback developer control plane.
