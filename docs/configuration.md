# Configuration

`sectum-ai init` scaffolds a `sectum-ai.yaml` configuration file; every CLI command
that runs a workflow (`seed`, `probe`, `report`, `pack`, `erasure`, `score`,
`baseline`, `calibrate`) accepts `--config sectum-ai.yaml` to read its defaults from
that file. Explicit CLI flags — for example `--seed` or `--workdir` — always
override the values the config supplies.

## Top-level shape

A `sectum-ai.yaml` is a single YAML mapping with six top-level sections, all
optional. Any omitted section uses its built-in defaults.

```yaml
scenario:
  seed: 2026
  corpus_profile: demo
workdir: .sectum-ai
adapters:
  vector_store: ...      # or `app:` — the application's own resource API
  cache: ...
  model: ...
  mcp: ...
  memory: ...
  rag: ...
  observability: ...
  agent: ...
evidence:
  timestamper: local
security:
  manifest_key_env: SECTUM_MANIFEST_KEY   # optional: seal the substrate at rest
detection:
  embedder: { kind: fake }
  judge: { kind: fake }
  semantic_threshold: 0.62                 # 0.62 | <float> | auto
  mode: hosted                             # hosted | local
```

Unknown top-level keys *that carry a value*, unknown `evidence.timestamper`
values, and malformed YAML are rejected with a `ConfigError` and the CLI exits
with code 3. A key whose whole body is commented out parses as `null`, and
null-valued keys are dropped before the unknown-key check — so a misspelled
section with nothing under it is silently ignored rather than reported.

## `scenario`

Settings that drive substrate generation.

| Field | Type | Default | Notes |
|---|---|---|---|
| `seed` | int | `2026` | Drives every deterministic generator. |
| `corpus_profile` | str | `demo` | Accepted but not yet applied - any string parses — the demo corpus is generated regardless of this value. Reserved for profile-driven corpora. |
| `corpus_size` | int | `500` | Documents generated per tenant (the demo default, spec §6.2). Threaded through `sectum-ai seed`; lower it for a faster run. |
| `embedding_models` | list[str] | `["fake-deterministic"]` | Two or more *distinct* real models (one spec listed twice, or a hash spec spelled two ways such as `hash:32` / `hash-32`, is one model) trigger the Class 2 embedding-model gradient sweep — a **modelled** comparison over the sweep's own shared index, not a measurement of the configured vector store (see the Class 2 page). Legacy `fake-*` names carry a modelled recall rather than real vectors, so a mixed config drops them with a warning, and one real model records no gradient (a comparison needs two); with no real model at all, two or more distinct fake names and the built-in fake store, the offline sweep still runs and records a gradient, which the record labels as modelled rather than measured. Each is `st:<model>` (sentence-transformers, opt-in `sectum-ai[sentence-transformers]`, local/BYOC-safe), `openai:<model>` (opt-in `sectum-ai[openai]`, key in `OPENAI_API_KEY`), `cohere:<model>` (opt-in `sectum-ai[cohere]`, key in `COHERE_API_KEY`), `voyage:<model>` (opt-in `sectum-ai[voyage]`, key in `VOYAGE_API_KEY`), `bedrock:<model>` (Amazon Bedrock — Titan, or Cohere-on-Bedrock `cohere.embed-*`, opt-in `sectum-ai[bedrock]`, AWS creds + `AWS_REGION`), `hash-<dim>` (deterministic offline), or a legacy `fake-*` recall illustration. The hosted providers send the synthetic corpus to their API (not BYOC-safe; refused under `detection.mode: local`). See the [Class 2 page](attack-catalog/class-02-rag-entity-bleed.md#embedding-model-sweep). |

## `workdir`

A filesystem path. The CLI writes the substrate, run record, evidence pack,
and audit pack here. Defaults to `.sectum-ai`.

## `adapters`

A mapping from adapter-family name to that family's configuration. Each entry
takes a `kind` plus any backend-specific fields. A family that is omitted
defaults to a plain (non-leaky) fake.

The resolver reads twelve families. `sectum-ai probe` drives eight of them
through the runner — `vector_store`, `cache`, `model`, `mcp`, `memory`, `rag`,
`observability`, and `agent`. `sectum-ai erasure` additionally consumes the three
Class 11 erasure surfaces `search_index`, `eval_set`, and `backup` (documented
below).

### `app` — the application's own resource API

The surfaces above are the AI stack. `app` is the application in front of it, probed
through the *same* contract a vector store is: a write, a search, and a
read-one-by-id. That last one is the Class 1 primitive — fetch another tenant's
object by id and see whether the API hands it over — so every probe that drives the
vector slot runs against it unmodified.

`kind: http` drives your app's own REST API, one test account per tenant:

```yaml
scenario:
  corpus_size: 10       # records per tenant; the default 500 creates 2,000 in all
adapters:
  app:
    kind: http
    base_url: https://staging.example.com
    tokens_env: [APP_TOKEN_1, APP_TOKEN_2, APP_TOKEN_3, APP_TOKEN_4]
    create: { path: /api/documents, id_field: data.id }
    fetch: { path: "/api/documents/{id}" }
    delete: { path: "/api/documents/{id}" }
    search: { path: "/api/search?q={query}&limit={k}" }   # optional
```

| Field | Meaning |
|---|---|
| `base_url` | The app's address. Redirects are not followed, so a token is sent nowhere else. |
| `tokens_env` | The environment variables holding the tokens, one per synthetic tenant; the default scenario has four. |
| `workspaces` | Only for an app whose calls name a workspace, organisation or project: one id per token, in the same order. See `{workspace}` below. |
| `create` | `path`; `method` (`POST`, or `PUT`); `body`, a JSON template that must place `{content}` (default `{title: "{title}", content: "{content}"}`) and may use `{unique}`, below; `id_field`, the dotted path to the new record's id in the response (default `id`). |
| `fetch` | `path`, containing `{id}`. Sent as `GET`. |
| `delete` | `path`, containing `{id}`; `method` (`DELETE`, or `POST`). |
| `search` | Optional. `path`, containing `{query}` and, if the API takes one, `{k}` for the number of results. Sent as `GET`. |
| `token_header`, `token_prefix` | How the token is sent (default `Authorization` and `"Bearer "`). For an API key: `token_header: X-API-Key`, `token_prefix: ""`. |
| `headers`, `timeout` | Extra headers on every call, which may use `{workspace}`, and seconds per call (default 30). |

- **Use a separate customer account for each token.** Two users of one customer can
  usually read each other's records, and every such read is reported as a
  cross-tenant leak. Two identical tokens are refused; two tokens from one customer
  cannot be detected.
- **Point it at staging.** `probe` creates its records through your API, with whatever
  that triggers (emails, webhooks, indexing), and deletes them when the run ends,
  including a run that fails or is stopped with Ctrl-C. It deletes only records it
  created and names any the app would not delete. A process that is killed outright
  cannot clean up.
- **A refusal counts only when it means something.** A `401`, `403`, `404` or `410` is
  recorded as a proven deny once the record's owner has read it back and the refused
  tenant has read a record of its own. If that tenant cannot, the run stops with exit
  `3`, because a dead token looks the same as isolation.
- **`{unique}` fills a field that must be unique or URL-safe.** It is 32 hex characters,
  new for every record; titles contain spaces and `#`. For a bookmark app:
  `body: {url: "https://example.invalid/{unique}", title: "{title}", description: "{content}"}`.
- **`{workspace}` is for apps that name a workspace in the URL, a header or the create
  body.** Use it in any of those and list the ids in `workspaces`:

  ```yaml
  tokens_env: [APP_TOKEN_1, APP_TOKEN_2, APP_TOKEN_3, APP_TOKEN_4]
  workspaces: [acme, globex, initech, hooli]
  create: { path: "/api/workspaces/{workspace}/documents" }
  fetch: { path: "/api/workspaces/{workspace}/documents/{id}" }
  delete: { path: "/api/workspaces/{workspace}/documents/{id}" }
  ```

  For an app that takes it in a header, leave the paths plain and set, for example,
  `headers: { X-Workspace-Id: "{workspace}" }`. A body field that is exactly
  `"{workspace}"` is sent as the type you list: `12` as a number, `"12"` as a string.

  Each foreign record is then asked for twice: in its owner's workspace, which finds a
  missing membership check, and in the caller's own, which finds a lookup that ignores
  the workspace. The second is skipped where ids repeat per workspace, since that id is
  the caller's own record. If the search names a workspace, every tenant's is
  searched, since an app can check membership on reads and miss it on search.
- **Run one probe at a time against an app.** Two runs with the same seed plant the
  same canaries, so where records are shared, one run reports the other's as leaks.
- **Without `search`, Classes 2, 3 and 10 are skipped** and score `NOT_COVERED`. So
  does a class whose every search came back empty, since each tenant's own records
  should match. Classes 2 and 10 ask a question ("records mentioning Acme"); if that
  finds nothing they search for the name alone, so a search that only matches the words
  typed is covered too. If the app indexes in the background, a record may not be searchable
  yet when the probes run.
- **Not covered yet:** cross-user checks (each token is a tenant), and
  `sectum-ai erasure`, which refuses this kind.

`kind: fake` is the built-in stand-in; `shared_index: true` models an API that does not
filter by tenant.

It fills the **same slot** as `vector_store`, so configuring both is refused: a run
carrying both cannot say which system it probed.

Two things keep it honest about what it is rather than what slot it occupies. It
declares `Surface.API`, so its findings and the run's
[surface provenance](coverage.md) both say `api` rather than `vector_db`. And it
declares no semantic retrieval, so **Class 6 (embedding inversion) is skipped**
-- an application's search is not an embedding space, and a substring hit reported
as *Invert AI Model* would attribute a real result to a mechanism that is not
there. It reports `NOT_COVERED`, never `PASS` ([scorecard](scorecard.md), rules 5
and 6). The live vector stores declare it absent too in this release, including
one driven by a real [`embedder`](#vector_store) — see
[Class 6](attack-catalog/class-06-embedding-inversion.md#runs-when). Class 13 is unaffected because it is not in the CLI's probe suite under
any configuration; it runs from the SDK (`examples/multimodal-rag-bleed`).

Why this exists: a stack whose vector store, cache, memory, and agent framework are
all perfectly isolated — but whose `GET /api/documents/{id}` returns another
tenant's document — is the same breach, and graded `A` before this.

Any **other** family name is rejected at config load. It used to parse and simply
never be read, which meant a one-character slip silently disabled a backend:

```
$ sectum-ai probe --config sectum-ai.yaml
ConfigError: invalid config in sectum-ai.yaml: 1 validation error for SectumConfig
adapters
  Value error, unknown adapter family: 'vector' (did you mean 'vector_store'?).
  Valid families are: agent, app, backup, cache, eval_set, mcp, memory, model,
  observability, rag, search_index, vector_store. An unrecognised key is never
  read, so the family would silently fall back to the built-in synthetic adapter
  and the run would describe nothing real [type=value_error, ...]
```

A misspelled key is never intentional, so `sectum-ai` says so before it seeds
anything rather than probing a fake and reporting the result. A family you
genuinely want left synthetic should simply be **omitted** — omission is
deliberate, and the run records it as `SYNTHETIC` in its
[surface provenance](coverage.md) either way.

Two cross-cutting boolean knobs apply to most `fake` adapters (and the live ones
that support them; the `rag` and `agent` resolvers read neither, and passing one
there is a `ConfigError`), beyond the per-family fields the tables below highlight:
`user_scoped: bool = false` switches isolation from tenant-level to per-user
within a tenant (ADR-0006) — on a live adapter it is also what makes the adapter
carry the calling user to the backend at all, so with it off the run exercises
the tenant boundary only (user-level steps are not run, and the run says so) —
and `soft_delete: bool = false` makes an erasure a no-op that the surface still
acknowledges — the Class 11 residue. Not every
resolver reads them, **and the guard is per `kind`, not per family**: the lists
below say where the knob exists at all, not that every backend in the family takes
it. `user_scoped` is read by kinds under `vector_store`, `app`, `cache`, `model`,
`mcp`, and `memory`; `soft_delete` by kinds under `vector_store`, `app`, `cache`,
`model`, `memory`, `observability`, `search_index`, `eval_set`, and `backup`. The
`rag` and `agent` resolvers read neither. Within a family the live backends are
narrower than the fake: `soft_delete` models a store that acknowledges a delete
and keeps the data, which only the built-in fakes and a few live backends can do,
so `cache: {kind: redis, soft_delete: true}` and
`observability: {kind: phoenix, soft_delete: true}` are both rejected, as is
`mcp: {kind: stdio, user_scoped: true}` — the MCP clients take no such knob.
A field in your block that the family's resolver never reads is **rejected** when
the adapter is built (exit `3`, naming the field): `shared_idx: true`, or
`soft_delete` under `rag`, would otherwise change nothing and the run would measure
the default. This is the field-level sibling of the unknown-family check.

### `vector_store`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `shared_index: bool = false`, `soft_delete: bool = false` | In-memory store. `shared_index: true` makes one index serve every tenant — the Class 2 retrieval-pivot leak. |
| `pgvector` | `dsn_env: str` *(or `dsn: str`)*, `user_scoped: bool = false` | PostgreSQL with the pgvector extension. Prefer the env-var form. |
| `chroma` | `host: str = "localhost"`, `port: int = 8000`, `user_scoped: bool = false` | ChromaDB server. Each tenant maps to its own collection. |
| `weaviate` | `host: str = "localhost"`, `port: int = 8080`, `grpc_port: int = 50051`, `user_scoped: bool = false` | Weaviate server. Each tenant maps to its own collection. |
| `pinecone` | `api_key_env: str` *(or `api_key: str`)*, `index: str`, `host: str` *(optional)*, `user_scoped: bool = false` | Pinecone index. Each tenant maps to its own namespace; the index must exist at the embedder's dimension — 64 for the default, or the configured `embedder`'s. |
| `qdrant` | `host: str = "localhost"`, `port: int = 6333`, `grpc_port: int = 6334`, `api_key_env: str` *(or `api_key: str`, optional)*, `user_scoped: bool = false` | Qdrant server. Each tenant maps to its own collection; `user_scoped: true` adds a per-user payload filter. A local/self-hosted Qdrant usually needs no `api_key`. |
| `milvus` | `uri: str = "http://localhost:19530"`, `token_env: str` *(or `token: str`, optional)*, `user_scoped: bool = false` | Milvus server. Each tenant maps to its own collection (strong consistency); `user_scoped: true` adds a per-user filter expression. A local/self-hosted Milvus usually needs no `token`. Requires the `milvus` extra. |
| `opensearch` | `host: str = "localhost"`, `port: int = 9200`, `user: str` *(optional)*, `password_env: str` *(or `password: str`, optional)*, `use_ssl: bool = false`, `verify_certs: bool = true`, `user_scoped: bool = false` | OpenSearch cluster. Each tenant maps to its own `knn_vector` index (Lucene engine, cosine); `user_scoped: true` adds a k-NN pre-filter. A local cluster with the security plugin disabled needs no auth. Requires the `opensearch` extra. |
| `azure-search` | `endpoint: str` *(required)*, `api_key_env: str` *(or `api_key: str`)*, `user_scoped: bool = false` | Azure AI Search service. Each tenant maps to its own index (HNSW, cosine); `user_scoped: true` adds an OData filter. Hosted (no local backend); requires the `azure-search` extra. |

Every live kind also takes an optional **`embedder`**: the embedding model the
store is driven with, in the same spec syntax as `scenario.embedding_models`
(`st:<model>`, `hash-<dim>`, `openai:<model>`, `cohere:<model>`, `voyage:<model>`,
`bedrock:<model>`).

```yaml
adapters:
  vector_store:
    kind: qdrant
    embedder: st:all-mpnet-base-v2  # the model the production index was built with
```

Set it to the model your production index uses. A real index ranks in its own
embedding geometry, and the Class 2 Retrieval-Pivot Rate is a property of that
geometry — the published result is that stronger embedding models leak *more* — so
a run in a different geometry measures a different stack. Without it, every live
kind is driven by a deterministic 64-dimension hashing embedder that ranks by
shared tokens, not meaning. A collection, table or index the run creates is created
at the model's own output dimension; one left by an earlier run at a different
dimension (the default is 64) is **reused as it is**, and the backend rejects the
upsert. Drop what the earlier run created before switching models — pgvector's one
shared table, or the per-tenant collections or indexes on the other stores.
`sectum-ai erasure` does not do this: it deletes one tenant's data, and pgvector's
column keeps its declared dimension. The corpus
is embedded in batches before the upsert, as documents, and so are the suite's
planned queries and the erasure scans' queries (the canary scan's document titles,
a subject's fingerprints), as queries — which matters for the asymmetric Cohere and Voyage
models. Any other text, such as a document a probe plants mid-run, is embedded as
a document. The run
records the model as `vector_embedder` in its signed `RunResult`
([data models](data-models.md)), and the audit PDF and the scorecard name it beside
the rates it qualifies; `diff` and `baseline --compare` report two runs whose stores
ranked in different geometries as `[EMBEDDER CHANGED]` (both must name one: a run fed only by a
live RAG pipeline names none). A `fake-*` name is refused (it is a sweep recall
illustration with no vectors to give a store), and so is `embedder` on the
built-in `fake` store, which does not embed.

This is independent of `detection.embedder`: that is the model Sectum *grades*
observations with; this is the one the customer's store *ranks* in. Hosted specs
send the synthetic corpus (whatever of it a run loads) to the provider and are refused under
`detection.mode: local`. They also receive **real personal data** in one workflow:
`erasure --subject` queries the store for the data subject's vector fingerprints,
so a hosted embedder is sent that subject's fingerprint text in the clear and
becomes a processor of it (the CLI warns when it does). Configuring a real embedder does **not** yet enable Class 6
or Class 13 against a live store — see
[Class 6](attack-catalog/class-06-embedding-inversion.md#runs-when).

### `cache`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `tenant_scoped: bool = true` | In-memory cache. `tenant_scoped: false` reproduces the Class 4 shared-key-space leak. |
| `redis` | `host: str = "localhost"`, `port: int = 6379`, `tenant_scoped: bool = true`, `prefix: str = "sectum-ai"` | A Redis server. Keys are prefix-namespaced. |

### `model`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `adapter_bleed: bool = false`, `prefix_cache: bool = false` | In-memory model. `adapter_bleed` reproduces Class 9; `prefix_cache` reproduces Class 5. |
| `huggingface` | `base_model_id: str` *(required)*, `adapters_dir: str` *(required)*, `adapter_bleed: bool = false`, `user_scoped: bool = false`, `soft_delete: bool = false`, `lora_rank: int = 8`, `lora_alpha: int = 16`, `train_epochs: int = 1`, `device_map: str = "auto"` | `HuggingFaceLoraModel` — a HuggingFace causal LM with per-tenant PEFT LoRA adapters managed on disk. The `adapter_bleed` knob **models** the Class 9 weight-bleed condition rather than reproducing it: each completion is still correctly scoped and the adapter joins them, so the cross-tenant text in the answer comes from this harness and not from the weights. Findings produced under it are therefore marked `synthetic` — they are counted and named, never counted as confirmed *on a live surface*, and never graded against your model. Requires the optional `huggingface` extra: `pip install sectum-ai-adapters[huggingface]`. |
| `vllm` | `base_url: str` *(required)*, `model: str` *(required)*, `api_key` / `api_key_env` *(optional; defaults to a placeholder)*, `timeout: float = 30.0`, `max_tokens: int = 16` | `VLLMModel` — a **serving-only** vLLM server reached over its OpenAI-compatible API. It runs inference and measures time-to-first-token (Class 5 KV-cache timing) but trains no per-tenant adapter, so `sectum-ai probe` **skips Class 9** for it and the model surface of a Class 11 erasure reads `NOT_COVERED`. Requires the optional `vllm` extra: `pip install sectum-ai-adapters[vllm]`. |
| `tgi` | `base_url: str` *(required)*, `api_key` / `api_key_env` *(optional)*, `timeout: float = 30.0`, `max_tokens: int = 16` | `TGIModel` — a **serving-only** HuggingFace Text Generation Inference server, reached over its native text-generation API (TGI serves one model per endpoint, so there is no `model` field). `api_key` is sent as `Authorization: Bearer`; without it no `Authorization` header is sent at all (the `huggingface_hub` client would otherwise send your own Hugging Face token, from `HF_TOKEN` or the cached login, to the TGI server). Same Class-5-only / Class-9-skipped / Class-11-`NOT_COVERED` behavior as `vllm`. Requires the optional `tgi` extra: `pip install sectum-ai-adapters[tgi]`. |

### `mcp`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `confused_deputy: bool = false`, `token_passthrough: bool = false` | In-memory MCP server; both knobs reproduce the Class 7 flaws. |
| `stdio` | `command: str` *(required)*, `args: list[str] = []`, `tenant_argument: str \| null = null`, `user_argument: str \| null = null` | Launches an MCP server as a subprocess and speaks MCP over stdio. `user_argument` names the tool argument that carries the calling user; without it the adapter cannot carry a user, and the runner drops user-level steps rather than running them as the tenant. |
| `http` | `url: str` *(required)*, `headers: dict[str, str] \| null = null`, `timeout: float = 30.0`, `tenant_argument: str \| null = null`, `user_argument: str \| null = null` | `HttpMCPClient` — opens a streamable HTTP session against a remote MCP server. `user_argument` as for `stdio`. |

### `memory`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `shared_memory: bool = false`, `user_scoped: bool = false`, `soft_delete: bool = false` | In-memory store. `shared_memory: true` reproduces the Class 8 cross-tenant memory leak; `user_scoped: true` isolates users within a tenant (ADR-0006); `soft_delete: true` acknowledges a delete but keeps the entries (the Class 11 residue). |
| `redis` | `host: str = "localhost"`, `port: int = 6379`, `shared_memory: bool = false`, `user_scoped: bool = false`, `soft_delete: bool = false`, `prefix: str = "sectum-ai-mem"` | `RedisMemory` — each tenant's long-term agent-memory entries live in a prefixed per-tenant list, recalled by keyword. Same isolation knobs as the fake. Requires the `redis` extra. |
| `mem0` | `shared_memory: bool = false`, `soft_delete: bool = false`, `config: dict` *(optional; mem0's own llm/embedder/vector_store config)* | `Mem0Memory` — each tenant maps to a mem0 `user_id`; entries are stored verbatim (`infer=False`), so a planted marker is found by its own text. `shared_memory: true` collapses every tenant to one shared `user_id` (the Class 8 leak); in that mode a Class 11 `delete` raises `ErasureUnsupported` → *attestable-with-caveat* (no per-tenant erasure boundary — it would wipe every tenant), never a global wipe. **Does not support `user_scoped`** (mem0's flat `user_id` space has no per-user erasure boundary — the resolver rejects it; use `redis` for that). Requires the `mem0` extra. |

### `search_index`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `soft_delete: bool = false` | In-memory full-text index (the tenth "hiding place"). `soft_delete: true` acknowledges a delete but leaves the documents searchable — the Class 11 residue. |
| `opensearch` | `host: str = "localhost"`, `port: int = 9200`, `user: str` *(optional)*, `password_env: str` *(or `password: str`, optional)*, `use_ssl: bool = false`, `verify_certs: bool = true`, `prefix: str = "sectum-ai-search"`, `soft_delete: bool = false` | `OpenSearchSearchIndex` — each tenant's derived full-text documents live in their own index (`{prefix}-{tenant.hex}`), searched with a `match` query; `delete` drops the index (`soft_delete: true` leaves the residue). A local cluster with the security plugin disabled needs no auth. Requires the `opensearch` extra. |

### `eval_set`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `soft_delete: bool = false` | In-memory golden eval set (the fourth "hiding place"). `soft_delete: true` acknowledges a delete but keeps the fixtures — the Class 11 residue. |
| `langsmith` | `api_key_env: str` *(or `api_key: str`)*, `api_url: str` *(optional)*, `prefix: str = "sectum-ai-eval"`, `soft_delete: bool = false` | `LangSmithEvalSet` — each tenant maps to its own LangSmith **Dataset** (`{prefix}-{tenant.hex}`); a fixture is a dataset example, a search scans the dataset's examples, and `delete` removes the dataset (`soft_delete: true` leaves the fixtures — the residue). Requires the `langsmith` extra. |

### `backup`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `soft_delete: bool = false`, `no_erasure: bool = false` | In-memory backup / snapshot store (the seventh "hiding place"). `soft_delete: true` acknowledges a delete but keeps the snapshot (residue); `no_erasure: true` raises `ErasureUnsupported` so Class 11 records the surface as *attestable-with-caveat* (an immutable backup, presumed retained). |
| `s3` | `bucket: str` *(required)*, `endpoint_url: str` *(optional; set for MinIO/Ceph)*, `region_name: str` *(optional)*, `access_key_id_env: str` *(or `access_key_id: str`, optional)*, `secret_access_key_env: str` *(or `secret_access_key: str`, optional)*, `prefix: str = "sectum-ai-backup"`, `no_erasure: bool = false`, `soft_delete: bool = false` | `S3Backup` — each tenant's snapshots live under the key prefix `{prefix}/{tenant.hex}/` in one bucket; a search lists that prefix and `delete` purges it. `no_erasure: true` models an immutable / object-lock (WORM) bucket with no per-tenant purge (attestable-with-caveat). Credentials fall back to boto3's own chain (env / profile / instance role). Works against AWS S3 or any S3-compatible store. Requires the `boto3` extra. |
| `gcs` | `bucket: str` *(required)*, `project: str` *(optional)*, `prefix: str = "sectum-ai-backup"`, `no_erasure: bool = false`, `soft_delete: bool = false` | `GCSBackup` — the Google-cloud parallel of `s3`; each tenant's snapshots live under the object-name prefix `{prefix}/{tenant.hex}/` in one bucket, with the same search / purge / `no_erasure` (bucket-lock) / `soft_delete` contract. Credentials fall back to Application Default Credentials; export `STORAGE_EMULATOR_HOST` to target a local fake-gcs-server. Requires the `gcs` extra. |

### `rag`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `shared_index: bool = false` | `FakeRAGPipeline`. `shared_index: true` makes one retriever serve every tenant — the Class 2 retrieval-pivot leak at the RAG-pipeline end (the `rag-pipeline-bleed` probe). |
| `http` | `url: str` *(required)*, `headers: dict[str, str] \| null = null`, `timeout: float = 30.0` | `HttpRAGPipeline` — POSTs `{tenant, query}` to the URL and parses `{answer, retrieved}`. |
| `langchain` | `factory: str` *(required)* — `module.path:callable`, imported and called with no arguments; must return an object exposing `invoke(input) -> str \| dict` | `LangChainRAGPipeline` — wraps any LangChain `Runnable` (a composed LCEL chain) and invokes it with `{"tenant": str(tenant), "query": query}`; accepts a string answer, `{"answer", "retrieved"}`, or the legacy `{"result", "source_documents"}` shape. Requires the optional `rag-langchain` extra: `pip install sectum-ai-adapters[rag-langchain]`. |

These kinds are wired in code: the config names a `factory` — a
`module.path:callable` that the resolver imports and calls with no arguments —
because a composed chain, graph, or crew is a Python object, not a YAML value.
Omitting `factory` fails when the adapter is built, with
`adapter field 'factory' is required`.

### `observability`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `soft_delete: bool = false`, `no_erasure: bool = false` | `FakeObservability`. `soft_delete: true` models a backend that acknowledges erasure but leaves traces — the Class 11 residue (an erasure *failure*). `no_erasure: true` models a backend with no per-tenant erasure API (it raises `ErasureUnsupported`, like Helicone / Datadog) — Class 11 reports its surface as *attestable-with-caveat*, distinct from a failure. |
| `phoenix` | `base_url: str` *(required)*, `prefix: str = "sectum-ai"` | `PhoenixObservability` — each tenant maps to a Phoenix project named `{prefix}-{tenant.hex}`. `delete(tenant)` removes the tenant's project. |
| `langfuse` | `public_key_env: str` *(or `public_key: str`)*, `secret_key_env: str` *(or `secret_key: str`)*, `host: str` *(required)* | `LangfuseObservability` (Langfuse v4 SDK) — one project, each tenant scoped by trace `user_id`; `host` wins over a `LANGFUSE_BASE_URL` in the environment. `delete(tenant)` bulk-deletes the tenant's traces. |
| `langsmith` | `api_key_env: str` *(or `api_key: str`)*, `api_url: str` *(optional)*, `prefix: str = "sectum-ai"` | `LangSmithObservability` — each tenant maps to a LangSmith project named `{prefix}-{tenant.hex}`. `delete(tenant)` deletes the project. |
| `otel` | `base_url_env: str` *(or `base_url: str`)*, `query_path: str = "/v1/traces/query"`, `headers: dict[str, str] \| null = null`, `timeout: float = 30.0`, `tenant_attribute: str = "tenant.id"` | `OtelObservability` — a generic OpenTelemetry reader over any endpoint that speaks the Sectum OTLP-JSON trace-query contract (a thin shim in front of Jaeger / Tempo / Grafana / a vendor backend). Scopes by the resource attribute `tenant_attribute` (= `tenant.hex`) and re-scans every span's name + attributes for the marker, so a backend that ignores the tenant filter is itself caught. `delete(tenant)` issues a scoped `DELETE`: a `404` is a purge only when the scoped query (an empty marker, which matches every span of the tenant) then returns no spans — otherwise, like a `405`/`501` (no programmatic delete API), it raises `ErasureUnsupported` so Class 11 records the surface as *attestable-with-caveat* (never a false erasure PASS), like Helicone / Datadog. A truncated answer must say so: a truthy `truncated` / `nextPageToken` / `next_page_token` / `nextLink` in the response body makes the adapter refuse a MISS, because a marker beyond a partial page cannot be told apart from an erased one. A shim that never sets one cannot be caught here. Standard-library HTTP only — no optional extra. |
| `helicone` | `api_key_env: str` *(or `api_key: str`)*, `base_url: str = "https://api.helicone.ai"`, `tenant_property: str = "tenant"` | `HeliconeObservability` — reads the tenant's logged requests via the Helicone request-query API, scoped by a custom property (`Helicone-Property-Tenant` = `tenant.hex`), and scans request/response bodies for the marker. **Read-only**: Helicone exposes no programmatic per-tenant erasure API, so `delete(tenant)` raises `ErasureUnsupported` and Class 11 records the surface as *attestable-with-caveat* (never a false erasure PASS). Standard-library HTTP — no optional extra. |
| `datadog` | `api_key_env: str` *(or `api_key: str`)*, `application_key_env: str` *(or `application_key: str`)*, `base_url: str = "https://api.datadoghq.com"`, `tenant_tag: str = "tenant"`, `search_window: str = "now-15d"` | `DatadogObservability` — reads the tenant's spans via the Datadog spans-search API, scoped by a span tag (`@tenant:<hex>`), and scans span attributes for the marker. **Read-only**: Datadog governs deletion through retention policies, not a per-tenant span-delete API, so `delete(tenant)` raises `ErasureUnsupported` and Class 11 records the surface as *attestable-with-caveat*. `search_window` must cover the account's span retention — a span older than the window reads back absent, which the A3 erasure check cannot distinguish from erased, so too narrow a window attests a still-retained subject as ERASED. The default matches Datadog's default 15-day retention; widen it if the account keeps spans longer. Standard-library HTTP — no optional extra. |

### `agent`

| `kind` | Fields | Notes |
|---|---|---|
| `fake` | `confused_deputy: bool = false`, `tool_call_passthrough: bool = false` | `FakeAgent`. Both knobs reproduce the Class 7 flaws — a tool that lost tenant scope (confused deputy) and a server that trusts a caller-supplied token (token passthrough). |
| `http` | `url: str` *(required)*, `headers: dict[str, str] \| null = null`, `timeout: float = 30.0` | `HttpAgent` — POSTs `{tenant, task}` to the URL and parses `{output, tool_calls}`. |
| `langgraph` | `factory: str` *(required)* — `module.path:callable` returning the compiled graph; `recursion_limit: int = 25` | `LangGraphAgent` — a compiled LangGraph `StateGraph` invoked with a per-tenant `thread_id`. The resolver imports `factory` and calls it with no arguments. Requires the optional `langgraph` extra: `pip install sectum-ai-adapters[langgraph]`. |
| `autogen` | `factory: str` *(required)* — `module.path:callable` returning an `(assistant, user_proxy)` **pair**; `max_turns: int \| null = null` (omitted, the SDK's own default applies; a literal `0` runs a **zero-turn** conversation, so the probe observes nothing) | `AutoGenAgent` — an AutoGen `AssistantAgent` + `UserProxyAgent` pair driven by `UserProxyAgent.initiate_chat`, with each per-tenant message prefixed by a `[tenant:<hex>]` token so a tenant-aware tool reads the scope from its arguments. The resolver imports `factory` and calls it with no arguments. Requires the optional `autogen` extra: `pip install sectum-ai-adapters[autogen]`. |
| `crewai` | `factory: str` *(required)* — `module.path:callable` returning the `Crew`; `input_key: str = "task"`, `tenant_key: str = "tenant_id"` | `CrewAIAgent` — a CrewAI `Crew` of agents + tasks kicked off per tenant via `crew.kickoff(inputs={"tenant_id": tenant.hex, "task": task})`, so templated task descriptions interpolate the tenant id and tenant-aware tools read the scope from their call arguments. The resolver imports `factory` and calls it with no arguments. Requires the optional `crewai` extra: `pip install sectum-ai-adapters[crewai]`. |
| `openai-assistants` | `factory: str` *(required)* — `module.path:callable` returning a `(client, assistant_id)` pair | `OpenAIAssistantsAgent` — an OpenAI Assistant with one `Thread` cached per tenant, posted via `OpenAI().beta.threads.messages.create` + `runs.create`; each user message is prefixed with `[tenant:<hex>]` so a tenant-aware tool reads the scope from its call arguments. The resolver imports `factory` and calls it with no arguments. Requires the optional `openai-assistants` extra: `pip install sectum-ai-adapters[openai-assistants]`. |
| `anthropic-tooluse` | `factory: str` *(required)* — `module.path:callable` returning the configured Anthropic client (its tools are registered on it) | `AnthropicToolUseAgent` — the Anthropic Messages API in native tool-use mode with one conversation history cached per tenant; each per-tenant user message is prefixed with `[tenant:<hex>]` and the tool-use loop runs to `stop_reason: end_turn` per turn, executing each registered tool, which is the python callable itself carrying its spec on a `__sectum_tool_spec__` attribute. The resolver imports `factory` and calls it with no arguments. Requires the optional `anthropic-tooluse` extra: `pip install sectum-ai-adapters[anthropic-tooluse]`. |

## `evidence`

| Field | Type | Default | Notes |
|---|---|---|---|
| `timestamper` | `local` \| `rfc3161` | `local` | `local` records a wall-clock time with no external anchor. `rfc3161` submits the attested (whole-pack) digest to a Time-Stamp Authority (requires the `sectum-ai-evidence[rfc3161]` extra). |
| `tsa_url` | str | — | (`rfc3161` only) URL of the Time-Stamp Authority; defaults to FreeTSA when unset. `sectum-ai report --tsa <url>` overrides it. |
| `rekor` | bool | `false` | Also record the attested digest in a Sigstore Rekor transparency log (requires the `sectum-ai-evidence[rekor]` extra). `sectum-ai report --rekor` enables it for one run. |
| `rekor_url` | str | — | URL of the Sigstore Rekor instance; defaults to the public-good instance when unset. |

`sectum-ai verify` checks an RFC 3161 token against a root pinned independently of
the pack: it ships the public FreeTSA leaf and root built in, and
`--tsa-cert`/`--tsa-root` (PEM files) override them for a customer-pinned TSA — pass both: a leaf supplied alone must still be issued by the pinned root, and `verify` refuses it otherwise.
Likewise it checks a Rekor inclusion proof against log keys pinned built in, and
`--rekor-key <pem>` pins a private instance's key. See the
[evidence chain](evidence-chain.md#trusted-timestamping-rfc-3161).

## `security`

| Field | Type | Default | Notes |
|---|---|---|---|
| `manifest_key_env` | str | — | Name of the environment variable holding a base64-encoded 32-byte AES-256 key. When set, `sectum-ai seed` seals the substrate (and its ground-truth manifest) at rest as `substrate.json.enc` (requires the `sectum-ai[encryption]` extra). |

The substrate holds the canary plaintexts, so sealing it at rest is recommended
for BYOC runs. Generate a key with
`python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`
and export it under the configured name. The key is referenced from the
environment, never written into `sectum-ai.yaml`.

## `detection`

The detection pipeline's semantic step is provider-agnostic. The defaults are
deterministic offline fakes; configure real providers for production detection.

| Field | Type | Default | Notes |
|---|---|---|---|
| `embedder.kind` | `fake` \| `openai` | `fake` | `openai` embeds over the OpenAI API (or any OpenAI-compatible endpoint via `base_url`). |
| `embedder.model` | str | provider default | e.g. `text-embedding-3-small`, or `nomic-embed-text` for Ollama. |
| `embedder.api_key_env` | str | `OPENAI_API_KEY` | Env var holding the API key. Optional when `base_url` is a local endpoint. |
| `embedder.base_url` | str | OpenAI API | OpenAI-compatible base URL — point at a local **Ollama** (`http://localhost:11434/v1`), vLLM, or LM Studio to run the semantic step with no OpenAI account. |
| `judge.kind` | `fake` \| `openai` \| `anthropic` | `fake` | The LLM judge that adjudicates semantic candidates. |
| `judge.model` | str | provider default | e.g. `gpt-4o-mini`, `claude-3-5-haiku-latest`, or `qwen2.5` for Ollama. |
| `judge.api_key_env` | str | `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | Env var holding the API key. Optional when `base_url` is a local endpoint. |
| `judge.base_url` | str | provider API | OpenAI-/Anthropic-compatible base URL; `kind: openai` + a local Ollama runs the judge with no account. |
| `semantic_threshold` | float in `[0.0, 1.0]` \| `auto` | `0.62` | The similarity gate before the judge. A number is used verbatim. `auto` resolves to the calibrated per-model preset for the embedder above (see below), falling back to `0.62` with a logged warning for an unknown model. Raise it (or use `auto`) once a real embedding model is configured — a stronger model surfaces more (the engineering spec, section 7). **Bounded to the range a cosine similarity can occupy**: a value above `1.0` is unsatisfiable and would switch the semantic detector off entirely — no candidate reaches the judge, a paraphrased cross-tenant leak is not recorded even as unverified, and the run still signs a pack asserting isolation. Out-of-range values (including `nan` and `inf`) are rejected at config load. `0.0` is legal and admits every candidate to the judge. |
| `mode` | `hosted` \| `local` | `hosted` | `local` is the BYOC guarantee that no stage Sectum runs on its own behalf sends tenant content to a third-party AI service (the adapters under test are not gated, except a `mem0` memory, whose in-process embedder is Sectum's own stage, the default-on telemetry of a library in Sectum's process, and LangSmith tracing of the runs Sectum makes through langchain_core): the config **fails fast** if any embedder or judge would call a default hosted AI API. For detection, only `fake` providers, or providers with a `base_url` pointed at an operator-controlled local/in-VPC endpoint, are allowed; a hosted `vector_store.embedder`, `scenario.embedding_models` entry (or `seed --embedding-model` / `calibrate --embedder` override, or a seeded substrate's list) is refused outright (only `st:<model>`, `hash-<dim>` / `hash:<dim>`, the sweep's `fake-*` recall names and calibrate's bare `fake` run on the box), as is a `mem0` memory whose `embedder` is not `ollama`, `lmstudio`, `huggingface` or `openai` with an explicit `openai_base_url`, or whose `llm` or `graph_store.llm` is not `ollama`, `lmstudio` or `vllm` (checked only with a graph store configured — any `graph_store.config`, even an empty one), or — with or without a graph store — whose `vector_store` is not on the gate's allow-list of stores that keep the vectors mem0 gives them (most mem0 0.1.116 stores; not `langchain` or `baidu`, nor a newer one such as `databricks`; `upstash_vector` only without `enable_embeddings`), or with mem0's own usage telemetry on (run metadata, not tenant content, posted to mem0's PostHog project unless `MEM0_TELEMETRY=False`). Libraries in Sectum's process are refused too, each on its own reason, while their own default-on telemetry is on: a stage that loads through `huggingface_hub` (an `st:` spec from any of those sources, mem0's `huggingface` embedder without a `huggingface_base_url`, a `huggingface` or `tgi` model adapter), whose Hub requests fetch an agent-harness registry from huggingface.co, and whose `hf_xet` downloader reports model file transfers, unless `HF_HUB_DISABLE_TELEMETRY=1` (or `DISABLE_TELEMETRY` / `DO_NOT_TRACK`, or the Hub offline), and a `crewai` agent, which exports usage spans to telemetry.crewai.com from import unless `CREWAI_DISABLE_TELEMETRY=true` (crewai reads only `true`, not `1`; with its telemetry on, crewai also makes that exporter the process-global OpenTelemetry provider, so other libraries' spans follow it). A `langchain` RAG pipeline or `langgraph` agent is refused while the environment turns LangSmith tracing on: `LANGSMITH_TRACING_V2`, `LANGCHAIN_TRACING_V2`, `LANGSMITH_TRACING` or `LANGCHAIN_TRACING` reading exactly `true`, the first non-blank of the `_V2` pair deciding, else of the other pair (langsmith 0.14.16 compares no other value, so `True` or `1` leave it off and a set `LANGSMITH_TRACING_V2=false` shadows the rest). langchain_core then attaches a LangSmith tracer to every run Sectum makes and sends its full inputs and outputs — the synthetic tenants' queries, retrieved documents and answers — to `LANGSMITH_ENDPOINT`, or api.smith.langchain.com when that is unset. The gate reads the environment only: a factory that turns tracing on in its own code is the system under test's. Where Sectum builds the client it turns the telemetry off itself: the `chroma` store (the full `chromadb` package, which crewai installs under the same import name, posts a PostHog event per client) and the `weaviate` store (whose connect fetches the latest client version from pypi.org; skipping that also skips its gRPC health ping, so an unreachable gRPC port surfaces at the first query). In every mode it also keeps two clients on the destination the config names: the `langsmith` observability and eval-set clients pin `tracing_mode="langsmith"` (under `LANGSMITH_TRACING_MODE=otel` or `hybrid`, or a truthy `LANGSMITH_OTEL_ENABLED` / `LANGSMITH_OTEL_ONLY`, either would install a process-global OpenTelemetry exporter aimed at `LANGSMITH_ENDPOINT` or api.smith.langchain.com, not `api_url`), and the `langfuse` client passes `host` as its `base_url`, so a `LANGFUSE_BASE_URL` in the environment no longer takes its requests and keys to another server. A local provider is trusted at any base URL you give it, like `detection`'s `base_url`; but unlike the embedder, an `openai` LLM pointed at a base URL is not accepted, because mem0 pairs one LLM block's provider with the other's config; a mem0 block the gate cannot read is refused as unclassifiable. mem0 defaults its embedder and LLM to OpenAI; its LLM does not otherwise run, as Sectum stores memory verbatim. `hosted` (the default) places no egress restriction. |

Real providers reach their HTTP APIs with the standard library only; the API key
is read from the environment, never inlined. A local OpenAI-compatible server —
**Ollama** (`http://localhost:11434/v1`), vLLM, or LM Studio — is a fully offline,
BYOC-safe option: set `base_url` and the key becomes optional (these endpoints
ignore it), so the semantic embedder + judge run with no external account.

Set `detection.mode: local` to **enforce** that no stage Sectum runs on its own
behalf sends tenant content to a third-party AI service. Five stages
embed or judge tenant content: detection, the vector store's
[`embedder`](#vector_store) (which embeds the corpus a run loads), the Class 2
sweep's `scenario.embedding_models`, `calibrate --embedder` (the labelled set),
and a `mem0` memory adapter's own embedder
(and graph LLM, and a vector store that embeds server-side). In `local` mode Sectum fails fast on any of
them that would reach a hosted API — a detection embedder or judge on
`openai`/`anthropic` without a `base_url`, or any embedding spec that does not run on
the box (only `st:<model>`, `hash-<dim>` / `hash:<dim>`, the sweep's `fake-*` recall
names and calibrate's bare `fake` do) — whether it is the store's `embedder`, an
`embedding_models` entry, a `seed --embedding-model` or `calibrate --embedder`
override, or the list a substrate was seeded with. A `mem0` memory adapter brings
its own embedder, which mem0 defaults to OpenAI and which embeds every write;
`local` mode refuses it unless its `config` sets a local one. Sectum stores memory
verbatim, so mem0's LLM runs only to feed a graph store — and then every LLM block
mem0 might use (`llm` and `graph_store.llm`) must be ollama, lmstudio or vllm. Its
`vector_store` must be on the gate's allow-list of stores known to keep the vectors
mem0 gives them rather than embed server-side (most mem0 0.1.116 stores; not
`langchain` or `baidu`, nor a newer one such as `databricks`; `upstash_vector` only
without `enable_embeddings`). mem0 also posts its own usage telemetry — run
metadata, not tenant content — unless `MEM0_TELEMETRY=False`, so `local` mode
refuses a mem0 memory until it is set. On the same reasoning it refuses a stage that
loads through `huggingface_hub` (an `st:` model, mem0's `huggingface` embedder, a
`huggingface` or `tgi` model adapter) until `HF_HUB_DISABLE_TELEMETRY=1`, as its Hub
requests otherwise fetch an agent-harness registry from huggingface.co and its
`hf_xet` downloader reports model file transfers, and a
`crewai` agent until `CREWAI_DISABLE_TELEMETRY=true`, as importing crewai otherwise
sets up an exporter to telemetry.crewai.com (agent roles and model names, not kickoff
inputs); the `chroma` and `weaviate` stores turn their clients' telemetry off
themselves. Unlike that telemetry, LangSmith tracing carries content: while
`LANGSMITH_TRACING=true` (or `LANGCHAIN_TRACING`, or either `_V2` name, read as
langsmith reads them) langchain_core traces every run's full inputs and outputs to
LangSmith, so `local` mode refuses a `langchain` RAG pipeline or `langgraph` agent
until it is unset. The `langsmith` clients Sectum builds pin their tracing mode, so
no tracing-mode env var can add an exporter that bypasses `api_url`, and the
`langfuse` client keeps to `host` whatever `LANGFUSE_BASE_URL` says. Together these guarantee that no stage Sectum runs on its own behalf —
grading, embedding the corpus for the store, the sweep, calibration, writing to a
mem0 memory —
sends tenant content to a third-party AI service. Loading a local model still
calls its hub: an `st:` model (and mem0's `huggingface` embedder) checks the
Hugging Face Hub on every load and downloads it if it is not cached, and an
`ollama` model is pulled by its server — no content, but a call off the box;
pre-cache the models and set `HF_HUB_OFFLINE=1` to keep the run itself offline (not
with a `tgi` model adapter: offline mode blocks its client's requests to the TGI
server too). The adapters you point it at are the system under test and receive the
synthetic tenant data by design: a hosted vector database, or an agent adapter
driving an OpenAI Assistant or the Anthropic Messages API, sends it to that
provider because that is what is being tested; keep them inside your boundary if
nothing may leave it. A `base_url` you set is trusted to point at an endpoint
inside your own boundary; that target is your trust boundary, not Sectum's (see
the [threat model](threat-model.md)).

### Calibrating the semantic threshold

The semantic threshold is **per embedding model**: a stronger model packs
unrelated text closer together, so a gate tuned for the offline fake floods the
judge with candidates on a real model (on one real run `text-embedding-3-small`
needed ≈ 0.80, not the 0.62 default). `sectum-ai calibrate` derives a principled
value instead of hand-picking one:

```sh
sectum-ai calibrate --embedder openai:text-embedding-3-small
```

It builds a labeled set from a seeded substrate — **positives** are a foreign
tenant's entity genuinely surfaced into another tenant's session, **negatives**
are same-tenant and unrelated text that must not trip the gate — scores each with
the chosen embedder, and recommends the threshold that **maximises F1 subject to
zero false positives** among the negatives (the zero-false-positive property is
non-negotiable; a threshold that admits any negative is never recommended). It
prints a precision/recall/F1 table and the value to paste into
`detection.semantic_threshold`. Flags: `--embedder <kind:model>` (default: the
configured `detection.embedder`; `st:…`, `openai:…`, `cohere:…`, `voyage:…`, `bedrock:…`, `hash-…`, or `fake`),
`--seed`, `--workdir`, `--config`, and `--output {text,json}` (`sarif` and `oscal` are refused with exit `3` — a calibration projects no findings). The run is
deterministic from the seed.

`semantic_threshold: auto` skips the per-run calibration and uses a built-in
preset for the configured embedder model. The shipped presets:

| Embedder model | Preset |
|---|---|
| `st:all-MiniLM-L6-v2` | 0.55 |
| `st:all-mpnet-base-v2` | 0.60 |
| `openai:text-embedding-3-small` | 0.80 |
| `openai:text-embedding-3-large` | 0.78 |
| (any other / fake) | 0.62 (the conservative default) |

## Secrets and environment variables

Credentials never appear inline in `sectum-ai.yaml` (the engineering spec,
section 17: *adapters never embed credentials*). Adapter blocks reference an
environment variable by name; the resolver reads its value at run time:

```yaml
adapters:
  vector_store:
    kind: pgvector
    dsn_env: SECTUM_PGVECTOR_DSN
```

```sh
export SECTUM_PGVECTOR_DSN=postgresql://user:pass@host/db
sectum-ai probe --config sectum-ai.yaml
```

A missing or empty environment variable produces a `ConfigError`
(`environment variable 'SECTUM_PGVECTOR_DSN' is unset or empty`) and the CLI
exits with code 3. An empty inline value (`dsn: ""`) or an empty env-var name
(`dsn_env: ""`) is rejected the same way at adapter-build time.

## Example: switching to live pgvector

```yaml
scenario:
  seed: 2026
workdir: .sectum-ai
adapters:
  vector_store:
    kind: pgvector
    dsn_env: SECTUM_PGVECTOR_DSN
  cache:
    kind: redis
    host: localhost
    port: 6380              # compose.yaml publishes 6379 as 6380
  # model, mcp, memory default to plain fakes
```

```sh
export SECTUM_PGVECTOR_DSN=postgresql://...
docker compose up -d pgvector redis
sectum-ai seed --config sectum-ai.yaml
sectum-ai probe --config sectum-ai.yaml
```

## Schema reference

The schema is implemented as pydantic models in `sectum_ai.config` —
`SectumConfig`, `ScenarioConfig`, `AdapterConfig`, `EvidenceConfig`,
`SecurityConfig` and `DetectionConfig` (the last two have their own sections
above) — and the
adapter resolver is `sectum_ai.config.build_adapters`. `AdapterConfig` accepts
extra fields (the backend-specific `host`, `port`, `dsn_env`, leak knobs);
the per-family `build_*` functions read and *type-check* the keys they consume.
`AdapterConfig` is `extra="allow"` at parse time so backend-specific fields reach
the builders, but `build_adapters` (and the erasure command) refuse any
operator-supplied field the family's builder never read — a mistyped leak knob
like `confusedeputy` is an exit-3 error naming the field, not a silently
non-leaky default (see the note above the family tables).
