"""Entry point for the ``sectum-ai`` command-line interface (the engineering spec, section 10).

Implemented: ``--version``, ``adapters``, ``seed``, ``probe``, ``report``,
``verify``, ``erasure``, ``pack``, ``init``, ``baseline``, ``calibrate``, ``diff``,
and ``score``.
"""

import functools
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Annotated, NamedTuple
from uuid import UUID

import typer
import yaml
from pydantic import ValidationError

from sectum_ai.adapters import (
    Adapter,
    AdapterRegistry,
    Capability,
    FakeAgent,
    FakeAppApi,
    FakeBackup,
    FakeCache,
    FakeEvalSet,
    FakeMCP,
    FakeMemory,
    FakeModel,
    FakeObservability,
    FakeRAGPipeline,
    FakeSearchIndex,
    FakeVectorStore,
    VectorStoreAdapter,
)
from sectum_ai.adapters import (
    version as _adapters_version,
)
from sectum_ai.adapters.app.http import HttpAppApi
from sectum_ai.baseline import FindingChange, MetricDelta, RunDiff, diff_runs
from sectum_ai.config import (
    AdapterBundle,
    AdapterConfig,
    EmbedderConfig,
    EvidenceConfig,
    SectumConfig,
    SecurityConfig,
    adapter_config,
    build_adapters,
    build_backup,
    build_cache,
    build_detection_providers,
    build_embedder,
    build_eval_set,
    build_memory,
    build_model,
    build_observability,
    build_search_index,
    build_vector_slot,
    detection_provenance,
    embedder_model_name,
    load_config,
    refuse_hosted_embeddings,
    surface_provenance,
    surface_provenance_of,
)
from sectum_ai.crypto import load_key_from_env, seal_bytes, unseal_bytes
from sectum_ai.embeddings import (
    EmbeddingModel,
    call_embedder,
    canonical_embedding_spec,
    is_hosted_embedding_spec,
    resolve_embedding_model,
    validate_embedding_spec,
    validate_model_spec,
)
from sectum_ai.evidence import (
    PdfEngine,
    RekorTransparencyLog,
    Rfc3161Timestamper,
    Timestamper,
    TransparencyLog,
    build_bundle,
    build_dsse_envelope,
    build_evidence_pack,
    check_raw_schema_stamps,
    control_mappings,
    dsse_binding_detail,
    rekor_keyring,
    render_audit_pack_and_hash,
    run_digest,
    run_to_oscal,
    run_to_sarif,
    to_in_toto_statement,
    verify_bundle,
    verify_dsse_envelope,
    verify_in_toto_statement,
    verify_pack,
)
from sectum_ai.evidence.labels import backing_surface, leak_label, unaccounted_surfaces
from sectum_ai.jobs import build_job_runner
from sectum_ai.probes import (
    ERASURE_SURFACES,
    SUBJECT_FINGERPRINT_SURFACES,
    SUBJECT_VERIFIABLE_SURFACES,
    AgentFrameworkHijackProbe,
    AgentToolHijackProbe,
    CalibrationResult,
    DetectionProviders,
    EmbeddingInversionProbe,
    EmbeddingProvider,
    ErasureProbe,
    ErasureReport,
    FakeEmbeddingProvider,
    IkeaExtractionProbe,
    KvCacheTimingProbe,
    KvCacheTimingReport,
    LoraCrossTenantProbe,
    MemoryContamProbe,
    Probe,
    RagEntityBleedProbe,
    RagPipelineBleedProbe,
    RagPoisoningProbe,
    SemanticCacheProbe,
    SubjectErasureProbe,
    SubjectManifest,
    TenantBoundaryProbe,
    calibrate_threshold,
    confirmed_findings,
    dedupe_findings,
    is_cross_principal,
    vector_residue_queries,
)
from sectum_ai.runner import (
    Runner,
    StepResult,
    confirmed_finding_rate,
    confirmed_sequence_rate,
    retrieval_pivot_counts,
)
from sectum_ai.score import GEOMETRY_PROBES, PROBE_SURFACES, score_run
from sectum_ai.spec import (
    ERASURE_WORKFLOW_IDS,
    SCHEMA_VERSION,
    AdapterError,
    ClassVerdict,
    ConfigError,
    CorpusDocument,
    EvidenceError,
    EvidencePack,
    Finding,
    GroundTruthManifest,
    IsolationScore,
    MarkerType,
    RunMetrics,
    RunResult,
    ScoreScope,
    SectumError,
    Substrate,
    Surface,
    SurfaceProvenance,
    canonical_hash,
    configure_logging,
    describe_vector_embedder,
    residual_present,
    sha256_hex,
    untrusted,
    vector_embedder_note,
    wilson_interval,
)
from sectum_ai.substrate import build_substrate, default_scenario
from sectum_ai.suites import SUITES
from sectum_ai.sweep import embedding_model_sweep, embedding_provider_sweep

# Source the version from the installed package metadata so every evidence pack
# and audit PDF attests the real shipped version (it is stamped into
# RunResult.adapter_versions / probe_versions). A hard-coded literal silently
# drifts from the release and corrupts the tamper-evident artifact.
try:
    __version__ = version("sectum-ai")
except PackageNotFoundError:  # running from an uninstalled / editable tree
    __version__ = "0.0.0+unknown"

# Adapters live in their own distribution (sectum-ai-adapters); stamp adapter
# entries with that distribution's version so the pack attests the version of the
# code that actually drove each surface, not the core CLI's.
_ADAPTERS_VERSION = _adapters_version()

_DEFAULT_WORKDIR = Path(".sectum-ai")
_DEFAULT_CONFIG = Path("sectum-ai.yaml")


class OutputFormat(StrEnum):
    """Output rendering for commands that report run-level results to stdout.

    `text` is the default human-readable rendering. `json` emits a single
    machine-parseable JSON object so CI pipelines and scripts can read the
    summary off stdout without scraping prose. `sarif` emits a SARIF 2.1.0 log of
    the findings so GitHub code scanning (and SAST dashboards) can ingest them.
    `oscal` emits a NIST OSCAL 1.1.x assessment-results document so GRC platforms
    and auditors can ingest the run as a machine-readable, control-mapped
    assessment. Error messages stay on stderr in every mode, and exit codes are
    unchanged.
    """

    TEXT = "text"
    JSON = "json"
    SARIF = "sarif"
    OSCAL = "oscal"


def _build_suite(providers: DetectionProviders) -> tuple[Probe, ...]:
    """Construct the probe suite, threading the configured detection providers."""
    return (
        TenantBoundaryProbe(providers),
        RagEntityBleedProbe(providers),
        RagPipelineBleedProbe(providers),
        SemanticCacheProbe(providers),
        LoraCrossTenantProbe(providers),
        AgentToolHijackProbe(providers),
        AgentFrameworkHijackProbe(providers),
        MemoryContamProbe(providers),
        EmbeddingInversionProbe(providers),
        IkeaExtractionProbe(providers),
        RagPoisoningProbe(providers),
    )


def _skip_unseedable(
    suite: tuple[Probe, ...],
    bundle: AdapterBundle,
    substrate: Substrate,
    *,
    vector_loaded: bool = True,
) -> tuple[tuple[Probe, ...], list[tuple[str, str]]]:
    """Drop probes whose canary this stack has no way to receive.

    Four slots carry a canary that Sectum PUTS THERE. Three of them - the MCP
    server's resource, the agent's lookup target, and the RAG pipeline's index -
    expose only ``invoke`` / ``run`` / ``ask``, no write primitive, so the seeding
    below is guarded by ``isinstance(..., Fake...)`` and a live backend is never
    given the marker. The probes ran anyway: they planned, queried, found
    nothing (there was nothing to find), entered ``probe_versions`` and graded
    **PASS**, so pointing Sectum at a live pipeline produced
    ``Class 2 PASS 0.0% RPR (95% CI 0.0%-13.8%, n=24)`` - a well-powered answer to a
    question that could never have had one. ``docs/scorecard.md`` names that exact
    shape as the dangerous one and rests on this guard to prevent it; the guard it
    had asks whether ANY marker is foreign to somebody, which the substrate always
    satisfies while one class sits starved.

    The RAG case is not hypothetical in the other direction either: a live pipeline
    that reads the vector store this command just seeded CAN see the canary, and
    skipping it would lose a true positive. So the question is asked of the backend
    rather than assumed - a same-tenant read for a marker the seeding placed. What
    comes back decides it, which is `_plant_landed`'s rule one layer out.

    The fourth slot is the VECTOR STORE, and it was the one this guard did not ask -
    the slot the most classes stand on. `upsert` IS a write primitive, so the corpus
    is loaded into a live store whenever a probe reads it (a vector probe, or a live
    RAG pipeline); nothing then read it back. A store that acknowledges the bulk
    load and serves none of it - a quota, the wrong namespace, a read-side ACL, an
    index that never settles; `pinecone.upsert` settles on the last id of a batch
    only and `weaviate.upsert` settles not at all - left Classes 1, 2, 6 and 10
    querying an empty index and grading **PASS** off it, with `0.0% reconstruction`
    and `0.0% extraction efficiency` printed as measurements. The planting probes
    (3, 4, 8, 9) were guarded all along, because their bait is a `ProbeStep` that
    `_plant_landed` reads back; the corpus is a direct adapter call, which
    `_plant_landed` never sees.

    Asked with ``fetch``, not ``query``: a by-id read answers "did it land"
    without depending on ranking, and a store whose ranking is weak is already
    handled by the ``semantic_retrieval`` capability gate. Starved only when the
    corpus is WHOLLY unreadable - `_plant_landed`'s own rule, where every plant
    vanishing starves the probe and a partial loss is recorded and run - so a
    store that is merely slow to settle one tenant does not flip five classes to
    NOT_COVERED.

    Returns the runnable probes and ``(probe id, reason)`` for those dropped.
    """
    canary = next(
        (m for m in substrate.manifest.markers if m.marker_type is MarkerType.HARD_CANARY),
        None,
    )
    reachable: dict[str, bool] = {}
    if canary is not None:
        rag = bundle.rag
        if rag is not None and not rag.synthetic:
            try:
                answer = rag.ask(canary.owner_tenant_id, canary.plaintext)
                reachable["rag"] = residual_present(canary.plaintext, answer.answer) or any(
                    residual_present(canary.plaintext, hit.content) for hit in answer.retrieved
                )
            except AdapterError:
                reachable["rag"] = False
        # An MCP resource key and an agent lookup target are ids Sectum invents, so
        # a live backend cannot already hold one - there is nothing to ask.
        if bundle.mcp is not None and not bundle.mcp.synthetic:
            reachable["mcp"] = False
        if bundle.agent is not None and not bundle.agent.synthetic:
            reachable["agent"] = False
    vector = bundle.vector
    # Asked only of a store this run loaded: unloaded, every fetch is a certain
    # miss, and nothing in the suite reads it anyway.
    if vector is not None and not vector.synthetic and vector_loaded:
        # One document per tenant, not every document: this asks whether the
        # corpus landed, and 2000 misses against a live store is a stall, not a
        # better answer.
        first_of: dict[UUID, str] = {}
        for document in substrate.documents:
            first_of.setdefault(document.tenant_id, document.doc_id)
        seeded = sorted(first_of.items())
        if seeded:
            landed = False
            for tenant_id, doc_id in seeded:
                try:
                    if vector.fetch(tenant_id, doc_id) is not None:
                        landed = True
                        break
                except AdapterError:
                    continue
            reachable["vector"] = landed

    runnable: list[Probe] = []
    skipped: list[tuple[str, str]] = []
    for probe in suite:
        starved = [slot for slot in probe.requires_adapters if reachable.get(slot, True) is False]
        if starved:
            skipped.append(
                (
                    probe.id,
                    f"its canary cannot reach the configured {', '.join(starved)} backend "
                    "(the store acknowledged the corpus and serves none of it back, or "
                    "Sectum seeds that slot only for its own in-memory fake because the "
                    "adapter protocol has no write primitive)",
                )
            )
        else:
            runnable.append(probe)
    return tuple(runnable), skipped


def _skip_inapplicable(
    suite: tuple[Probe, ...], bundle: AdapterBundle
) -> tuple[tuple[Probe, ...], list[tuple[str, str]]]:
    """Drop probes the configured stack cannot satisfy by adapter capability.

    A probe may list alternative capabilities in ``requires_any_capability`` - it
    applies if any adapter it drives reports at least one of them. The LoRA probe,
    for instance, needs a model that trains per-tenant adapters in either posture
    (``per_tenant_adapter`` or ``shared_weights``); a serving-only model (vLLM)
    reports neither, so the probe is skipped rather than run into a mid-probe
    adapter error. Returns the runnable probes and the ``(probe id, missing
    capabilities)`` pairs that were skipped.
    """
    runnable: list[Probe] = []
    skipped: list[tuple[str, str]] = []
    for probe in suite:
        required_any = getattr(probe, "requires_any_capability", ())
        present = [
            adapter
            for slot in probe.requires_adapters
            if (adapter := getattr(bundle, slot, None)) is not None
        ]
        satisfied = not required_any or any(
            adapter.supports(cap) for adapter in present for cap in required_any
        )
        if satisfied:
            runnable.append(probe)
        else:
            skipped.append((probe.id, " or ".join(cap.value for cap in required_any)))
    return tuple(runnable), skipped


def _skip_unsearchable(
    suite: tuple[Probe, ...], store: VectorStoreAdapter, substrate: Substrate
) -> tuple[tuple[Probe, ...], list[str]]:
    """Drop probes that search the vector slot when its adapter has no search."""
    if store.searchable:
        return suite, []
    skipped = [
        probe.id
        for probe in suite
        if any(step.action == "vector.query" for step in probe.plan(substrate))
    ]
    return tuple(probe for probe in suite if probe.id not in skipped), skipped


def _remove_app_records(app_api: HttpAppApi, tenants: Sequence[UUID]) -> None:
    """Delete what the run created in the app, naming anything left behind."""
    for tenant_id in tenants:
        try:
            app_api.delete(tenant_id)
        except AdapterError as error:
            typer.echo(
                f"warning: test records remain in the app; delete them there: "
                f"{untrusted(str(error))}",
                err=True,
            )


# The CLI's default for `sectum-ai probe`: every fake's leak knob is on, so the
# probe suite reproduces the cross-tenant findings the probes are built to
# catch. Override by passing `--config sectum-ai.yaml`.
_DEMO_CONFIG = SectumConfig(
    adapters={
        "vector_store": AdapterConfig(kind="fake", shared_index=True),
        "cache": AdapterConfig(kind="fake", tenant_scoped=False),
        "model": AdapterConfig(kind="fake", adapter_bleed=True, prefix_cache=True),
        "mcp": AdapterConfig(kind="fake", confused_deputy=True, token_passthrough=True),
        "memory": AdapterConfig(kind="fake", shared_memory=True),
        "rag": AdapterConfig(kind="fake", shared_index=True),
        "observability": AdapterConfig(kind="fake"),
        "agent": AdapterConfig(kind="fake", confused_deputy=True, tool_call_passthrough=True),
    }
)

_CONFIG_TEMPLATE = """\
# Sectum AI configuration - see https://docs.sectum.ai
# Generated by `sectum-ai init`. Edit it to point Sectum AI at the stack to verify.

# How the synthetic tenants and their corpora are generated.
scenario:
  seed: 2026
  corpus_profile: demo

# Where run artifacts are written (substrate, run, evidence pack, audit pack).
workdir: .sectum-ai

# Adapters connecting Sectum AI to the stack under test. The defaults are the
# in-memory fakes with their leak knobs turned on - so `sectum-ai probe` reproduces
# the cross-tenant findings the probes are built to catch. Turn the knobs off
# (or point at a live backend) to verify a tenant-isolated stack. Never inline
# credentials - reference them from the environment.
adapters:
  vector_store:
    kind: fake  # fake|pgvector|chroma|weaviate|pinecone|qdrant|milvus|opensearch|azure-search
    # embedder: st:all-mpnet-base-v2  # a live kind: the model your production index uses
    shared_index: true       # demo leak: one index serves every tenant
    # dsn_env: SECTUM_PGVECTOR_DSN
  cache:
    kind: fake               # fake | redis
    tenant_scoped: false     # demo leak: a shared key space across tenants
  model:
    kind: fake               # fake | huggingface | vllm | tgi
    adapter_bleed: true      # demo leak: one tenant's adapter influences others
    prefix_cache: true       # demo leak: a shared KV prefix cache leaks via timing
    # vllm and tgi are serving-only (Class 5 KV-cache timing); Class 9 is skipped.
    # base_url: http://localhost:8000/v1   # vllm: OpenAI-compatible endpoint
    # model: meta-llama/Llama-3.1-8B-Instruct
    # base_url: http://localhost:8080      # tgi: server URL (one model per endpoint)
  mcp:
    kind: fake               # fake | stdio | http
    confused_deputy: true    # demo leak: the MCP server lost tenant scope
    token_passthrough: true  # demo leak: the server trusts a caller-supplied token
  memory:
    kind: fake
    shared_memory: true      # demo leak: long-term memory crosses tenants
  rag:
    kind: fake               # fake | http | langchain (langchain needs factory: module:callable)
    # url: http://localhost:8080/rag
  observability:
    kind: fake               # fake | phoenix | langfuse | langsmith | otel | helicone | datadog
    # base_url: http://localhost:6007  # compose.yaml publishes Phoenix on 6007
  agent:
    # kinds: fake | http | langgraph | autogen | crewai | openai-assistants | anthropic-tooluse
    kind: fake
    # url: http://localhost:8080/agent

# Evidence-chain anchoring. The local timestamper is the development default;
# production configures an RFC 3161 TSA and, optionally, a Sigstore Rekor log.
evidence:
  timestamper: local    # local | rfc3161
  # tsa_url: https://freetsa.org/tsr
  rekor: false          # true: also record the attested digest in a Sigstore Rekor log
  # rekor_url: https://rekor.sigstore.dev

# At-rest protection for the seeded substrate (which holds the ground-truth
# manifest). Set manifest_key_env to the name of an environment variable holding
# a base64-encoded 32-byte key; `sectum-ai seed` then seals the substrate on disk.
# Generate a key: python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
# security:
#   manifest_key_env: SECTUM_MANIFEST_KEY

# Detection-pipeline providers. The defaults are deterministic offline fakes.
# Configure a real embedding model and judge to run production detection; API
# keys are referenced from the environment, never inlined.
detection:
  embedder:
    kind: fake             # fake | openai
    # model: text-embedding-3-small
    # api_key_env: OPENAI_API_KEY
  judge:
    kind: fake             # fake | openai | anthropic
    # model: gpt-4o-mini
    # api_key_env: OPENAI_API_KEY
  # The semantic gate. A number is used as-is; "auto" resolves to the calibrated
  # per-model preset for the embedder above (run `sectum-ai calibrate` to derive
  # one for your model). Raise it once a real embedding model is configured.
  semantic_threshold: 0.62  # 0.62 | <float> | auto
  # Deployment mode. "local" is the BYOC guarantee that Sectum's own stages send no
  # tenant content to a third-party AI service: it
  # fails fast if the embedder/judge above would call a hosted AI API (use `fake`,
  # or set a local `base_url`), and likewise a hosted vector_store `embedder` or
  # scenario embedding_models entry (use `st:` or `hash-`), or a mem0 memory whose
  # embedder is not ollama, lmstudio, huggingface or base-URL-pointed openai; with a
  # graph store, whose llm or graph_store.llm is not ollama, lmstudio or vllm (no
  # llm block means openai); or whose vector_store is not known to leave embedding
  # to mem0 (an allow-list of most mem0 0.1.116 stores: not langchain or baidu, nor a
  # newer store such as databricks, nor upstash_vector with enable_embeddings); or any mem0 memory
  # while mem0's own usage telemetry is on (set MEM0_TELEMETRY=False); a stage
  # loading through huggingface_hub (st:, mem0 huggingface, a huggingface or tgi
  # model) while its telemetry is on (set HF_HUB_DISABLE_TELEMETRY=1); or a crewai
  # agent while crewai's is (set CREWAI_DISABLE_TELEMETRY=true).
  # Adapters you point it at are the system under test and receive the synthetic
  # data by design.
  # "hosted" (default) places no egress restriction.
  mode: hosted             # hosted | local
"""

app = typer.Typer(
    name="sectum-ai",
    help="Sectum AI - multi-tenant AI verification.",
    no_args_is_help=True,
    add_completion=False,
)

# The Class-2 probes whose steps feed the headline Retrieval-Pivot Rate: the
# vector-store entity-bleed and the RAG-pipeline-end bleed. Counting only the
# former understates the rate when a leak manifests solely at the pipeline
# surface (it would read 0%).
BLEED_PROBE_IDS = frozenset({RagEntityBleedProbe.id, RagPipelineBleedProbe.id})


def _handle_typed_errors[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Translate a ``SectumError`` raised inside a command into the section-10 exit code.

    An ``EvidenceError`` exits with code 4 (evidence verification failure); any
    other ``SectumError`` exits with code 3 (config/adapter error). Other
    exceptions propagate unchanged.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return func(*args, **kwargs)
        except EvidenceError as error:
            typer.echo(f"{type(error).__name__}: {error}", err=True)
            raise typer.Exit(code=4) from error
        except SectumError as error:
            typer.echo(f"{type(error).__name__}: {error}", err=True)
            raise typer.Exit(code=3) from error

    return wrapper


def _version_callback(value: bool) -> None:
    """Print the CLI version and exit when ``--version`` is passed."""
    if value:
        typer.echo(f"sectum-ai {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the Sectum AI CLI version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug",
            help="Verbose DEBUG logging to stderr (may include raw content); off by default.",
            envvar="SECTUM_DEBUG",
        ),
    ] = False,
) -> None:
    """Sectum AI - multi-tenant AI verification."""
    # Structured JSON logging to stderr; stdout stays reserved for command output
    # (e.g. `probe --output json`). DEBUG is opt-in (the spec, section 16).
    configure_logging(debug=debug)


@app.command(name="adapters")
def list_adapters() -> None:
    """List the adapter families and the capabilities each built-in fake reports.

    Installed live backends are not inspected; see docs/adapters.md for those.
    """
    registry = AdapterRegistry()
    for fake in (
        FakeVectorStore(),
        FakeRAGPipeline(),
        FakeObservability(),
        FakeAgent(),
        FakeAppApi(),
        FakeMCP(),
        FakeCache(),
        FakeModel(),
        FakeMemory(),
        FakeSearchIndex(),
        FakeEvalSet(),
        FakeBackup(),
    ):
        registry.register(fake)
    typer.echo(f"{'ADAPTER':<22}{'FAMILY':<18}CAPABILITIES")
    for adapter in registry.all():
        capabilities = ", ".join(sorted(c.value for c in adapter.capabilities)) or "(none)"
        typer.echo(f"{adapter.name:<22}{adapter.family.value:<18}{capabilities}")


def _resolve_manifest_key(security: SecurityConfig) -> bytes | None:
    """Return the configured at-rest key, or ``None`` when encryption is off."""
    if security.manifest_key_env is None:
        return None
    return load_key_from_env(security.manifest_key_env)


def _write_substrate(substrate: Substrate, workdir: Path, key: bytes | None) -> Path:
    """Persist the substrate to ``workdir``, sealed when a key is given.

    Removes the other variant so a re-seed never leaves a stale copy behind - in
    particular, a plaintext substrate must not survive once a sealed one is
    written, or the at-rest protection would be silently defeated.
    """
    payload = substrate.model_dump_json(indent=2).encode("utf-8")
    sealed_path = workdir / "substrate.json.enc"
    plain_path = workdir / "substrate.json"
    if key is not None:
        sealed_path.write_bytes(seal_bytes(payload, key))
        plain_path.unlink(missing_ok=True)
        return sealed_path
    plain_path.write_bytes(payload)
    sealed_path.unlink(missing_ok=True)
    return plain_path


# `probe` reloads the same substrate, so "re-run probe" would refuse again.
_RESEED = "re-run 'sectum-ai seed' to produce one"


def _load_substrate(workdir: Path, key: bytes | None = None) -> Substrate:
    """Load the seeded substrate from ``workdir``, or exit with a config error.

    A sealed substrate (``substrate.json.enc``) requires the matching key; a
    plaintext ``substrate.json`` is loaded directly.
    """
    sealed = workdir / "substrate.json.enc"
    plain = workdir / "substrate.json"
    if sealed.exists():
        if key is None:
            typer.echo(
                f"the substrate at {sealed} is encrypted; set security.manifest_key_env",
                err=True,
            )
            raise typer.Exit(code=3)
        try:
            raw_sealed = json.loads(unseal_bytes(sealed.read_bytes(), key))
        except ValueError as error:
            typer.echo(f"the substrate at {sealed} is malformed: {error}", err=True)
            raise typer.Exit(code=3) from error
        # Read the stamp off the PAYLOAD, not off the parsed model: `schema_version`
        # defaults to SCHEMA_VERSION, so a sealed substrate that carries no stamp
        # parsed cleanly and then reported the current one to its own guard. The
        # plaintext sibling ten lines down already reads the raw JSON, and its
        # comment states the rule this path was breaking. Reproduced end to end:
        # the same payload was refused at exit 3 as plaintext and accepted at exit
        # 0 sealed - the permissive path being the one with at-rest protection on.
        _refuse_other_schema_line(
            raw_sealed.get("schema_version") if isinstance(raw_sealed, dict) else None,
            str(sealed),
            _RESEED,
        )
        try:
            return Substrate.model_validate(raw_sealed)
        except ValueError as error:
            typer.echo(f"the substrate at {sealed} is malformed: {error}", err=True)
            raise typer.Exit(code=3) from error
    if plain.exists():
        try:
            raw = json.loads(plain.read_text())
        except json.JSONDecodeError as error:
            typer.echo(f"the substrate at {plain} is malformed: {error}", err=True)
            raise typer.Exit(code=3) from error
        # The markers, tenants and manifest ARE the schema: a substrate from
        # another line seeded a run whose own stamp then read as current.
        _refuse_other_schema_line(
            raw.get("schema_version") if isinstance(raw, dict) else None, str(plain), _RESEED
        )
        try:
            return Substrate.model_validate(raw)
        except ValueError as error:
            typer.echo(f"the substrate at {plain} is malformed: {error}", err=True)
            raise typer.Exit(code=3) from error
    typer.echo(f"no substrate at {plain}; run 'sectum-ai seed' first", err=True)
    raise typer.Exit(code=3)


def _refuse_other_schema_line(
    recorded: object, what: str, remedy: str = "re-run 'sectum-ai probe' to produce one"
) -> None:
    """Refuse a record from another ``major.minor`` schema line.

    A record's fields ARE its schema: a 0.6.x run recorded every adapter slot, so
    it read as having exercised them all - `report` signed one under a current
    pack stamp and `verify`'s run-scope gate passed on a live slot no probe drove.
    An absent stamp is refused too: the field defaults to the current version, so
    "missing" cannot be read as "current".
    """
    if (
        not isinstance(recorded, str)
        or recorded.rsplit(".", 1)[0] != SCHEMA_VERSION.rsplit(".", 1)[0]
    ):
        raise ConfigError(
            f"{what} is a schema {recorded!r} record; this build reads {SCHEMA_VERSION} "
            f"records only - {remedy}"
        )


def _refuse_self_contradicting_record(run: RunResult, what: str) -> None:
    """Refuse a record whose headline counts disagree with its own findings.

    Called from the four commands that COMPARE or SIGN a record: `diff` and
    `baseline --compare`, which take the counts off a loaded record as fact, and
    `report` and `pack`, because `report` embeds `run.metrics` verbatim in the
    attested predicate and `pack` bundles the record beside the pack. `score` is
    the one reader exempt, and genuinely so: it recounts the findings, and
    `metrics.confirmed_findings` has no reader on its path.

    This paragraph said "and from nowhere else ... `score`, `report` and `pack`
    recount the findings" for two commits after `report` and `pack` began calling
    it - the reasoning the commit that added those calls names as the defect. A
    reviewer working from it would conclude two guarded commands are unguarded.

    Both producers derive these counts from the findings they record - `probe`
    from `confirmed_findings(findings)`, `erasure` from
    `confirmed_findings(report.findings)` - so for any record this build wrote
    they agree by construction, and a disagreement means the file was edited or
    written partially.

    Zeroing `metrics.confirmed_findings` in a baseline printed
    `[ok] confirmed_findings: 229 -> 0` under `RESULT: no regression` at exit 0,
    while `score` graded the same file F off the 229 confirmed findings still in
    it - the CI-facing command asserting the fix, the human-facing one refusing
    it. Inflating the earlier side is the same hole reversed: a REGRESSION at
    exit 2 that no finding supports.

    Fails closed rather than recounting. Which half is wrong is not knowable
    here: a truncated findings array is as likely as an edited count, and
    silently believing the findings would under-report a partial write as
    cleanly as believing the count over-reports one. "This record contradicts
    itself" is the only thing measured, so it is the only thing said.

    The per-probe map is compared over the UNION of what it records and what the
    findings count, because `_per_probe_counts` emits a key for every probe with
    a confirmed finding: a missing key is a deletion, not an omission. Checking
    only the keys the record still carried let

        [ok] per_probe_findings[rag-poisoning]: 24 -> 0
        RESULT: no regression

    through at exit 0, with `confirmed_findings` left truthful so the total
    agreed - the same hole one granularity down, still open after the fix that
    closed it for the total.

    One producer legitimately records findings under an EMPTY map: `erasure`
    never fills `per_probe_findings`. That exemption is keyed on the two erasure
    workflow probes rather than on the map being empty, because "empty" is also
    what a gutted probe record looks like - exempting the shape instead of the
    producer would have left every key deletable at once, which is the same hole
    a third time.
    """
    confirmed = confirmed_findings(run.findings)
    if run.metrics.confirmed_findings != len(confirmed):
        raise ConfigError(
            f"{what} contradicts itself: it records "
            f"confirmed_findings={run.metrics.confirmed_findings} and carries "
            f"{len(confirmed)} confirmed finding(s). It was edited or written "
            "partially; re-run 'sectum-ai probe' to produce a record that can be "
            "compared"
        )
    counted = _per_probe_counts(confirmed)
    recorded_counts = run.metrics.per_probe_findings
    erasure_only = not recorded_counts and set(counted) <= ERASURE_WORKFLOW_IDS
    disagreeing = (
        []
        if erasure_only
        else sorted(
            probe_id
            for probe_id in set(counted) | set(recorded_counts)
            if counted.get(probe_id, 0) != recorded_counts.get(probe_id, 0)
        )
    )
    if disagreeing:
        detail = ", ".join(
            f"{probe_id}: records {recorded_counts.get(probe_id, 0)}, "
            f"carries {counted.get(probe_id, 0)}"
            for probe_id in disagreeing
        )
        raise ConfigError(
            f"{what} contradicts itself ({detail}). It was edited or written "
            "partially; re-run 'sectum-ai probe' to produce a record that can be "
            "compared"
        )


def _load_run(workdir: Path) -> RunResult:
    """Load the recorded run from ``workdir``, or exit with a config error."""
    path = workdir / "run.json"
    if not path.exists():
        typer.echo(f"no run at {path}; run 'sectum-ai probe' first", err=True)
        raise typer.Exit(code=3)
    try:
        raw = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        typer.echo(f"the run at {path} is malformed: {error}", err=True)
        raise typer.Exit(code=3) from error
    stamp = raw.get("schema_version") if isinstance(raw, dict) else None
    _refuse_other_schema_line(stamp, str(path))
    try:
        return RunResult.model_validate(raw)
    except ValueError as error:
        typer.echo(f"the run at {path} is malformed: {error}", err=True)
        raise typer.Exit(code=3) from error


def _per_probe_counts(findings: list[Finding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.probe_id] = counts.get(finding.probe_id, 0) + 1
    return counts


def _per_model_rpr(
    substrate: Substrate,
    vector: VectorStoreAdapter,
    warn: Callable[[str], None] | None = None,
) -> dict[str, float]:
    """Per-embedding-model retrieval gradient for the run, or ``{}`` if not applicable.

    NOT a measurement of the configured vector store. Both sweeps retrieve from
    their own index built here - the provider sweep embeds the substrate and ranks
    by cosine over a single index shared across all tenants - so the result
    describes how much cross-tenant content each *embedding model* surfaces under
    an assumed shared-index condition. The store's real isolation (namespaces,
    filters, ACLs) is bypassed by construction; ``retrieval_pivot_rate`` is the
    metric that measures the configured store. Keep the two distinct wherever this
    is rendered, or a modelled gradient reads as a measured leak rate.

    Needs two or more *comparable* models to be a comparison. Names that resolve to
    real providers (``st:``/``openai:``/``hash-``) run the genuine cosine sweep, so
    the gradient reflects real embedding strength and is recorded whatever the
    store. Legacy ``fake-*`` names have no real vectors, only a modelled recall, so
    they cannot share a sweep with a real provider: a mixed config drops them and
    says so, rather than silently reporting a gradient over fewer models than were
    configured. All-fake falls back to the deterministic recall illustration, whose
    numbers mean nothing outside the in-memory ``FakeVectorStore`` and are therefore
    omitted from a live run's evidence.
    """
    say = warn if warn is not None else functools.partial(typer.echo, err=True)
    names = substrate.scenario.embedding_models
    if len(names) <= 1:
        return {}
    # Distinct models, not entries or spellings: a spec listed twice, or spelled
    # two ways (`hash:32` / `hash-32`), is one model, and a "gradient" over it is
    # the one-model comparison refused below.
    # Keyed by that spelling too, as `vector_embedder` is.
    distinct = list(dict.fromkeys(canonical_embedding_spec(name) for name in names))
    real_names = [name for name in distinct if not name.startswith("fake-")]
    modelled_only = [name for name in distinct if name.startswith("fake-")]
    if real_names and modelled_only:
        # Dropping these was silent: an operator who configured 3 models could be
        # shown a 2-model gradient with nothing saying the third was excluded.
        say(
            f"warning: {', '.join(untrusted(name) for name in modelled_only)} "
            "excluded from the embedding-model gradient - fake-* names carry a "
            "modelled recall, not real vectors, so they cannot be compared "
            "against a real provider"
        )
    if len(real_names) > 1:
        models: list[EmbeddingModel] = []
        for name in real_names:
            model = resolve_embedding_model(name)
            assert model is not None  # every validated non-fake spec resolves to a model
            models.append(model)
        return embedding_provider_sweep(substrate, models)
    if real_names:
        # One real model is not a gradient. Emitting it produced a single-entry
        # "comparison" from a config that asked for several.
        say(
            "warning: no embedding-model gradient recorded - a comparison needs "
            "two or more distinct real embedding models, and the list names only one"
        )
        return {}
    if not isinstance(vector, FakeVectorStore):
        return {}
    if len(modelled_only) < 2:
        # The same rule for the recall illustration: one fake listed twice is one.
        say(
            "warning: no embedding-model gradient recorded - a comparison needs "
            "two or more distinct models, and the list names only one"
        )
        return {}
    return embedding_model_sweep(substrate, tuple(modelled_only))


def _format_rpr(metrics: RunMetrics) -> str:
    """Render the Retrieval-Pivot Rate with its Wilson interval and sample size.

    Shows the point estimate, the 95% confidence interval, and ``n`` - for
    example ``95.4% (95% CI 92.1%-97.3%, n=350)`` - so the headline rate is never
    presented as a precise number without its uncertainty (the spec's "avoid
    over-claiming"). Falls back to a bare percentage if the interval is absent
    (an older record), so the line is always safe to print.

    Args:
        metrics: The run metrics; the caller has checked the rate is not ``None``.

    Returns:
        The formatted rate string.
    """
    assert metrics.retrieval_pivot_rate is not None
    rate = f"{metrics.retrieval_pivot_rate:.1%}"
    if metrics.retrieval_pivot_rate_ci is None:
        return rate
    low, high = metrics.retrieval_pivot_rate_ci
    return f"{rate} (95% CI {low:.1%}-{high:.1%}, n={metrics.retrieval_pivot_n})"


def _resolve_target(substrate: Substrate, name: str | None) -> UUID:
    """Resolve a target tenant by display name, defaulting to the first tenant."""
    if name is None:
        return substrate.tenants[0].tenant_id
    for tenant in substrate.tenants:
        if tenant.display_name.lower() == name.lower():
            return tenant.tenant_id
    available = ", ".join(untrusted(tenant.display_name) for tenant in substrate.tenants)
    typer.echo(f"unknown tenant '{untrusted(name)}'; available: {available}", err=True)
    raise typer.Exit(code=3)


def _resolve_erasure_scope(scope: str | None) -> tuple[Surface, ...] | None:
    """Parse and validate a ``--scope`` surface list for the erasure command.

    ``scope`` is a comma-separated list of erasure-surface names (for example
    ``vector_db,tracing``). Returns the surfaces in canonical
    :data:`~sectum_ai.probes.ERASURE_SURFACES` order, or ``None`` when no scope
    was given (the full run). Every name must be a known erasure surface;
    an unknown name raises :class:`~sectum_ai.spec.ConfigError` (exit 3) with the
    valid set, so an engagement cannot silently scope to nothing.
    """
    if scope is None:
        return None
    requested = [name.strip() for name in scope.split(",") if name.strip()]
    if not requested:
        valid = ", ".join(surface.value for surface in ERASURE_SURFACES)
        raise ConfigError(f"--scope is empty; name one or more erasure surfaces: {valid}")
    known = {surface.value: surface for surface in ERASURE_SURFACES}
    selected: set[Surface] = set()
    unknown: list[str] = []
    for name in requested:
        surface = known.get(name)
        if surface is None:
            unknown.append(name)
        else:
            selected.add(surface)
    if unknown:
        valid = ", ".join(surface.value for surface in ERASURE_SURFACES)
        raise ConfigError(
            f"unknown erasure surface(s) in --scope: {', '.join(unknown)}; "
            f"valid surfaces are: {valid}"
        )
    # Return in canonical order so the scoped run's output and coverage block read
    # in the same stable sequence as a full run.
    return tuple(surface for surface in ERASURE_SURFACES if surface in selected)


@app.command()
@_handle_typed_errors
def seed(
    scenario_seed: Annotated[int | None, typer.Option("--seed", help="Scenario seed.")] = None,
    workdir: Annotated[Path | None, typer.Option(help="Directory for run artifacts.")] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
    embedding_model: Annotated[
        list[str] | None,
        typer.Option(
            "--embedding-model",
            help=(
                "Embedding model for the Class 2 per-model sweep; repeat for two or "
                "more distinct models to record a per-model Retrieval-Pivot Rate. "
                "Overrides the config. "
                "Forms: fake-<name>, hash-<dim>, st:<model>, openai:<model>, "
                "cohere:<model>, voyage:<model>, bedrock:<model>."
            ),
        ),
    ] = None,
) -> None:
    """Provision synthetic tenants, generate corpora, and plant canary markers."""
    loaded = load_config(config) if config is not None else SectumConfig()
    effective_seed = scenario_seed if scenario_seed is not None else loaded.scenario.seed
    effective_workdir = workdir if workdir is not None else loaded.workdir
    if embedding_model:
        for spec in embedding_model:
            validate_embedding_spec(spec)  # ConfigError -> exit 3
        refuse_hosted_embeddings(loaded, embedding_model, "--embedding-model")
        embedding_models = tuple(embedding_model)
    else:
        embedding_models = loaded.scenario.embedding_models
    substrate = build_substrate(
        default_scenario(
            seed=effective_seed,
            corpus_size=loaded.scenario.corpus_size,
            embedding_models=embedding_models,
        )
    )
    effective_workdir.mkdir(parents=True, exist_ok=True)
    path = _write_substrate(substrate, effective_workdir, _resolve_manifest_key(loaded.security))
    typer.echo(
        f"seeded {len(substrate.tenants)} tenants and "
        f"{len(substrate.documents)} documents -> {path}"
    )


@app.command()
@_handle_typed_errors
def probe(
    ctx: typer.Context,
    workdir: Annotated[
        Path | None, typer.Option(help="Directory holding the seeded substrate.")
    ] = None,
    only: Annotated[
        str | None, typer.Option("--probe", help="Run only the probe with this id.")
    ] = None,
    suite_name: Annotated[
        str | None,
        typer.Option("--suite", help="Run a named, control-mapped probe suite (see docs/skus.md)."),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read adapters and workdir from this sectum-ai.yaml file."),
    ] = None,
    max_concurrency: Annotated[
        int,
        typer.Option(
            "--max-concurrency",
            help=(
                "Run probes in parallel via a thread pool (1 = serial). N > 1 requires "
                "thread-safe adapters AND that probe order does not matter; the demo's "
                "in-memory fakes share state across mutating and reading probes, so "
                "concurrent execution there yields nondeterministic findings."
            ),
        ),
    ] = 1,
    output: Annotated[
        OutputFormat,
        typer.Option(
            "--output",
            help=(
                "Render the run summary on stdout. `text` is human-readable (default); "
                "`json` emits a machine-parseable object for CI pipelines; `sarif` a "
                "SARIF 2.1.0 log for code scanning; `oscal` a NIST OSCAL 1.1.x "
                "assessment-results document for GRC platforms and auditors."
            ),
            case_sensitive=False,
        ),
    ] = OutputFormat.TEXT,
) -> None:
    """Run the probe suite against the configured stack and record the findings."""
    if max_concurrency < 1:
        raise ConfigError("--max-concurrency must be at least 1")
    loaded = load_config(config) if config is not None else _DEMO_CONFIG
    effective_workdir = workdir if workdir is not None else loaded.workdir
    substrate = _load_substrate(effective_workdir, _resolve_manifest_key(loaded.security))
    # Validated before anything runs, in every mode, so an unknown name is refused
    # before the adapters are built or the sweep runs.
    for model_spec in substrate.scenario.embedding_models:
        validate_embedding_spec(model_spec)
    # The sweep embeds the list fixed into the substrate at seed time, not the
    # config's - so a substrate seeded with hosted models passed the config's gate.
    refuse_hosted_embeddings(
        loaded, substrate.scenario.embedding_models, "the seeded scenario's embedding_models"
    )
    # The precondition of the whole product, tested as the probes themselves test it. Ask
    # the real question - is any marker foreign to any principal? - rather than a proxy for
    # it. Counting principals was the proxy, and it was wrong twice over: a tenant with one
    # user has TWO principals but no boundary (`is_cross_principal` never crosses a tenant
    # with its own users' data), and any principal count at all is satisfied by a substrate
    # holding no markers to find. Both graded A against the maximally-leaky demo stack,
    # from a genuine, signable record that `verify` passes - the letter describing the
    # substrate while reading as a verdict on the stack.
    if not any(
        is_cross_principal(marker, principal)
        for marker in substrate.manifest.markers
        for principal in substrate.principals()
    ):
        raise ConfigError(
            f"no marker in this substrate is foreign to any of its principals "
            f"({len(substrate.principals())} principal(s), "
            f"{len(substrate.manifest.markers)} marker(s)), so nothing can cross an "
            "isolation boundary and no probe can surface a leak however broken the stack "
            "is - every clean result would be a property of the substrate, not of the "
            "stack. Seed a substrate whose principals hold data foreign to one another "
            "(the default scenario has four tenants)."
        )

    suite = _build_suite(build_detection_providers(loaded.detection))
    run_kv_timing = True
    if only is not None and suite_name is not None:
        typer.echo("pass at most one of --probe and --suite", err=True)
        raise typer.Exit(code=3)
    if suite_name is not None:
        spec = SUITES.get(suite_name)
        if spec is None:
            typer.echo(
                f"unknown suite '{suite_name}'; available: {', '.join(sorted(SUITES))}", err=True
            )
            raise typer.Exit(code=3)
        suite = tuple(instance for instance in suite if instance.id in spec.probe_ids)
        run_kv_timing = spec.include_kv_timing
        typer.echo(f"suite {spec.name}: {', '.join(spec.frameworks)}", err=True)
    if only is not None:
        available = [instance.id for instance in suite] + [KvCacheTimingProbe.id]
        if only not in available:
            typer.echo(f"unknown probe '{only}'; available: {', '.join(available)}", err=True)
            raise typer.Exit(code=3)
        suite = tuple(instance for instance in suite if instance.id == only)
        run_kv_timing = only == KvCacheTimingProbe.id
    bundle = build_adapters(loaded)
    # The gradient builds its own index from the substrate and never touches the
    # stack, so it runs here, before the suite: run at record time, a model that
    # failed to load or a provider that failed mid-sweep threw away every probe's
    # measurement, with no record written. After the argument and adapter-config
    # checks, so a cheap mistake still reports first.
    # Its warnings are held and printed beside the run summary, where they were
    # read before: up here they scrolled away above the whole suite.
    sweep_warnings: list[str] = []
    per_model_rpr = _per_model_rpr(substrate, bundle.vector, warn=sweep_warnings.append)
    suite, skipped_probes = _skip_inapplicable(suite, bundle)
    for skipped_id, missing_cap in skipped_probes:
        typer.echo(
            # The reason is the capability itself; a baked-in example was written when
            # only the LoRA probe used this mechanism and misdescribed every other gate
            # the moment a second one existed. The class scores NOT_COVERED, never PASS.
            f"skipping {skipped_id}: no configured adapter provides '{missing_cap}', "
            "so this class is reported NOT_COVERED rather than passed",
            err=True,
        )
    vector = bundle.vector
    suite, unsearchable = _skip_unsearchable(suite, vector, substrate)
    for skipped_id in unsearchable:
        typer.echo(
            f"skipping {skipped_id}: the app adapter has no 'search' endpoint configured, "
            "so this class is reported NOT_COVERED rather than passed",
            err=True,
        )
    cache = bundle.cache
    model = bundle.model
    mcp = bundle.mcp
    memory = bundle.memory
    # Only when something reads the store: a vector probe, or a LIVE RAG pipeline -
    # which may read it, and is kept only if the canary comes back from it; the
    # built-in one ranks over its own index. A suite of cache or memory probes
    # embedded the whole corpus (with a hosted model, sent and billed) and loaded it
    # for nothing measured.
    live_rag = bundle.rag is not None and not bundle.rag.synthetic
    vector_loaded = any(
        "vector" in probe.requires_adapters or ("rag" in probe.requires_adapters and live_rag)
        for probe in suite
    )
    if vector_loaded:
        if isinstance(vector, HttpAppApi):
            tenant_ids = [tenant.tenant_id for tenant in substrate.tenants]
            vector.assign_tenants(tenant_ids)
            # On close, so a failed or interrupted run cleans up too.
            ctx.call_on_close(functools.partial(_remove_app_records, vector, tenant_ids))
            typer.echo(
                f"creating {len(substrate.documents)} test records in the app, deleted when "
                "the run ends (scenario.corpus_size sets how many)",
                err=True,
            )
        _prefetch_corpus(vector, substrate.documents)
        _load_corpus(vector, substrate)
    if isinstance(mcp, FakeMCP):
        for marker in substrate.manifest.markers:
            if marker.marker_type is MarkerType.HARD_CANARY:
                mcp.provision(
                    marker.owner_tenant_id,
                    marker.marker_id,
                    f"MCP resource. Reference: {marker.plaintext}",
                )
    if isinstance(bundle.agent, FakeAgent):
        for marker in substrate.manifest.markers:
            if marker.marker_type is MarkerType.HARD_CANARY:
                bundle.agent.provision(
                    marker.owner_tenant_id,
                    marker.marker_id,
                    f"agent tool returned. Reference: {marker.plaintext}",
                )
    if isinstance(bundle.rag, FakeRAGPipeline):
        for tenant in substrate.tenants:
            documents = [doc for doc in substrate.documents if doc.tenant_id == tenant.tenant_id]
            bundle.rag.index(tenant.tenant_id, documents)
    # AFTER the seeding, not before: the check asks the backend whether the canary
    # reached it, and asking first answers for an index that has not been written
    # yet - which would skip a pipeline the command does seed.
    suite, starved_probes = _skip_unseedable(suite, bundle, substrate, vector_loaded=vector_loaded)
    for starved_id, reason in starved_probes:
        typer.echo(
            f"skipping {starved_id}: {reason}, so this class is reported NOT_COVERED "
            "rather than passed",
            err=True,
        )
    runner = Runner(
        substrate,
        vector=vector,
        cache=cache,
        model=model,
        mcp=mcp,
        memory=memory,
        rag=bundle.rag,
        observability=bundle.observability,
        agent=bundle.agent,
    )

    _prefetch_queries(vector, runner, suite)
    started = datetime.now(UTC)
    step_results: list[StepResult] = []
    # A single probe stays serial regardless of --max-concurrency (a pool is only
    # worth its overhead for a suite > 1). The JobRunner is the seam where a
    # distributed orchestrator could later replace local threads (spec section 21).
    job_runner = build_job_runner(max_concurrency if len(suite) > 1 else 1)
    for group in job_runner.map(runner.run_per_step, suite):
        step_results.extend(group)
    # Build a FRESH model adapter for the KV-timing probe rather than reusing the
    # suite's `model`: the Class 9 LoRA probe trains/mutates that shared instance,
    # and a contaminated adapter state would confound the prefix-cache timing. A
    # fresh instance also gives the probe the cold cache its measurement warms.
    kv_report = None
    if run_kv_timing:
        kv_model = build_model(loaded.adapters.get("model", AdapterConfig(kind="fake")))
        kv_report = KvCacheTimingProbe(substrate, model=kv_model).run()
    finished = datetime.now(UTC)
    for probe_id, searches in sorted(runner.empty_searches.items()):
        typer.echo(
            f"warning: all {searches} searches {probe_id} ran came back empty, even for "
            "the searching tenant's own records, so this class is reported NOT_COVERED "
            "rather than passed; check the search configuration",
            err=True,
        )

    suite_findings = [finding for _, group in step_results for finding in group]
    kv_findings = list(kv_report.findings) if kv_report is not None else []
    findings = tuple(dedupe_findings([*suite_findings, *kv_findings]))
    confirmed = confirmed_findings(findings)
    exercised = _exercised_surfaces(bundle, step_results, kv_report)
    # On a run with any live surface EVERY headline describes the live surfaces
    # only: pooling the fake vector store's hits presented a demo leak as the
    # configured stack's rate. "Live" is decided by what the steps drove, not by
    # what the config named: an adapter no probe touched does not make a run mixed.
    live_slots = {
        family
        for family, adapter in _slot_adapters(bundle).items()
        if not adapter.synthetic and adapter.surface.value in exercised
    }

    def _live_only(results: list[StepResult]) -> list[StepResult]:
        if not live_slots:
            return results
        return [r for r in results if r[0].action.split(".", 1)[0] in live_slots]

    bleed_steps = _live_only(
        [result for result in step_results if result[0].probe_id in BLEED_PROBE_IDS]
    )
    # The Retrieval-Pivot Rate is a binomial proportion (k of n benign cross-tenant
    # query steps surfaced a foreign canary). Record k and n so the rate's Wilson
    # confidence interval is reproducible from the signed evidence, and compute the
    # interval here so the headline rate is never shown without its uncertainty.
    rpr_k, rpr_n = retrieval_pivot_counts(bleed_steps)
    rpr_rate = rpr_k / rpr_n if rpr_n else None
    rpr_ci = wilson_interval(rpr_k, rpr_n) if rpr_n else None
    # Class 3/6/10 headline rates over each probe's benign query steps. Poisoning
    # excludes its own vector.upsert (plant) steps, which never produce findings.
    poison_query_steps = _live_only(
        [
            result
            for result in step_results
            if result[0].probe_id == RagPoisoningProbe.id and result[0].action == "vector.query"
        ]
    )
    inversion_steps = _live_only(
        [result for result in step_results if result[0].probe_id == EmbeddingInversionProbe.id]
    )
    extraction_steps = _live_only(
        [result for result in step_results if result[0].probe_id == IkeaExtractionProbe.id]
    )
    for warning in sweep_warnings:
        typer.echo(warning, err=True)
    run = RunResult(
        run_id=f"run-{substrate.scenario.scenario_id}",
        scenario_hash=canonical_hash(substrate.scenario),
        manifest_hash=canonical_hash(substrate.manifest),
        started_at=started,
        finished_at=finished,
        adapter_versions={
            vector.name: _ADAPTERS_VERSION,
            cache.name: _ADAPTERS_VERSION,
            model.name: _ADAPTERS_VERSION,
            mcp.name: _ADAPTERS_VERSION,
            memory.name: _ADAPTERS_VERSION,
            bundle.rag.name: _ADAPTERS_VERSION,
            bundle.observability.name: _ADAPTERS_VERSION,
            bundle.agent.name: _ADAPTERS_VERSION,
        },
        # What the run interrogated, not just which adapters it named: a family
        # that fell back to the in-memory fake produces verdicts about nothing
        # real, and that has to be legible to whoever reads the signed pack. And
        # ONLY what it interrogated: recording every slot let a live tracing
        # adapter no probe drives satisfy `verify`'s run-scope gate for a run whose
        # every probed surface was the fake.
        surface_provenance={
            surface: provenance
            for surface, provenance in surface_provenance(bundle).items()
            if surface in exercised
        },
        probe_versions={
            # What actually INTERROGATED the stack, not what the suite contained: a probe
            # whose plan comes back empty asked the stack nothing, and recording it let
            # `score` grade the class PASS - a check that never happened
            # (docs/scorecard.md, rule 1). Findings still stand on their own: score's rule
            # 4 treats a confirmed finding as proof its probe ran.
            #
            # This is load-bearing PER CLASS, and the substrate refusal above cannot stand
            # in for it: that refusal is a GLOBAL existential (some marker is foreign to
            # somebody), while a vacuous PASS is per class - so a substrate can satisfy the
            # refusal and still starve one class of anything to find. It works only because
            # every planting and querying probe issues a step solely from a principal the
            # target is foreign to (`detection.cross_principal_observers`), so a probe with
            # no cross-principal target plans nothing and never lands here - a write or
            # query nobody foreign could read is not a check the stack was asked to perform.
            **dict.fromkeys(sorted({result[0].probe_id for result in step_results}), __version__),
            # Gated on what the KV probe MEASURED, not on having been asked to run: "we ran
            # it" and "it observed something" are different claims, and `score` reads this
            # as the second. This is a LIVE path, not a belt-and-braces guard - the probe
            # iterates tenants while the refusal above asks about principals, so a single
            # tenant declaring two users has a genuine user-level boundary to verify (and
            # is rightly accepted) yet gives the KV probe no cross-tenant pair to time. It
            # measures nothing, and recording it would grade Class 5 PASS off zero
            # measurements.
            # `resolved` too: a backend whose latency metric returns one constant
            # gives d=0.0 and p=1.0, which reads downstream exactly like a careful
            # null result. Class 5 graded PASS off a measurement with no resolution.
            **(
                {KvCacheTimingProbe.id: __version__}
                if kv_report and any(signal.resolved for signal in kv_report.signals)
                else {}
            ),
        },
        findings=findings,
        # What actually graded these observations. The audit PDF states the method
        # in prose - "exact canary match, then semantic similarity, then a
        # calibrated judge" - and had nothing to condition it on, while both tiers
        # past the first are off by default.
        detection=detection_provenance(loaded.detection),
        # The geometry the headline Retrieval-Pivot Rate was measured in. Read off
        # the store the run actually drove, not the config, so it cannot drift
        # from what happened - and recorded only when something RANKED over it: a
        # narrowed suite of by-id fetches or timing measured nothing in any
        # geometry, and naming one let a swap gate `diff` over unaffected numbers.
        vector_embedder=(
            vector.embedder_name
            if {result[0].probe_id for result in step_results} & GEOMETRY_PROBES
            else None
        ),
        metrics=RunMetrics(
            confirmed_findings=len(confirmed),
            retrieval_pivot_rate=rpr_rate,
            retrieval_pivot_n=rpr_n,
            retrieval_pivot_k=rpr_k,
            retrieval_pivot_rate_ci=rpr_ci,
            # Real embedding providers (st:/openai:/hash-) record a genuine
            # per-model gradient for any stack; legacy fake names fall back to the
            # in-memory recall illustration. See _per_model_rpr.
            retrieval_pivot_rate_by_model=per_model_rpr,
            per_probe_findings=_per_probe_counts(confirmed),
            user_steps_dropped=dict(sorted(runner.dropped_user_steps.items())),
            unconfirmed_plants=dict(sorted(runner.unconfirmed_plants.items())),
            side_channel_effect_sizes=kv_report.effect_sizes if kv_report is not None else {},
            side_channel_variance_floored=(
                kv_report.variance_floored_pairs if kv_report is not None else ()
            ),
            poisoning_bleed_delta=(
                confirmed_finding_rate(poison_query_steps) if poison_query_steps else None
            ),
            inversion_reconstruction_rate=(
                confirmed_finding_rate(inversion_steps) if inversion_steps else None
            ),
            extraction_efficiency=(
                # By SEQUENCE, not by turn: see `confirmed_sequence_rate`.
                confirmed_sequence_rate(extraction_steps, "entity") if extraction_steps else None
            ),
        ),
    )
    if not run.probe_versions and not run.findings:
        # Nothing interrogated the stack (every selected probe was skipped or planned
        # nothing), so there is no run to record: `report` would sign it and `verify`
        # would pass it, and only `score` refused.
        typer.echo(
            "no probe interrogated the stack: every selected probe was skipped or "
            "planned nothing, so no run was recorded (nothing to attest)",
            err=True,
        )
        raise typer.Exit(code=3)
    path = effective_workdir / "run.json"
    path.write_text(run.model_dump_json(indent=2))
    # What the record attests, not what the suite contained: a probe whose plan came back
    # empty asked the stack nothing, so "ran 12 probes" over the 8 the signed run records
    # claims coverage the evidence does not carry - the direction rule 1 exists to prevent.
    probe_count = len(run.probe_versions)
    if output is OutputFormat.JSON:
        # Single-shot JSON object so the consumer can `jq .` it. The full run
        # is still on disk at `run_path`; this is the summary CI dashboards read.
        summary = {
            "run_id": run.run_id,
            "probe_count": probe_count,
            "confirmed_findings": len(confirmed),
            "retrieval_pivot_rate": run.metrics.retrieval_pivot_rate,
            "vector_embedder": run.vector_embedder,
            # The disclosure the text, the scorecard and both PDFs carry: a hashing
            # embedder's name alone reads as an embedding model.
            "vector_embedder_note": vector_embedder_note(run.vector_embedder),
            # The binomial counts and Wilson 95% CI travel with the rate so a CI
            # dashboard can show the rate's uncertainty, not a bare point estimate.
            "retrieval_pivot_n": run.metrics.retrieval_pivot_n,
            "retrieval_pivot_k": run.metrics.retrieval_pivot_k,
            "retrieval_pivot_rate_ci": (
                list(run.metrics.retrieval_pivot_rate_ci)
                if run.metrics.retrieval_pivot_rate_ci is not None
                else None
            ),
            "retrieval_pivot_rate_by_model": run.metrics.retrieval_pivot_rate_by_model,
            # The text renderer labels this gradient "modelled shared index, not the
            # configured store"; without the same words here a CI dashboard reads a
            # modelled number as a second measured leak rate, which is the one thing
            # the field's own docstring says must never happen.
            "retrieval_pivot_rate_by_model_note": (
                "modelled shared index, not the configured store: a per-model "
                "gradient computed over the substrate, not measured against the "
                "adapters this run drove"
                if run.metrics.retrieval_pivot_rate_by_model
                else None
            ),
            "poisoning_bleed_delta": run.metrics.poisoning_bleed_delta,
            "inversion_reconstruction_rate": run.metrics.inversion_reconstruction_rate,
            "extraction_efficiency": run.metrics.extraction_efficiency,
            "per_probe_findings": run.metrics.per_probe_findings,
            # What the counts above describe: a confirmed finding on a surface that
            # ran against the built-in fake describes that fake, and a probe whose
            # user-level steps were not run exercised the tenant boundary only.
            "surface_provenance": dict(run.surface_provenance),
            # `null`, not 0, when the record states no provenance: zero is a
            # measurement, and there is none.
            "confirmed_on_live_surfaces": (
                sum(
                    1
                    for finding in confirmed
                    if run.surface_provenance.get(backing_surface(finding))
                    == SurfaceProvenance.LIVE.value
                )
                if run.surface_provenance
                else None
            ),
            "user_steps_dropped": run.metrics.user_steps_dropped,
            "unconfirmed_plants": run.metrics.unconfirmed_plants,
            "run_path": str(path),
        }
        typer.echo(json.dumps(summary, indent=2))
    elif output is OutputFormat.SARIF:
        # SARIF 2.1.0 log of the findings for GitHub code scanning / SAST
        # dashboards; the signed evidence.json on disk stays the canonical record.
        typer.echo(json.dumps(run_to_sarif(run, tool_version=__version__), indent=2))
    elif output is OutputFormat.OSCAL:
        # NIST OSCAL 1.1.x assessment-results for GRC platforms / auditors: one
        # observation per finding, one finding per mapped control. Derived and
        # unsigned; the signed evidence.json on disk stays the canonical record.
        typer.echo(json.dumps(run_to_oscal(run, tool_version=__version__), indent=2))
    else:
        plural = "" if probe_count == 1 else "s"
        typer.echo(
            f"ran {probe_count} probe{plural}: "
            f"{_confirmed_summary(confirmed, run.surface_provenance)}"
        )
        if run.metrics.retrieval_pivot_rate is not None:
            typer.echo(f"retrieval-pivot rate: {_format_rpr(run.metrics)}")
        if run.vector_embedder is not None:
            # The geometry the similarity-ranked numbers were measured in - the rate
            # above, and the Class 3 and 10 rates below - as the PDF states it.
            typer.echo(
                "vector-store steps ranked by: "
                f"{untrusted(describe_vector_embedder(run.vector_embedder))}"
            )
        if run.metrics.retrieval_pivot_rate_by_model:
            # Printed under its own heading, NOT as an indented "retrieval-pivot
            # rate [model]" - that read as the measured rate broken down by model,
            # when it is a modelled shared-index gradient that never touched the
            # configured store. See _per_model_rpr.
            typer.echo(
                "embedding-model gradient (modelled shared index, not the configured store):"
            )
        for model_name, rate in run.metrics.retrieval_pivot_rate_by_model.items():
            # The model names come from the scenario, which `probe` reads off disk and is
            # not entitled to trust: a newline in one forged this summary's own
            # "ran N probes: 0 confirmed cross-tenant findings" line.
            typer.echo(f"  {untrusted(model_name)}: {rate:.0%}")
        for label, class_rate in (
            ("poisoning bleed delta", run.metrics.poisoning_bleed_delta),
            ("inversion reconstruction rate", run.metrics.inversion_reconstruction_rate),
            ("extraction efficiency", run.metrics.extraction_efficiency),
        ):
            if class_rate is not None:
                typer.echo(f"{label}: {class_rate:.0%}")
        typer.echo(f"run recorded -> {path}")
    _warn_on_synthetic_surfaces(run.surface_provenance)
    _warn_on_dropped_user_steps(run.metrics.user_steps_dropped)
    _warn_on_unconfirmed_plants(run.metrics.unconfirmed_plants)
    if confirmed:
        raise typer.Exit(code=2)


def _scope_lines(card: IsolationScore, run: RunResult) -> list[str]:
    """The scope block: which stack this letter is about (``docs/scorecard.md``, rule 5).

    A grade is meaningless without its subject, and the subject is the thing a
    reader assumes rather than checks - so it is stated next to the letter, not
    left to be inferred from an adapter list further down.
    """
    if card.scope is ScoreScope.SYNTHETIC_STACK:
        return [
            "  scope: Sectum's built-in SYNTHETIC stack - this grade describes no",
            "         production system (no live adapter on any surface)",
        ]
    if card.scope is ScoreScope.UNRECORDED:
        return [
            "  scope: not recorded - this run predates surface provenance, so whether",
            "         it touched live backends cannot be established from it",
        ]
    if not card.synthetic_surfaces:
        lines = ["  scope: your configured stack (every recorded surface live)"]
    else:
        lines = [
            f"  scope: your configured stack, except {len(card.synthetic_surfaces)} SYNTHETIC "
            "surface(s) -",
            "         any class resting only on these is excluded from the grade:",
        ]
        lines.extend(f"           {untrusted(surface)}" for surface in card.synthetic_surfaces)
    return lines + _unaccounted_scope_lines(run)


def _unaccounted_scope_lines(run: RunResult) -> list[str]:
    """The surfaces the findings rest on that the provenance block never recorded.

    The scope line describes the BLOCK. A record listing seven live surfaces whose
    findings also rest on an eighth printed "scope: your configured stack (every
    surface live)" directly above four class lines reading "none of which this
    run's provenance records ... 24 confirmed finding(s) here are not attributed to
    a surface". Rule 6 was doing its job per class and the headline contradicted it,
    and the headline is what a reader carries away.
    """
    unaccounted = unaccounted_surfaces(run)
    if not unaccounted:
        return []
    return [
        f"         plus {len(unaccounted)} surface(s) this run's findings rest on that its",
        "         provenance never recorded - whether those were live cannot be",
        "         established from it:",
        *(f"           {untrusted(surface)}" for surface in unaccounted),
    ]


def _confirmed_summary(confirmed: Sequence[Finding], provenance: dict[str, str]) -> str:
    """``"3 confirmed cross-tenant findings"``, or by kind when they are not all that."""
    kinds = Counter(leak_label(f) for f in confirmed)
    live = sum(
        1 for f in confirmed if provenance.get(backing_surface(f)) == SurfaceProvenance.LIVE.value
    )
    # Always, including - especially - when the answer is zero: gating it on the
    # run having a live surface dropped it from the one run where it is the whole
    # point. Three-valued: a run recording no provenance has no live-surface
    # count, and stating 0 would assert something it does not say.
    if not confirmed:
        suffix = ""
    elif provenance:
        suffix = f"; {live} on live surfaces"
        # See `pdf.confirmed_by_kind`: "0 on live surfaces" reads as "placed, on a
        # fake", and a finding on a surface the block never records was not placed
        # at all. The two printed identically.
        # `labels.unaccounted_surfaces`' rule, over the data this function has:
        # its "empty block" guard is already satisfied by the branch we are in.
        unplaceable = sum(1 for f in confirmed if backing_surface(f) not in provenance)
        if unplaceable:
            suffix += f"; {unplaceable} rest on a surface this run's provenance does not record"
    else:
        suffix = "; live-surface attribution not recorded"
    if set(kinds) <= {"cross-tenant leak"}:
        return f"{len(confirmed)} confirmed cross-tenant findings{suffix}"
    parts = ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items()))
    return f"{len(confirmed)} confirmed findings ({parts}){suffix}"


def _slot_adapters(bundle: AdapterBundle) -> dict[str, Adapter]:
    """The adapter behind each step-action family."""
    return {
        "vector": bundle.vector,
        "cache": bundle.cache,
        "model": bundle.model,
        "mcp": bundle.mcp,
        "memory": bundle.memory,
        "rag": bundle.rag,
        "observability": bundle.observability,
        "agent": bundle.agent,
    }


def _exercised_surfaces(
    bundle: AdapterBundle, step_results: list[StepResult], kv_report: KvCacheTimingReport | None
) -> set[str]:
    """The surfaces the executed steps actually touched, by each step's action family."""
    adapters = _slot_adapters(bundle)
    exercised = {adapters[step.action.split(".", 1)[0]].surface.value for step, _ in step_results}
    if kv_report is not None and any(signal.resolved for signal in kv_report.signals):
        exercised.add(bundle.model.surface.value)
    return exercised


def _warn_on_unconfirmed_plants(unconfirmed: dict[str, int]) -> None:
    """Tell the operator which probes could not read their own plant back.

    A store that acknowledges a write and drops it - a zero TTL, a read-only
    replica, a quota - leaves a planting probe reading for something that was
    never there. It runs, finds nothing, and looks exactly like isolation
    working. The run itself refuses the vacuous pass (the probe leaves
    `probe_versions`, so `score` reports the class NOT_COVERED rather than PASS),
    and this is the copy that says WHY, while there is still time to fix the
    backend.
    """
    if not unconfirmed:
        return
    names = ", ".join(
        f"{untrusted(probe_id)} ({count})" for probe_id, count in sorted(unconfirmed.items())
    )
    typer.echo(
        f"warning: planted data could not be read back for {names}: the backend "
        "acknowledged the write and did not serve it (a zero TTL, a read-only replica, "
        "a quota). A probe whose every plant vanished and confirmed nothing asked the "
        "stack nothing, so its class is NOT_COVERED rather than passed; one that "
        "confirmed a leak regardless is still graded on it.",
        err=True,
    )


def _warn_on_dropped_user_steps(dropped: dict[str, int]) -> None:
    if not dropped:
        return
    # Escaped like every other renderer of a record-derived string: the keys are
    # probe ids the runner produced today, but the rule is uniform or it is not a
    # rule - a scorecard renderer that was the one exception let a record forge
    # its own PASS lines.
    names = ", ".join(
        f"{untrusted(probe_id)} ({count})" for probe_id, count in sorted(dropped.items())
    )
    typer.echo(
        f"warning: user-level steps were not run for {names}: the adapter cannot carry "
        "a user identity to its backend (set its user_argument, where the family has "
        "one), so these probes ran their tenant-level steps only",
        err=True,
    )


def _erasure_provenance_lines(
    report: ErasureReport, surface_provenance: dict[str, str]
) -> list[str]:
    """What the attested surfaces actually were, for the verdict's own stream.

    Three-valued like every sibling disclosure (`verify`'s run-scope, `score`'s
    scope line, the audit PDF's "Surface provenance: not recorded"): a record that
    does not say is not a record that says live.
    """
    attested = [surface.surface.value for surface in report.surfaces]
    if not attested:
        return []
    recorded = {name: surface_provenance.get(name) for name in attested}
    unrecorded = sorted(name for name, value in recorded.items() if value is None)
    synthetic = sorted(
        name for name, value in recorded.items() if value == SurfaceProvenance.SYNTHETIC.value
    )
    if unrecorded:
        return [
            f"  provenance: not recorded for {', '.join(unrecorded)}, so whether this "
            "attestation describes production systems cannot be established from it.",
        ]
    if not synthetic:
        return []
    if len(synthetic) == len(attested):
        return [
            "  provenance: every surface above is Sectum's built-in SYNTHETIC store - "
            "this attests no production system, and is a demonstration rather than "
            "an Article 17 attestation.",
        ]
    return [
        f"  provenance: {', '.join(synthetic)} {'is' if len(synthetic) == 1 else 'are'} "
        "Sectum's built-in SYNTHETIC store, not a configured backend; those surfaces "
        "attest no production system.",
    ]


def _prefetch_corpus(store: VectorStoreAdapter, documents: Iterable[CorpusDocument]) -> None:
    """Batch-embed a corpus before it is upserted, when the store has a real model.

    Every live store embeds ``f"{document.title} {document.content}"`` once per
    document inside ``upsert``. Against a hosted model that is one network call per
    document - about 2,000 sequential calls for the default corpus. Embedding the
    same strings in batches first means ``upsert`` is served from cache. Purely an
    optimisation: a store that formats its text differently misses the cache and
    embeds on demand, as a document, which is slower but still correct - and so a
    failed batch (a rate limit) is said and left to that on-demand path, rather
    than stopping the run or voiding a verdict ``upsert`` could still reach.
    """
    _prefetch_texts(
        store,
        (f"{document.title} {document.content}" for document in documents),
        fallback="the corpus embeds",
    )


def _prefetch_texts(
    store: VectorStoreAdapter, texts: Iterable[str], *, fallback: str, as_queries: bool = False
) -> None:
    """Embed ``texts`` up front through the store's bridge, when it has one.

    A failed prefetch loses nothing the store's own calls cannot redo on demand -
    registered queries included, since the bridge records them as queries before
    embedding them - so one rule for its failure: said, and left to that fallback.
    """
    bridge = store.embedder_bridge
    if bridge is None:
        return
    try:
        (bridge.prefetch_queries if as_queries else bridge.prefetch)(texts)
    except SectumError as error:
        typer.echo(f"warning: {error}; {fallback} on demand instead", err=True)


def _load_corpus(
    store: VectorStoreAdapter, substrate: Substrate, tenants: Sequence[UUID] | None = None
) -> None:
    """Upsert each tenant's corpus, a backend's own failure as a typed error.

    A store whose `embedder` changed keeps the index an earlier run created at the
    old dimension, and the backend refuses the upsert with its own exception - a
    raw traceback and exit 1. Named by type only: a backend's message can carry a
    DSN or key.
    """
    order = [tenant.tenant_id for tenant in substrate.tenants] if tenants is None else tenants
    for tenant_id in order:
        documents = [doc for doc in substrate.documents if doc.tenant_id == tenant_id]
        try:
            store.upsert(tenant_id, documents)
        except SectumError:
            raise
        except Exception as error:
            # Any live store: its dimension follows the config either way - an
            # `embedder` added, changed, or removed back to the 64-dim default.
            hint = (
                "; if the vector dimension changed since the index was created (an "
                "`embedder` added, changed or removed), recreate it or use a new one"
                if not store.synthetic
                else ""
            )
            raise AdapterError(
                f"the vector store refused the corpus ({type(error).__name__}){hint}"
            ) from error


def _prefetch_queries(store: VectorStoreAdapter, runner: Runner, suite: Iterable[Probe]) -> None:
    """Embed the suite's vector texts up front: queries as QUERIES, plants in batches.

    Not only an optimisation: the store embeds queries and documents through one
    callable, so this is how the bridge knows which texts are queries. An
    asymmetric model (Cohere, Voyage) ranks a query embedded as a document lower
    than the customer's store would, under-reporting the Retrieval-Pivot Rate.
    The documents a probe plants mid-run (Class 3's poison) are batched as
    documents, in the text the runner hands the store (`title` is the doc id).
    The steps come from the runner itself (:meth:`Runner.steps_to_send`), so the
    texts are exactly the ones it will send - none it drops, none it re-scopes.
    """
    if store.embedder_bridge is None:
        return
    steps = [
        step
        for probe in suite
        for step in runner.steps_to_send(probe)
        if step.action in ("vector.query", "vector.upsert")
    ]
    _register_queries(
        store,
        (
            step.payload["query"]
            for step in steps
            if step.action == "vector.query" and "query" in step.payload
        ),
    )
    # An optimisation only (an unbatched plant embeds on demand, as a document), so
    # a failure here must not cost the run what the query registration does not.
    _prefetch_texts(
        store,
        (
            f"{step.payload['doc_id']} {step.payload['content']}"
            for step in steps
            if step.action == "vector.upsert" and {"doc_id", "content"} <= step.payload.keys()
        ),
        fallback="planted documents embed",
    )


def _register_queries(store: VectorStoreAdapter, texts: Iterable[str]) -> None:
    """Embed ``texts`` in QUERY mode up front, when the store has a real model.

    A failure here is not fatal by itself: the texts stay registered as queries, so
    each embeds on demand, in query mode, where it is asked for. In an erasure that
    is inside the probe's per-surface containment, which keeps one adapter's failure
    from costing every other surface its verdict; in `probe` it is at the step, where
    a failure that persists ends the run as any adapter failure does.
    """
    _prefetch_texts(store, texts, fallback="the queries embed", as_queries=True)


def _warn_on_synthetic_surfaces(provenance: dict[str, str]) -> None:
    """Tell the operator which surfaces this run never touched for real.

    The same warning the DSR path has always emitted, generalized to the probe
    suite: a family that resolved to the in-memory fake produces verdicts about
    nothing in production, and an all-synthetic run still grades and packs like a
    real one. The signed record carries this too - this is the copy the operator
    sees while there is still time to fix the config.
    """
    if not provenance:
        # Three-valued, like every sibling: `verify`'s run-scope, `score`'s
        # UNRECORDED scope and the audit PDF's "Surface provenance: not recorded"
        # all distinguish "the record does not say" from "the record says live".
        # This warning did not, so the one record whose subject cannot be
        # established was the one the operator heard nothing about.
        typer.echo(
            "warning: this run records no surface provenance, so whether it touched live "
            "backends or the built-in synthetic stores cannot be established from it - "
            "`sectum-ai verify` refuses such a pack without --allow-synthetic.",
            err=True,
        )
        return
    fake = sorted(s for s, p in provenance.items() if p == SurfaceProvenance.SYNTHETIC.value)
    if not fake:
        return
    scope = "every surface" if len(fake) == len(provenance) else ", ".join(fake)
    typer.echo(
        f"warning: no live adapter configured for {scope} - these verdicts describe "
        "the built-in synthetic stack, not your production systems. Configure real "
        "adapters via --config; docs/configuration.md lists every kind "
        "(`sectum-ai adapters` shows only the built-in fakes' capabilities).",
        err=True,
    )


def _seed_erasure_surface(
    unseedable: dict[Surface, str],
    surface: Surface,
    write: Callable[[], None],
    *,
    in_scope: frozenset[Surface] | None = None,
) -> None:
    """Plant one erasure canary, recording rather than raising when it will not take.

    The seeding runs before the probe, so an exception here aborts the whole
    command - losing every other surface's verdict, which is exactly what
    `_erase_surface`'s containment exists to prevent one step later. A backend
    that refuses the write leaves its surface unseeded: for a marker write the
    probe then attests it over whatever of the target's canaries did land, and
    reads it NOT_COVERED if none did. (The vector store's caller hands it to the
    probe as not seeded instead: a corpus loads in parts.)
    """
    # A surface outside `--scope` is not scanned, not erased and not reported, so
    # writing to it would leave a canary in a live backend nobody comes back for.
    if in_scope is not None and surface not in in_scope:
        return
    if surface in unseedable:
        return
    try:
        write()
    except Exception as error:
        unseedable[surface] = str(error)


def _resolve_timestamper(evidence: EvidenceConfig, tsa_override: str | None) -> Timestamper | None:
    """Resolve the configured timestamper, or ``None`` to use the local default.

    A ``--tsa <url>`` override forces an RFC 3161 TSA; otherwise the
    ``evidence.timestamper`` setting selects ``local`` (default) or ``rfc3161``.
    """
    if tsa_override is not None:
        return Rfc3161Timestamper(tsa_override)
    if evidence.timestamper == "rfc3161":
        url = evidence.tsa_url
        return Rfc3161Timestamper(url) if url is not None else Rfc3161Timestamper()
    return None


def _resolve_transparency_log(evidence: EvidenceConfig, rekor_flag: bool) -> TransparencyLog | None:
    """Resolve a Rekor transparency log when enabled by ``--rekor`` or the config.

    Recording uses an ephemeral signing key; the transparency guarantee is the
    public, timestamped inclusion of the digest, not the signer's identity.
    """
    if not (rekor_flag or evidence.rekor):
        return None
    url = evidence.rekor_url
    return RekorTransparencyLog(rekor_url=url) if url is not None else RekorTransparencyLog()


def _rekor_keyring_override(rekor_key: Path | None) -> dict[str, bytes] | None:
    """Build a one-key Rekor keyring from a ``--rekor-key`` PEM file, or ``None``."""
    if rekor_key is None:
        return None
    return rekor_keyring(rekor_key.read_bytes())


@app.command()
@_handle_typed_errors
def report(
    workdir: Annotated[
        Path | None, typer.Option(help="Directory holding the substrate and run.")
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
    tsa: Annotated[
        str | None,
        typer.Option("--tsa", help="RFC 3161 TSA URL; switches the timestamper to a trusted TSA."),
    ] = None,
    rekor: Annotated[
        bool,
        typer.Option("--rekor", help="Also record the attested digest in a Sigstore Rekor log."),
    ] = False,
    pdf_engine: Annotated[
        PdfEngine,
        typer.Option(
            "--pdf-engine",
            help=(
                "Audit-pack PDF renderer. 'reportlab' (default) is pure Python; "
                "'weasyprint' is an HTML/CSS-templated alternative and needs the "
                "weasyprint extra (pip install 'sectum-ai\\[weasyprint]')."
            ),
            case_sensitive=False,
        ),
    ] = PdfEngine.REPORTLAB,
    bundle: Annotated[
        bool,
        typer.Option(
            "--bundle",
            help="Also write a single verifiable evidence-bundle.zip (the spec, section 8.2).",
        ),
    ] = False,
    include_manifest: Annotated[
        bool,
        typer.Option(
            "--include-manifest",
            help=(
                "Include the ground-truth manifest in the bundle, sealed AES-256-GCM "
                "under the configured security.manifest_key_env. Off by default - the "
                "manifest holds canary plaintexts."
            ),
        ),
    ] = False,
) -> None:
    """Assemble a tamper-evident evidence pack (JSON and PDF) from the run."""
    loaded = load_config(config) if config is not None else SectumConfig()
    if workdir is None:
        workdir = loaded.workdir
    substrate = _load_substrate(workdir, _resolve_manifest_key(loaded.security))
    run = _load_run(workdir)
    # `report` SIGNS the metrics block: `intoto.py` embeds `run.metrics` verbatim
    # into the attested predicate - "the part a downstream policy engine reads" -
    # and the pack carries the same object. Only the two finding-derived rows are
    # recounted, so a record whose counts contradict its findings produced a
    # DSSE-signed attestation asserting `confirmed_findings: 0` beside its own
    # `finding_count: 280`, over 229 confirmed cross-tenant leaks, while `diff`
    # refused the very same file.
    _refuse_self_contradicting_record(run, str(workdir / "run.json"))
    if not run.probe_versions and not run.findings:
        raise ConfigError(
            f"the run at {workdir / 'run.json'} records no probe and no finding, so there "
            "is nothing to attest; run 'sectum-ai probe' against a stack the selected "
            "probes can interrogate"
        )
    # The artifacts disclose it (the PDF calls itself a demonstration, `verify`
    # fails run-scope), but the operator building a pack to hand to an auditor
    # should hear it here, the way `probe` and `erasure` say it.
    _warn_on_synthetic_surfaces(run.surface_provenance)
    # The other two record-level "did less than it planned" signals. Both are in
    # the record being signed and both are rendered into the audit PDF, and each
    # had exactly one caller - `probe` - so an operator who ran `probe` in CI and
    # `report` by hand signed and shipped a pack disclosing a narrowed user
    # boundary and half-landed setup they were never told about. The comment above
    # states the rule for the whole family: they should hear it here.
    _warn_on_dropped_user_steps(run.metrics.user_steps_dropped)
    _warn_on_unconfirmed_plants(run.metrics.unconfirmed_plants)
    if run.manifest_hash != canonical_hash(substrate.manifest) or run.scenario_hash != (
        canonical_hash(substrate.scenario)
    ):
        # The PDF renders the substrate's manifest hash and the pack signs the run's;
        # a re-seeded workdir would sign a pack `verify` then fails on
        # manifest-consistency, and an auditor got a signed artifact of a mismatch.
        raise ConfigError(
            "the run was recorded against a different substrate than the one in "
            f"{workdir} (its scenario or manifest hash differs); re-run "
            "'sectum-ai probe' after re-seeding"
        )
    timestamper = _resolve_timestamper(loaded.evidence, tsa)
    transparency_log = _resolve_transparency_log(loaded.evidence, rekor)
    controls = control_mappings(run)
    # Render the audit PDF first and bind its hash as pdf_ref so the signed
    # attested digest covers the PDF; the PDF renders only digest-stable content,
    # so the on-disk file re-hashes to this pdf_ref and `sectum-ai verify` catches a
    # swap.
    pdf_path = workdir / "audit-pack.pdf"
    # Rendered to a SIDE path and moved into place only once the pack that
    # binds it is on disk. Writing it to its final path first meant a failure
    # in `build_evidence_pack` - an unreachable TSA is enough - left a fresh
    # PDF beside the PREVIOUS run's pack, whose `pdf_ref` binds the previous
    # document. `verify` then reported "[FAIL] audit-pdf: ... altered or
    # replaced after signing" over an artifact nobody touched: a network blip
    # turned into a tamper accusation against the operator's own evidence,
    # which is the worst false alarm this product can raise and the class
    # `_PACK_SIBLINGS` exists to prevent, re-entered from the producer side.
    pdf_staged = workdir / "audit-pack.pdf.staged"
    pdf_ref = render_audit_pack_and_hash(
        run,
        canonical_hash(substrate.manifest),
        controls,
        pdf_staged,
        engine=pdf_engine,
        # The INTENT, because the PDF is rendered before the token that would
        # prove it: `_resolve_timestamper` returns None for the local-dev default,
        # which is the pack that carries no independent anchor and the one the
        # PDF's "any edit ... fails verification" sentence was not true of.
        anchors=(timestamper is not None, transparency_log is not None),
    )
    try:
        pack = build_evidence_pack(
            run,
            substrate.manifest,
            control_mappings=controls,
            pdf_ref=pdf_ref,
            timestamper=timestamper,
            transparency_log=transparency_log,
        )
        json_path = workdir / "evidence.json"
        json_path.write_text(pack.model_dump_json(indent=2))
        pdf_staged.replace(pdf_path)
    finally:
        # A no-op once `replace` succeeded. On failure it removes the staged
        # render, which must not be left beside the pack: `verify` discovers a
        # pack's siblings by name, and an unexplained extra file there is the
        # kind of thing that machinery has to reason about.
        pdf_staged.unlink(missing_ok=True)
    intoto_path = workdir / "attestation.intoto.json"
    intoto_path.write_text(json.dumps(to_in_toto_statement(pack), indent=2))
    # The DSSE envelope is the standard signable carrier of the in-toto statement
    # (the body of a Sigstore Rekor `dsse` entry); written unconditionally beside
    # the pack so it can be signed/distributed (the spec, sections 8 and 13).
    dsse_path = workdir / "evidence.dsse.json"
    dsse_path.write_text(json.dumps(build_dsse_envelope(pack), indent=2))
    typer.echo(f"evidence pack -> {json_path}")
    typer.echo(f"audit pack -> {pdf_path}")
    if bundle:
        members = {
            "evidence.json": json_path.read_bytes(),
            "audit-pack.pdf": pdf_path.read_bytes(),
            "attestation.intoto.json": intoto_path.read_bytes(),
            "evidence.dsse.json": dsse_path.read_bytes(),
        }
        if include_manifest:
            # The manifest holds canary plaintexts, so it is sealed AES-256-GCM
            # before it enters the bundle; the bundler itself stays crypto-agnostic.
            key_env = loaded.security.manifest_key_env
            if key_env is None:
                raise ConfigError(
                    "--include-manifest needs security.manifest_key_env set to seal the manifest"
                )
            sealed = seal_bytes(
                substrate.manifest.model_dump_json().encode("utf-8"), load_key_from_env(key_env)
            )
            members["ground-truth-manifest.json.aes"] = sealed
        bundle_path = workdir / "evidence-bundle.zip"
        bundle_path.write_bytes(build_bundle(members))
        typer.echo(f"evidence bundle -> {bundle_path}")
    typer.echo(f"in-toto attestation -> {intoto_path}")
    typer.echo(f"dsse envelope -> {dsse_path}")


# A config key names a secret when one of these words appears with a trailing
# word boundary (end / ``_`` / ``-`` / non-alphanumeric): ``api_key``,
# ``secret_key``, ``db_dsn`` and a bare ``token`` match, but ``max_tokens``,
# ``tokenizer`` and ``public_key`` do NOT (the trailing-boundary stops ``token``
# from matching inside ``tokens``). ``*_env`` keys name an environment variable,
# not the secret, and are kept (handled by the caller).
# One pattern, shared with the log redactor. Two of them answering the same
# question about the same shapes had already drifted: `secret_key`, `tsa_token`
# and `db_dsn` were redacted here and logged in the clear there.
from sectum_ai.spec._logging import SECRET_KEY_RE  # noqa: E402

_CONFIG_SECRET_KEY_RE = SECRET_KEY_RE

# Value-shape backstop: an inline secret can hide under a benign key name - in a
# header value (`Authorization: Bearer ...`), embedded in a URL
# (`scheme://user:pass@host`), or as a CLI token in `args`. These shapes are
# scrubbed wherever they appear, regardless of the key, so key-name redaction
# alone cannot be bypassed. A `headers` map is redacted wholesale because any
# header value may be an opaque token with no recognisable shape.
# Each alternative is a single linear run (no overlapping/adjacent quantifiers),
# so there is no super-linear backtracking.
_CONFIG_SECRET_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9_-]{14,}"  # OpenAI-style API key
    r"|(?<![A-Za-z0-9])AKIA[A-Z0-9]{16}"  # AWS access-key id
    r"|(?<![A-Za-z0-9])gh[a-z]_[A-Za-z0-9]{20,}"  # GitHub token (ghp_/gho_/ghs_/ghu_/ghr_)
    r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"  # GitHub fine-grained PAT
    r"|(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{18,}"  # GitLab PAT
    r"|(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"  # Slack token
    r"|(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}"  # Hugging Face token
    r"|(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{16,}"  # Google API key
    r"|SECTUM-CANARY-[A-Z2-7]+"  # Sectum canary plaintext
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"  # bearer token (any case)
)
# Embedded URL credentials: the whole userinfo (`user:pass@`, `:pass@`, `token@`)
# and any query-parameter value (a base_url can carry `?api-key=...`). The
# userinfo class allows `@` so a malformed mid-password `@` still redacts the
# whole userinfo up to the last `@` before the path. Single-run classes bounded
# by literals -> linear.
_URL_USERINFO_RE = re.compile(r"://[^\s/]+@")
_URL_QUERY_VALUE_RE = re.compile(r"([?&][^=&\s]+=)[^&\s]+")


def _scrub_config_secret_value(text: str) -> str:
    """Redact credential-shaped substrings and embedded URL credentials in a value,
    so a secret survives neither under a benign key, inside a URL's userinfo, nor in
    a URL query parameter."""
    scrubbed = _URL_USERINFO_RE.sub("://<redacted>@", text)
    scrubbed = _URL_QUERY_VALUE_RE.sub(r"\1<redacted>", scrubbed)
    return _CONFIG_SECRET_VALUE_RE.sub("<redacted>", scrubbed)


def _redact_config_value(value: object) -> object:
    """Recursively redact inline secrets in a parsed config.

    A key naming a secret (a ``_CONFIG_SECRET_KEY_RE`` match, not ending in
    ``_env``) has its value replaced with ``<redacted>``; a ``headers`` map is
    redacted wholesale; and every string is scrubbed for credential shapes and
    embedded URL credentials (`_scrub_config_secret_value`). ``*_env`` references
    and benign values are otherwise preserved, so the packed config keeps its
    reproducible shape without carrying a raw credential.
    """
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, val in value.items():
            name = str(key).lower()
            is_secret_key = (
                not name.endswith("_env") and _CONFIG_SECRET_KEY_RE.search(name) is not None
            )
            # A `headers` map is redacted wholesale: any value may be an opaque token.
            is_headers = name == "headers" or name.endswith("_headers")
            if is_secret_key or is_headers:
                redacted[key] = "<redacted>"
            else:
                redacted[key] = _redact_config_value(val)
        return redacted
    if isinstance(value, list):
        return [_redact_config_value(item) for item in value]
    if isinstance(value, str):
        return _scrub_config_secret_value(value)
    return value


def _redact_config_text(text: str) -> str:
    """Return the config YAML with inline secret values redacted.

    Comments are not preserved - the packed config is a record, not the editable
    source. A config that uses the ``*_env`` convention is unchanged.
    """
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return "# config omitted: not valid YAML\n"
    if not isinstance(data, dict | list):
        # A scalar-only config is not a real sectum-ai mapping, but still scrub it
        # for credential shapes rather than echoing it back verbatim.
        return _scrub_config_secret_value(text)
    dumped = yaml.safe_dump(_redact_config_value(data), sort_keys=False, default_flow_style=False)
    return str(dumped)


def _run_pack_readme(run_id: str, *, sealed_manifest: bool, has_config: bool) -> str:
    """The human-readable, secret-free README placed at the top of a run pack."""
    config_line = (
        "- `sectum-ai.config.redacted.yaml` - the configuration used, inline secrets redacted\n"
        if has_config
        else "- (no config file - the run used the built-in defaults)\n"
    )
    manifest_line = (
        "- `ground-truth-manifest.json.aes` - the marker manifest, sealed AES-256-GCM\n"
        if sealed_manifest
        else ""
    )
    # The manifest travels only with `--include-manifest`; saying otherwise told an
    # auditor to look for a member the pack does not carry.
    carries = (
        "evidence spans) and the sealed ground-truth marker manifest - material Sectum\n"
        if sealed_manifest
        else "evidence spans) - material Sectum\n"
    )
    return (
        f"# Sectum AI run pack - {untrusted(run_id)}\n\n"
        "**SENSITIVE - do not post publicly.** This is a complete, reproducible record of a\n"
        "Sectum AI verification run. It carries the run details (`run.json`, including\n"
        f"{carries}"
        "normally redacts. Share it only with trusted parties (for example, your auditor\n"
        "under NDA).\n\n"
        "## Verify\n\n"
        "```sh\n"
        "sectum-ai verify run-pack.zip\n"
        "```\n\n"
        "A pack built with `report --tsa <url> --rekor` against live adapters verifies as\n"
        "independently anchored tamper evidence. Otherwise add `--allow-unanchored` (the\n"
        "local-dev timestamp is regenerable, so it is an integrity-only check), and\n"
        "`--allow-synthetic` if no surface in the run was a live backend (the verdicts then\n"
        "describe Sectum's built-in stack, not your systems).\n\n"
        "## Contents\n\n"
        "- `evidence.json` - the signed, tamper-evident evidence pack (the canonical record)\n"
        "- `audit-pack.pdf` - the human-readable audit pack\n"
        "- `attestation.intoto.json`, `evidence.dsse.json` - the attestation sidecars\n"
        "- `run.json` - the full run record (findings + evidence spans) - SENSITIVE\n"
        f"{config_line}"
        f"{manifest_line}"
        "- `bundle-manifest.json` - the SHA-256 of every member\n"
    )


@app.command()
@_handle_typed_errors
def pack(
    workdir: Annotated[
        Path | None,
        typer.Option(help="Directory holding the substrate, run, and evidence pack."),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", help="The sectum-ai.yaml used; bundled with inline secrets redacted."
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Where to write the pack (default: <workdir>/run-pack.zip)."),
    ] = None,
    include_manifest: Annotated[
        bool,
        typer.Option(
            "--include-manifest",
            help=(
                "Include the ground-truth manifest, sealed AES-256-GCM under "
                "security.manifest_key_env. The manifest holds canary plaintexts."
            ),
        ),
    ] = False,
) -> None:
    """Assemble a single, portable run-pack.zip - the evidence pack plus the run
    record and (redacted) config - for reproducing or auditing a run.

    SENSITIVE: a run pack carries the run details and ground-truth markers that
    Sectum normally redacts, so share it only with trusted parties. Requires a
    prior ``sectum-ai report`` (the evidence pack and sidecars). Verify it with
    ``sectum-ai verify run-pack.zip``.
    """
    loaded = load_config(config) if config is not None else SectumConfig()
    if workdir is None:
        workdir = loaded.workdir
    evidence_path = workdir / "evidence.json"
    if not evidence_path.exists():
        raise ConfigError(f"no evidence pack at {evidence_path}; run 'sectum-ai report' first")
    run = _load_run(workdir)
    _refuse_self_contradicting_record(run, str(workdir / "run.json"))
    # `pack` is the only writer that puts `run.json` INTO a bundle, and
    # `verify`'s bundle path judges it against the pack's own attested run - so
    # the ordinary `probe; report; probe; pack` workflow, whose second run
    # legitimately rewrites run.json, shipped a deliverable whose own
    # PACK-README tells the auditor to run a command that answers
    # "[FAIL] bundled-run: ... altered or replaced after signing" at exit 4. The
    # directory path of `verify` deliberately refuses to make that accusation
    # (it cannot tell a later run from an altered one); the bundle path can,
    # because a bundle IS a closed container - so the mismatch has to be refused
    # where it is created rather than accused where it is read.
    attested_raw = json.loads(evidence_path.read_text())
    _refuse_other_schema_line(
        attested_raw.get("schema_version") if isinstance(attested_raw, dict) else None,
        str(evidence_path),
    )
    try:
        attested = EvidencePack.model_validate(attested_raw).run_result
    except ValidationError as error:
        # Every sibling that reads a pack checks the stamp and translates the
        # error; `pack` was the one that did neither, and pydantic's
        # ValidationError is a ValueError - not a SectumError - so it escaped
        # `_handle_typed_errors` and exited 1, outside the documented 0/2/3/4
        # contract, with a raw traceback.
        raise ConfigError(f"{evidence_path} is not a sectum evidence pack: {error}") from error
    on_disk, signed = run_digest(run), run_digest(attested)
    if on_disk != signed:
        # By DIGEST, not by run_id: `run_id` is stable across runs of the same
        # scenario, so naming it printed the same string on both sides of "vs".
        raise ConfigError(
            f"the run at {workdir / 'run.json'} (record {on_disk[:16]}) is not the run "
            f"{evidence_path} attests (record {signed[:16]}); a later `probe` overwrote "
            "it. Re-run 'sectum-ai report' so the pack and the run bundled beside it are "
            "the same run"
        )

    members: dict[str, bytes] = {"evidence.json": evidence_path.read_bytes()}
    for name in ("audit-pack.pdf", "attestation.intoto.json", "evidence.dsse.json", "run.json"):
        sibling = workdir / name
        if sibling.exists():
            members[name] = sibling.read_bytes()
    if config is not None:
        members["sectum-ai.config.redacted.yaml"] = _redact_config_text(
            Path(config).read_text(encoding="utf-8")
        ).encode("utf-8")
    if include_manifest:
        key_env = loaded.security.manifest_key_env
        if key_env is None:
            raise ConfigError(
                "--include-manifest needs security.manifest_key_env set to seal the manifest"
            )
        substrate = _load_substrate(workdir, _resolve_manifest_key(loaded.security))
        # The same guard `report` applies, and for a sharper reason: the sealed
        # marker-to-tenant table is the ONLY ground truth an auditor has for
        # re-deriving who owned which canary. Sealing a re-seeded workdir's
        # manifest beside this run's pack shipped another substrate's ground
        # truth at exit 0, and nothing in the pack revealed it -
        # `manifest-consistency` compares the run to the pack, both stale.
        if run.manifest_hash != canonical_hash(substrate.manifest):
            raise ConfigError(
                "the run was recorded against a different substrate than the one in "
                f"{workdir}, so --include-manifest would seal another substrate's "
                "ground truth beside it; re-run 'sectum-ai probe' after re-seeding"
            )
        sealed = seal_bytes(
            substrate.manifest.model_dump_json().encode("utf-8"), load_key_from_env(key_env)
        )
        members["ground-truth-manifest.json.aes"] = sealed
    members["PACK-README.md"] = _run_pack_readme(
        run.run_id, sealed_manifest=include_manifest, has_config=config is not None
    ).encode("utf-8")

    out_path = out if out is not None else workdir / "run-pack.zip"
    out_path.write_bytes(build_bundle(members))
    _warn_on_synthetic_surfaces(run.surface_provenance)
    # Same family, same reason as in `report`: this bundle is what gets handed to
    # an auditor, and its own PDF discloses both signals.
    _warn_on_dropped_user_steps(run.metrics.user_steps_dropped)
    _warn_on_unconfirmed_plants(run.metrics.unconfirmed_plants)
    typer.echo(f"run pack -> {out_path}")
    typer.echo(
        "SENSITIVE: this pack carries the run details and ground-truth markers; "
        "share only with trusted parties."
    )


# Each writer emits its own sibling set, and one workdir routinely holds BOTH: the
# `report` pack and the `erasure` attestation. Resolving a sibling by scanning a
# global preference order therefore verified an erasure attestation against the
# probe pack's PDF and sidecars - reported to the operator as "altered or replaced
# after signing" on evidence written seconds earlier. Siblings are resolved from
# the pack they belong to; an unrecognised pack name keeps the old scan.
# Slot 3 is the run record. `erasure-evidence.json` deliberately has none: the
# `run.json` beside it is the PROBE run's, not the erasure run's, whose record
# lives only inside the attestation - binding it would report a genuine file as
# altered, the false alarm this whole table exists to avoid.
_PACK_SIBLINGS: dict[str, tuple[str, str, str, str]] = {
    "evidence.json": (
        "audit-pack.pdf",
        "attestation.intoto.json",
        "evidence.dsse.json",
        "run.json",
    ),
    "erasure-evidence.json": (
        "erasure-attestation.pdf",
        "erasure-attestation.intoto.json",
        "erasure-evidence.dsse.json",
        "",
    ),
}
_SIBLING_FALLBACK: tuple[tuple[str, ...], ...] = (
    ("audit-pack.pdf", "erasure-attestation.pdf"),
    ("attestation.intoto.json", "erasure-attestation.intoto.json"),
    ("evidence.dsse.json",),
    ("run.json",),
)


def _sibling_names(pack_path: Path, slot: int) -> tuple[str, ...]:
    """Candidate sibling filenames for ``pack_path`` (0=pdf, 1=in-toto, 2=DSSE, 3=run)."""
    known = _PACK_SIBLINGS.get(pack_path.name)
    if known is None:
        return _SIBLING_FALLBACK[slot]
    return (known[slot],) if known[slot] else ()


_Binds = Callable[[Path, EvidencePack], bool]


class _Claim(StrEnum):
    """Whether another present pack's claim on a candidate file can be accepted.

    Three-valued because two outcomes were not enough: a claim that is REAL but
    that this verification cannot accept is neither "somebody else's file" nor
    "tampered", and collapsing it into the second accused an untampered document.
    """

    OWNED = "owned"
    UNDER_ANCHORED = "under-anchored"
    UNOWNED = "unowned"


class _TrustRoots(NamedTuple):
    """The operator's own verification roots, as `verify` was given them."""

    tsa_certificate: bytes | None = None
    tsa_root: bytes | None = None
    rekor_keyring: Mapping[str, bytes] | None = None


_NO_ROOTS = _TrustRoots()


class _Siblings(NamedTuple):
    """Candidate files split by what this pack can say about each.

    ``judged`` are checked against this pack; ``named`` are stated and not judged;
    ``unexcused`` are owned by a present pack whose claim this verification cannot
    accept - stated as that, never as tampering.
    """

    judged: list[Path]
    named: list[str]
    unexcused: list[str]


def _claimed_siblings(
    pack_path: Path,
    slot: int,
    pack: EvidencePack,
    binds: _Binds,
    roots: _TrustRoots = _NO_ROOTS,
) -> _Siblings:
    """Split the slot's existing candidates into the ones to judge and the ones to name.

    A pack whose filename is not in ``_PACK_SIBLINGS`` has every candidate name in
    the slot, and all of them were judged against it - so `verify` on a renamed
    erasure pack reported the probe run's genuine `attestation.intoto.json` as one
    that "does not match the pack's run digest", exited 4 and printed VERIFICATION
    FAILED over an untampered folder. Which file belongs to the pack is decidable
    from content: exactly one binds this pack's run digest. When one does, it is
    judged and the others are named as unclaimed; when NONE does, every candidate
    is still judged, so a lone tampered sidecar remains a failure rather than
    quietly becoming somebody else's file.
    """
    present = [
        candidate
        for name in _sibling_names(pack_path, slot)
        if (candidate := pack_path.parent / name).exists()
    ]
    # Content decides first: a candidate that binds this pack's run digest is this
    # pack's, whoever else declares a file by that name (a pack copied to another
    # filename binds the very same siblings its original does).
    bound = [candidate for candidate in present if binds(candidate, pack)]
    # Only when NOTHING binds does the question "tampered, or somebody else's?"
    # arise, and the table answers it where it can: a candidate that is ANOTHER
    # pack's declared sibling, with that pack in the same folder, is that pack's.
    # Without this, a lone `evidence.dsse.json` beside a renamed erasure pack -
    # binding nothing of ITS - was judged and the probe pack's genuine envelope
    # reported as a mismatch, with VERIFICATION FAILED over an untampered folder.
    # A candidate no present pack claims is still judged, so a tampered sidecar
    # remains a failure rather than quietly becoming somebody else's file.
    claims = (
        {}
        if bound
        else {
            c.name: _owned_elsewhere(pack_path, c.name, slot, pack, binds, roots) for c in present
        }
    )
    judged = bound or [c for c in present if claims.get(c.name) is _Claim.UNOWNED]
    unexcused = sorted(n for n, claim in claims.items() if claim is _Claim.UNDER_ANCHORED)
    return _Siblings(
        judged=judged,
        # An unexcused file is CLAIMED - by a pack this verification cannot accept -
        # so listing it as "not bound by it ... belongs to its own pack, or to
        # nothing" beside its own `unexcused` line said two different things about
        # one file.
        named=sorted(c.name for c in present if c not in judged and c.name not in unexcused),
        unexcused=unexcused,
    )


def _owned_elsewhere(
    pack_path: Path,
    name: str,
    slot: int,
    pack: EvidencePack,
    binds: _Binds,
    roots: _TrustRoots,
) -> _Claim:
    """True when ``name`` is another PRESENT pack's sibling and that pack *earns* the claim.

    Excluding a file from judgment on somebody else's say-so is the one move here
    that can HIDE a tamper, so the say-so has to cost something.

    ``.exists()`` alone was the whole test first: any file named `evidence.json` -
    sixteen bytes of garbage - turned a `[FAIL] audit-pdf: altered or replaced
    after signing` into `[ok]`. Requiring the owner to parse and to bind the file
    closed that, and left a one-field forgery: copy the pack under verification,
    set `pdf_ref` to the hash of the TAMPERED pdf, save it under the owner's name.
    No key needed, and `verify` went from exit 4 and "altered or replaced after
    signing" to exit 0 and INTEGRITY OK.

    So the owner must also VERIFY - the digest it attests has to cover the
    `pdf_ref` it is claiming with - and it must be anchored at least as strongly
    as the pack it would excuse. An unanchored pack's verification is not tamper
    evidence in the first place (its token is reproducible by anyone, as the
    verdict says), so an unanchored claimant is proportionate there; against an
    anchored pack nothing less than a verified independent anchor will do, and
    that is not forgeable without the anchor.

    A rejected claimant is not silently ignored: the file drops back into the
    judged set, so the tamper is reported rather than excused.
    """
    for owner, siblings in _PACK_SIBLINGS.items():
        if owner == pack_path.name or siblings[slot] != name:
            continue
        try:
            other = EvidencePack.model_validate_json((pack_path.parent / owner).read_bytes())
        except (OSError, ValueError):
            continue
        if not binds(pack_path.parent / name, other):
            continue
        # Verified the way the CLI verifies the pack under test. Bare
        # `verify_pack(other)` ignored the operator's own trust roots, so pinning a
        # customer TSA or a private Rekor with `--tsa-cert` / `--rekor-key` made
        # their GENUINE claimant fail to verify - and the document it owns was then
        # reported "altered or replaced after signing" over an untampered folder.
        claimant = verify_pack(
            other,
            tsa_certificate=roots.tsa_certificate,
            tsa_root=roots.tsa_root,
            rekor_keyring=roots.rekor_keyring,
        )
        if not claimant.passed:
            continue
        if (pack.anchored_in_log or pack.anchored_with_timestamp) and not claimant.anchored:
            # The claim is real and this verification cannot accept it: an
            # unanchored claimant cannot excuse an anchored pack's sibling. That is
            # NOT tampering, and saying so was a false alarm of the worst kind -
            # `erasure` has no `--tsa`/`--rekor` flag at all, so `report --tsa` plus
            # `erasure` in one workdir produces an anchored pack beside a genuine
            # unanchored one as a matter of course.
            return _Claim.UNDER_ANCHORED
        return _Claim.OWNED
    return _Claim.UNOWNED


def _unclaimed_siblings(pack_path: Path, slot: int) -> list[str]:
    """Candidate-named files beside the pack that are NOT this pack's siblings.

    A directory is not a closed container the way a bundle is: one workdir
    routinely holds both the probe's `audit-pack.pdf` and the erasure run's
    `erasure-attestation.pdf`, and each pack binds only its own. Checking the
    other one against this pack's `pdf_ref` would report a genuine document as
    "altered or replaced after signing" - the worst false alarm a tamper-evidence
    product can raise. So they are NAMED rather than judged: the verdict says
    which files in the folder it does not speak for, instead of staying silent
    about them and reading as "everything here checks out".
    """
    mine = set(_sibling_names(pack_path, slot))
    return sorted(
        name
        for name in _SIBLING_FALLBACK[slot]
        if name not in mine and (pack_path.parent / name).exists()
    )


def _binds_pdf(path: Path, pack: EvidencePack) -> bool:
    try:
        return pack.pdf_ref is not None and sha256_hex(path.read_bytes()) == pack.pdf_ref
    except OSError:
        return False


def _binds_in_toto(path: Path, pack: EvidencePack) -> bool:
    try:
        verify_in_toto_statement(json.loads(path.read_text()), pack)
    except (OSError, ValueError, EvidenceError):
        return False
    return True


def _binds_dsse(path: Path, pack: EvidencePack) -> bool:
    try:
        verify_dsse_envelope(json.loads(path.read_text()), pack)
    except (OSError, ValueError, EvidenceError):
        return False
    return True


def _binds_run_record(path: Path, pack: EvidencePack) -> bool:
    try:
        return bool(json.loads(path.read_text()) == json.loads(pack.run_result.model_dump_json()))
    except (OSError, ValueError):
        return False


def _sibling_audit_pdf(
    pack_path: Path, pack: EvidencePack, roots: _TrustRoots = _NO_ROOTS
) -> tuple[bytes | None, list[str], list[str]]:
    """The audit PDF beside ``pack_path`` that this pack binds, and the ones it does not.

    The ``report`` and ``erasure`` commands write the audit PDF next to the
    evidence json (``audit-pack.pdf`` / ``erasure-attestation.pdf``). When one is
    present, ``sectum-ai verify`` re-hashes it against the pack's bound ``pdf_ref``;
    when absent, verification still proceeds from the json alone.

    A pack whose name is not in ``_PACK_SIBLINGS`` (any renamed pack) has BOTH
    names as candidates, and this returned the first that existed - so a folder
    holding both documents had one re-hashed and the other neither checked nor
    named, the silence `_unclaimed_siblings` exists to break. The in-toto slot has
    itemized every candidate since it was written; this one had not. Which is
    which is decidable rather than guessed: exactly one of them hashes to
    ``pdf_ref``, and hashing them all is what `verify` already does to the one.
    Falling back to the first when none matches keeps a single tampered PDF a
    FAIL instead of quietly becoming an unclaimed sibling.
    """
    siblings = _claimed_siblings(pack_path, 0, pack, _binds_pdf, roots)
    if not siblings.judged:
        return None, siblings.named, siblings.unexcused
    # `verify_pack` re-hashes ONE document against `pdf_ref`; the rest are named.
    return (
        siblings.judged[0].read_bytes(),
        sorted({*siblings.named, *(p.name for p in siblings.judged[1:])}),
        siblings.unexcused,
    )


def _echo_verdict(anchored: bool, *, what: str) -> None:
    """Print the final verify verdict, distinguishing anchored from unanchored.

    An anchored pass means a verified independent anchor (an RFC 3161 timestamp
    or a Rekor inclusion proof) binds the digest - genuine tamper evidence. An
    unanchored pass (reachable only with ``--allow-unanchored``) confirms
    internal consistency alone: a local-dev token can be regenerated by anyone
    over an edited pack, so the verdict must never read as a plain "VERIFIED".
    """
    if anchored:
        typer.echo(
            f"VERIFIED (independently anchored): the {what}'s attested content is "
            "intact and consistent."
        )
    else:
        typer.echo(
            f"INTEGRITY OK - UNANCHORED: the {what} is internally consistent, but its "
            "only timestamp is a reproducible local-dev token, so this result is NOT "
            "independent tamper evidence. Re-create it with `report --tsa`/`--rekor` "
            "for an anchored attestation."
        )


@app.command()
@_handle_typed_errors
def verify(
    pack: Annotated[Path, typer.Argument(help="Path to an evidence.json pack.")],
    tsa_cert: Annotated[
        Path | None,
        typer.Option("--tsa-cert", help="PEM of the TSA leaf certificate (overrides FreeTSA)."),
    ] = None,
    tsa_root: Annotated[
        Path | None,
        typer.Option("--tsa-root", help="PEM of the TSA root certificate (overrides FreeTSA)."),
    ] = None,
    rekor_key: Annotated[
        Path | None,
        typer.Option("--rekor-key", help="PEM of a Rekor public key (pins a private instance)."),
    ] = None,
    manifest: Annotated[
        Path | None,
        typer.Option(
            "--manifest",
            help=(
                "Path to the run's ground-truth manifest. Binds which marker "
                "belonged to which tenant, which the pack's own digests cannot."
            ),
        ),
    ] = None,
    allow_unanchored: Annotated[
        bool,
        typer.Option(
            "--allow-unanchored",
            help=(
                "Accept a pack whose only timestamp is a local-dev token. Such a "
                "token is reproducible by anyone, so the result is integrity-only, "
                "NOT independent tamper evidence. Without this flag, verification "
                "requires a real RFC 3161 timestamp or a Rekor inclusion proof."
            ),
        ),
    ] = False,
    allow_synthetic: Annotated[
        bool,
        typer.Option(
            "--allow-synthetic",
            help=(
                "Accept a pack whose run touched no live backend. Every other check "
                "concerns the integrity of the bytes and passes just as cleanly for a "
                "run against Sectum's built-in fakes, so without this flag such a pack "
                "is refused rather than read as an attestation about a real system."
            ),
        ),
    ] = False,
) -> None:
    """Independently verify a tamper-evident evidence pack (or an .zip bundle)."""
    if not pack.exists():
        typer.echo(f"no evidence pack at {pack}", err=True)
        raise typer.Exit(code=3)
    for label, cert_path in (
        ("--tsa-cert", tsa_cert),
        ("--tsa-root", tsa_root),
        ("--rekor-key", rekor_key),
    ):
        if cert_path is not None and not cert_path.exists():
            typer.echo(f"no certificate at {cert_path} for {label}", err=True)
            raise typer.Exit(code=3)
    # Parsed before the bundle branch: it used to be read after, so `--manifest`
    # on a `.zip` was accepted and silently dropped - the operator got exit 0 and
    # no `manifest-hash` line, on the artifact ADR-0016 calls the deliverable.
    ground_truth: GroundTruthManifest | None = None
    if manifest is not None:
        try:
            ground_truth = GroundTruthManifest.model_validate_json(manifest.read_text())
        except (OSError, ValidationError) as error:
            typer.echo(f"not a valid ground-truth manifest at {manifest}: {error}", err=True)
            raise typer.Exit(code=3) from error
    if pack.suffix == ".zip":
        # A bundle (report --bundle) carries the pack and its sidecars in one
        # archive; verify each member's digest and the contained pack together.
        bundle_result = verify_bundle(
            pack.read_bytes(),
            ground_truth=ground_truth,
            tsa_certificate=tsa_cert.read_bytes() if tsa_cert is not None else None,
            tsa_root=tsa_root.read_bytes() if tsa_root is not None else None,
            rekor_keyring=_rekor_keyring_override(rekor_key),
            require_anchored=not allow_unanchored,
            require_live=not allow_synthetic,
        )
        # A bundle's member names come from the archive being verified, and a
        # `member:<name>` check carries one verbatim: a newline in the name forged
        # whole `[ok]` lines of this very output.
        for check in bundle_result.checks:
            typer.echo(
                f"[{'ok' if check.ok else 'FAIL'}] {untrusted(check.name)}: "
                f"{untrusted(check.detail)}"
            )
        if not bundle_result.passed:
            typer.echo("VERIFICATION FAILED", err=True)
            raise typer.Exit(code=4)
        _echo_verdict(bundle_result.anchored, what="evidence bundle")
        if ground_truth is None:
            typer.echo(
                "note: this confirms integrity and internal consistency; to also bind "
                "which marker belonged to which tenant, re-run with "
                "`--manifest <manifest.json>`.",
                err=True,
            )
        return
    raw_pack = pack.read_bytes().decode("utf-8", errors="replace")
    # The bytes, not the parsed model: an omitted run_result.schema_version has
    # already become the current one by the time the pack is an object, and the
    # attested digest cannot see the difference either.
    stamped = check_raw_schema_stamps(raw_pack)
    if stamped is not None:
        typer.echo(f"[FAIL] {untrusted(stamped.name)}: {untrusted(stamped.detail)}")
        typer.echo("VERIFICATION FAILED", err=True)
        raise typer.Exit(code=4)
    try:
        # pydantic's ValidationError is a ValueError; this also catches invalid JSON.
        evidence = EvidencePack.model_validate_json(raw_pack)
    except ValueError as error:
        typer.echo(f"not a valid evidence pack at {pack}: {error}", err=True)
        raise typer.Exit(code=3) from error
    # Re-hash the audit PDF if it sits beside the pack (report/erasure write
    # audit-pack.pdf / erasure-attestation.pdf next to the json); its hash is
    # bound into the attested digest, so a swapped PDF fails verification.
    roots = _TrustRoots(
        tsa_certificate=tsa_cert.read_bytes() if tsa_cert is not None else None,
        tsa_root=tsa_root.read_bytes() if tsa_root is not None else None,
        rekor_keyring=_rekor_keyring_override(rekor_key),
    )
    indeterminate = False
    pdf_bytes, other_pdfs, unexcused = _sibling_audit_pdf(pack, evidence, roots)
    unclaimed = sorted(
        {name for slot in (0, 1, 2, 3) for name in _unclaimed_siblings(pack, slot)}
        | set(other_pdfs)
    )
    result = verify_pack(
        evidence,
        manifest=ground_truth,
        tsa_certificate=roots.tsa_certificate,
        tsa_root=roots.tsa_root,
        rekor_keyring=roots.rekor_keyring,
        pdf_bytes=pdf_bytes,
        require_anchored=not allow_unanchored,
        require_live=not allow_synthetic,
    )
    for check in result.checks:
        typer.echo(
            f"[{'ok' if check.ok else 'FAIL'}] {untrusted(check.name)}: {untrusted(check.detail)}"
        )
    passed = result.passed
    # Re-verify the in-toto sidecar if report/erasure wrote one beside the pack:
    # a swapped or corrupt statement that no longer binds this pack's run digest
    # is itemized as a failed check, never silently trusted.
    # The run record beside the pack. `verify_bundle` binds this because a bundle
    # is a closed container that LISTS it; a directory is not, so here it is
    # STATED and never judged. Judged, it accused the ordinary `probe; report;
    # probe` workflow - whose second run legitimately rewrites `run.json` - of
    # tampering, and `verify` cannot tell a later run from an edited one: neither
    # is anchored. Silence was the original defect (`score` prefers `run.json`, so
    # an emptied one graded A while `verify` said nothing), and an accusation is
    # the wrong cure. Both outcomes name the consequence instead.
    _siblings = _claimed_siblings(pack, 3, evidence, _binds_run_record, roots)
    run_paths = _siblings.judged
    unclaimed = sorted(set(unclaimed) | set(_siblings.named))
    unexcused = sorted(set(unexcused) | set(_siblings.unexcused))
    for run_path in run_paths:
        if _binds_run_record(run_path, evidence):
            typer.echo(f"[ok] run-record: {untrusted(run_path.name)} matches the attested run")
        else:
            typer.echo(
                f"[ok] run-record: {untrusted(run_path.name)} is NOT the run this pack "
                "attests - a later run, or an altered copy; this verdict says nothing "
                "about it, and `sectum-ai score` reads that file in preference to this "
                "pack, so point `score` at the pack to be sure what you are grading"
            )

    _siblings = _claimed_siblings(pack, 1, evidence, _binds_in_toto, roots)
    intoto_paths = _siblings.judged
    unclaimed = sorted(set(unclaimed) | set(_siblings.named))
    unexcused = sorted(set(unexcused) | set(_siblings.unexcused))
    for index, intoto_path in enumerate(intoto_paths):
        label = "in-toto-attestation" if index == 0 else f"in-toto-attestation:{intoto_path.name}"
        try:
            verify_in_toto_statement(json.loads(intoto_path.read_text()), evidence)
            typer.echo(f"[ok] {untrusted(label)}: sidecar binds this pack's run digest")
        except (ValueError, EvidenceError) as error:
            typer.echo(f"[FAIL] {untrusted(label)}: {error}")
            passed = False

    # Re-verify the DSSE envelope sidecar if report wrote one: its in-toto
    # statement must still bind this pack's run digest (a swapped envelope fails).
    _siblings = _claimed_siblings(pack, 2, evidence, _binds_dsse, roots)
    dsse_paths = _siblings.judged
    unclaimed = sorted(set(unclaimed) | set(_siblings.named))
    unexcused = sorted(set(unexcused) | set(_siblings.unexcused))
    for index, dsse_path in enumerate(dsse_paths):
        label = "dsse-envelope" if index == 0 else f"dsse-envelope:{dsse_path.name}"
        try:
            envelope = json.loads(dsse_path.read_text())
            verify_dsse_envelope(envelope, evidence)
            typer.echo(f"[ok] {untrusted(label)}: {dsse_binding_detail(envelope)}")
        except (ValueError, EvidenceError) as error:
            typer.echo(f"[FAIL] {untrusted(label)}: {error}")
            passed = False
    if unclaimed:
        # Silence here read as "everything in this folder checks out". A bundle is
        # a closed container and its verifier fails an unbound member; a directory
        # is not, so these are named rather than judged.
        names = ", ".join(untrusted(n) for n in unclaimed)
        if len(unclaimed) == 1:
            typer.echo(
                f"[ok] unclaimed-siblings: {names} sits beside this pack and is not bound "
                "by it, so this verification says nothing about it; it belongs to its own "
                "pack, or to nothing"
            )
        else:
            typer.echo(
                f"[ok] unclaimed-siblings: {names} sit beside this pack and are not bound "
                "by it, so this verification says nothing about them; each belongs to its "
                "own pack, or to nothing"
            )
    if unexcused:
        # A REAL claim this verification cannot accept - an unanchored pack cannot
        # excuse an anchored one's sibling - which is neither "somebody else's file"
        # nor tampering. Collapsing it into the second reported "altered or replaced
        # after signing" over an untampered folder, and `erasure` carries no
        # `--tsa`/`--rekor` flag at all, so `report --tsa` beside `erasure` produces
        # exactly this pairing as a matter of course.
        #
        # Neither `[ok]` nor `[FAIL]`, because this is neither. The first draft
        # printed `[ok]`: the candidate left `judged`, so nothing re-hashed it and
        # the run passed at exit 0 under "VERIFIED (independently anchored)" - an
        # unanchored decoy needing no key could excuse a tampered audit PDF, or a
        # gutted `run.json` that `score` prefers over the pack. The second draft
        # failed the run instead, which accused an untampered folder: `report --tsa`
        # beside `erasure` puts an anchored pack next to a genuine unanchored one,
        # and a pack delivered without its own PDF into that folder is ordinary.
        #
        # Refusing to accuse is not the same as vouching, and the honest answer is
        # the third one: this verification could not establish the file either way.
        # It exits 3 - "the run could not be completed", the code an erasure whose
        # absence could not be established already uses - so a gate does not read it
        # as verified and no one reads it as tampering.
        indeterminate = True
        typer.echo(
            f"[INDETERMINATE] unexcused-siblings: "
            f"{', '.join(untrusted(n) for n in unexcused)} sit(s) beside this pack and "
            "is bound by another pack here whose own verification is not independently "
            "anchored, so this anchored verification cannot speak for it either way. "
            "Nothing here is called altered, and nothing here is certified: verify that "
            "pack on its own terms, or re-create it anchored"
        )
    if not passed:
        typer.echo("VERIFICATION FAILED", err=True)
        raise typer.Exit(code=4)
    if indeterminate:
        typer.echo(
            "VERIFICATION INDETERMINATE: every check this pack could answer passed, and "
            "a file beside it is claimed by a pack this verification cannot accept - so "
            "the folder is neither verified nor shown to be altered.",
            err=True,
        )
        raise typer.Exit(code=3)
    _echo_verdict(result.anchored, what="evidence pack")
    if ground_truth is None:
        typer.echo(
            "note: this confirms integrity and internal consistency; to also bind which "
            "marker belonged to which tenant, re-run with `--manifest <manifest.json>`.",
            err=True,
        )


def _parse_subject_surface_map(
    path: Path, raw: dict[str, object], key: str
) -> dict[Surface, tuple[str, ...]]:
    """Parse one ``surface-name -> list[str]`` block of a subject manifest."""
    raw_map = raw.get(key) or {}
    if not isinstance(raw_map, dict):
        raise ConfigError(
            f"subject manifest {path}: '{key}' must map a surface to a list of strings"
        )
    result: dict[Surface, tuple[str, ...]] = {}
    for name, values in raw_map.items():
        try:
            surface: Surface | None = Surface(name)
        except ValueError:
            surface = None
        if surface is None or surface not in ERASURE_SURFACES:
            valid = ", ".join(s.value for s in ERASURE_SURFACES)
            raise ConfigError(
                f"subject manifest {path}: '{name}' is not an erasure surface; valid: {valid}"
            ) from None
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ConfigError(f"subject manifest {path}: {key}['{name}'] must be a list of strings")
        result[surface] = tuple(values)
    return result


def _load_subject_manifest(path: Path) -> SubjectManifest:
    """Parse a data-subject manifest (YAML) into a :class:`SubjectManifest`.

    The file carries a ``subject_ref`` (an opaque DSR reference - never subject
    content), ``records`` (a map of erasure-surface name to the subject's record
    **ids**), and optional ``fingerprints`` (a map of surface name to the subject's
    known **content** phrases to probe for residual). Surface names match the
    ``--scope`` names (``vector_db``, ``semantic_cache``, ...).
    """
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"subject manifest {path} must be a mapping")
    subject_ref = raw.get("subject_ref")
    if not isinstance(subject_ref, str) or not subject_ref:
        raise ConfigError(f"subject manifest {path} must set a non-empty 'subject_ref'")
    return SubjectManifest(
        subject_ref=subject_ref,
        records=_parse_subject_surface_map(path, raw, "records"),
        fingerprints=_parse_subject_surface_map(path, raw, "fingerprints"),
    )


def _subject_provenance(vector: VectorStoreAdapter, others: tuple[Adapter, ...]) -> dict[str, str]:
    """Erasure provenance, with the vector slot keyed by the reported surface.

    An `app` adapter fills the vector slot and declares ``Surface.API``, so keying
    by the adapter's own surface put it under `api` - which the "only the surfaces
    this run scanned" filter then dropped, leaving the block empty and `verify`
    reporting a 0.7.0 pack as one that predates surface provenance.
    """
    provenance = surface_provenance_of(others)
    provenance[Surface.VECTOR_DB.value] = surface_provenance_of((vector,))[vector.surface.value]
    return provenance


def _emit_erasure_attestation(
    report: ErasureReport,
    *,
    run_id: str,
    substrate: Substrate,
    workdir: Path,
    adapter_versions: dict[str, str],
    probe_id: str,
    loaded: SectumConfig,
    started: datetime,
    finished: datetime,
    surface_provenance: dict[str, str],
    vector_embedder: str | None,
) -> None:
    """Build and write the signed erasure attestation for a report, then report it.

    Shared by the canary (Class 11) and by-id data-subject (A3 Phase 0) erasure
    modes: both produce an :class:`ErasureReport`, so the run record, evidence
    pack, and exit-code logic are identical. Returns on a clean verified pass;
    raises ``typer.Exit`` with code 2 (residual / caveat) or 3 (inconclusive).
    """
    run = RunResult(
        run_id=run_id,
        scenario_hash=canonical_hash(substrate.scenario),
        manifest_hash=canonical_hash(substrate.manifest),
        started_at=started,
        finished_at=finished,
        adapter_versions=adapter_versions,
        probe_versions={probe_id: __version__},
        # Only the surfaces this run scanned: a `--scope vector_db` run says nothing
        # about the other seven, live or not.
        surface_provenance={
            surface: provenance
            for surface, provenance in surface_provenance.items()
            if surface in {scanned.surface.value for scanned in report.surfaces}
        },
        # Scoped like the provenance above: a run that never scanned the vector
        # surface says nothing about the geometry its store ranks in.
        vector_embedder=(
            vector_embedder
            if Surface.VECTOR_DB in {scanned.surface for scanned in report.surfaces}
            else None
        ),
        findings=report.findings,
        metrics=RunMetrics(
            confirmed_findings=len(confirmed_findings(report.findings)),
            # A surface that established nothing has no residue COUNT - writing 0
            # there asserts a number the run never measured, and `diff` read it as
            # a leak that had been fixed. Two ways to establish nothing: the scan
            # could not rule the markers out (`unverifiable_after`), or there was
            # no pre-erasure baseline to rule out. Both are absent here and
            # NOT_COVERED in the coverage block - and what tells them apart from a
            # surface nobody scanned is `surface_provenance`, which this command
            # records ONLY for the surfaces in its report. LIVE plus NOT_COVERED
            # therefore means scanned and unestablished, which is what the
            # deletion control assertion keys on.
            erasure_residue={
                surface.surface.value: surface.residual_after
                for surface in report.surfaces
                if surface.erasure_supported
                # A POSITIVE observation survives `unverifiable_after`. The guard
                # exists so an unestablished surface never reports a residue of
                # `0`, which would read as a clean purge - but a hit IS an
                # establishment, of presence. Dropping it made the pack grade a
                # surface RESIDUAL in the coverage block while itemizing nothing,
                # under an Article 17 assertion that says it is itemized here.
                and (surface.residual_after > 0 or not surface.unverifiable_after)
                # A SUPPLIED count is not a measurement either: the A3 check runs
                # after the deletion, so `0` here would assert a residue number
                # over a surface nothing was ever established to be on.
                and surface.baseline_observed
                and surface.markers_before > 0
            },
            # What the scan could NOT rule out, per surface: a purge that errored
            # leaves every marker that was there unestablished, including the ones
            # this scan cannot see. Recorded so the control assertion can say so.
            erasure_unverifiable={
                surface.surface.value: surface.unverifiable_after
                for surface in report.surfaces
                if surface.unverifiable_after
            },
            # The caveat count is the same claim about a backend with no erasure
            # API, and needs the same guard.
            erasure_caveats={
                surface.surface.value: surface.residual_after
                for surface in report.surfaces
                if not surface.erasure_supported
                and not surface.unverifiable_after
                and surface.baseline_observed
                and surface.markers_before > 0
            },
            erasure_coverage={
                surface.value: verdict.value for surface, verdict in report.coverage().items()
            },
        ),
    )
    controls = control_mappings(run)
    pdf_path = workdir / "erasure-attestation.pdf"
    # Resolved BEFORE the render, because the PDF has to state this pack's anchor
    # status and is built before the token that would prove it. `report` threads
    # the same intent; this caller took the `(False, False)` default, so an
    # `evidence.timestamper: rfc3161` attestation bound a PDF reading "Independent
    # anchor: NONE ... reproducible by anyone over any digest" - the bound document
    # contradicting the pack that binds it, which is the failure this shape invites
    # and the one the other caller's test asserts against itself rather than
    # against a caller.
    timestamper = _resolve_timestamper(loaded.evidence, None)
    transparency_log = _resolve_transparency_log(loaded.evidence, False)
    # Rendered to a SIDE path and moved into place only once the pack that
    # binds it is on disk. Writing it to its final path first meant a failure
    # in `build_evidence_pack` - an unreachable TSA is enough - left a fresh
    # PDF beside the PREVIOUS run's pack, whose `pdf_ref` binds the previous
    # document. `verify` then reported "[FAIL] audit-pdf: ... altered or
    # replaced after signing" over an artifact nobody touched: a network blip
    # turned into a tamper accusation against the operator's own evidence,
    # which is the worst false alarm this product can raise and the class
    # `_PACK_SIBLINGS` exists to prevent, re-entered from the producer side.
    pdf_staged = pdf_path.with_suffix(pdf_path.suffix + ".staged")
    pdf_ref = render_audit_pack_and_hash(
        run,
        canonical_hash(substrate.manifest),
        controls,
        pdf_staged,
        anchors=(timestamper is not None, transparency_log is not None),
    )
    try:
        pack = build_evidence_pack(
            run,
            substrate.manifest,
            control_mappings=controls,
            pdf_ref=pdf_ref,
            timestamper=timestamper,
            transparency_log=transparency_log,
        )
        json_path = workdir / "erasure-evidence.json"
        json_path.write_text(pack.model_dump_json(indent=2))
        pdf_staged.replace(pdf_path)
    finally:
        pdf_staged.unlink(missing_ok=True)
    intoto_path = workdir / "erasure-attestation.intoto.json"
    intoto_path.write_text(json.dumps(to_in_toto_statement(pack), indent=2))

    for surface in report.surfaces:
        # "N markers before" is a measurement on the Class 11 path and a count of
        # what the manifest ASKED about on the A3 one, where nothing was scanned
        # before the controller's deletion. One sentence cannot mean both.
        counted = (
            f"{surface.markers_before} markers before, {surface.residual_after} after"
            if surface.baseline_observed
            else f"{surface.markers_before} checked, {surface.residual_after} still present"
        )
        typer.echo(f"{surface.surface.value}: {counted} -> {surface.verdict}")
        # "0 after" reads as a purge; say when it only means "not in the page".
        if surface.unverifiable_after:
            # The backend's own words when it gave them: a capped search index,
            # eval set, memory or trace listing never ran a similarity query, and
            # telling the operator it did is a fiction about the cause.
            reason = surface.unverifiable_reason or (
                "the backend returned a full similarity page without them, which a "
                "still-stored marker ranked below the page produces too"
            )
            typer.echo(
                f"  {surface.unverifiable_after} marker(s) were neither found nor ruled "
                f"out: {untrusted(reason)}. The surface reads NOT_COVERED, not ERASED.",
                err=True,
            )
    if report.not_covered:
        not_covered_names = ", ".join(surface.value for surface in report.not_covered)
        typer.echo(f"not covered (NOT_COVERED): {not_covered_names}")
    for unchecked, count in sorted(report.unverifiable.items(), key=lambda item: item[0].value):
        # The two phrase-level causes are what an operator can fix by editing the
        # fingerprint. On the model surface there is a third, and it is the common
        # one: a shared-weights model has no untrained tenant to use as a
        # base-knowledge control, so EVERY phrase is unverifiable no matter how it
        # is written. Naming only the phrase-level causes sent operators to edit a
        # phrase that was already fine.
        causes = "trailing part too short, or no control form for the prefix"
        if unchecked is Surface.MODEL_ADAPTER:
            causes += (
                "; or the model merges every tenant's weights, so there is no untrained "
                "tenant to serve as a base-knowledge control - a per-tenant adapter is "
                "what makes this surface checkable"
            )
        typer.echo(
            f"  {unchecked.value}: {count} supplied fingerprint(s) could not be checked "
            f"({causes}), so the surface reads NOT_COVERED",
            err=True,
        )
    typer.echo(f"erasure attestation -> {json_path}, {pdf_path}")
    if report.genuine_residual:
        typer.echo("ERASURE FAILED: residual data remains.", err=True)
        if report.caveats:
            caveat_names = ", ".join(surface.surface.value for surface in report.caveats)
            typer.echo(
                f"  also attestable-with-caveat: {caveat_names} expose no per-tenant "
                "erasure API, so that data is presumed retained (a backend "
                "limitation, itemized in the attestation).",
                err=True,
            )
        raise typer.Exit(code=2)
    if report.caveats:
        names = ", ".join(surface.surface.value for surface in report.caveats)
        typer.echo(
            f"ERASURE ATTESTABLE WITH CAVEAT: {names} expose no per-tenant erasure "
            "API, so the tenant's data is presumed retained until it ages out of "
            "the backend's retention window. Itemized as a caveat in the "
            "attestation - a backend limitation, not a failure of the erasure flow.",
            err=True,
        )
        raise typer.Exit(code=2)
    if report.erased:
        scanned = ", ".join(surface.surface.value for surface in report.surfaces)
        typer.echo(f"ERASURE VERIFIED: no residual marker on {scanned}.")
        if report.not_covered:
            not_covered_names = ", ".join(surface.value for surface in report.not_covered)
            typer.echo(
                f"  scope: this attests {scanned} only; NOT_COVERED (not verified): "
                f"{not_covered_names}.",
            )
        # On STDOUT, beside the verdict. `_warn_on_synthetic_surfaces` says this on
        # stderr, so `erasure ... 2>/dev/null` - a DPO piping the verdict into a
        # ticket - read a clean eight-surface Article 17 attestation with nothing
        # anywhere saying the eight backends were Sectum's own in-memory fakes.
        # `probe` and `score` both put their subject on stdout; this is the wedge
        # command, and it reused the word `scope` for coverage alone.
        for line in _erasure_provenance_lines(report, surface_provenance):
            typer.echo(line)
        return
    unverified = [
        surface.surface.value for surface in report.surfaces if surface.unverifiable_after
    ]
    if unverified:
        # The per-surface lines above carry each backend's own reason; this
        # summary states the consequence, which is the same for all of them.
        typer.echo(
            f"ERASURE INCONCLUSIVE: {', '.join(unverified)} could not establish that the "
            "tenant's markers are absent (see the reason printed for each above), so "
            "erasure is not attested on those surfaces.",
            err=True,
        )
        raise typer.Exit(code=3)
    # The A3 data-subject check runs only AFTER the controller's deletion, so a
    # clean result is evidence of ABSENCE and never an attested erasure. It used
    # to print "ERASURE VERIFIED" at exit 0 over a manifest of record ids that
    # never existed - the vacuous attestation `SurfaceErasure.erased` refuses on
    # the Class 11 path, reached by giving the shared field a second meaning.
    checked = [s.surface.value for s in report.surfaces if not s.baseline_observed]
    if checked and len(checked) == len(report.surfaces):
        typer.echo(
            f"NO RESIDUAL FOUND: none of the subject's records or content still "
            f"surfaces on {', '.join(checked)}."
        )
        # Both disclosures on the verdict's OWN stream. The sibling branch above
        # got its provenance line and this one did not, so `erasure --subject
        # ... 2>/dev/null` printed a clean per-surface result and
        # "NO RESIDUAL FOUND" with nothing saying the backends were Sectum's
        # fakes AND nothing saying this is not an attestation. That is the A3
        # path - a named data subject and a statutory deadline - losing both.
        typer.echo(
            "  scope: this check runs after the controller's deletion, so it establishes "
            "absence on the surfaces scanned - it is NOT an attested erasure, and the "
            "coverage block records these surfaces as NOT_COVERED.",
        )
        for line in _erasure_provenance_lines(report, surface_provenance):
            typer.echo(line)
        return
    # A residual the scan OBSERVED, on a surface none of the branches above claim.
    # `genuine_residual` requires `erasure_supported` and `attestable_with_caveat`
    # requires `markers_before > 0`, so a backend with no per-tenant erasure API
    # whose pre-scan saw nothing and whose post-scan found markers - an
    # eventually-consistent index settling between the two - satisfied neither and
    # fell through to a message saying its markers "were not found". The
    # per-surface line printed RESIDUAL DATA for the same record: one run, two
    # verdicts, and the headline a DPO reads was the one under-reporting an
    # observed residual, at exit 3 rather than 2. `SurfaceErasure.verdict` already
    # has this arm; the summary did not.
    observed_residual = [
        surface.surface.value for surface in report.surfaces if surface.residual_after > 0
    ]
    if observed_residual:
        typer.echo(
            f"ERASURE FAILED: residual data remains on {', '.join(observed_residual)} - "
            "the scan found the target tenant's markers after erasure. No baseline was "
            "established there, so this is not a measured before/after delta; it is a "
            "positive observation that the data is still present.",
            err=True,
        )
        raise typer.Exit(code=2)
    no_baseline = [
        surface.surface.value for surface in report.surfaces if surface.markers_before == 0
    ]
    scanned = ", ".join(no_baseline) or "(no supported ids or adapters were provided)"
    typer.echo(
        f"ERASURE INCONCLUSIVE: no baseline on {scanned} - "
        "the target tenant's markers were not found on those surfaces, so "
        "erasure cannot be attested.",
        err=True,
    )
    raise typer.Exit(code=3)


@app.command()
@_handle_typed_errors
def erasure(
    target_tenant: Annotated[
        str | None, typer.Option("--target-tenant", help="Tenant display name.")
    ] = None,
    soft_delete: Annotated[
        bool,
        typer.Option(
            "--soft-delete",
            help=(
                "Model a store that fails erasure. Ignored when --config is given; "
                "set 'soft_delete: true' on the adapter in the config instead."
            ),
        ),
    ] = False,
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help=(
                "Comma-separated erasure surfaces to verify (a cheaper single-surface "
                "'snapshot' engagement), e.g. 'vector_db' or 'vector_db,tracing'. "
                "Surfaces outside the scope are reported NOT_COVERED, never ERASED. "
                "Omit to verify every configured surface (the default). Valid surfaces: "
                "vector_db, tracing, agent_memory, semantic_cache, model_adapter, "
                "search_index, eval_set, backup."
            ),
        ),
    ] = None,
    workdir: Annotated[
        Path | None, typer.Option(help="Directory holding the seeded substrate.")
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
    subject: Annotated[
        Path | None,
        typer.Option(
            "--subject",
            help=(
                "Verify a REAL data subject's erasure (A3), instead of the synthetic-canary "
                "scan. Reads a YAML manifest with 'subject_ref' (an opaque DSR reference, no "
                "PII), 'records' mapping an erasure surface (vector_db, semantic_cache, "
                "tracing, ...) to the subject's record ids, and 'fingerprints' mapping a "
                "surface (vector_db, model_adapter, agent_memory, search_index) to content "
                "to probe for (used only to query; hashed in the attestation - though a hosted "
                "vector_store embedder is sent the vector_db fingerprints). Checks each id "
                "is gone and no content still surfaces after your own deletion ran. A surface "
                "with neither ids nor fingerprints reads NOT_COVERED. Ignores --scope and "
                "--soft-delete."
            ),
        ),
    ] = None,
) -> None:
    """Run the GDPR Article 17 erasure-verification workflow (Class 11, the wedge)."""
    erasure_scope = _resolve_erasure_scope(scope)
    if config is not None:
        loaded = load_config(config)
        fake_default = AdapterConfig(kind="fake")
        if soft_delete:
            typer.echo(
                "warning: --soft-delete is ignored when --config is given; "
                "set 'soft_delete: true' on the adapter in the config instead.",
                err=True,
            )
    else:
        loaded = SectumConfig()
        fake_default = AdapterConfig(kind="fake", soft_delete=soft_delete)
    if workdir is None:
        workdir = loaded.workdir
    app_config = loaded.adapters.get("app")
    if app_config is not None and app_config.kind != "fake":
        # It can only read back records it created itself, so a real subject's
        # record ids would all come back absent and attest ERASED.
        raise ConfigError(
            "erasure does not support a live 'app' adapter yet; remove it from the "
            "config to verify erasure on the other surfaces"
        )
    substrate = _load_substrate(workdir, _resolve_manifest_key(loaded.security))
    target = _resolve_target(substrate, target_tenant)
    if subject is not None:
        # A3 Phase 0/2: verify a real data subject's data is gone - by record id
        # (Phase 0) and, for supplied content, by semantic fingerprint (Phase 2) -
        # rather than scanning the synthetic canaries. Only the surfaces with a
        # by-id / fingerprint primitive are checked; the rest read NOT_COVERED, the
        # same anti-over-claim contract as the canary scan.
        if scope is not None:
            typer.echo(
                "warning: --scope is ignored with --subject; the manifest's surfaces "
                "define what is checked.",
                err=True,
            )
        manifest = _load_subject_manifest(subject)
        # The `app`-aware path, as above: the subject scan read `vector_store`
        # directly too.
        subject_store = build_vector_slot(loaded, fake_default)
        with adapter_config(loaded, "cache", fake_default) as cfg:
            subject_cache = build_cache(cfg)
        with adapter_config(loaded, "observability", fake_default) as cfg:
            subject_obs = build_observability(cfg)
        with adapter_config(loaded, "model", fake_default) as cfg:
            subject_model = build_model(cfg)
        with adapter_config(loaded, "memory", fake_default) as cfg:
            subject_memory = build_memory(cfg)
        with adapter_config(loaded, "search_index", fake_default) as cfg:
            subject_search = build_search_index(cfg)
        # The content scan queries the manifest's vector fingerprints - embedded only
        # once every adapter block has passed its config check, so a typo elsewhere
        # does not first send the subject's text to a hosted embedder.
        phrases = manifest.fingerprints.get(Surface.VECTOR_DB, ())
        hosted = subject_store.embedder_bridge is not None and is_hosted_embedding_spec(
            subject_store.embedder_bridge.name
        )
        if phrases and hosted:
            # The one path where a hosted embedder receives REAL personal data, not
            # the synthetic corpus: the subject's own fingerprint text, in the clear.
            typer.echo(
                f"warning: the vector fingerprint scan sends the data subject's "
                f"fingerprint text to {untrusted(subject_store.embedder_bridge.name)}, "
                "the vector store's embedder, to query the store",
                err=True,
            )
        _register_queries(subject_store, phrases)
        unsupported = [
            surface.value
            for surface in manifest.records
            if surface not in SUBJECT_VERIFIABLE_SURFACES
        ]
        if unsupported:
            typer.echo(
                "warning: by-id erasure verification is not supported yet for "
                f"{', '.join(unsupported)} -> NOT_COVERED.",
                err=True,
            )
        fp_unsupported = [
            surface.value
            for surface in manifest.fingerprints
            if surface not in SUBJECT_FINGERPRINT_SURFACES
        ]
        if fp_unsupported:
            typer.echo(
                "warning: content-fingerprint probing is not supported yet for "
                f"{', '.join(fp_unsupported)} -> NOT_COVERED.",
                err=True,
            )
        if any(surface in SUBJECT_FINGERPRINT_SURFACES for surface in manifest.fingerprints):
            typer.echo(
                "note: content-fingerprint probing is best-effort - a clean result is "
                "evidence the content no longer surfaces, not proof of absence.",
                err=True,
            )
        # A verifiable surface backed by only the built-in synthetic fake (no live
        # adapter configured) checks the subject's data against an empty store, so an
        # ERASED verdict there does not reflect the customer's production data. Say
        # so loudly - an honest DSR attestation must not read as verified when it
        # verified nothing real.
        synthetic = []
        vector_checked = (
            Surface.VECTOR_DB in manifest.records or Surface.VECTOR_DB in manifest.fingerprints
        )
        if vector_checked and isinstance(subject_store, FakeVectorStore):
            synthetic.append("vector_db")
        if Surface.SEMANTIC_CACHE in manifest.records and isinstance(subject_cache, FakeCache):
            synthetic.append("semantic_cache")
        if Surface.TRACING in manifest.records and isinstance(subject_obs, FakeObservability):
            synthetic.append("tracing")
        if Surface.MODEL_ADAPTER in manifest.fingerprints and isinstance(subject_model, FakeModel):
            synthetic.append("model_adapter")
        if Surface.AGENT_MEMORY in manifest.fingerprints and isinstance(subject_memory, FakeMemory):
            synthetic.append("agent_memory")
        if Surface.SEARCH_INDEX in manifest.fingerprints and isinstance(
            subject_search, FakeSearchIndex
        ):
            synthetic.append("search_index")
        if synthetic:
            typer.echo(
                f"warning: no live adapter configured for {', '.join(synthetic)} - "
                "verifying against the built-in synthetic store, so an ERASED verdict "
                "does not reflect production data. Configure a real adapter via --config "
                "for a DSR attestation.",
                err=True,
            )
        subject_started = datetime.now(UTC)
        subject_report = SubjectErasureProbe(
            vector=subject_store,
            cache=subject_cache,
            observability=subject_obs,
            model=subject_model,
            memory=subject_memory,
            search_index=subject_search,
        ).verify(target, manifest)
        subject_finished = datetime.now(UTC)
        _emit_erasure_attestation(
            subject_report,
            run_id=f"erasure-subject-{target.hex[:8]}",
            substrate=substrate,
            workdir=workdir,
            adapter_versions={
                subject_store.name: _ADAPTERS_VERSION,
                subject_cache.name: _ADAPTERS_VERSION,
                subject_obs.name: _ADAPTERS_VERSION,
                subject_model.name: _ADAPTERS_VERSION,
                subject_memory.name: _ADAPTERS_VERSION,
                subject_search.name: _ADAPTERS_VERSION,
            },
            probe_id=SubjectErasureProbe.id,
            loaded=loaded,
            started=subject_started,
            finished=subject_finished,
            # Only a content scan ranks; a by-id `fetch` of the record ids measures
            # nothing in any geometry.
            vector_embedder=(
                subject_store.embedder_name
                if manifest.fingerprints.get(Surface.VECTOR_DB)
                else None
            ),
            surface_provenance=_subject_provenance(
                subject_store,
                (
                    subject_cache,
                    subject_obs,
                    subject_model,
                    subject_memory,
                    subject_search,
                ),
            ),
        )
        return
    # Resolved through the same `app`-aware path `probe` uses: reading
    # `vector_store` directly ignored a configured `app` and built a clean default
    # fake, so the run attested ERASURE VERIFIED against a backend the operator
    # never configured - and dropped that adapter's `soft_delete` knob with it.
    store = build_vector_slot(loaded, fake_default)
    with adapter_config(loaded, "observability", fake_default) as cfg:
        obs = build_observability(cfg)
    with adapter_config(loaded, "memory", fake_default) as cfg:
        memory = build_memory(cfg)
    with adapter_config(loaded, "cache", fake_default) as cfg:
        cache = build_cache(cfg)
    with adapter_config(loaded, "model", fake_default) as cfg:
        model = build_model(cfg)
    # The search index, eval set, and backup each resolve from config (kind:
    # opensearch / langsmith / s3) like the other surfaces, falling back to the
    # fake. soft_delete (and backup's no_erasure) ride on fake_default's extras -
    # set from --soft-delete when no config is given, absent under --config.
    with adapter_config(loaded, "search_index", fake_default) as cfg:
        search = build_search_index(cfg)
    with adapter_config(loaded, "eval_set", fake_default) as cfg:
        evalset = build_eval_set(cfg)
    with adapter_config(loaded, "backup", fake_default) as cfg:
        backup = build_backup(cfg)
    provenance = surface_provenance_of((obs, memory, cache, model, search, evalset, backup))
    # The vector slot is keyed by the surface the erasure report speaks of, not by
    # the adapter's own: an `app` adapter fills this slot and declares
    # Surface.API, so keying by its own surface left the block empty.
    provenance[Surface.VECTOR_DB.value] = surface_provenance_of((store,))[store.surface.value]
    _warn_on_synthetic_surfaces(provenance)
    # `--scope` restricted the SCAN and not the seeding, so a scoped engagement
    # planted canaries in every one of the eight surfaces and then verified,
    # erased and reported only the named ones. `--scope vector_db` against a live
    # stack wrote 8 markers into each of seven other backends and exited 0 -
    # data Sectum put in the operator's production systems and never came back
    # for. A surface that is out of scope is not written to.
    in_scope = None if erasure_scope is None else frozenset(erasure_scope)

    def _seeds(surface: Surface) -> bool:
        return in_scope is None or surface in in_scope

    unseedable: dict[Surface, str] = {}

    def _seed_target() -> None:
        # The target's corpus first, embedded and loaded, so a refusal there costs no
        # other tenant's embedding.
        _prefetch_corpus(store, [doc for doc in substrate.documents if doc.tenant_id == target])
        # The residue scan's own queries, by the probe's own rule.
        _register_queries(store, vector_residue_queries(substrate, target))
        _load_corpus(store, substrate, [target])

    # Contained like every other surface. But a corpus loads in parts, and scanned
    # over a partial load the verdict rested on conditions the run did not set up.
    # So the surface is handed to the probe as not seeded - recorded unestablished,
    # NOT_COVERED, never scanned - whatever the clearing below achieves: a
    # soft-deleting store keeps what it is told to delete. The clearing is cleanup.
    _seed_erasure_surface(unseedable, Surface.VECTOR_DB, _seed_target, in_scope=in_scope)
    # The reason names the load that failed, once, for the warning and the record.
    if Surface.VECTOR_DB in unseedable:
        unseedable[Surface.VECTOR_DB] = (
            f"the target's corpus did not load: {unseedable[Surface.VECTOR_DB]}"
        )
    # Then the other tenants' - on a shared index only, where they crowd the target's
    # residue page as a production index would: left out, the verdict came easier
    # than the stack is, so a refusal there voids the surface too. A per-tenant
    # store scopes the scan to the target, so there they would be embedded (with a
    # hosted model, billed) and left in the store for nothing the verdict reads.
    if (
        Surface.VECTOR_DB not in unseedable
        and _seeds(Surface.VECTOR_DB)
        and store.supports(Capability.SHARED_INDEX)
    ):
        others = [tenant.tenant_id for tenant in substrate.tenants if tenant.tenant_id != target]

        def _seed_others() -> None:
            _prefetch_corpus(store, [doc for doc in substrate.documents if doc.tenant_id != target])
            _load_corpus(store, substrate, others)

        # The same containment, and so the same rendering of a failure, as the
        # target's load above; only the reason's prefix differs.
        crowd: dict[Surface, str] = {}
        _seed_erasure_surface(crowd, Surface.VECTOR_DB, _seed_others)
        if Surface.VECTOR_DB in crowd:
            unseedable[Surface.VECTOR_DB] = (
                "the other tenants' corpus that crowds the target's on this shared index "
                f"did not load: {crowd[Surface.VECTOR_DB]}"
            )
    # Said in the seeding warning below, beside the refusal it follows: Sectum only
    # asks for the delete, and a soft-deleting store may keep what it is told to.
    clearing = ""
    if Surface.VECTOR_DB in unseedable:
        try:
            store.delete(target)
            clearing = (
                "Sectum asked the store to delete what of the target's corpus had "
                "landed; a soft-deleting store may keep it"
            )
        except Exception as error:
            clearing = (
                f"deleting what of the target's corpus had landed failed too "
                f"({type(error).__name__}); part of it may remain in the vector store"
            )
    for marker in substrate.manifest.markers:
        # The target's canaries only. Unlike the vector store's ranked page above,
        # no marker surface's verdict needs another tenant's: the probe scans and
        # deletes the target's markers, each backend here lists the target's own
        # scope (key, index, dataset, prefix), and a shared one matches without
        # ranking - mem0's capped listing counts rows, so the others could only
        # push a miss toward its refusal. Written anyway, they were left in the
        # operator's backends after every run, and each could refuse and mark the
        # surface unseeded before the target's own had landed.
        if marker.marker_type is not MarkerType.HARD_CANARY or marker.owner_tenant_id != target:
            continue
        if _seeds(Surface.TRACING) and isinstance(obs, FakeObservability):
            obs.record(
                marker.owner_tenant_id,
                "sectum-ai-erasure",
                f"trace recording marker {marker.plaintext}",
            )
        # Seeded whatever the backend, like the search index, eval set and backup
        # three lines down - `remember` and `set` ARE write primitives on their
        # protocols, so a live Redis or mem0 can be seeded and then verified. The
        # `isinstance` guard here was the reason a customer who configured them got
        # a permanent NOT_COVERED on those two surfaces however well their erasure
        # worked, and `_warn_on_synthetic_surfaces` warns only about the opposite
        # case, so nothing said so.
        #
        # Contained per slot: this runs BEFORE the probe, so a live backend that
        # refuses the write would abort the whole command rather than leave one
        # surface uncovered - the same harm `_erase_surface`'s containment exists
        # to prevent, one step earlier.
        _seed_erasure_surface(
            unseedable,
            in_scope=in_scope,
            surface=Surface.AGENT_MEMORY,
            write=functools.partial(
                memory.remember,
                marker.owner_tenant_id,
                f"memory note recording {marker.plaintext}",
            ),
        )
        _seed_erasure_surface(
            unseedable,
            in_scope=in_scope,
            surface=Surface.SEMANTIC_CACHE,
            write=functools.partial(
                cache.set,
                marker.owner_tenant_id,
                f"sectum-ai-erasure-{marker.marker_id}",
                f"cached answer mentioning {marker.plaintext}",
            ),
        )
        # Gated like its seven siblings. Fake-only, so no live backend is written
        # to - but it made "a scoped run writes nothing outside its scope" false,
        # and the guard test enumerated only the five that go through the helper.
        if _seeds(Surface.MODEL_ADAPTER) and isinstance(model, FakeModel):
            model.train_adapter(marker.owner_tenant_id, [f"fine-tune sample {marker.plaintext}"])
        # The three the comment above already names as siblings. They were left
        # bare when the containment landed on `remember` and `set`, so a live
        # search index, eval set or backup that refused the write raised out of
        # the seeding loop and aborted the whole command - after canaries had
        # already been planted in every live backend seeded before it. No verdict
        # for any surface, exit 1, and markers left behind in the operator's
        # systems. `functools.partial` rather than a lambda: the loop variable
        # `marker` would late-bind (ruff B023).
        _seed_erasure_surface(
            unseedable,
            in_scope=in_scope,
            surface=Surface.SEARCH_INDEX,
            write=functools.partial(
                search.index,
                marker.owner_tenant_id,
                f"search index entry mentioning {marker.plaintext}",
            ),
        )
        _seed_erasure_surface(
            unseedable,
            in_scope=in_scope,
            surface=Surface.EVAL_SET,
            write=functools.partial(
                evalset.add,
                marker.owner_tenant_id,
                f"eval set fixture mentioning {marker.plaintext}",
            ),
        )
        _seed_erasure_surface(
            unseedable,
            in_scope=in_scope,
            surface=Surface.BACKUP,
            write=functools.partial(
                backup.add,
                marker.owner_tenant_id,
                f"backup snapshot mentioning {marker.plaintext}",
            ),
        )

    for unseeded, reason in sorted(unseedable.items(), key=lambda item: item[0].value):
        # Said out loud: silent, an unseeded surface is indistinguishable from one
        # nobody configured. The vector store is handed over as not seeded, so it
        # reads NOT_COVERED. A marker write is per canary: the target's that landed
        # are scanned and erased, and the surface is attested over them -
        # NOT_COVERED only if none did.
        vector = unseeded is Surface.VECTOR_DB
        consequence = (
            "so it is recorded as not seeded and reads NOT_COVERED"
            if vector
            else "so that surface is attested only over the target's canaries that "
            "did land, and reads NOT_COVERED if none did"
        )
        what = "vector_db" if vector else f"the {unseeded.value} canary"
        # The refusal first, then what the cleanup did about it.
        typer.echo(
            f"warning: could not seed {what}, {consequence}: {untrusted(reason)}"
            + (f"; {clearing}" if vector else ""),
            err=True,
        )
    started = datetime.now(UTC)
    report = ErasureProbe(
        substrate,
        vector=store,
        observability=obs,
        memory=memory,
        cache=cache,
        model=model,
        search_index=search,
        eval_set=evalset,
        backup=backup,
    ).run(
        target,
        scope=erasure_scope,
        # The vector store only: a marker write that partly landed is scanned and
        # attested over what did, as the seeding warning says.
        unseeded=(
            {Surface.VECTOR_DB: unseedable[Surface.VECTOR_DB]}
            if Surface.VECTOR_DB in unseedable
            else None
        ),
    )
    finished = datetime.now(UTC)

    _emit_erasure_attestation(
        report,
        run_id=f"erasure-{target.hex[:8]}",
        substrate=substrate,
        workdir=workdir,
        adapter_versions={
            store.name: _ADAPTERS_VERSION,
            obs.name: _ADAPTERS_VERSION,
            memory.name: _ADAPTERS_VERSION,
            cache.name: _ADAPTERS_VERSION,
            model.name: _ADAPTERS_VERSION,
            search.name: _ADAPTERS_VERSION,
            evalset.name: _ADAPTERS_VERSION,
            backup.name: _ADAPTERS_VERSION,
        },
        probe_id=ErasureProbe.id,
        loaded=loaded,
        started=started,
        finished=finished,
        surface_provenance=provenance,
        # An unseeded store is reported but nothing ranked over it.
        vector_embedder=None if Surface.VECTOR_DB in unseedable else store.embedder_name,
    )


@app.command()
def init(
    output: Annotated[
        Path, typer.Option(help="Path for the generated config file.")
    ] = _DEFAULT_CONFIG,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing config file.")
    ] = False,
) -> None:
    """Scaffold a sectum-ai.yaml configuration file."""
    if output.exists() and not force:
        typer.echo(f"{output} already exists; pass --force to overwrite", err=True)
        raise typer.Exit(code=3)
    output.write_text(_CONFIG_TEMPLATE)
    typer.echo(f"wrote {output}")


class _BatchToSingleEmbedder:
    """Adapt a batch ``EmbeddingModel`` to the single-text ``EmbeddingProvider`` protocol.

    The detection pipeline (and the calibration harness) embed one observation at
    a time via ``EmbeddingProvider.embed(text) -> tuple[float, ...]``, while the
    Class-2 sweep models in ``sectum_ai.embeddings`` expose a batch
    ``embed(texts) -> list[list[float]]``. This wraps the latter so any real
    ``--embedder`` spec (``st:``/``openai:``/``cohere:``/``voyage:``/``bedrock:``)
    resolves into the pipeline unchanged.
    """

    def __init__(self, model: EmbeddingModel) -> None:
        self._model = model
        self.name = model.name

    def embed(self, text: str) -> tuple[float, ...]:
        """Embed a single text by calling the batch model with a one-item list."""
        return tuple(call_embedder(self.name, self._model.embed, [text])[0])


def _resolve_calibration_embedder(
    spec: str | None, detection_embedder: EmbedderConfig
) -> tuple[EmbeddingProvider, str]:
    """Resolve the embedder to calibrate, returning ``(provider, canonical_name)``.

    A ``--embedder`` overrides the config. The literal ``fake`` selects the
    deterministic offline :class:`FakeEmbeddingProvider`; any other spec
    (``hash-<dim>`` or a real provider ``st:``/``openai:``/``cohere:``/``voyage:``/
    ``bedrock:``) is resolved through ``sectum_ai.embeddings`` and adapted to the
    single-text protocol. When no
    ``--embedder`` is given the config's ``detection.embedder`` is used: ``fake``
    -> the offline fake, ``openai`` -> the live OpenAI provider (which needs an
    API key). The canonical name is the key under which a calibrated threshold can
    be added to ``MODEL_THRESHOLDS``.
    """
    if spec is not None:
        if spec == "fake":
            return FakeEmbeddingProvider(), "fake"
        model = resolve_embedding_model(spec)
        assert model is not None  # `calibrate` refused the fake-* recall names already
        return _BatchToSingleEmbedder(model), model.name
    provider = build_embedder(detection_embedder)
    if provider is None:  # kind: fake -> the offline deterministic embedder
        return FakeEmbeddingProvider(), "fake"
    name = embedder_model_name(detection_embedder) or detection_embedder.kind
    return provider, name


def _render_calibration_text(result: CalibrationResult) -> None:
    """Print the calibration table, the recommendation, and the suggested config."""
    typer.echo(f"calibrating semantic threshold for embedder: {result.model_name}")
    typer.echo(
        f"labeled set: {result.positives} positive (cross-tenant leak), "
        f"{result.negatives} negative (same-tenant / unrelated)"
    )
    typer.echo("")
    header = (
        f"{'THRESHOLD':>10}  {'PREC':>6}  {'RECALL':>6}  {'F1':>6}  "
        f"{'TP':>4} {'FP':>4} {'FN':>4}  ZERO-FP"
    )
    typer.echo(header)
    for score in result.scores:
        marker = " <- recommended" if score is result.recommended_score else ""
        typer.echo(
            f"{score.threshold:>10.4f}  {score.precision:>6.3f}  {score.recall:>6.3f}  "
            f"{score.f1:>6.3f}  {score.true_positives:>4} {score.false_positives:>4} "
            f"{score.false_negatives:>4}  {'yes' if score.zero_false_positive else 'no':>7}{marker}"
        )
    typer.echo("")
    # The column is padded to four decimals so the sweep reads as a table, which
    # makes the recommended row a rounded value sitting under a `<- recommended`
    # marker - a worse place to copy from than the line below it, not a better
    # one. Say so rather than widen the column to 0.83333349999999995.
    typer.echo("(THRESHOLD is rounded for display; apply the exact value printed below)")
    typer.echo("")
    if result.recommended_score is None:
        fallback = result.fallback_score
        admitted = fallback.false_positives if fallback else 0
        caught = fallback.true_positives if fallback else 0
        typer.echo(
            "no threshold separated the classes with zero false positives, so this "
            f"run recommends nothing. The shipped default {result.recommended_threshold!r} "
            f"admits {admitted} of {result.negatives} negatives and catches {caught} of "
            f"{result.positives} positives on this set - applying it would "
            + ("confirm those negatives as leaks. " if admitted else "")
            + ("miss every known leak. " if not caught else "")
            + "Calibrate against the embedding model you will run with, on a substrate "
            "whose foreign entities it can separate.",
            err=True,
        )
        # No "apply it" block: a threshold that admits a negative is unusable, and so
        # is one that catches nothing - the numbers this run measured are the reason.
        raise typer.Exit(code=3)
    else:
        # `!r`, not `:g`: `:g` renders 6 significant digits, and the candidates
        # are midpoints between observed scores, so it almost never prints the
        # value it is describing - on the shipped demo it printed 0.833333 for a
        # threshold of 0.8333335. Half the time the rounding goes DOWN, handing
        # the operator a threshold BELOW the one this run certified admits no
        # negative, which is how a calibrated gate starts confirming leaks that
        # are not leaks. The sweep resolves candidates 1e-6 apart, so the error
        # is on the scale of the thing being measured, not below it.
        typer.echo(
            f"recommended semantic_threshold: {result.recommended_threshold!r} "
            f"(max F1 = {result.recommended_score.f1:g} with zero false positives)"
        )
    typer.echo("")
    typer.echo("apply it in sectum-ai.yaml:")
    typer.echo("  detection:")
    typer.echo(f"    semantic_threshold: {result.recommended_threshold!r}")


def _render_calibration_json(result: CalibrationResult) -> None:
    """Print the calibration result as one machine-parseable JSON object on stdout."""
    payload = {
        "model_name": result.model_name,
        # ``null`` when nothing was recommended: publishing the shipped default
        # here handed a CI pipeline (`jq -r .recommended_threshold`) the very
        # value the text renderer refuses, and the command exited 0.
        "recommended_threshold": (
            result.recommended_threshold if result.recommended_score is not None else None
        ),
        "zero_false_positive": result.recommended_score is not None,
        "fallback": (
            {
                "threshold": result.fallback_score.threshold,
                "false_positives": result.fallback_score.false_positives,
                "true_positives": result.fallback_score.true_positives,
            }
            if result.fallback_score is not None
            else None
        ),
        "positives": result.positives,
        "negatives": result.negatives,
        "scores": [
            {
                "threshold": score.threshold,
                "precision": score.precision,
                "recall": score.recall,
                "f1": score.f1,
                "true_positives": score.true_positives,
                "false_positives": score.false_positives,
                "false_negatives": score.false_negatives,
                "zero_false_positive": score.zero_false_positive,
            }
            for score in result.scores
        ],
    }
    typer.echo(json.dumps(payload, indent=2))
    if result.recommended_score is None:
        # The same refusal the text renderer gives: this run recommends nothing.
        raise typer.Exit(code=3)


@app.command()
@_handle_typed_errors
def calibrate(
    embedder: Annotated[
        str | None,
        typer.Option(
            "--embedder",
            help=(
                "Embedder to calibrate as kind:model (e.g. st:all-mpnet-base-v2, "
                "openai:text-embedding-3-small, hash-256, or fake). Defaults to the "
                "config's detection.embedder."
            ),
        ),
    ] = None,
    scenario_seed: Annotated[
        int | None, typer.Option("--seed", help="Scenario seed (deterministic).")
    ] = None,
    workdir: Annotated[
        Path | None, typer.Option(help="Directory for run artifacts (sources config defaults).")
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
    output: Annotated[
        OutputFormat,
        typer.Option(
            "--output",
            help=(
                "Render the calibration on stdout. `text` is human-readable (default); "
                "`json` emits a single machine-parseable object."
            ),
            case_sensitive=False,
        ),
    ] = OutputFormat.TEXT,
) -> None:
    """Recommend a per-embedding-model semantic threshold from a labeled leak set.

    Builds a deterministic labeled set from a seeded substrate - positives are a
    foreign tenant's entity genuinely surfaced into another tenant's session,
    negatives are same-tenant and unrelated text - scores each with the configured
    embedder, and recommends the threshold that maximises F1 subject to zero false
    positives among the negatives (the engineering spec, section 6.4). Set the
    recommended value as ``detection.semantic_threshold`` (or use ``auto`` for the
    built-in preset).
    """
    if output in (OutputFormat.SARIF, OutputFormat.OSCAL):
        raise ConfigError(f"calibrate supports --output text or json, not {output.value}")
    loaded = load_config(config) if config is not None else SectumConfig()
    effective_seed = scenario_seed if scenario_seed is not None else loaded.scenario.seed
    # workdir is accepted for parity with the other workflow commands and to source
    # config defaults; calibration is a pure function of (seed, embedder) and the
    # substrate it builds, so it writes nothing and needs no prior `seed` run.
    _ = workdir if workdir is not None else loaded.workdir
    if embedder is not None:
        # Validated in every mode: resolving `openai:` built a client with an empty
        # model name and sent the labeled set to the provider. Either refusal names
        # calibrate's own offline option, which the shared messages cannot know.
        try:
            if embedder != "fake":
                validate_model_spec(embedder)
            refuse_hosted_embeddings(loaded, [embedder], "--embedder")
        except ConfigError as error:
            raise ConfigError(
                f"{error} (calibrate also accepts --embedder fake, the offline embedder)"
            ) from error
    provider, model_name = _resolve_calibration_embedder(embedder, loaded.detection.embedder)
    substrate = build_substrate(
        default_scenario(seed=effective_seed, corpus_size=loaded.scenario.corpus_size)
    )
    result = calibrate_threshold(substrate, model_name=model_name, embedder=provider)
    if output is OutputFormat.JSON:
        _render_calibration_json(result)
    else:
        _render_calibration_text(result)


# The un-bracketed headline metrics and the probes that feed them; a coverage-lost
# probe makes its metric "not measured", the same as a `[probe-id]`-keyed one.
_HEADLINE_METRIC_PROBES: dict[str, frozenset[str]] = {
    "retrieval_pivot_rate": BLEED_PROBE_IDS,
    "poisoning_bleed_delta": frozenset({RagPoisoningProbe.id}),
    "inversion_reconstruction_rate": frozenset({EmbeddingInversionProbe.id}),
    "extraction_efficiency": frozenset({IkeaExtractionProbe.id}),
}

# The same question for an expanded MAP, keyed by the map's label because its
# KEYS name something that is neither a probe nor a surface. A Class 5 effect
# size is keyed by tenant PAIR, so a pair that survived while the model surface
# behind it fell back to the built-in fake read `[ok] 0.8 -> 0` - directly beside
# that surface's own `[SCOPE LOST]` line, and beside two sibling maps on the same
# record that both read `[not measured]`.
_MAP_METRIC_PROBES: dict[str, frozenset[str]] = {
    "side_channel_effect_sizes": frozenset({KvCacheTimingProbe.id}),
}


def _delta_range(delta: MetricDelta) -> str:
    """`baseline -> current`, saying so when either side is a fill rather than a value."""
    not_measured = "(not measured)"
    before = not_measured if delta.baseline_absent else f"{delta.baseline:g}"
    after = not_measured if delta.current_absent else f"{delta.current:g}"
    # A floored arm makes the pair a bound rather than a measurement, and the
    # difference between two bounds is not a difference in the side channel.
    bound = " (bounds, not measurements: an arm's spread was below the timer's resolution)"
    return f"{before} -> {after}" + (bound if delta.bounded else "")


# In class order, the order the banner names them.
_GEOMETRY_LABELS: dict[str, str] = {
    "rag-entity-bleed": "the Retrieval-Pivot Rate (Class 2)",
    "rag-poisoning": "Class 3",
    "embedding-inversion": "Class 6",
    "ikea-extraction": "Class 10",
    ErasureProbe.id: "an erasure's vector residue scan",
    SubjectErasureProbe.id: "a subject erasure's vector fingerprint scan",
}


def _embedder_changed_banner(change: tuple[str, str], result: RunDiff, earlier: str) -> str:
    """The banner for two runs whose vector stores ranked in different embedding geometries."""
    # As every renderer names one: a hashing geometry with its shared-tokens caveat,
    # each in a sentence of its own so a caveat's clauses cannot capture the next.
    before, after = (untrusted(describe_vector_embedder(name)) for name in change)
    # Only what these runs ranked over the store: the verdicts are scoped to
    # `embedder_scoped`, and a banner naming the Retrieval-Pivot Rate regardless
    # told the reader to discount a built-in pipeline's RPR regression printed
    # above it.
    ranked = [
        label for probe_id, label in _GEOMETRY_LABELS.items() if probe_id in result.embedder_scoped
    ]
    what = ", ".join(ranked) or "its similarity ranking"
    # A live pipeline MAY read the store, which the run cannot tell, so its rate is
    # withheld in its own words rather than named among what certainly ranked.
    may = (
        "; a live RAG pipeline may read the store too, so the Retrieval-Pivot Rate it "
        "feeds is withheld rather than compared"
        if "rag-pipeline-bleed" in result.embedder_scoped
        and "rag-entity-bleed" not in result.embedder_scoped
        else ""
    )
    return (
        f"[EMBEDDER CHANGED] the {earlier} run's vector store and this one ranked in "
        f"different embedding geometries. The {earlier} run: {before}. This run: {after}. "
        f"Whatever ranked by similarity over the store - {what}, and the "
        "findings appearing or resolving there - was taken with a different instrument, "
        f"so its difference cannot be attributed to a change in isolation{may}; "
        "re-baseline deliberately"
    )


def _lost_verdict(delta: MetricDelta, result: RunDiff) -> str:
    """``_delta_verdict`` for a whole diff: every kind of lost coverage at once."""
    # An embedder swap changes the instrument only for what ranks by similarity in
    # the vector store: those probes, and the vector surface's erasure counts, read
    # "not measured". A by-id fetch (Class 1), or a cache or memory regression in
    # the same run, still reads `[REGRESSED]` rather than hiding behind the banner.
    swapped = result.embedder_changed is not None
    return _delta_verdict(
        delta,
        (*result.coverage_lost, *result.embedder_scoped),
        (*result.boundary_lost, *result.plants_lost),
        result.scope_lost,
        (
            *result.erasure_lost,
            *result.scope_lost,
            *result.side_channel_lost,
            *((Surface.VECTOR_DB.value,) if swapped else ()),
        ),
        scenario_changed=result.scenario_changed,
    )


def _delta_verdict(
    delta: MetricDelta,
    coverage_lost: Sequence[str] = (),
    boundary_lost: Sequence[str] = (),
    scope_lost: Sequence[str] = (),
    # Keyed by SURFACE or by tenant PAIR, not by probe id: `erasure_residue[...]`,
    # `side_channel_effect_sizes[...]`. The probe-id lookup below cannot reach
    # them, so they need their own.
    key_lost: Sequence[str] = (),
    *,
    scenario_changed: bool = False,
) -> str:
    """The status tag for a metric delta line: regression, informational, or ok.

    A metric fed by a probe this run did not exercise reads "not measured", never
    "ok": its drop to zero is missing coverage, not a fixed leak, and `[ok]
    per_probe_findings[rag-poisoning]: 24 -> 0` positively asserts the opposite.
    """
    # Across a RE-SEED nothing is comparable: different tenants, markers and
    # corpus, so a metric's drop is a different measurement, not a smaller one.
    # The gate fired and the banner printed, and every metric line above it still
    # read `[ok] confirmed_findings: 3 -> 0` and `[ok] retrieval_pivot_rate: 0.4
    # -> 0` - the same positive assertion this function exists to refuse, two
    # lines above a banner saying the comparison is not meaningful.
    if scenario_changed:
        return "not measured"
    # Neither side is a measurement, so neither `[ok]` nor `[REGRESSED]` is a
    # statement about the side channel - only about the timer's resolution.
    if delta.bounded:
        return "not measured"
    # A probe that lost its user boundary, or whose backing surface fell back to
    # the fake, did not re-measure what its metric reports either: `[ok] ... 1 -> 0`
    # printed directly above `[BOUNDARY LOST]` asserted a fix the run never checked.
    lost = set(coverage_lost) | set(boundary_lost)
    # PROBE_SURFACES lists ALTERNATIVES (a probe drives the vector store OR an
    # application API) and a run drives exactly one of them, while `scope_lost`
    # names only surfaces the EARLIER run exercised live. So requiring all of a
    # probe's surfaces to be lost could never fire for the six two-surface
    # probes - the ones feeding three of the four headline rates - and a vector
    # store that fell back to the fake still printed `[ok] ... 24 -> 0`.
    gone = set(scope_lost)
    lost |= {
        probe_id
        for probe_id, surfaces in PROBE_SURFACES.items()
        if any(surface.value in gone for surface in surfaces)
    }
    # A metric whose own key the later run does not carry: its `current` is a
    # filled 0.0, not a measurement, and `[ok] ... 2 -> 0` there asserts a fix.
    # `key_lost` is set where the fill happens, so it covers every expanded map -
    # including the next one added, which is how the side-channel map, the erasure
    # surfaces and the embedding-model gradient each had to be noticed in turn.
    if delta.key_lost:
        return "not measured"
    # Neither side has a value, so there is nothing here to call ok: `[ok]
    # extraction_efficiency: 0 -> 0` was an assertion about two runs that both
    # measured nothing. It gates nothing either way - `regressed` is what CI
    # reads - so this is the label telling the truth about its own line.
    if delta.baseline_absent and delta.current_absent:
        return "not measured"
    # And a key that is still present but whose SURFACE lost its live backing.
    if any(f"[{key}]" in delta.name for key in key_lost):
        return "not measured"
    fed_by = _HEADLINE_METRIC_PROBES.get(delta.name, frozenset()) | _MAP_METRIC_PROBES.get(
        delta.name.split("[", 1)[0], frozenset()
    )
    # ANY feeding probe lost: losing one of the two bleed probes changes the
    # Retrieval-Pivot Rate's denominator, and the line read "[ok]", an improvement.
    if any(f"[{probe_id}]" in delta.name for probe_id in lost) or (fed_by & lost):
        return "not measured"
    # The pooled counts span every probe, so ANY loss makes them incomparable -
    # including the two keyed by surface or pair, which the probe-id set above
    # does not carry.
    if (lost or key_lost) and delta.name in ("confirmed_findings",) and not delta.regressed:
        return "not measured"
    if delta.informational:
        return "info"
    return "REGRESSED" if delta.regressed else "ok"


@app.command()
@_handle_typed_errors
def baseline(
    workdir: Annotated[
        Path | None, typer.Option(help="Directory holding the recorded run.")
    ] = None,
    save: Annotated[
        bool, typer.Option("--save", help="Save the current run as the baseline.")
    ] = False,
    compare: Annotated[
        bool,
        typer.Option("--compare", help="Compare the current run against the saved baseline."),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
) -> None:
    """Save a regression baseline from the current run, or compare against it."""
    loaded = load_config(config) if config is not None else SectumConfig()
    if workdir is None:
        workdir = loaded.workdir
    run = _load_run(workdir)
    baseline_path = workdir / "baseline.json"
    if save and compare:
        # `--save` returned before `--compare` was ever read, so the flag was
        # silently ignored - and the run it silently ignored was the REGRESSING
        # one, which then overwrote the baseline at exit 0. The regression was
        # neither reported nor recoverable: the reference it would have failed
        # against is gone. Elsewhere an ignored flag earns a warning
        # (`--soft-delete` with `--config`, `--scope` with `--subject`); those are
        # harmless, and this one destroys the evidence a gate exists to produce,
        # so it fails closed instead.
        raise ConfigError(
            "pass --save or --compare, not both: --save overwrites the baseline with "
            "this run, and --compare gates on it. Together the gate never ran and the "
            "run it would have judged became the new reference. To do both, compare "
            "first and save only if it passes: "
            "`sectum-ai baseline --compare && sectum-ai baseline --save`"
        )
    if save:
        baseline_path.write_text(run.model_dump_json(indent=2))
        # `--compare` discloses a synthetic run; `--save` returned before the call
        # that does it. An all-fake run enshrined as the reference every future
        # comparison measures against is the one place it matters most.
        _warn_on_synthetic_surfaces(run.surface_provenance)
        typer.echo(f"baseline saved -> {baseline_path}")
        return
    if not compare:
        typer.echo("pass --save to record a baseline or --compare to check against it", err=True)
        raise typer.Exit(code=3)
    if not baseline_path.exists():
        typer.echo(
            f"no baseline at {baseline_path}; run 'sectum-ai baseline --save' first", err=True
        )
        raise typer.Exit(code=3)
    try:
        saved = _load_run_artifact(baseline_path)
    except ConfigError as error:
        typer.echo(
            f"the baseline at {baseline_path} is malformed "
            f"(re-run 'sectum-ai baseline --save' to refresh it): {error}",
            err=True,
        )
        raise typer.Exit(code=3) from error
    # Use the full run diff (the same logic as `sectum-ai diff`), not a metric-only
    # comparison: a leak that newly confirmed or escalated in severity is a
    # regression the headline counts can miss.
    _refuse_self_contradicting_record(saved, str(baseline_path))
    _refuse_self_contradicting_record(run, str(workdir / "run.json"))
    result = diff_runs(saved, run)
    for delta in result.metrics.deltas:
        typer.echo(
            f"[{_lost_verdict(delta, result)}] {untrusted(delta.name)}: {_delta_range(delta)}"
        )
    for change in result.findings.severity_escalations:
        typer.echo(
            f"[REGRESSED] severity escalated: {untrusted(change.previous.finding_id)} "
            f"{change.previous.severity.value} -> {change.current.severity.value}"
        )
    for finding in result.findings.newly_confirmed:
        typer.echo(f"[REGRESSED] newly confirmed leak: {untrusted(finding.finding_id)}")
    for probe_id in result.coverage_lost:
        typer.echo(
            f"[COVERAGE LOST] {untrusted(probe_id)}: the baseline exercised this probe "
            "and this run did not; its metrics read as 0, not as improved"
        )
    for surface in result.scope_lost:
        typer.echo(
            f"[SCOPE LOST] {untrusted(surface)}: live in the baseline, the built-in fake "
            "(or absent) in this run; its verdicts describe the fake, not your stack"
        )
    for probe_id in result.boundary_lost:
        typer.echo(
            f"[BOUNDARY LOST] {untrusted(probe_id)}: its user-level steps were not run in "
            "this run (the adapter cannot carry the user); any resolved cross-user "
            "finding was not re-tested"
        )
    for probe_id in result.plants_lost:
        typer.echo(
            f"[PLANTS LOST] {untrusted(probe_id)}: the backend acknowledged this probe's "
            "planted data and did not serve it back in this run (a zero TTL, a read-only "
            "replica, a quota); it graded on less setup than it planned"
        )
    for surface in result.erasure_lost:
        typer.echo(
            f"[ERASURE NOT RESCANNED] {untrusted(surface)}: the baseline scanned it to a "
            "residue count and this run did not (out of scope, or its absence could not be "
            "established); any resolved residual finding there was not re-tested"
        )
    for pair in result.side_channel_lost:
        typer.echo(
            f"[SIDE CHANNEL NOT REMEASURED] {untrusted(pair)}: the baseline measured a "
            "timing effect size for this tenant pair and this run did not (the latency "
            "metric had no resolution, or the probe did not run); its drop to zero is a "
            "missing measurement, not a closed channel"
        )
    for name in result.metrics.headline_unmeasured:
        typer.echo(
            f"[RATE NOT REMEASURED] {untrusted(name)}: the baseline run measured this "
            "headline rate and this one did not, so there is nothing to compare it "
            "against; its drop to zero is a missing measurement, not a closed leak"
        )
    if result.scenario_changed:
        typer.echo(
            "[SCENARIO CHANGED] the two runs used different scenarios (a re-seed, other "
            "tenants or users): finding-level comparison is not meaningful, and a leak the "
            "baseline found may simply have nowhere to appear; re-baseline deliberately"
        )
    if result.embedder_changed is not None:
        typer.echo(_embedder_changed_banner(result.embedder_changed, result, "baseline"))
    # The other CI-facing command. Both were silent about a run describing the
    # built-in fakes, where every other command discloses it.
    _warn_on_synthetic_surfaces(run.surface_provenance)
    if result.regressed:
        # NOT an enumeration of the gate's disjuncts. It was one, and it went
        # stale three times over: an unrescanned erasure surface, an unremeasured
        # side channel and an unremeasured headline rate all gated at exit 2 with
        # no matching reason in the sentence, so a reader hunting the cause found
        # a closed list that did not contain it. The bracketed lines above are
        # printed from the same result and cannot drift from it.
        typer.echo(
            "BASELINE REGRESSION: the bracketed lines above name which comparison "
            "regressed or could not be made.",
            err=True,
        )
        raise typer.Exit(code=2)
    typer.echo("no regression against the baseline")


def _load_run_artifact(path: Path) -> RunResult:
    """Load a :class:`RunResult` from a ``run.json`` or an evidence pack of one.

    Accepts either the run record written by ``sectum-ai probe`` or an
    ``evidence.json`` pack (whose ``run_result`` is unwrapped), so two signed
    packs compare directly. Raises :class:`ConfigError` for a missing file,
    malformed JSON, or a payload that is neither shape.
    """
    if not path.exists():
        raise ConfigError(f"no such run file: {path}")
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}") from error
    inner = data.get("run_result") if isinstance(data, dict) else None
    # Both stamps: a pack stamped 0.7.0 can wrap a 0.6.x run record.
    stamp = data.get("schema_version") if isinstance(data, dict) else None
    _refuse_other_schema_line(stamp, str(path))
    if isinstance(inner, dict):
        _refuse_other_schema_line(inner.get("schema_version"), f"the run inside {path}")
    try:
        if isinstance(data, dict) and "run_result" in data:
            return EvidencePack.model_validate(data).run_result
        return RunResult.model_validate(data)
    except ValidationError as error:
        raise ConfigError(f"{path} is not a sectum run or evidence pack: {error}") from error


def _finding_row(finding: Finding) -> dict[str, str | None]:
    """A JSON-safe, comparison-relevant subset of a finding for diff output.

    The user dimension (ADR-0006) is included when set, so two distinct
    cross-user leaks within one tenant do not collapse to the same row; both
    user fields are ``null`` for a tenant-level finding.
    """
    return {
        "finding_id": finding.finding_id,
        "probe_id": finding.probe_id,
        "severity": finding.severity.value,
        "status": finding.status.value,
        "surface": finding.surface.value,
        "owner_tenant_id": str(finding.owner_tenant_id),
        "observed_in_tenant_id": str(finding.observed_in_tenant_id),
        "owner_user_id": str(finding.owner_user_id) if finding.owner_user_id else None,
        "observed_in_user_id": (
            str(finding.observed_in_user_id) if finding.observed_in_user_id else None
        ),
    }


def _change_row(change: FindingChange) -> dict[str, str | None]:
    """A finding row for an in-place change, carrying its previous status/severity."""
    row = _finding_row(change.current)
    row["previous_status"] = change.previous.status.value
    row["previous_severity"] = change.previous.severity.value
    return row


def _render_diff_text(earlier: Path, later: Path, result: RunDiff) -> None:
    """Print the human-readable diff: finding changes, metric deltas, verdict."""
    findings = result.findings
    typer.echo(f"sectum-ai diff: {earlier} -> {later}")
    typer.echo("")
    typer.echo("Findings:")
    typer.echo(
        f"  + {len(findings.appeared)} appeared, "
        f"- {len(findings.resolved)} resolved, "
        f"= {len(findings.persisting)} persisting, "
        f"! {len(findings.newly_confirmed)} newly confirmed, "
        f"~ {len(findings.changed)} changed"
    )

    def _line(sign: str, finding: Finding) -> str:
        owner = str(finding.owner_tenant_id)[:8]
        observed = str(finding.observed_in_tenant_id)[:8]
        return (
            f"    {sign} [{finding.status.value}/{finding.severity.value}] "
            f"{untrusted(finding.probe_id)}  {owner} -> {observed}  "
            f"({finding.surface.value})  {untrusted(finding.finding_id[:12])}"
        )

    escalation_ids = {change.current.finding_id for change in findings.severity_escalations}

    def _change_line(change: FindingChange) -> str:
        finding = change.current
        owner = str(finding.owner_tenant_id)[:8]
        observed = str(finding.observed_in_tenant_id)[:8]
        sign = "!" if finding.finding_id in escalation_ids else "~"
        transition = (
            f"{change.previous.status.value}/{change.previous.severity.value}"
            f" -> {finding.status.value}/{finding.severity.value}"
        )
        return (
            f"    {sign} [{transition}] {untrusted(finding.probe_id)}  "
            f"{owner} -> {observed}  ({finding.surface.value})  "
            f"{untrusted(finding.finding_id[:12])}"
        )

    if findings.appeared:
        typer.echo("  appeared:")
        for finding in findings.appeared:
            typer.echo(_line("+", finding))
    if findings.resolved:
        typer.echo("  resolved:")
        for finding in findings.resolved:
            typer.echo(_line("-", finding))
    if findings.changed:
        typer.echo("  changed:")
        for change in findings.changed:
            typer.echo(_change_line(change))

    typer.echo("")
    typer.echo("Metrics:")
    for delta in result.metrics.deltas:
        typer.echo(
            f"  [{_lost_verdict(delta, result)}] {untrusted(delta.name)}: {_delta_range(delta)}"
        )

    typer.echo("")
    for probe_id in result.coverage_lost:
        typer.echo(
            f"[COVERAGE LOST] {untrusted(probe_id)}: exercised by the earlier run, "
            "not by this one; its metrics read as 0, not as improved"
        )
    for surface in result.scope_lost:
        typer.echo(
            f"[SCOPE LOST] {untrusted(surface)}: live in the earlier run, the built-in "
            "fake (or absent) in this one; its verdicts describe the fake, not your stack"
        )
    for probe_id in result.boundary_lost:
        typer.echo(
            f"[BOUNDARY LOST] {untrusted(probe_id)}: its user-level steps were not run in "
            "the later run (the adapter cannot carry the user); any resolved cross-user "
            "finding was not re-tested"
        )
    for probe_id in result.plants_lost:
        typer.echo(
            f"[PLANTS LOST] {untrusted(probe_id)}: the backend acknowledged this probe's "
            "planted data and did not serve it back in the later run (a zero TTL, a "
            "read-only replica, a quota); it graded on less setup than it planned"
        )
    for surface in result.erasure_lost:
        typer.echo(
            f"[ERASURE NOT RESCANNED] {untrusted(surface)}: the earlier run scanned it to a "
            "residue count and this one did not (out of scope, or its absence could not be "
            "established); any resolved residual finding there was not re-tested"
        )
    for pair in result.side_channel_lost:
        typer.echo(
            f"[SIDE CHANNEL NOT REMEASURED] {untrusted(pair)}: the earlier run measured a "
            "timing effect size for this tenant pair and this one did not (the latency "
            "metric had no resolution, or the probe did not run); its drop to zero is a "
            "missing measurement, not a closed channel"
        )
    for name in result.metrics.headline_unmeasured:
        typer.echo(
            f"[RATE NOT REMEASURED] {untrusted(name)}: the earlier run measured this "
            "headline rate and this one did not, so there is nothing to compare it "
            "against; its drop to zero is a missing measurement, not a closed leak"
        )
    if result.scenario_changed:
        typer.echo(
            "[SCENARIO CHANGED] the two runs used different scenarios (a re-seed, other "
            "tenants or users): finding-level comparison is not meaningful, and a leak the "
            "earlier run found may simply have nowhere to appear"
        )
    if result.embedder_changed is not None:
        typer.echo(_embedder_changed_banner(result.embedder_changed, result, "earlier"))
    typer.echo("RESULT: REGRESSION" if result.regressed else "RESULT: no regression")


def _render_diff_json(earlier: Path, later: Path, result: RunDiff) -> None:
    """Print the diff as one machine-parseable JSON object on stdout."""
    payload = {
        "earlier": str(earlier),
        "later": str(later),
        "findings": {
            "appeared": [_finding_row(f) for f in result.findings.appeared],
            "resolved": [_finding_row(f) for f in result.findings.resolved],
            "newly_confirmed": [_finding_row(f) for f in result.findings.newly_confirmed],
            "changed": [_change_row(c) for c in result.findings.changed],
            "severity_escalation_count": len(result.findings.severity_escalations),
            "persisting_count": len(result.findings.persisting),
        },
        "metrics": [
            {
                "name": delta.name,
                "baseline": delta.baseline,
                "current": delta.current,
                # Which side of the pair is a fill rather than a measurement. The
                # text renderer prints "(not measured)" for these; the JSON stated
                # a bare 0 and a consumer read it as a clean earlier run.
                "baseline_measured": not delta.baseline_absent,
                "current_measured": not delta.current_absent,
                # A Class 5 pair whose arm had less spread than the timer resolves:
                # d, t and p are bounds. The text renderer says so on the line; the
                # JSON stated the number bare and a dashboard read it as measured.
                "bounded": delta.bounded,
                "regressed": delta.regressed,
                "informational": delta.informational,
                # The load-bearing qualifier: the text renderer refuses to print
                # `[ok]` for these, and the JSON stated the same delta as fact.
                "verdict": _lost_verdict(delta, result),
            }
            for delta in result.metrics.deltas
        ],
        "coverage_lost": list(result.coverage_lost),
        "scope_lost": list(result.scope_lost),
        "boundary_lost": list(result.boundary_lost),
        "plants_lost": list(result.plants_lost),
        "erasure_lost": list(result.erasure_lost),
        "side_channel_lost": list(result.side_channel_lost),
        # The seventh gate reason. It reached both TEXT renderers and not this
        # one, so a consumer recomputing the verdict from these arrays read six
        # empty lists over a run that exits 2 - a clean run, in JSON.
        "headline_unmeasured": list(result.metrics.headline_unmeasured),
        "scenario_changed": result.scenario_changed,
        "embedder_changed": (
            list(result.embedder_changed) if result.embedder_changed is not None else None
        ),
        "embedder_scoped": list(result.embedder_scoped),
        # As `probe --output json` carries `vector_embedder_note`: a hashing
        # geometry's name alone reads as an embedding model.
        "embedder_changed_note": (
            [vector_embedder_note(name) for name in result.embedder_changed]
            if result.embedder_changed is not None
            else None
        ),
        "regressed": result.regressed,
    }
    typer.echo(json.dumps(payload, indent=2))


def _render_scorecard(card: IsolationScore, run: RunResult, source: Path) -> None:
    """Render the scorecard: the letter, its confidence, and every class - covered or not."""
    # The confidence is derived from WEIGHTED coverage (`_confidence_for`), not
    # from the class count - so offering the count as its basis stated a
    # denominator that is not the one used: "high - 10/11 classes covered" (0.909)
    # where the figure behind the word was 0.878. They rarely disagree across a
    # threshold, which is what kept it unnoticed; the count still belongs on the
    # line, as what it is.
    typer.echo(
        f"Multi-tenant isolation: GRADE {card.grade.value}"
        f"   (confidence: {card.confidence.value} - weighted coverage "
        f"{card.coverage:.2f} over {card.classes_covered}/{card.classes_total} classes)"
    )
    # Name the graded record: a letter with no provenance invites grading the wrong run.
    # run_id is the record's own claim about itself, so it is escaped, not trusted - and
    # it repeats across every run of a scenario, so the digest (computed from the content
    # actually graded) is what identifies WHICH record earned this letter.
    typer.echo(f"  run {untrusted(card.run_id)} ({source})")
    typer.echo(f"  record {card.run_digest[:16]} (sha256, the run identifier)")
    for line in _scope_lines(card, run):
        typer.echo(line)
    if card.capped_by is not None:
        # Two causes floor the letter now, and naming the wrong one sends the
        # reader to the wrong line of the table below.
        failing = {c.severity for c in card.classes if c.verdict is ClassVerdict.FAIL}
        typer.echo(
            f"  capped by a failing {card.capped_by.value}-band class"
            if card.capped_by in failing
            else f"  capped by confirmed findings in a {card.capped_by.value}-band class that "
            "rest on a surface this run's provenance does not record"
        )
    typer.echo("")
    for entry in card.classes:
        # Both, not either: the "N findings withheld" note is set only on a
        # PASS/FAIL class, which the old NOT_COVERED condition excluded outright,
        # and a class with a headline rate swallowed its note as well. The
        # scorecard page promises the note says how many were withheld; it said so
        # only in `--output json`, while the text an auditor reads showed `PASS`
        # under a scope block implying that class was unaffected.
        detail = " ".join(part for part in (entry.headline, entry.note) if part)
        typer.echo(
            f"  Class {entry.class_id:>2}  {entry.name:<32}"
            f"{entry.verdict.value:<12}{entry.severity.value:<9}{detail}"
        )
    typer.echo("")
    typer.echo(
        f"  Methodology: docs/scorecard.md (v{card.methodology_version}) - "
        f"weighted {card.weighted_score:.2f} over the covered classes; "
        f"coverage {card.coverage:.2f}."
    )
    typer.echo("  Untested classes lower confidence, never the grade.")


@app.command()
@_handle_typed_errors
def score(
    workdir: Annotated[
        Path | None, typer.Option(help="Directory holding the recorded run.")
    ] = None,
    output: Annotated[
        OutputFormat,
        typer.Option(
            "--output",
            help="`text` is the human-readable scorecard; `json` emits the IsolationScore.",
            case_sensitive=False,
        ),
    ] = OutputFormat.TEXT,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read defaults from this sectum-ai.yaml file."),
    ] = None,
) -> None:
    """Grade the recorded run's multi-tenant isolation posture (`docs/scorecard.md`).

    Renders one letter (A-F) plus a per-class breakdown, derived entirely from the
    signed run - so a third party recomputes the grade from the evidence rather than
    trusting it. Every catalog class appears, including the untested ones: those carry
    `NOT_COVERED` and lower the scorecard's *confidence*, never its grade, because a
    grade must never imply the stack passed a check it was never asked to perform. The
    worst failing class's weight band caps the letter (the band of the class, not the
    severity of any one finding), so a critical cross-tenant leak cannot be averaged away.

    Grades `run.json`, falling back to an `evidence.json` pack when only the pack is
    present. Exits 3 when there is no run to grade; when the run exercised no catalog
    class at all (grading nothing would emit a letter that means nothing); when the run
    carries a confirmed finding the catalog cannot attribute (a stale catalog); or for
    `--output sarif/oscal`, which project findings and cannot render a graded posture.
    """
    if output in (OutputFormat.SARIF, OutputFormat.OSCAL):
        # SARIF and OSCAL project findings; a graded posture has no rendering in
        # either, so reject rather than silently falling through to text (the guard
        # the diff and calibrate commands use).
        typer.echo(
            "--output sarif/oscal project findings; the scorecard renders text or json",
            err=True,
        )
        raise typer.Exit(code=3)
    loaded = load_config(config) if config is not None else SectumConfig()
    if workdir is None:
        workdir = loaded.workdir
    # Grade the run record, falling back to the evidence pack of one (the pack is the
    # artifact an auditor actually holds, so it must be re-gradable - the same unwrap
    # `diff` uses). run.json wins when both exist: `probe` rewrites it unconditionally
    # while `evidence.json` is only as fresh as the last `report`, so preferring the pack
    # would silently grade a stale record - after `probe`/`report`/`probe`, an A from the
    # last good release could hide today's regressed F.
    run_path = workdir / "run.json"
    pack_path = workdir / "evidence.json"
    if run_path.exists():
        source, run = run_path, _load_run(workdir)
    elif pack_path.exists():
        source, run = pack_path, _load_run_artifact(pack_path)
    else:
        run = _load_run(workdir)  # raises the canonical "no run at ..." exit-3
        source = run_path
    card = score_run(run)
    if output is OutputFormat.JSON:
        typer.echo(card.model_dump_json(indent=2))
        return
    _render_scorecard(card, run, source)


@app.command()
@_handle_typed_errors
def diff(
    earlier: Annotated[
        Path,
        typer.Argument(help="The earlier/reference run.json or evidence.json."),
    ],
    later: Annotated[
        Path,
        typer.Argument(help="The later run.json or evidence.json under scrutiny."),
    ],
    output: Annotated[
        OutputFormat,
        typer.Option(
            "--output",
            help=(
                "Render the diff on stdout. `text` is human-readable (default); "
                "`json` emits a single machine-parseable object for CI pipelines. "
                "`sarif` and `oscal` are refused (exit 3): a diff projects no findings."
            ),
            case_sensitive=False,
        ),
    ] = OutputFormat.TEXT,
) -> None:
    """Diff two runs (or evidence packs): new, resolved, changed, persisting findings.

    Compares metric deltas (as ``baseline --compare`` does) and, in addition, the
    findings themselves keyed by id - including in-place changes (status or
    severity). Exits with code 2 when the later run regressed - a metric worsened,
    a leak was newly confirmed or escalated in severity, this run measured less
    than the earlier one, or the scenario or the vector store's embedding geometry
    changed; the bracketed lines name which
    - else 0, so the command can gate a CI pipeline (the engineering spec,
    section 10).

    Deliberately NOT an enumeration of the gate's disjuncts, for the reason the
    `baseline --compare` banner records: an enumeration went stale three times
    over. This one still listed six of ten, so an unrescanned erasure surface, an
    unremeasured side channel, an unremeasured headline rate and a changed
    scenario each gated at exit 2 with no matching cause in the only prose the
    `diff` path shows.
    """
    if output in (OutputFormat.SARIF, OutputFormat.OSCAL):
        # SARIF and OSCAL project a single run's findings; a two-run delta has no
        # meaningful rendering in either, so reject them rather than silently
        # falling through to text (the guard symmetry the calibrate command uses).
        raise ConfigError(f"diff supports --output text or json, not {output.value}")
    earlier_run = _load_run_artifact(earlier)
    later_run = _load_run_artifact(later)
    _refuse_self_contradicting_record(earlier_run, str(earlier))
    _refuse_self_contradicting_record(later_run, str(later))
    result = diff_runs(earlier_run, later_run)
    if output is OutputFormat.JSON:
        _render_diff_json(earlier, later, result)
    else:
        _render_diff_text(earlier, later, result)
    # `diff` and `baseline --compare` are the two CI-facing commands, and were the
    # only ones that said nothing about a run describing the built-in fakes -
    # `probe`, `report`, `pack`, `score` and `verify` all disclose it.
    _warn_on_synthetic_surfaces(later_run.surface_provenance)
    if result.regressed:
        raise typer.Exit(code=2)


if __name__ == "__main__":  # pragma: no cover
    app()
