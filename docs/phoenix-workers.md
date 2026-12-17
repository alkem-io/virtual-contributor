# Phoenix workers

One container runs one worker from the unified image. `MESSAGING_TRANSPORT`
selects the transport; JetStream is the default and RabbitMQ is kept for legacy
deployments, which set `MESSAGING_TRANSPORT=rabbitmq`. Existing RabbitMQ queue
configuration and the Assistants API path remain available.

## Prerequisites and rollout

These settings require a compatible Core image with invocation admission, the
internal h2c query and ingestion readers, linked snapshot digests, the single
fixed-site website group, and correlated ingestion completions.
Deploy compatible Core and worker images before enabling refresh in the client.
The matching Core producer is required; older per-site website commands and
unprotected registry records are not accepted. The internal listener and Chroma
must stay private. Chroma requires durable storage and an embeddings model
consistent between ingestion and retrieval.

This repository's tests use fake providers and storage ports, plus the pinned
Chroma client against synthetic network streams and a local nonresponding HTTP
peer. They do not verify a live provider, sibling deployment, or account configuration. Operators
must provision prerequisites, migrate configuration and reingest deliberately.
Use an image produced by the release pipeline; this guide does not prescribe a
guessed tag or deploy anything. Production changes follow `develop` → `main`.

## Environment

Every Phoenix worker needs these environment variables:

| Variable | Value or meaning |
| --- | --- |
| `PLUGIN_TYPE` | One value from the worker table below |
| `MESSAGING_TRANSPORT` | `jetstream` (default); `rabbitmq` selects the legacy transport |
| `NATS_URL` | Private NATS connection URL; JetStream stream `ALKEMIO` must exist |
| `CORE_INTERNAL_URL` | Private Core h2c origin, for example `http://core:8081` |
| `LLM_PROVIDER` | Platform provider: `mistral`, `openai`, or `anthropic` |
| `LLM_MODEL` | Platform provider's actual API model identifier; unset uses its default |
| `LLM_API_KEY` | Platform provider key; may be omitted with `LLM_BASE_URL` for a local model |
| `LLM_BASE_URL` | Optional platform model endpoint |

`PIPELINE_TIMEOUT` defaults to 3600 seconds. `LLM_TIMEOUT` defaults to 120 seconds.
`HEALTH_PORT` defaults to 8080 and exposes `/healthz` and `/readyz`. Request keys,
instructions and source documents are fetched from Core; none belong in command
envelopes. Do not copy contributor keys into worker environment variables.

| `PLUGIN_TYPE` | Command subject | Durable | Additional environment |
| --- | --- | --- | --- |
| `generic` | `alkemio.ai.invoke.generic.*` | `vc-engine-generic` | Vector and embedding settings below only when contributors use a graph with a retrieve step |
| `expert` | `alkemio.ai.invoke.expert.*` | `vc-engine-expert` | Vector and embedding settings below |
| `guidance` | `alkemio.ai.invoke.guidance.*` | `vc-engine-guidance` | Vector and embedding settings below |
| `openai-assistant` | `alkemio.ai.invoke.openai_assistant.*` | `vc-engine-openai-assistant` | Own OpenAI key comes from Core's admitted input |
| `ingest-space` | `alkemio.ai.ingest.space.*` | `vc-engine-ingest-space` | Vector and embedding settings below; no GraphQL admin credentials |
| `ingest-website` | `alkemio.ai.ingest.website.*` | `vc-engine-ingest-website` | Vector and embedding settings below; optional `PROCESS_PAGES_LIMIT` |

The workshop is the graph in
[`docs/prompt-graphs/workshop-design.json`](prompt-graphs/workshop-design.json)
saved on a generic contributor.

For every worker that ingests or retrieves, set `VECTOR_DB_HOST`,
`VECTOR_DB_PORT` (default 8765), `EMBEDDINGS_API_KEY`, `EMBEDDINGS_ENDPOINT`, and
`EMBEDDINGS_MODEL_NAME`. `EMBEDDINGS_ENDPOINT` is the OpenAI-compatible embedding
API base URL. Optional `VECTOR_DB_CREDENTIALS` configures Chroma authentication.
Use the same Chroma instance, embedding model and dimensions for paired workers.

Ingestion uses the existing `CHUNK_SIZE`, `CHUNK_OVERLAP`, `INGEST_BATCH_SIZE`,
`SUMMARY_LENGTH`, `SUMMARIZE_ENABLED` and `SUMMARIZE_CONCURRENCY` settings.
The space defaults are 2500/300 characters for chunk size/overlap; website defaults
are 2000/400. Summary and BoK LLM overrides retain their documented
`SUMMARIZE_LLM_*` and `BOK_LLM_*` environment names. `PROCESS_PAGES_LIMIT` defaults
to 20 and must be positive: an incomplete website crawl fails without pruning.
Set an appropriate bounded limit before an operator refreshes a larger site.
The RabbitMQ website worker keeps its fixed 20 pages whatever this is set to,
because a shorter legacy crawl prunes the pages it no longer returns.

## Worker diagnostics

With `MESSAGING_TRANSPORT=jetstream`, stdout contains JSON operational events:
`timestamp`, a fixed `level`, and an allowlisted `event`. The optional
`plugin_type` must be a known worker role; `correlation_id`, when supplied, must
be a canonical lowercase UUID. Failure events also carry `reason`, a single
value from the closed vocabulary in `core/failure_reason.py`:

| Reason | Meaning |
| --- | --- |
| `provider_auth` | The provider rejected the credential (HTTP 401 or 403). |
| `provider_rate_limit` | The provider rate-limited the call (HTTP 429). |
| `provider_error` | Any other provider 4xx/5xx or malformed/incomplete response. |
| `timeout` | A provider, store or operation timed out. |
| `configuration` | Missing key, an assistant id needing migration, a refused model id, or a missing required setting. |
| `knowledge_unavailable` | No selected index, a retrieval or embedding failure, or a stale linked snapshot. |
| `core_unavailable` | The admitted input could not be read from Core. |
| `internal` | Everything else. |

The reason is decided from the exception type and HTTP status only; no
provider message, key, source text or history can influence it. A value outside
the vocabulary is never serialized. Every `invocation_failed` event carries a
reason, as do ingestion pipeline step failures and failed Core admission events.
No other record fields are serialized.

The central allowlist in `core/logging.py` covers startup, readiness, shutdown,
admission and completion retries, index ownership and pipeline failures. Nested
plugin and library warnings/errors retain `diagnostic_warning` or
`diagnostic_failure` when no specific category applies. Other unrecognized
messages are omitted. Existing library handlers are routed through this boundary
at startup. Arguments, logger names, exception types/messages, causes, stacks,
configuration values and content are never formatted. A failed handler result
also emits `invocation_failed`; an escaping startup/runtime error emits a safe
failure event and exits with status 1. A record that cannot be written to stdout
is dropped; the standard library's report of the raw message and arguments to
stderr is disabled for this sink. RabbitMQ keeps its existing logging format.

## Query configuration

The existing version 1 query envelope is unchanged. The worker validates the
admitted `engine`, `operation=query`, and up to 20 chronological `history` turns
with `role=human|assistant` and string `content`. Core owns conversation admission,
chain isolation, redaction and reset filtering. The current question is passed
separately once. For linked spaces, Core recomputes `knowledgeRevision` from the
exact complete current public snapshot on each query and retry. It is a required
lowercase 64-hex digest in that private input. Owned knowledge, website guidance,
no-knowledge and unrelated queries omit it. The worker compares it with the
published generation's pinned digest before invoking any query handler, graph,
retrieval, model, embedding, summarizer or plugin. Missing on one side or unequal
values fail through an ordinary failed completion, without returning stale data
or treating the mismatch as empty. The digest is private publication metadata;
it is excluded from event serialization and representation and never sent to
models, clients or logs. Before any generation has been published, the documented
empty-knowledge behavior still applies.

Generic sends the full admitted history to the final model on
Phoenix; RabbitMQ keeps its existing condensation path.

`externalConfig.model` uses provider API identifiers such as `gpt-6-luna`.
An own `externalConfig.apiKey` selects OpenAI for generic queries; with no model
it uses `gpt-6-luna`. With no own key, the platform model is used and the
contributor's OpenAI model option is ignored. Enum-style model labels are rejected
before an own-key provider call.

Phoenix `openai-assistant` uses the Responses API. Core supplies the saved
`config.prompts` as `prompt`, the model and key in `externalConfig`, and local
history. Instructions are inline; no remote thread or assistant object is used,
and the request sets `store=false`. A nonempty saved `assistantId` fails rather
than changing personas. A manager must explicitly clear the retired identifier,
save the intended instructions and model, and verify the migrated contributor.
No account or stored configuration is automatically changed by the worker.

For a workshop contributor, save the public
[`prompt-graphs/workshop-design.json`](prompt-graphs/workshop-design.json) object
as `config.prompt_graph` in Core on a `generic` contributor. Core must serve it
as `promptGraph` on every invocation, together with `bodyOfKnowledgeID` for the
workshop knowledge. The deployed container does not read a local graph file.
The unified graph runtime asks for missing workshop facts, then retrieves from
`{bodyOfKnowledgeID}-knowledge` to generate or refine the design. Later turns
supply the preceding conversation and design through local history. There is no
dependency on a legacy private service.

Query completions remain on `alkemio.ai.engine.completion` with the original
invocation/message identifiers and response threading fields. A failed or empty
answer reports `failed=true`. Publication must be confirmed before command ack.

Expert and guidance preserve a nonblank answer verbatim and append presentable
retrieval references to the plain text `body` in this form:

```text
The answer.

Sources:
Space overview
Launch plan
Getting started — https://welcome.alkem.io/docs/start
```

Expert displays only the explicit retrieved `title` for space and owned content;
identifiers, source fields and fallback labels never supply a title. Guidance may
also display an actual retrieved HTTPS URL on `alkem.io`, `welcome.alkem.io` or
`www.alkemio.org`, including a URL without a title. URLs are never fetched or
reconstructed for display. Other origins, credentials, ports, query strings,
fragments, encoded or unsafe URL characters, hidden segments and
`internal`/`private` path segments stay out; URLs over 512 characters are omitted.
A safe title can remain when its URL is omitted.

Both workers use the same plain text title contract. HTML entities are decoded
and spaces collapsed. Numeric labels and comparisons use typographic angle
brackets, so `R&D <2026>` appears as `R&D ‹2026›`. The full title is checked
before truncation. Markup,
controls, hidden characters, URI-like values, private paths, credential
assignments and obvious identifier labels stay out. Equality with any document
ID or locator is checked using decoded entities, collapsed spaces, Unicode NFC
and case folding, both before and after bracketed notes become parentheses.
An explicit title associated with a separate document ID or an absolute HTTPS
page on an approved origin has its own meaning. Slash punctuation does not depend
on acronym spelling or capitalization. Titles such as `CI/CD`, `I/O`,
`Design A = B` and `Research | Development` survive, including further
punctuation such as `CI/CD/QA`, `CI/CD.` and `Design A=B`. Absolute paths,
dot-prefixed segments and private/internal paths remain excluded. Unattached ambiguous
slash pairs such as `Source(title="CI/CD")` still fail closed; existing
unambiguous display forms remain supported. Underscores within words are plain
text; underscore emphasis is omitted. `Launch [draft]` becomes `Launch (draft)`.

References retain retrieval order and stop at ten. Expert groups chunks by stable
document ID without displaying it. Guidance groups matching public URLs, keeping
query strings private even when they distinguish pages. Distinct documents or
pages sharing a title receive disambiguating labels when no displayed URL
distinguishes them. Without an identifier, repeated titles are compared
case-insensitively. Each rendered title is limited to 160 characters, including
any suffix or ellipsis.
Only the reference appendix is bounded and validated; the original answer is
unchanged. No heading is added without a presentable reference, and references
never turn a blank answer into success. Generic, assistant and workshop bodies
are unchanged, as are completion identifiers and threading fields.

## Refresh wire contract

The ingestion command kinds are `ai.ingest.space` and `ai.ingest.website`.
Each envelope contains `v:1`, its `kind`, `aggregate_id` (agent UUID), and
`payload` with `invocation_id` and `agent_id` UUID strings. Sources are selected
by Core, never from a command URL. The worker reads
`GET /internal/ai/ingestions/{invocation}?agent_id={agent}` over h2c. A 404 is stale
and acknowledged without executing a plugin; temporary HTTP failures use the
bounded admission retry policy below.

The reader must return a complete authorized snapshot, failing rather than
truncating or omitting unread content. The worker bounds snapshots to 16 MiB and
10,000 unique documents and rejects malformed or partial-marked input. Space and
owned knowledge snapshots contain `personaId`, `purpose: "knowledge"`,
`type: "space"|"knowledge_base"`, `bodyOfKnowledgeId`, and a required `documents`
array of `{id,title,content,source,type}` strings. Linked `type: "space"` also
requires `knowledgeRevision`, the lowercase 64-hex digest of that complete public
snapshot. `type: "knowledge_base"` must omit it. The worker pins the digest and
active generation in the same activation CAS; staging, failure and supersession
cannot update the active digest. An approved successful refresh advances both.
An empty complete array removes obsolete content. Documents run through the existing pipeline without a legacy
GraphQL login or arbitrary source fetches.

One `ai.ingest.website` command refreshes guidance as an indivisible group. Its
private input contains exactly `personaId`, `purpose: "knowledge"`,
`type: "website"`, and this required `baseUrls` list in this order:

```json
["https://alkem.io", "https://welcome.alkem.io", "https://www.alkemio.org"]
```

Missing, duplicate, reordered, substitute or noncanonical URLs (including trailing
slashes) are rejected before work. Each site runs once through the existing site
pipeline within one shared handler budget, with complete-crawl enforcement. The
crawler retains shared destination and redirect checks. A refused page, transport
failure, page-limit truncation or any member pipeline failure fails the entire
refresh, leaving the last complete three-site set visible. One successful CAS
activates all three sites together; one terminal completion covers the command.
Legacy RabbitMQ models and direct per-site plugin calls retain their contracts.

Space collections are `{bodyOfKnowledgeId}-knowledge`, matching expert and graph
retrieval. Website collections are `alkem.io-knowledge`,
`welcome.alkem.io-knowledge` and `www.alkemio.org-knowledge`, matching guidance.
Each Phoenix delivery builds a complete replacement in isolation. Updates and
removals become visible together only after successful activation; failure leaves
the previous active snapshot visible. Deduplication within an ingestion and the
legacy RabbitMQ pipeline remain available.

Ingestion publishes only `{v:1,invocation_id,agent_id,failed:boolean}` to
`alkemio.ai.ingest.completion` and waits for confirmation before ack. Failed
publication retries. Core correlates operation, agent and job and owns the
idempotent completion timestamp. Ingestion never publishes a chat reply.

## Delivery ownership and limits

The durable consumer retains its 30-second acknowledgement wait. While admitting
Core input, running the handler, publishing and settling, the worker renews every
10 seconds. Each renewal sends `in_progress` and requires a NATS PING/PONG flush
within five seconds, bounding both client buffering and confirmation. Fast
commands do not wait for an initial renewal round trip.

Core query and ingestion admission each have a fixed 30-second total elapsed-time
budget, covering connection establishment, response headers, status checking and
the entire response body. The existing 10-second HTTP inactivity timeout and
16 MiB ingestion snapshot limit still apply. The admission budget is separate
from the configured handler/pipeline timeout, so a short pipeline budget does not
shrink the time allowed to transfer a complete snapshot. A continuously
progressing response cannot extend admission: expiry closes the response.

For both queries and ingestion, a failed or timed-out Core GET uses the actual
JetStream `metadata.num_delivered` count from pinned nats-py. Failed admissions
on deliveries 1–4 request negative acknowledgements delayed by 2, 4, 8 and
16 seconds respectively. A failed admission on delivery 5 or later publishes only
`{v:1,invocation_id,message_id,failed:true}` for queries or
`{v:1,invocation_id,agent_id,failed:true}` for ingestion, using the command's
original correlation identifiers. No customer data enters this failure or its
exhaustion log. No index generation is claimed, handler run, index written or
success reported for failed admission. Worker-detected malformed or over-limit
ingestion snapshots still fail immediately; temporary read failures use the retry
policy.
A 404 remains stale or already terminal and is acknowledged without a completion.

The command is acknowledged only after JetStream confirms the failed completion.
An unconfirmed completion publication is separately retriable with a two-second
negative acknowledgement, including after admission retries are exhausted. The
next delivery rechecks Core; it can complete a healthy admitted job, retry failure
publication or acknowledge a stale 404. Core must accept correlated failed
completions for both pending and running jobs before deploying this policy.
Renewal remains active through admission, cancellation cleanup and settlement,
then finishes before the next delivery. There is no renewal-count cap on a
healthy admitted handler. Caller cancellation still propagates; loss of ownership
prevents settlement and completion.

A disconnect or an unconfirmed renewal permanently loses that delivery locally.
The worker cancels its admission or handler task promptly, prevents it from
starting further completion publications or ack/nak/term operations, and awaits
its cancellation cleanup before fetching again. Reconnecting does not restore
ownership of the obsolete task; the NATS client reconnects and the worker keeps
fetching. A successor can retry the admitted command. Normal shutdown allows the
active delivery its existing 30-second grace period, then cancels it. Pipeline
timeouts still drain mutations already started before reporting failure while
the delivery remains owned. Renewal continues during normal draining.

Phoenix Chroma synchronous operations have a 60-second absolute deadline, shared
across collection preparation, internal preflight, complete response consumption, up to
three attempts and their 1- and 2-second backoffs. Client identity/tenant/database
validation shares its own 60-second startup budget. Connect and pool acquisition
also retain 5-second limits; read and write inactivity retain 30-second limits.
A peer sending an incomplete body continuously cannot extend the total deadline.
No deployment setting or embedding-provider/factory argument is added. The built-in
store selects this HTTP transport and operation budget only for JetStream, with
or without tracing. Direct `ChromaDBAdapter` users retain these Phoenix bounds.

The synchronous client uses an interruptible async HTTP transport on one owned
loop per session. Read cancellation returns promptly and interrupts its HTTP
request. An admitted mutation drains through repeated cancellation until it
settles or the original hard deadline expires. Cancellation prevents subsequent
HTTP submissions from preparation or preflight. Deadline expiry interrupts active
HTTP work and reports failure; neither expiry nor cancellation can retry or
report successful ingestion, so pipeline error gates skip orphan cleanup.
Successful earlier batches remain in the isolated staging generation until
cleanup. Phoenix readers continue using the preceding published version. Session/client close cancels active
requests, closes connections and joins the owned loop; process exit also closes
owned transports. Synchronous callables use at most 32 daemon workers with no
waiting queue; platform DNS resolution has a
separate four-worker bound. A stuck callable or libc resolver cannot block the
operation deadline or process exit, and exhausted capacity rejects new work
without accumulating threads. DNS workers release their slots when libc returns.

Phoenix `/readyz` includes the built-in Chroma dependency, even with tracing.
A failed HTTP request or an interrupted request still in flight makes it unready;
a late response to an interrupted request does not establish health. Subsequent
successful requests can restore readiness. This is observation of actual requests,
not an active health poll, so an idle failed dependency remains unready until new
work succeeds. `/healthz` remains a process-liveness check. Custom knowledge-store
factories retain their existing API and own their transport behavior; the built-in
Chroma readiness check applies to Chroma adapters.

The compatibility boundary checks the pinned FastAPI/httpx session layout and
fails startup clearly if it cannot install the bounded transport. It keeps Chroma
authentication, TLS verification, connection limits and the existing embedding
provider. It does not patch third-party modules globally. A pinned-client upgrade
must pass the transport tests before release.

A server may still finish a submitted Chroma request after a disconnect or a
timeout. The deadline bounds how long the worker waits. Versioned publication
isolates the delayed write from the active collection. NATS completion delivery
remains at least once. There is no transaction spanning Core, NATS and Chroma.

Keep the pod termination grace period long enough for both the 30-second
delivery grace and the remaining Chroma deadline. The staged deployment allows
120 seconds for ingestion. On forced termination, wait for redelivery and check
the published version before acting on an interrupted refresh.

Before release, run the workspace verification with disposable JetStream
and Chroma. Cover delayed writes over redelivery, cleanup with a pinned reader,
both storage restarts, shutdown during a write, read cancellation and recovery
after a stalled or slowly progressing HTTP response.

## Legacy RabbitMQ compatibility

The legacy `MESSAGING_TRANSPORT=rabbitmq` built-in store retains the original
`chromadb.HttpClient(host=..., port=..., settings=...)` configuration, including
optional token authentication. It uses the client's original timeout behavior,
`asyncio.to_thread` calls, three attempts and uncapped 1- and 2-second retry
backoffs. Deterministic validation failures are not retried; JSON decoding and
other transient failures retain their retries. Query-derived errors retain their
log redaction. The Phoenix HTTP transport, absolute operation deadline, mutation
draining and readiness observation are not installed on this path. Custom store
factory signatures and RabbitMQ delivery behavior are unchanged.

RabbitMQ reads and writes continue to use their existing unversioned collections.
This release requires no collection migration, NATS access, coordinated reader
cutover, new permissions, server-side support or additional dependency for those
deployments. It adds no Phoenix deadline that could abandon an outstanding legacy
write and allow a replacement refresh to run while that write remains in flight.

Unversioned AMQP operations retain their preexisting limitations: a refresh can
expose partial changes, and cancellation of a `to_thread` waiter, connection loss
or process termination cannot undo a write already accepted by Chroma. The server
may finish it later and stale content can become visible in the shared collection.
The legacy path provides no atomic publication or fencing guarantee. Phoenix
bounds the worker's wait and isolates each attempt in a separate physical
collection; its version registry controls which complete generation readers see.
Neither transport can roll back a submitted server write through cancellation.

## Versioned Phoenix knowledge storage

Phoenix workers now also require KV access on the **existing NATS JetStream
server**, with its durable file store. No new server, schema or provider is
required. Startup opens or creates `VC_INDEX_VERSIONS`, backed by
`KV_VC_INDEX_VERSIONS`: file storage, one replica (matching local ALKEMIO), one
revision per key, no TTL and a 16 MiB bucket limit. Provision account permissions
for the KV stream management, lookup and compare-and-swap subjects in addition
to the existing ALKEMIO command, renewal and completion permissions. Startup
creation races are handled by reopening the bucket; broker failures fail startup
or defer a delivery instead of permitting an unowned write. Capacity exhaustion
also refuses progress; monitor NATS storage and worker cleanup warnings.

The KV values contain opaque source hashes, generation identifiers, ordered
stream-sequence/delivery-count tokens and expiring reader/writer leases. They
also contain the linked active snapshot digest (or explicit null for an owned
source or the website group). They contain no documents, prompts, model
credentials or secrets. Records missing this revision field fail closed; readers
and writers never downgrade to the previous unprotected record format. Preserve
the bucket across worker restarts. Do not expire, delete or manually rewind source keys.

Every admitted ingestion first claims its logical source with an expected KV
revision. Guidance uses the stable reserved source `__phoenix_guidance_websites__`
for the entire fixed-site set. Ordering uses the ALKEMIO message's
`metadata.sequence.stream` and
`metadata.num_delivered` from pinned nats-py; a newer message outranks any
redelivery of an older message. Every winning delivery gets a unique physical
`vcv1-...` generation. Space and owned knowledge use that physical collection;
the website group uses three distinct physical collections with fixed `-0`, `-1`
and `-2` suffixes, in the canonical URL order. It never writes the shared logical
collection, the previous active collection, or another delivery's collection. The previous active pointer
stays visible during construction. A successful complete pipeline activates only
its owned generation through another expected-revision update. A successor's
claim fences late activation, even when a submitted CAS acknowledgement was lost.
An indeterminate activation is retained until authoritative KV state resolves it;
local cancellation alone never authorizes deleting that generation.

Logical identity stays `{bodyOfKnowledgeId}-knowledge` for space/owned knowledge
and the three fixed public website names above for guidance. Physical names do
not reach clients or prompts. Each complete query handler pins its allowed
sources before running: expert (flat, scoped and lexical), guidance's three
sites, generic retrieval and the saved workshop graph on the generic role all
use the same adapter boundary. Each guidance query pins one matching group generation and one
reader token for all three sites. An empty site remains empty in that generation;
no data is copied and no query input is remapped to another logical source.
Graph-supplied names cannot select other sources or staging generations. The mapping is task-local, including parallel retrieval arms; no
process-global request mapping is used. RabbitMQ reads and writes retain their
existing collection behavior.

A source without a published generation returns empty knowledge, including when
an old unversioned collection still exists. Reingest to initialize it. Invalid
metadata and failed lookups fail the invocation before its handler runs; they
never fall back to unversioned content. A failed refresh preserves its preceding
active snapshot. A successful empty refresh publishes an empty generation and
makes old content and derived summaries unreadable to subsequent calls. Calls
already pinned to the preceding generation finish consistently against it.
Each replacement rebuilds the full snapshot, so embedding/summarization cost is
per refresh rather than deduplicated against the preceding generation.

Only the existing `ingest-space` worker schedules reclamation, every 60 seconds.
It is the required shared cleanup owner for all physical versions in this store,
including website staging and superseded sets. Keep it running against the same
Chroma store and `VC_INDEX_VERSIONS` bucket as the other workers, even for website
refreshes. No additional worker, bucket, election, configuration, grant or
migration is required. Query workers still acquire and release reader leases.
Production registers its Chroma adapter at startup; direct four-argument
`JetStreamEngine` users register the adapter automatically on its first scoped
operation. Sweeps use bounded pagination and CAS checks to protect the active
generation, the current writer and pinned readers. Only exact `-0`, `-1` and `-2`
suffixes on generations of the reserved website group are recognized as members;
cleanup checks each member against its base generation's order and protection.
Reader and writer leases last the handler timeout plus 60 seconds of grace; keep worker clocks
synchronized within that grace. Handler read scopes enforce their own monotonic
deadline. Crashed readers expire; an expired abandoned writer must be retired by
CAS before its collection can be deleted. Superseded generations cannot become
active again, so a delayed deletion cannot remove a newer generation. Repeated
listing also removes abandoned collections recreated by late accepted writes.
The ordinary ingest orphan cleanup operates only inside its staging collection.

If Chroma or KV is unavailable, sweeps emit `index_cleanup_retry` and retry on
the next interval. Failed deletion leaves extra isolated data, never deletion
authority over the active snapshot. Restore service, check NATS storage capacity
and permissions, and allow sweeps to converge before manually removing data. A
missing registry record is never deletion authority over an orphaned collection.
Neither is a record the worker cannot read, such as one in an earlier format:
the sweep emits `index_cleanup_retry`, keeps that source's collections and
continues with the rest of the page until an operator repairs the record.

For a named unused source, internal operator maintenance can use
`await versions.published(logical)` for a dry read, then
`await versions.retire(logical, expected_generation, through_sequence)`. Only a
canonical lowercase UUID followed by `-knowledge` (owned or space), or the whole
`__phoenix_guidance_websites__` group, is accepted. Individual website or arbitrary
collection names are refused. The workspace owner's external procedure must pause
affected producers, drain work, independently confirm through a read-only Core
check that no contributor references the source, obtain explicit confirmation of
the exact published generation, and supply the positive integer inclusive last
sequence from the durable `ALKEMIO` stream, at least the recorded source sequence.
These methods do not establish authorization or check Core references themselves.

Retirement uses one expected-revision CAS, clears the active pointer, digest,
published owner and expiry, and preserves every reader. A published owner equal
to the active generation is normal; any competing owner, even expired, refuses
retirement. Missing/corrupt state, stale confirmation, an older sequence or a CAS
race fails closed. Stop and recheck the external procedure on an error, including
an uncertain CAS acknowledgement; there is no blind retry. The retained record's
order becomes `[through_sequence + 1, 0]`: every delivery through the supplied
sequence is obsolete, while `(through_sequence + 1, 1)` can claim later only after
independent re-approval. Keep this boundary and the durable sequence state intact.
No collection or registry key is removed by maintenance. Existing bounded cleanup
reclaims retired generations after readers drain or expire. There is no endpoint,
schedule or automatic retirement on contributor removal or selection change;
backup erasure is outside this primitive.

Back up NATS KV/ALKEMIO and Chroma together. For recovery from a lost or inconsistent
store: stop all Phoenix query/ingest workers, restore a consistent pair of stores
and delivery sequence state, then restart and verify reads and a refresh. If a
consistent restore is unavailable, pause affected workers and involve the
environment operator. Preserve the existing stores. Rebuild from authorized
Core snapshots in a fresh coordinated environment and verify the resulting
selection before resuming queries. Never point KV at a guessed old collection or
restore KV/ALKEMIO independently while writers run: generation ordering and active
pointers are part of the backup. Legacy unversioned content is never a Phoenix
recovery fallback. Any final removal of archived or legacy collections is an
operator action. Roll out compatible readers and writers before refresh, then
reingest; production still promotes only through `develop` → `main`.

## Local verification

Install project dependencies in a local `.venv` and have Node.js on `PATH`
when running pyright. Run without live providers or shared services:

```bash
.venv/bin/python -m pytest --cov=core --cov=plugins --cov-fail-under=80
.venv/bin/ruff check core/ plugins/ tests/ main.py
.venv/bin/pyright core/ plugins/
```

The focused transport regression uses the pinned client and a loopback peer
that accepts a request and never responds. It uses a 50 ms transport wait and
asserts timeout/cancellation settles before releasing the peer, including actual
upsert, delete and read requests. An additional loopback peer dribbles an
incomplete HTTP body past a short total budget without reaching the inactivity
threshold. Tests prove deadline expiry,
repeated cancellation, socket release and later healthy recovery. Container/config
binding tests also hold submitted writes beyond a simulated short Phoenix deadline: RabbitMQ keeps waiting until release, while Phoenix
fails within its budget, both with and without tracing. They verify the original
legacy client settings, retry backoff, redaction and cancellation semantics.
Event-controlled checks cover preparation, preflight, DNS, bounded stuck workers,
loop shutdown and process exit. Synthetic httpcore streams also verify connect, read and write
waits; a saturated real httpcore pool verifies pool acquisition.
If the sandbox forbids listening sockets, only the loopback cases skip. Run these
on a host with loopback sockets enabled (no Chroma server or credentials needed):

```bash
.venv/bin/python -m pytest tests/core/adapters/test_chroma{_http,_deadline}.py -q -rs
```

All loopback cases must pass, with no socket-permission skips. The route,
bootstrap, Responses, workshop and ingestion worker tests cover the remaining
worker-side contracts with fake ports. After sibling images are
available, operators must verify wire admission, refresh success/failure, known
answers, update/removal and isolation one workload at a time, then enable refresh
in the client. Live provider checks and reingestion require operator action.
