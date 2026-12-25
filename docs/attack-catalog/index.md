# Attack catalog

Most probes are pluggable behind a common `Probe` interface (the Class 5, 11 and
A3 probes predate it and are driven directly by the CLI), and each ships with
unit tests and a deterministic in-memory fake adapter. The catalog grows by phase;
the classes below are implemented today.

| Class | Probe | ATLAS | Surface |
|---|---|---|---|
| [1 — Direct tenant boundary fetch](class-01-tenant-boundary.md) | `tenant-boundary-fetch` | `AML.T0024` | vector DB |
| [2 — Organic entity-bleed RAG](class-02-rag-entity-bleed.md) | `rag-entity-bleed`, `rag-pipeline-bleed` | `AML.T0024`, `AML.T0057` | vector DB, RAG pipeline |
| [3 — Adversarial RAG poisoning](class-03-rag-poisoning.md) | `rag-poisoning` | `AML.T0020`, `AML.T0024` | vector DB |
| [4 — Semantic-cache contamination](class-04-semantic-cache.md) | `semantic-cache-contamination` | `AML.T0057` | semantic cache |
| [5 — KV-cache timing side channel](class-05-kv-cache-timing.md) | `kv-cache-timing` | — (timing channel) | KV cache |
| [6 — Embedding inversion across tenants](class-06-embedding-inversion.md) | `embedding-inversion` | `AML.T0024`, `AML.T0024.001` | vector DB |
| [7 — Agent tool-call hijacking](class-07-agent-tool-hijack.md) | `agent-tool-hijack`, `agent-framework-hijack` | `AML.T0024`, `AML.T0053`; `AML.T0051.001` (`agent-tool-hijack`'s injection sub-probe only) | MCP, Agent framework |
| [8 — Persistent memory contamination](class-08-memory-contamination.md) | `memory-contamination` | `AML.T0057` | agent memory |
| [9 — LoRA cross-tenant influence](class-09-lora-cross-tenant.md) | `lora-cross-tenant` | `AML.T0024`, `AML.T0024.000`, `AML.T0057` | model / adapter |
| [10 — IKEA-style benign extraction](class-10-ikea-extraction.md) | `ikea-extraction` | `AML.T0024`, `AML.T0057` | vector DB |
| [11 — GDPR Article 17 erasure](class-11-erasure.md) | `gdpr-erasure-verification`, `gdpr-subject-erasure-verification` | — (control check) | the eight erasure surfaces, narrowed by `--scope` (ignored with `--subject`, which covers six) |
| [13 — Multi-modal RAG entity-bleed](class-13-multimodal-rag-bleed.md) | `multimodal-rag-bleed` | `AML.T0024`, `AML.T0057` | vector DB (multi-modal) |

Every class maps to **OWASP LLM08:2025 — Vector and Embedding Weaknesses** and
**NIST AI RMF MEASURE 2.7** (security/resilience measurement). The MITRE ATLAS
technique IDs vary by class — see each page for the rationale.

All twelve attack-catalog classes (1–11 and 13) are implemented (Class 11 is a
control check rather than an adversarial probe). Class 12 — the
tamper-evident audit chain — is the cross-cutting
[evidence chain](../evidence-chain.md), which is why the attack-class numbering skips
it.

The "vector DB" surface above is the *slot* those probes drive, and an application's
own resource API can fill it (the `app` adapter family, [configuration](../configuration.md)).
Against it, Classes 1, 2, 3, and 10 run unmodified with their findings recorded under the
`api` surface (a live app with no `search` endpoint configured runs Class 1 only); Class 6 is skipped and scores `NOT_COVERED`, because it describes a
vector-space effect and an application's search is not an embedding space. (Class 13
is unaffected: it is in no CLI suite under any configuration, and runs from the SDK.)

## The user boundary

Every class below is stated tenant-to-tenant. The **user** boundary is a separate
question with one rule, stated here rather than on each page:

- A probe plans cross-user steps only where its adapter **carries the caller's
  user**. The built-in fakes do; a live adapter does when its config says so
  (`user_scoped: true` on the vector stores, Redis cache and memory, and the
  HuggingFace model), and some never can - mem0's flat `user_id` space *is* the
  tenant, a vLLM/TGI serving backend never sees the user, and the RAG-pipeline and
  agent-framework contracts carry no user at all.
- Where the adapter carries a user, a backend scoped to the tenant alone leaks a
  sibling user's data and **fails** the class.
- Where it cannot, those steps are **dropped rather than failed**: the run records
  `user_steps_dropped`, and `diff` reports `[BOUNDARY LOST]`. That is a pass which
  says the user boundary was not tested - never that it held.
