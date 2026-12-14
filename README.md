# Assignment 4 — Data pipeline and scale

**Name:** Tina Dallal · **Campus:** Segovia

A support-ticket pipeline built on Azure's managed services, **with no keys anywhere**. Ticket
documents land in Blob Storage. An Azure Function picks each one up, extracts structured
fields and asks **Azure OpenAI (in Azure AI Foundry)** to classify it (category, sentiment,
priority, a one-line summary and the language). It stores the result in **Cosmos DB**, and an
HTTP API serves queries. Every hop authenticates with the Function App's **managed identity**.
The storage account, the Cosmos DB account and the AI resource all have key authentication
switched off.

## Architecture

```mermaid
flowchart LR
    U[Upload<br/>tools/upload.sh<br/>Entra ID login] -->|ticket JSON| B[(Blob Storage<br/>incoming/ · Hot<br/>shared keys OFF)]
    B -->|BlobCreated| EG[Event Grid]
    EG -->|webhook| I[ingest<br/>Function, Flex Consumption]
    I -->|1 parse + validate| I
    I -->|2 classify · Entra token<br/>429 → Retry-After backoff| AI[Azure OpenAI<br/>gpt-4.1-mini · 1K TPM<br/>local auth OFF]
    I -->|3 upsert · pk /customerId| C[(Cosmos DB serverless<br/>support/tickets<br/>local auth OFF)]
    T[retry_pending<br/>timer, every 5 min] -->|ai_status = pending| C
    T -->|re-classify| AI
    Q[Client] -->|GET /api/tickets…<br/>function key| API[get_ticket / list_tickets]
    API -->|point read / query| C
    LC[Lifecycle rule] -.->|30 d Cool · 180 d Archive · 730 d delete| B
```

In words: **ingest** never loses a ticket because the model failed. Deterministic fields are
extracted first, so the ticket is stored and queryable even if classification fails; it is
then marked `ai_status = "pending"` and **retry_pending** finishes the job later. The **query
API never calls the model**, so readers never wait for it.

| Piece | Resource | Why this one |
|:--|:--|:--|
| Documents | Storage account `stcca4…`, container `incoming`, Hot tier | Durable, cheap, and a native Event Grid source |
| Compute | Function App on Flex Consumption, Python 3.12, system-assigned identity | Event-driven, scales to zero (Assignment 2) |
| AI | Azure AI Foundry (`AIServices`) resource, `gpt-4.1-mini` GlobalStandard deployment `triage` | A small, cheap model is enough for 5-way triage. `gpt-4o-mini` has **0 quota** on this subscription ([`evidence/ai-quota.txt`](evidence/ai-quota.txt)) |
| Database | Cosmos DB for NoSQL, **serverless**, database `support`, container `tickets`, partition key `/customerId` | Pay per request while small. Schema-free JSON fits a model's output |

## Run it

Prerequisites: Azure CLI (logged in), Azure Functions Core Tools v4, Python 3.12.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q tests                 # 12 tests: extraction + the AI failure handling

OWNER=<you> ./infra/deploy.sh             # ~10 min; everything below is keyless
tools/upload.sh data/tickets/T-00001.json # one document, with your Entra ID login
tools/query.sh "tickets/c-0008/T-00001"                  # point read
tools/query.sh "tickets?customer=c-0008"                 # a customer's history
tools/query.sh "tickets?category=billing&sentiment=negative"   # dashboard query (cross-partition)
tools/burst.sh 30                         # rate-limit test
./infra/teardown.sh                       # delete the resource group
```

[`infra/deploy.sh`](infra/deploy.sh) creates everything and is safe to re-run. It writes the
resource *names* to `infra/.env.deployed` (git-ignored), which the `tools/` read. App
settings hold only endpoints and names: `AzureWebJobsStorage__accountName`,
`DataStorage__blobServiceUri`, `COSMOS_ENDPOINT`, `AI_ENDPOINT`… (listed in
[`evidence/keyless.txt`](evidence/keyless.txt)).

**Local development** uses the same code with *your* identity: copy
`local.settings.example.json` to `local.settings.json`, fill in the endpoints, give yourself
the same data roles, and `DefaultAzureCredential` picks up `az login`. There is no Cosmos DB
or Event Grid emulator in this setup, so the blob trigger is exercised in Azure. The
extraction and AI-handling logic is unit-tested offline: `tests/` uses a fake AI service
and a fake clock.

## Part A — Store and query

### Managed identity, everywhere it is supported

| Hop | How it authenticates | Role, at the narrowest scope |
|:--|:--|:--|
| Function host's own storage (`AzureWebJobsStorage`) | MI (`__accountName` + `__credential=managedidentity`) | Blob Data Owner, Queue + Table Data Contributor on the account |
| Deployment package upload | MI (`--deployment-storage-auth-type SystemAssignedIdentity`) | Blob Data Contributor |
| Blob trigger (`DataStorage` connection) | MI (`__blobServiceUri`, `__queueServiceUri`) | same |
| Cosmos DB | MI via `DefaultAzureCredential` | **Cosmos DB Built-in Data Contributor** (Cosmos's own RBAC) |
| Azure OpenAI | MI, Entra token for `https://cognitiveservices.azure.com/.default` | **Cognitive Services OpenAI User** on the AI resource only |
| Me, uploading and inspecting | My Entra ID login (`--auth-mode login`) | Blob Data Contributor; Cosmos Data Contributor |

The services have keys switched off, not merely unused: `allowSharedKeyAccess: false`,
`disableLocalAuth: true` on Cosmos and on the AI resource. A key-based call is refused with
`KeyBasedAuthenticationNotPermitted` ([`evidence/keyless.txt`](evidence/keyless.txt)).

Getting the Flex app fully keyless took two attempts. `az functionapp create` writes a key-based
`DEPLOYMENT_STORAGE_CONNECTION_STRING`, and switching it to the identity *after* creation
left the deployment service still trying the key (`BlobUploadFailedException: Key based
authentication is not permitted`). Creating the app with
`--deployment-storage-auth-type SystemAssignedIdentity` from the start fixed it.

The one remaining secret is the **function key** on the HTTP query API (`AuthLevel.FUNCTION`).
It authenticates *callers of my API*, not my app to a service. `tools/query.sh` fetches it
at run time and never stores it. In production I would replace it with Entra ID
authentication (Easy Auth) or an API gateway.

### Access tier — Hot, aging to Cool and Archive

Each ticket blob is **written once and read once, within seconds**, by the trigger. After that
it is read only if something has to be re-processed or audited. Prices for France Central,
fetched 13 Dec 2026 ([`evidence/prices.txt`](evidence/prices.txt)):

| Tier | Storage / GB-month | Write / 10K | Read / 10K | Retrieval / GB | Minimum stay |
|:--|--:|--:|--:|--:|:--|
| Hot | $0.0192 | $0.059 | $0.0047 | — | — |
| Cool | $0.0105 | $0.110 | $0.011 | $0.011 | 30 days |
| Archive | $0.0018 | $0.120 | $5.30 (+ hours to rehydrate) | $0.021 | 180 days |

A ticket is about 0.5 KB, so **operations, not capacity, dominate its cost**. One million
tickets is 0.5 GB: storing them a month costs $0.0096 in Hot and $0.0053 in Cool. Writing
and then reading them once costs $5.90 + $0.47 in Hot but $11.00 + $1.10 + retrieval in Cool.
Hot is therefore the right tier on arrival. Cool would *double* the ingest cost to save half
a cent of storage.

The lifecycle rule ([`infra/lifecycle.json`](infra/lifecycle.json)) moves blobs to Cool after
30 days and Archive after 180 (both minimum stays are respected, so there are no early-deletion
charges), and deletes them after 730 days. Beyond 30 days the raw file is kept only for
audit, and nobody needs it back in milliseconds. The database, not the blob, is what
everyone reads.

### Schema and partition key — `/customerId`, chosen from the queries

I wrote the queries down first:

| # | Query | Who, how often | With `/customerId` |
|:--|:--|:--|:--|
| Q1 | Open one ticket: `GET /tickets/{customer}/{id}` | Agents, constantly | **Point read**, 1.00 RU measured |
| Q2 | A customer's history: `?customer=c-0008` | Agents, on every contact | **Single partition** |
| Q3 | Dashboard: `?category=billing&sentiment=negative[&since=…]` | Supervisors, occasionally | **Cross-partition**: fans out to every partition |
| Q4 | `retry_pending`: `ai_status = 'pending'` | Timer, every 5 min | Cross-partition, small and rare |

Q1 and Q2 are the agent's workflow and the bulk of the traffic, and both name the customer.
`/customerId` makes both cheap and keeps every customer's tickets together. Writes also spread
across thousands of customers. The alternatives fail against these queries:

- **`/id`** gives perfect distribution, but Q2 becomes cross-partition.
- **`/category`** has 6 values, so at most 6 logical partitions of 20 GB each. That caps the
  container at 120 GB, every billing ticket hits one hot partition, and Q1/Q2 become
  cross-partition.

The document is shaped for those queries. `category`, `sentiment` and `priority` are promoted
from the model's output to top-level fields, so Q3 filters on them directly. `body` and
`ai.summary` are excluded from the index ([`infra/cosmos-index.json`](infra/cosmos-index.json))
because nobody filters on free text, and that makes every write cheaper. A composite index
`(category ASC, createdAt DESC)` serves Q3's filter-and-sort. Personal data stays out of
the structured fields: an email address in the body is recorded only as
`mentionsEmail: true`.

Measured on the deployed pipeline ([`evidence/4-queries.txt`](evidence/4-queries.txt)), with
40 tickets from 12 customers:

| Operation | Request charge |
|:--|--:|
| Q1 point read, through the API | **1.00 RU** |
| Q2 one customer's history (5 tickets), single-partition | **2.97–3.03 RU** |
| Q3 `category = technical AND sentiment = negative`, cross-partition | **3.12–3.16 RU** |
| Q4 `COUNT` of pending tickets, cross-partition | 2.99 RU |
| One upsert of a 968-byte ticket (body unindexed) | **10.29 RU** |

At this size, Q2 and Q3 cost the same, and that is expected: 40 tickets fit in **one physical
partition**, so "cross-partition" means one partition. The difference appears only when the
data spans many physical partitions, because a cross-partition query pays its ~3 RU **in each
one**. That is the Part C.1 argument.

## Part B — The AI step

[`pipeline/ai.py`](pipeline/ai.py) calls the chat-completions REST endpoint directly. I chose
that over an SDK so that the retry, timeout and failure behaviour is mine, visible and
unit-tested. The prompt asks for a JSON object (`response_format: json_object`,
`temperature: 0`, `max_tokens: 150`), and the response is **validated against the schema**
before it is trusted. An unknown category becomes `other`. An invalid sentiment or priority
counts as a failed attempt.

| Concern | What the pipeline does | Evidence |
|:--|:--|:--|
| **Rate limits** | On **429**, wait for the service's `retry-after-ms`/`Retry-After` (capped at 30 s), otherwise exponential backoff with ±20 % jitter, for at most 4 attempts. Then give up *for now*: the ticket is stored as `pending`. The timer re-tries at most 20 pending tickets per run, so a backlog cannot cause its own 429 storm | `tests/test_ai.py`, `evidence/2-rate-limit-*.txt` |
| **Latency** | Measured 1.56 s for the end-to-end ticket (`aiLatencyMs: 1564`; the latency of other calls was not captured) (vs 1.00 RU and a few ms for a Cosmos point read). Hard 20 s timeout per call. The query API never calls the model, and classification happens in the background trigger | `evidence/1-end-to-end.txt` (`aiLatencyMs`) |
| **Failure** | Transient errors (timeouts, DNS, 5xx, invalid output) are retried. Non-transient ones (400 content filter, 401/403, 404) are **not** retried and are stored as `rejected` with the error. After 5 attempts across runs a ticket becomes `failed`. Nothing is dropped: the ticket and its deterministic fields are always in the database | `tests/test_ai.py`, `evidence/3-ai-outage.txt` |
| **Duplicates** | Event Grid delivers at least once. If the stored ticket has the same content hash and `ai_status = done`, ingest skips the model call. Re-uploading T-00001 in the burst cost no tokens | `evidence/2-rate-limit-status.txt` |

### What happened under load and under failure

**Rate limit** ([`evidence/2-rate-limit-status.txt`](evidence/2-rate-limit-status.txt),
[`evidence/2-rate-limit-metrics.txt`](evidence/2-rate-limit-metrics.txt)). I uploaded 40 tickets in 3
seconds to a deployment deliberately sized at **1,000 tokens per minute**:

- Azure OpenAI answered **180 requests with 429** and 19 with 200 (and one 408 timeout,
  retried) in the following 19 minutes. Within about three minutes, 34 tickets had been stored as
  `pending: gave up after 4 attempts: HTTP 429`.
- No ticket was lost. Each was queryable at once with its deterministic fields; Q2 above
  shows some with `category: null`.
- The timer then drained the backlog at a steady **one ticket a minute**, about 195 tokens a
  minute, *a fifth of the nominal TPM*. Azure counts a request's prompt **plus its
  `max_tokens`** (≈ 350) against the quota *before* generating, and its `Retry-After` pushes
  a sequential retrier into the next window.
- At 13:22 I raised the deployment to 10K TPM: one command, in place, `Succeeded` in 3 s
  (13:22:33 → 13:22:36, [`evidence/2b-tpm-raise.txt`](evidence/2b-tpm-raise.txt)). The remaining 19 tickets (pending at the 13:22:03 snapshot) were
  all classified by the 13:29:08 snapshot, about 7 minutes later. **All 40 done by 13:29, 0 failed, 0 lost.**
- The re-uploaded T-00001 was skipped as a duplicate: no model call, original timestamps kept.

**Failure** ([`evidence/3-ai-outage.txt`](evidence/3-ai-outage.txt)). I pointed `AI_ENDPOINT` at
an unresolvable host and uploaded three tickets. All three were stored within 4 s as
`pending` with `network: Name or service not known` after 4 attempts. Their order IDs were
already extracted. I restored the setting at 13:31:04 and did nothing else. The next
`retry_pending` run (13:35:02) classified all three: `aiTries: 2`, `ai_status: done`.

**A limit I observed but did not fix:** the model filed two "great service, arrived early"
tickets under `shipping` rather than `feedback`. A small model with a one-line prompt is good
at sentiment and priority but fuzzy on overlapping categories. A production version would add
category definitions and a few examples to the prompt, and measure accuracy on a labelled
sample.

## Part C — Design for scale

### C.1 Partitioning at 500 GB and 50,000 queries/s

**I keep `/customerId`**, and the reason is the query mix, not uniqueness. Sizing:

- A stored ticket is about 1 KB (968 bytes measured), so 500 GB is about **500 million
  tickets**. A physical
  partition holds at most 50 GB and serves at most 10,000 RU/s, so storage alone needs
  ≥ 10 physical partitions.
- Assume 50,000 queries/s that are 70 % Q1 point reads (1.00 RU measured), 25 % Q2 history
  queries (~3 RU measured for one partition) and 5 % Q3 dashboard queries.
- Q1 + Q2 cost 35,000 + 37,500 = **72,500 RU/s**, spread over all customers. That needs
  ≥ 8 physical partitions, already covered by the 10 for storage.

**The query this choice makes slow is Q3**, "all negative billing tickets since Monday". It
names no customer, so Cosmos DB sends it to **every** physical partition and merges the
results. Measured on one partition it costs 3.1 RU. Over at least 10 physical partitions it
costs at least 10 × 3.1 ≈ **31 RU**, and its latency is that of the slowest partition. At
2,500 Q3/s (5 % of 50 k) × 31 RU it would add **77,500 RU/s**, more than all of the agent
traffic. So Q3 must not hit `tickets` at that scale. I would serve it from a **materialised
view**: the change feed (a Cosmos DB trigger on the Function App) maintains a second container
`ticket_stats` partitioned by `/category`, with one document per category per day and
counters per sentiment and priority. The dashboard then makes one point read per day shown.
That costs a little consistency (the dashboard lags by seconds) and doubles the writes.

Two risks with `/customerId`:

- **A 20 GB logical-partition cap per customer.** That is about 20 M tickets (at ~1 KB each) for one customer.
  A large B2B account could approach it, and the fix is a **hierarchical partition key**
  `/customerId` + `/yearMonth`.
- **A hot customer** (one account generating a ticket flood) concentrates writes in one
  partition. The same hierarchical key spreads that across sub-partitions.

### C.2 The bottleneck — the model's tokens per minute

Each component's ceiling, from my own measurements and this subscription's quotas:

| Component | Ceiling | In tickets or queries per second |
|:--|:--|--:|
| **Azure OpenAI, as deployed** | 1,000 TPM; measured **1 ticket/min** under sustained load (each request reserves ≈ 350 tokens: prompt + `max_tokens`) | **0.017 tickets/s** |
| Azure OpenAI, whole subscription quota | 200,000 TPM (listed as `OpenAI.GlobalStandard.gpt4.1-mini … 200.0`, in units of 1,000 TPM, in [`ai-quota.txt`](evidence/ai-quota.txt)) ÷ 350 reserved per call | **~9.5 tickets/s** |
| Cosmos DB serverless (per container) | Microsoft's documented serverless ceiling of 5,000 RU/s ÷ 10.29 RU per upsert (measured) | ~485 writes/s |
| Flex Consumption | 100 instances (default max) × 16 concurrent executions, ~2 s each (dominated by the model call) | ~800 tickets/s |
| Blob Storage | 20,000 requests/s per account ÷ ~5 operations per ticket | ~4,000 tickets/s |
| Event Grid | Thousands of events/s per topic | not a constraint |

The per-ticket figures (10.29 RU, 350 tokens, 1 ticket/min) are measured. The service ceilings
(5,000 RU/s serverless, 100 × 16 Flex executions, 20,000 requests/s per storage account) are
Microsoft's documented limits (linked in Sources), not measurements of mine.

**The AI service saturates first, by more than an order of magnitude.** Even with the whole
200K TPM subscription quota on one deployment, ingestion tops out at 200,000 / 350 ≈
**570 tickets per minute** (~9.5/s, about 820,000 a day). Everything else would be nearly
idle: the database at ~2 % of a serverless container's write ceiling, the Functions at about
1 % of the default scale-out. Adding Function instances does not help. It only produces more
429s, which is exactly what my burst test shows at 1K TPM.

The measurement also points at a cheap lever. Because the quota counts *reserved* tokens,
cutting `max_tokens` from 150 to the ~60 that a classification actually needs would raise
throughput per TPM by about 35 % without buying any quota (≈ 350 reserved tokens per call
falls to ≈ 260; 350 ÷ 260 ≈ 1.35). The ≈ 350 is an upper-bound estimate: T-00001 used
`aiTokens: 203` in total ([`1-end-to-end.txt`](evidence/1-end-to-end.txt)), so its prompt is at
most 203 tokens, and 203 + 150 = 353.

On the **query** side (no AI involved) the first limit is Cosmos DB. Serverless caps a
container at 5,000 RU/s, which is ~5,000 point reads/s, a tenth of the 50,000 queries/s in
C.1. At that scale the database must move to **provisioned autoscale** throughput of about
75,000–150,000 RU/s.

### C.3 A pattern that helps — an event-driven queue in front of the model

**What it fixes in my architecture.** Today Event Grid calls `ingest` as fast as documents
arrive, and each invocation calls the model immediately. When 40 tickets arrived in 3 seconds,
40 functions all hit a 1K TPM deployment at once. Most got 429, then slept in back-off while
holding a Flex instance (billed GB-seconds spent sleeping), and many ended `pending`. That is
a *retry storm*: the burst comes back as more bursts. A queue fixes this:

```
ingest: parse → store (ai_status=queued) → enqueue {customerId, id}   ← fast, never calls the model
classify: queue trigger, batchSize/newBatchThreshold and maxDequeueCount set so that
          concurrency × tokens per call stays under the TPM  → AI → update the ticket
```

The queue absorbs the burst, and the consumer drains it at the rate the model allows. A
consumer that still fails leaves the message to reappear after its visibility timeout, and
after `maxDequeueCount` it goes to a poison queue (Session 7), instead of my hand-rolled
`pending` + timer.

**What it costs:**

- **Latency.** A ticket's classification is no longer seconds after upload. With a 10-minute
  backlog it is 10 minutes, and dashboards and agents see `queued` until then.
- **Consistency.** The database holds tickets in two states for longer, and every reader must
  handle `ai = null`.
- **Complexity.** There is one more component, plus poison-queue handling and idempotent
  consumers (a message can be delivered twice).
- **Money (small).** Storage queue operations are about $0.004 per 10K (from the Azure
  Storage pricing page; this price is not in `evidence/prices.txt`). Three per ticket (put,
  get, delete) for 1 M tickets is $1.20 a month.

It does **not** raise the ceiling from C.2. It turns a 429 storm into an orderly backlog. To
go faster you need more TPM, or a second deployment in another region behind a gateway that
spreads calls across them.

### C.4 Placement — nothing here belongs at the edge

In Session 2's terms, the edge (Front Door/CDN points of presence, or on-premises devices) is
for work that must be **close to the user**: latency-critical responses, caching of
**public, shared** content, or processing data that cannot leave a site. None of my
components fits:

- **Ingest and AI** are asynchronous. A ticket takes 1.5–3 s of model time; shaving 30–50 ms
  of network round trip at an edge location changes nothing a user can perceive. The model
  only runs in Azure regions anyway.
- **The database** must have one writable source of truth. Placing replicas at the edge for
  writes means multi-region writes and conflict resolution, a heavy price for a support tool.
- **The query API** returns **per-customer, authenticated personal data**. An edge cache could
  only cache it per user, which gives few hits and carries the risk of serving one customer's
  tickets to another. It is the opposite of "public and shared".
- **Data residency** pulls the other way. Tickets contain personal data of EU customers, so
  storage and processing stay in an EU region (France Central). One honest caveat: the
  **GlobalStandard** deployment type may process prompts in *any* Azure region. A production
  system would use a **DataZone (EU)** deployment, which this subscription has no quota for
  ([`ai-quota.txt`](evidence/ai-quota.txt)).

The only edge-friendly part would be a future **static** agent dashboard (HTML/JS): put it on
a CDN, and the data calls still go to the region.

## Evidence

| File | What it shows |
|:--|:--|
| `keyless.txt` | Keys off on storage, Cosmos DB and AI; app settings without secrets; the app identity's roles; a key-based call refused |
| `1-end-to-end.txt` | One ticket: upload → Event Grid → ingest → AI → Cosmos DB → query API; malformed `bad.json` rejected |
| `2-rate-limit-status.txt` | 40-ticket burst against 1K TPM: status in the database minute by minute until all are classified |
| `2b-tpm-raise.txt` | The `az` command that raised the deployment from 1K to 10K TPM at 13:22 and its output (recovered verbatim from the session log) |
| `2-rate-limit-metrics.txt` | Azure OpenAI request counts by HTTP status (200 vs 429) during the burst |
| `3-ai-outage.txt` | AI endpoint made unreachable: tickets stored as `pending`; endpoint restored: the timer completes them |
| `4-queries.txt` | The query API: point read, single-partition and cross-partition queries, with RU charges |
| `ai-quota.txt` | OpenAI quotas on this subscription: why `gpt-4.1-mini`, why GlobalStandard |
| `prices.txt` | Blob tier and Cosmos DB prices used above, with the fetch date |

## AI use

I used Claude (Anthropic) through Claude Code as an assistant. 
It helped design and write the pipeline, the tests and the deploy script, ran the Azure deployment and tests with me,
and helped structure this README. I reviewed the design decisions (partition key, tiers, retry policy) and the arithmetic with Claude's help. 
Every measurement comes from my own deployment on 13 Dec 2026, captured in `evidence/`.
A final audit/fix pass of README and evidence consistency was done with an AI coding agent (Claude Code) on 14 Dec 2026.

## Sources

- Course labs: `session-12` (keyless storage and Cosmos DB with `DefaultAzureCredential`,
  lifecycle policy, RU costs of each query shape) and `session-07`/`session-08` (Functions,
  poison queues).
- Microsoft Learn: *Azure OpenAI quotas and limits* (TPM/RPM, 429 and `retry-after-ms`);
  *Cosmos DB partitioning*, *hierarchical partition keys*, *serverless limits*;
  *Identity-based connections for Azure Functions*; *Flex Consumption deployment storage*;
  *Blob access tiers* and *lifecycle management*.

Links (read 13–14 Dec 2026):

- Prices: [Azure Retail Prices API](https://prices.azure.com/api/retail/prices) (queried 13 Dec 2026, output in [`evidence/prices.txt`](evidence/prices.txt));
  [Queue Storage pricing](https://azure.microsoft.com/pricing/details/storage/queues/)
- [Azure OpenAI quotas and limits](https://learn.microsoft.com/azure/ai-services/openai/quotas-limits)
- [Cosmos DB partitioning](https://learn.microsoft.com/azure/cosmos-db/partitioning-overview),
  [hierarchical partition keys](https://learn.microsoft.com/azure/cosmos-db/hierarchical-partition-keys),
  [serverless](https://learn.microsoft.com/azure/cosmos-db/serverless)
- [Identity-based connections for Azure Functions](https://learn.microsoft.com/azure/azure-functions/functions-reference#configure-an-identity-based-connection),
  [Flex Consumption plan](https://learn.microsoft.com/azure/azure-functions/flex-consumption-plan)
- [Blob access tiers](https://learn.microsoft.com/azure/storage/blobs/access-tiers-overview),
  [lifecycle management](https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-overview),
  [storage account scalability targets](https://learn.microsoft.com/azure/storage/common/scalability-targets-standard-account)
