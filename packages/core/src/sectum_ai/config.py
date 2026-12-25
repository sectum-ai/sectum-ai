"""Read and validate ``sectum-ai.yaml`` and resolve its adapter blocks.

The CLI flag ``--config sectum-ai.yaml`` loads a ``SectumConfig``: a typed view
of the configuration that ``sectum-ai init`` scaffolds. Explicit CLI flags
override the values the config supplies, and the config supplies values the
built-in defaults would otherwise use (the engineering spec, section 10).

``build_adapters`` turns the config's ``adapters`` block into concrete
adapter instances the CLI's probe suite can drive. Each family resolves
``kind: fake`` to its in-memory fake and dispatches the live kinds to their
adapters (for example
``pgvector``/``chroma``/``weaviate``/``pinecone``/``qdrant``/``milvus``/
``opensearch``/``azure-search`` for the vector store, ``redis`` for the cache,
``phoenix``/``langfuse``/``langsmith``/``otel``/``helicone``/``datadog``
for observability, ``http``/``langchain`` for RAG,
``http``/``langgraph``/``autogen``/``crewai``/``openai-assistants``/
``anthropic-tooluse`` for agents, ``stdio``/``http`` for MCP); an unsupported
kind raises ``ConfigError`` with a clear message.

Credentials never appear inline in the file. Adapter blocks will reference
environment variables (for example ``dsn_env: SECTUM_PGVECTOR_DSN``) so the
adapter resolver can look them up at run time without storing secrets.
"""

import hashlib
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from sectum_ai.adapters import (
    Adapter,
    AgentAdapter,
    BackupAdapter,
    CacheAdapter,
    Capability,
    EvalSetAdapter,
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
    MCPAdapter,
    MemoryAdapter,
    ModelAdapter,
    ObservabilityAdapter,
    RAGPipelineAdapter,
    SearchIndexAdapter,
    VectorStoreAdapter,
)
from sectum_ai.embeddings import (
    EmbedderBridge,
    canonical_embedding_spec,
    is_hosted_embedding_spec,
    resolve_embedding_model,
    validate_embedding_spec,
    validate_model_spec,
)
from sectum_ai.probes import (
    AnthropicJudge,
    DetectionProviders,
    EmbeddingProvider,
    Judge,
    OpenAIEmbeddingProvider,
    OpenAIJudge,
    resolve_semantic_threshold,
)
from sectum_ai.spec import (
    HASHING_EMBEDDER_NAME,
    AdapterError,
    ConfigError,
    DetectionProvenance,
    SurfaceProvenance,
)


class ScenarioConfig(BaseModel):
    """Scenario settings driving substrate generation."""

    model_config = ConfigDict(extra="forbid")

    seed: int = 2026
    corpus_profile: str = "demo"
    # ~500 documents per tenant is the demo default (the engineering spec, section
    # 6.2); lower it in a config for a faster run. Tests build small corpora by
    # passing ``corpus_size`` to ``default_scenario`` directly.
    corpus_size: int = 500
    embedding_models: tuple[str, ...] = ("fake-deterministic",)

    @field_validator("embedding_models")
    @classmethod
    def _check_embedding_models(cls, models: tuple[str, ...]) -> tuple[str, ...]:
        """Reject an unknown embedding-model name at config-load time (not silently)."""
        for spec in models:
            try:
                validate_embedding_spec(spec)
            except ConfigError as error:
                raise ValueError(str(error)) from error
        return models


class AdapterConfig(BaseModel):
    """One adapter's configuration: a kind plus any backend-specific fields.

    The resolver dispatches on ``kind`` (for example ``fake``, ``pgvector``,
    ``chroma``, ``redis``) and reads backend-specific fields from the extra
    keys (for example ``host``, ``port``, ``dsn_env``, ``shared_index``).
    """

    model_config = ConfigDict(extra="allow")

    kind: str


class EvidenceConfig(BaseModel):
    """Evidence-chain anchoring settings."""

    model_config = ConfigDict(extra="forbid")

    timestamper: Literal["local", "rfc3161"] = "local"
    tsa_url: str | None = None
    rekor: bool = False
    rekor_url: str | None = None


class SecurityConfig(BaseModel):
    """At-rest protection settings for the seeded substrate."""

    model_config = ConfigDict(extra="forbid")

    # Name of the env var holding a base64-encoded 32-byte AES-256 key. When set,
    # `sectum-ai seed` seals the substrate (and its ground-truth manifest) at rest.
    manifest_key_env: str | None = None


class EmbedderConfig(BaseModel):
    """The embedding provider for the detection pipeline's semantic step."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["fake", "openai"] = "fake"
    model: str | None = None
    api_key_env: str | None = None
    # An OpenAI-compatible base URL. Point it at a local server that speaks the
    # OpenAI embeddings API - e.g. Ollama at "http://localhost:11434/v1"
    # (model: "nomic-embed-text"), vLLM, or LM Studio - to run the semantic step
    # with no OpenAI account. When set, the API key is optional (these endpoints
    # ignore the Authorization header); leave it unset for the real OpenAI API.
    base_url: str | None = None


class JudgeConfig(BaseModel):
    """The judge provider that adjudicates semantic leak candidates."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["fake", "openai", "anthropic"] = "fake"
    model: str | None = None
    api_key_env: str | None = None
    # An OpenAI-/Anthropic-compatible base URL (see EmbedderConfig.base_url): point
    # `kind: openai` at a local Ollama ("http://localhost:11434/v1",
    # model: "qwen2.5") to adjudicate candidates with no OpenAI account.
    base_url: str | None = None


class DetectionConfig(BaseModel):
    """Detection-pipeline providers and calibration."""

    model_config = ConfigDict(extra="forbid")

    embedder: EmbedderConfig = Field(default_factory=EmbedderConfig)
    judge: JudgeConfig = Field(default_factory=JudgeConfig)
    # The semantic-similarity gate. A number is used verbatim (back-compat). The
    # literal "auto" resolves to the calibrated per-model preset for the configured
    # embedder (`sectum-ai calibrate` recommends these), falling back to the
    # conservative 0.62 default with a logged warning for an unknown model. The
    # default suits the fake embedder; raise it (or set "auto") once a real
    # embedding model is configured - a stronger model surfaces more (the spec §7).
    #
    # Bounded to the range a cosine similarity can actually occupy. Unbounded, a
    # threshold above 1.0 was accepted and silently switched the semantic detector
    # OFF: no similarity can clear it, so every candidate was skipped before the
    # judge, a paraphrased cross-tenant leak was not recorded even as an unverified
    # candidate, and the run still signed a pack asserting isolation. NaN was worse
    # than unsatisfiable - it inverted the gate, since every `<` against NaN is
    # False - and inf/-inf were accepted too. A gate the operator can disable by
    # typo, with no trace in the evidence, is the anti-over-claim guarantee's
    # blind spot. 0.0 stays legal: it admits every candidate to the judge, which
    # errs toward surfacing rather than away from it.
    semantic_threshold: Annotated[float, Field(ge=0.0, le=1.0)] | Literal["auto"] = 0.62
    # Detection deployment mode. "hosted" (default) permits hosted embedder/judge providers (the
    # real OpenAI/Anthropic APIs). "local" is the BYOC guarantee that Sectum's own stages send
    # no tenant content to a third-party AI service: it fails fast if any configured embedder or
    # judge would call a default third-party AI API. Only the offline `fake` providers, and
    # providers explicitly pointed at an operator-controlled `base_url` (a local or in-VPC
    # endpoint), are allowed - so Sectum itself makes no call to a hosted AI API. The `base_url`
    # target is the operator's trust boundary, not Sectum's; the threat model documents this.
    # Detection is NOT the only stage that embeds tenant content: the vector store's `embedder`,
    # the Class 2 sweep and a mem0 memory adapter are gated by
    # `SectumConfig._enforce_local_mode_stages`; specs from a CLI override or a seeded substrate
    # are gated where used, by `refuse_hosted_embeddings`. The no-tenant-content claim rests on
    # all three - a new command that embeds specs from a flag or a substrate must call the last.
    mode: Literal["hosted", "local"] = "hosted"

    @model_validator(mode="after")
    def _enforce_local_mode(self) -> "DetectionConfig":
        """In ``local`` mode, reject any provider that would egress to a hosted AI API.

        A ``fake`` provider is offline; an ``openai``/``anthropic`` provider calls
        its vendor API unless ``base_url`` points it at an operator-controlled local
        or in-VPC endpoint. So ``local`` mode requires every non-``fake`` embedder
        and judge to set ``base_url`` — otherwise the detector would leave the box,
        breaking the zero-egress guarantee. Raises ``ValueError`` (surfaced as a
        ``ConfigError`` by :func:`load_config`) naming each offending provider.
        """
        if self.mode != "local":
            return self
        offenders: list[str] = []
        if self.embedder.kind != "fake" and self.embedder.base_url is None:
            offenders.append(f"embedder (kind={self.embedder.kind!r})")
        if self.judge.kind != "fake" and self.judge.base_url is None:
            offenders.append(f"judge (kind={self.judge.kind!r})")
        if offenders:
            joined = ", ".join(offenders)
            raise ValueError(
                f"detection.mode 'local' forbids hosted providers, but {joined} "
                "would call a hosted AI API. Use kind 'fake', or set base_url to a "
                "local/in-VPC endpoint (e.g. http://localhost:11434/v1)."
            )
        return self


ADAPTER_FAMILIES: frozenset[str] = frozenset(
    {
        "vector_store",
        "app",
        "cache",
        "model",
        "mcp",
        "memory",
        "rag",
        "observability",
        "agent",
        "search_index",
        "eval_set",
        "backup",
    }
)
"""Every adapter family a config may name, i.e. every key the resolvers read.

``tests/unit/test_adapter_key_validation.py`` pins this against the ``adapters.get``
call sites, so a family added to a resolver but not here cannot silently become
un-configurable.
"""


class SectumConfig(BaseModel):
    """The parsed ``sectum-ai.yaml`` configuration."""

    model_config = ConfigDict(extra="forbid")

    scenario: ScenarioConfig = Field(default_factory=ScenarioConfig)
    workdir: Path = Path(".sectum-ai")
    adapters: dict[str, AdapterConfig] = Field(default_factory=dict)
    evidence: EvidenceConfig = Field(default_factory=EvidenceConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    detection: DetectionConfig = Field(default_factory=DetectionConfig)

    @field_validator("adapters")
    @classmethod
    def _check_adapter_families(
        cls, adapters: dict[str, AdapterConfig]
    ) -> dict[str, AdapterConfig]:
        """Reject an adapter family this build cannot resolve, rather than ignoring it.

        Every resolver reads its family with ``config.adapters.get(name, fake)``, so
        an unrecognised key was simply never looked up: the family fell back to the
        built-in in-memory fake and the run proceeded as if configured. ``vector:``
        instead of ``vector_store:`` is the whole failure - one character short of
        a real backend, and the operator who wrote it believed they had probed
        production. Nothing about the result said otherwise until the run's surface
        provenance made it visible after the fact.

        A misspelled key is never intentional, so the honest moment to say so is
        config load, before anything is seeded or probed.
        """
        unknown = sorted(set(adapters) - ADAPTER_FAMILIES)
        if not unknown:
            return adapters
        details = []
        for key in unknown:
            near = get_close_matches(key, ADAPTER_FAMILIES, n=1, cutoff=0.6)
            details.append(f"{key!r}" + (f" (did you mean {near[0]!r}?)" if near else ""))
        raise ValueError(
            f"unknown adapter {'families' if len(unknown) > 1 else 'family'}: "
            f"{', '.join(details)}. Valid families are: "
            f"{', '.join(sorted(ADAPTER_FAMILIES))}. An unrecognised key is never "
            "read, so the family would silently fall back to the built-in synthetic "
            "adapter and the run would describe nothing real"
        )

    @model_validator(mode="before")
    @classmethod
    def _drop_null_sections(cls, data: Any) -> Any:
        """Treat a section commented down to ``key: null`` as absent (use its default).

        A ``sectum-ai.yaml`` that comments out a whole section's body - e.g. a
        ``security:`` header whose only remaining line is ``# manifest_key_env:`` -
        parses that section to ``None``. A non-optional section field would then
        reject ``None``; dropping such keys lets the field's default apply, which
        matches the obvious intent and keeps a ``sectum-ai init`` template loadable.
        """
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data

    @model_validator(mode="after")
    def _validate_vector_embedder(self) -> "SectumConfig":
        """Refuse an unknown ``vector_store.embedder`` spec at load, in every mode.

        `scenario.embedding_models` is checked at load by its field validator; this
        is its sibling, so a typo surfaces before `seed` rather than at `probe`, and
        the egress gate below never has to classify a spec nobody could resolve.
        """
        store = self.adapters.get("vector_store")
        extras = (store.model_extra or {}) if store else {}
        # Present but blank (`embedder:` with no value) is refused, not read as
        # absent: the run would fall back to the hashing default with no error.
        if "embedder" in extras:
            try:
                _check_vector_embedder(extras["embedder"])
            except ConfigError as error:
                raise ValueError(str(error)) from error
        return self

    @model_validator(mode="after")
    def _enforce_local_mode_stages(self) -> "SectumConfig":
        """In ``detection.mode: local``, refuse a stage sending tenant content to a hosted AI API.

        ``DetectionConfig._enforce_local_mode`` gates the detection embedder and
        judge, and the guarantee used to rest on it alone, on the premise that
        detection is the only stage that embeds or judges tenant content. That
        premise was false. ``scenario.embedding_models``
        embeds the corpus for the Class 2 sweep and was never gated, so ``mode: local``
        failed OPEN silently; and the vector slot's ``embedder`` embeds the corpus a
        run loads. A validator on
        ``DetectionConfig`` cannot see either, so the guarantee lives here, where all
        three are visible. ``st:`` and ``hash-`` run on the box and stay allowed.

        A ``mem0`` memory adapter brings its own embedder, which mem0 defaults to
        OpenAI: ``memory: {kind: mem0}`` alone sends every memory write there (see
        :func:`_hosted_mem0_providers` for its LLM and vector-store rules too), and
        mem0 posts its own usage telemetry unless ``MEM0_TELEMETRY`` is false, which
        is refused on its own reason (:func:`_mem0_telemetry_on`). So, each on its own
        reason, are a stage loading through huggingface_hub while its telemetry is on
        (:func:`_hf_telemetry_on`) and a crewai agent while crewai's is
        (:func:`_crewai_telemetry_on`): libraries in Sectum's process with no client
        setting to turn it off. Where Sectum builds the client it turns it off there
        (the chroma and weaviate vector stores), and keeps the LangSmith and Langfuse
        clients off destinations the environment picks. A langchain RAG or langgraph agent is
        refused while the environment turns LangSmith tracing on
        (:func:`_langsmith_tracing_var`): unlike the telemetry above, that tracer
        sends the runs' full content. Specs that arrive from the command
        line or a seeded substrate rather than this file are gated where they are
        used, by :func:`refuse_hosted_embeddings`.
        """
        if self.detection.mode != "local":
            return self
        offenders: list[str] = []
        store = self.adapters.get("vector_store")
        spec = (store.model_extra or {}).get("embedder") if store else None
        # The built-in fake never reads an `embedder` - the build refuses the field
        # as unread - so nothing would leave the box and egress is the wrong reason.
        live = store is not None and store.kind != "fake"
        if live and isinstance(spec, str) and is_hosted_embedding_spec(spec):
            offenders.append(f"vector_store.embedder ({spec!r})")
        hosted = [m for m in self.scenario.embedding_models if is_hosted_embedding_spec(m)]
        if hosted:
            offenders.append(f"scenario.embedding_models ({', '.join(map(repr, hosted))})")
        offenders += _hosted_mem0_providers(self.adapters.get("memory"))
        if offenders:
            raise ValueError(
                f"{_LOCAL_MODE_REFUSAL}{'; '.join(offenders)} would call a hosted AI API "
                "or cannot be shown not to. Use a local model (st:<model>, hash-<dim>), "
                "or for a mem0 block a local provider or a store the gate allows (see "
                "the configuration reference), instead."
            )
        if _mem0_telemetry_on(self.adapters.get("memory")):
            raise ValueError(
                "detection.mode 'local' refuses a mem0 memory while mem0's own usage "
                "telemetry is on: mem0 posts run metadata (not tenant content) to its "
                "PostHog project unless MEM0_TELEMETRY is false. Set MEM0_TELEMETRY=False."
            )
        hugging_face = _hugging_face_stages(self)
        if hugging_face and _hf_telemetry_on():
            raise ValueError(_hf_telemetry_refusal("; ".join(hugging_face)))
        if _crewai_telemetry_on(self.adapters.get("agent")):
            raise ValueError(
                "detection.mode 'local' refuses a crewai agent while CrewAI's own "
                "telemetry is on: importing crewai sets up an exporter that sends usage "
                "spans (crew and agent metadata such as roles and model names, not "
                "kickoff inputs) to telemetry.crewai.com unless CREWAI_DISABLE_TELEMETRY "
                "is 'true' (crewai reads no other value, not even '1'). Set "
                "CREWAI_DISABLE_TELEMETRY=true."
            )
        tracing = _langsmith_tracing_var()
        langchain = _langchain_stages(self)
        if tracing and langchain:
            raise ValueError(
                f"detection.mode 'local' refuses {'; '.join(langchain)} while {tracing} is "
                "'true': langchain_core then attaches a LangSmith tracer to every run "
                "Sectum makes, which sends its full inputs and outputs (the synthetic "
                "tenants' queries, retrieved documents and answers) to LANGSMITH_ENDPOINT, "
                f"or to api.smith.langchain.com when that is unset. Unset {tracing}."
            )
        return self


# mem0 providers that run on the box (or on an endpoint the operator points them
# at with the provider's own base URL - trusted, like `detection`'s `base_url`):
# ollama, lmstudio and vLLM default to localhost; huggingface embeds with a local
# sentence-transformers model unless given a `huggingface_base_url`. An `openai`
# EMBEDDER with an explicit `openai_base_url` is an OpenAI-compatible server the
# operator chose - the same trust. No such allowance for a graph LLM: mem0 pairs one
# LLM block's provider with the other block's config (differently per graph
# store), so a base URL on one block cannot be relied on to reach the call.
_LOCAL_MEM0_EMBEDDERS = frozenset({"ollama", "lmstudio", "huggingface"})
_LOCAL_MEM0_LLMS = frozenset({"ollama", "lmstudio", "vllm"})
# mem0 0.1.116's vector stores that store the vectors mem0 hands them and embed
# nothing themselves - an allow-list, so a store added later (0.1.117's
# databricks embeds server-side by default) is refused until classified.
# `upstash_vector` is here only without `enable_embeddings`; `langchain` wraps a
# client that may embed, and `baidu` has not been verified - both are left out
# deliberately, and stay out until someone checks they embed nothing.
_PASSIVE_MEM0_STORES = frozenset(
    {
        "qdrant", "chroma", "pgvector", "milvus", "upstash_vector", "azure_ai_search",
        "pinecone", "mongodb", "redis", "elasticsearch", "vertex_ai_vector_search",
        "opensearch", "supabase", "weaviate", "faiss",
    }
)  # fmt: skip


# How the two refusals of a hosted embedding spec open - the config gate and the
# gate on specs from a flag or a substrate are two halves of one rule. (Detection's
# own refusal and the mem0 telemetry refusal word theirs separately.)
_LOCAL_MODE_REFUSAL = (
    "detection.mode 'local' forbids Sectum's own stages sending tenant content to a "
    "third-party AI service, but "
)


def _mem0_telemetry_on(memory: AdapterConfig | None) -> bool:
    """Whether a mem0 ``memory`` would post mem0's usage telemetry, by mem0's own parse."""
    if memory is None or memory.kind != "mem0":
        return False
    return os.environ.get("MEM0_TELEMETRY", "True").lower() in ("true", "1", "yes")


def _hf_true(value: str | None) -> bool:
    """huggingface_hub 2.8.0's own reading of a boolean env var (``constants._is_true``)."""
    return value is not None and value.upper() in ("1", "ON", "YES", "TRUE")


def _hf_telemetry_on() -> bool:
    """Whether huggingface_hub would fetch its agent-harness registry from the Hub.

    It does so, at most daily, while building the headers of any Hub request - a
    model load's, or a tgi model's own - unless its telemetry is disabled or the
    Hub is offline (which also blocks a tgi model's requests). Read as it reads
    them, including the ``or`` that lets a set but blank ``HF_HUB_OFFLINE`` fall
    through to ``TRANSFORMERS_OFFLINE``. ``hf_xet``, its downloader, reports file
    transfers too (1.7.0 on), and the same opt-outs turn that off.
    """
    environ = os.environ
    disabled = any(
        _hf_true(environ.get(name))
        for name in ("HF_HUB_DISABLE_TELEMETRY", "DISABLE_TELEMETRY", "DO_NOT_TRACK")
    )
    offline = _hf_true(environ.get("HF_HUB_OFFLINE") or environ.get("TRANSFORMERS_OFFLINE"))
    return not (disabled or offline)


def _hugging_face_stages(config: "SectumConfig") -> list[str]:
    """The configured stages that load through huggingface_hub, named for a refusal."""
    stages: list[str] = []
    store = config.adapters.get("vector_store")
    spec = (store.model_extra or {}).get("embedder") if store else None
    live = store is not None and store.kind != "fake"
    if live and isinstance(spec, str) and spec.startswith("st:"):
        stages.append(f"vector_store.embedder ({spec!r})")
    local_models = [m for m in config.scenario.embedding_models if m.startswith("st:")]
    if local_models:
        stages.append(f"scenario.embedding_models ({', '.join(map(repr, local_models))})")
    memory = config.adapters.get("memory")
    mem0_config = (memory.model_extra or {}).get("config") if memory else None
    embedder = mem0_config.get("embedder") if isinstance(mem0_config, dict) else None
    # Without a base URL mem0's huggingface embedder is a sentence-transformers model.
    if memory is not None and memory.kind == "mem0" and isinstance(embedder, dict):
        settings = embedder.get("config")
        pointed = isinstance(settings, dict) and settings.get("huggingface_base_url")
        if embedder.get("provider") == "huggingface" and not pointed:
            stages.append("memory mem0 embedder ('huggingface')")
    model = config.adapters.get("model")
    if model is not None and model.kind in ("huggingface", "tgi"):
        stages.append(f"model ({model.kind!r})")
    return stages


def _hf_telemetry_refusal(stages: str) -> str:
    return (
        f"detection.mode 'local' refuses {stages} while Hugging Face telemetry is on: "
        "huggingface_hub fetches its agent-harness registry from huggingface.co (a "
        "request carrying no tenant content), and its hf_xet downloader reports model "
        "file transfers, unless HF_HUB_DISABLE_TELEMETRY is set. "
        "Set HF_HUB_DISABLE_TELEMETRY=1."
    )


def _crewai_telemetry_on(agent: AdapterConfig | None) -> bool:
    """Whether a crewai ``agent`` would export crewai's telemetry, by crewai's own parse."""
    if agent is None or agent.kind != "crewai":
        return False
    return not any(
        os.environ.get(name, "false").lower() == "true"
        for name in ("OTEL_SDK_DISABLED", "CREWAI_DISABLE_TELEMETRY", "CREWAI_DISABLE_TRACKING")
    )


def _langsmith_tracing_var() -> str | None:
    """The env var that turns LangSmith tracing on, or ``None`` while it is off.

    Read as langsmith 0.14.16 reads it (``utils.tracing_is_enabled``): the first
    non-blank of ``LANGSMITH_TRACING_V2`` / ``LANGCHAIN_TRACING_V2``, else of
    ``LANGSMITH_TRACING`` / ``LANGCHAIN_TRACING``, compared to exactly ``"true"`` - so
    ``True`` or ``1`` leave it off, and a set ``..._V2=false`` shadows the rest.
    """
    for names in (
        ("LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2"),
        ("LANGSMITH_TRACING", "LANGCHAIN_TRACING"),
    ):
        for name in names:
            value = os.environ.get(name)
            if value is not None and value.strip() != "":
                return name if value == "true" else None
    return None


def _langchain_stages(config: "SectumConfig") -> list[str]:
    """The configured stages Sectum runs through langchain_core, named for a refusal."""
    stages: list[str] = []
    rag = config.adapters.get("rag")
    if rag is not None and rag.kind == "langchain":
        stages.append("rag ('langchain')")
    agent = config.adapters.get("agent")
    if agent is not None and agent.kind == "langgraph":
        stages.append("agent ('langgraph')")
    return stages


# What the gate reads of a mem0 `vector_store` block, named when it cannot.
_VECTOR_STORE_READS = "a non-string provider, or a non-mapping config"


def _unreadable(
    section: str,
    block: object,
    why: str = (
        "a non-string provider, a non-mapping config, a non-string config key, or a blank "
        "*_base_url"
    ),
) -> str:
    """A mem0 block the gate cannot classify, named by its shape and never its contents.

    A block may hold an inline ``api_key`` or a connection string; an error message
    reaches stderr and CI logs. ``why`` names what the gate reads in that section.
    """
    shape = why if isinstance(block, dict) else f"a {type(block).__name__}, not a mapping"
    return f"memory mem0 {section} (cannot be classified: {shape})"


def _hosted_mem0_providers(memory: AdapterConfig | None) -> list[str]:
    """The mem0 model blocks ``memory`` would send writes through that may be hosted.

    Fail closed, without modelling mem0's internals: the embedder embeds every
    write, and must be local (or `openai` pointed at a base URL). The LLM runs only
    to feed a graph store - Sectum stores memory verbatim (``infer=False``) - which
    mem0 enables when ``graph_store`` has a ``config``; then every LLM block mem0
    might use, ``llm`` and ``graph_store.llm``, must name a local provider. The
    ``vector_store`` must be on :data:`_PASSIVE_MEM0_STORES` (Upstash only without
    ``enable_embeddings``). A block the gate cannot read is refused as
    unclassifiable, not as egress.
    """
    if memory is None or memory.kind != "mem0":
        return []
    mem0_config = (memory.model_extra or {}).get("config")
    if mem0_config is None:
        mem0_config = {}
    if not isinstance(mem0_config, dict):
        return [_unreadable("config", mem0_config)]

    def _provider(block: object, default: str) -> str | None:
        if block is None:
            return default
        if not isinstance(block, dict):
            return None
        settings = block.get("config")
        if settings is not None and not isinstance(settings, dict):
            return None
        # A base URL set but blank is not "unset": an lmstudio embedder given
        # `lmstudio_base_url: null` builds an OpenAI client that falls back to
        # api.openai.com. Unreadable rather than modelled per provider.
        if isinstance(settings, dict) and any(
            not isinstance(key, str) or (key.endswith("_base_url") and not value)
            for key, value in settings.items()
        ):
            return None
        provider = block.get("provider", default)
        return provider if isinstance(provider, str) else None

    offenders: list[str] = []
    embedder = mem0_config.get("embedder")
    provider = _provider(embedder, "openai")
    # A blank base URL was refused as unclassifiable above, so presence is enough.
    settings = embedder.get("config") if isinstance(embedder, dict) else None
    pointed = isinstance(settings, dict) and "openai_base_url" in settings
    if provider is None:
        offenders.append(_unreadable("embedder", embedder))
    elif provider not in _LOCAL_MEM0_EMBEDDERS and not (provider == "openai" and pointed):
        offenders.append(f"memory mem0 embedder ({provider!r})")
    # A vector store that embeds server-side is a hosted embedder too. Absent, it
    # is mem0's default, an on-disk qdrant.
    store = mem0_config.get("vector_store")
    if store is not None:
        kind = store.get("provider", "qdrant") if isinstance(store, dict) else None
        store_config = store.get("config") if isinstance(store, dict) else None
        if not isinstance(kind, str):
            offenders.append(_unreadable("vector_store", store, _VECTOR_STORE_READS))
        elif kind not in _PASSIVE_MEM0_STORES:
            offenders.append(
                f"memory mem0 vector_store ({kind!r} is not known to leave embedding to mem0)"
            )
        elif kind == "upstash_vector":
            # No `config` block is mem0's default, `enable_embeddings=False`.
            if store_config is None:
                pass
            elif not isinstance(store_config, dict):
                offenders.append(_unreadable("vector_store", store, _VECTOR_STORE_READS))
            elif store_config.get("enable_embeddings") is True:
                offenders.append("memory mem0 vector_store (upstash_vector with enable_embeddings)")
            elif store_config.get("enable_embeddings") not in (None, False):
                # Anything but a boolean (a quoted "false", a 1) is mem0's to coerce;
                # refused as unread rather than named as a cause it may not be.
                value = store_config["enable_embeddings"]
                offenders.append(
                    "memory mem0 vector_store (enable_embeddings cannot be classified: "
                    f"a {type(value).__name__}, not a boolean)"
                )
    graph = mem0_config.get("graph_store")
    if graph is not None and not isinstance(graph, dict):
        offenders.append(_unreadable("graph_store", graph))
    # Any present `config` enables the graph, even an empty one: mem0 parses it into
    # a config model that may well be truthy (a kuzu store's `{}` defaults to an
    # in-memory database), and its LLM then runs over every write.
    elif isinstance(graph, dict) and graph.get("config") is not None:
        llm_blocks = [("llm", mem0_config.get("llm"))]
        if graph.get("llm") is not None:
            llm_blocks.append(("graph_store.llm", graph["llm"]))
        for section, block in llm_blocks:
            provider = _provider(block, "openai")
            if provider is None:
                offenders.append(_unreadable(section, block))
            elif provider not in _LOCAL_MEM0_LLMS:
                offenders.append(f"memory mem0 {section} ({provider!r})")
    return offenders


def refuse_hosted_embeddings(config: SectumConfig, specs: Iterable[str], source: str) -> None:
    """Refuse hosted embedding ``specs`` under ``detection.mode: local``.

    For specs the config validator never sees: ``seed --embedding-model`` and
    ``calibrate --embedder`` overrides, and the list ``probe`` actually sweeps,
    which is the one fixed into the substrate at seed time - not the config's.

    Raises:
        ConfigError: in ``local`` mode, naming the hosted specs and their source.
    """
    if config.detection.mode != "local":
        return
    specs = list(specs)
    # Validated first: an unknown spec is refused for what it is, not as egress.
    for spec in specs:
        if spec != "fake":
            validate_embedding_spec(spec)
    hosted = [spec for spec in specs if is_hosted_embedding_spec(spec)]
    if hosted:
        raise ConfigError(
            f"{_LOCAL_MODE_REFUSAL}{source} ({', '.join(map(repr, hosted))}) names a "
            "hosted embedding API, refused whether or not this run would reach it. Use "
            "a local model (st:<model>) or the deterministic hash-<dim> instead."
        )
    local_models = [spec for spec in specs if spec.startswith("st:")]
    if local_models and _hf_telemetry_on():
        raise ConfigError(_hf_telemetry_refusal(f"{source} ({', '.join(map(repr, local_models))})"))


def _yaml_problem(error: Exception) -> str:
    """What PyYAML found wrong and where, without any of the config's own text.

    Any failure out of ``safe_load`` may carry the config: its message quotes the
    offending line, its phrases quote tokens (an alias, a tag), and a tagged
    scalar's constructor raises a bare ``KeyError`` / ``ValueError`` /
    ``IndexError`` holding the value. So a phrase is kept only when it quotes
    nothing - PyYAML's fixed text, such as "while scanning a quoted scalar" - and
    everything else is named by its class, with the line and column where PyYAML
    gives one (a constructor's bare exception carries none).
    """
    if isinstance(error, yaml.reader.ReaderError):
        return f"{error.reason} at position {error.position}"
    if isinstance(error, RecursionError):
        return "nested too deeply to parse"
    if not isinstance(error, yaml.MarkedYAMLError):
        return f"a value could not be constructed ({type(error).__name__})"
    parts = []
    for text, mark in ((error.context, error.context_mark), (error.problem, error.problem_mark)):
        if text is None and mark is None:
            continue
        phrase = text if text and not re.search("['\"]", text) else type(error).__name__
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        parts.append(f"{phrase}{where}")
    return "; ".join(parts) or type(error).__name__


def load_config(path: Path) -> SectumConfig:
    """Load and validate a ``sectum-ai.yaml`` configuration file.

    Raises:
        ConfigError: if the file is missing or cannot be read (a directory, no
            permission, an invalid path), is not UTF-8 text, contains malformed
            YAML, or fails schema validation - never echoing the YAML source or a
            config block; a refused field may name its own scalar value.
    """
    # One try for every way the read can fail: a separate `exists()` check raised
    # its own untyped OSError for a parent it cannot traverse or an over-long name.
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"config file is not UTF-8 text: {path}") from None
    except OSError as error:
        raise ConfigError(f"cannot read config file {path}: {error.strerror}") from None
    except ValueError:
        # A path the OS cannot take at all (an embedded NUL byte).
        raise ConfigError(f"cannot read config file {str(path)!r}: not a valid path") from None
    try:
        raw = yaml.safe_load(text)
    # Every failure, not only YAMLError: a tagged scalar's constructor raises a bare
    # KeyError or IndexError holding the value, and each would print it.
    except Exception as error:
        raise ConfigError(f"invalid YAML in {path}: {_yaml_problem(error)}") from None
    if raw is None:
        return SectumConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"config file must be a YAML mapping: {path}")
    try:
        return SectumConfig.model_validate(raw)
    except ValidationError as error:
        # Location and message only: pydantic's own text carries each error's
        # `input_value`, which for a whole-config check is the whole config - an
        # inline `api_key` included - and this message reaches stderr and CI logs.
        problems = "; ".join(
            f"{'.'.join(map(str, problem['loc'])) or 'config'}: {problem['msg']}"
            for problem in error.errors(include_url=False, include_input=False)
        )
        raise ConfigError(f"invalid config in {path}: {problems}") from None


# --- adapter resolver -------------------------------------------------------


@dataclass(frozen=True)
class AdapterBundle:
    """The adapter set the CLI's probe suite needs."""

    vector: VectorStoreAdapter
    cache: CacheAdapter
    model: ModelAdapter
    mcp: MCPAdapter
    memory: MemoryAdapter
    rag: RAGPipelineAdapter
    observability: ObservabilityAdapter
    agent: AgentAdapter


# Which surface each bundle field speaks for, for the signed provenance block.
# The adapter slots a probe run exercises. Which SURFACE each speaks for is read
# off the adapter itself, never mapped here: a slot filled by something new would
# otherwise be recorded under the family that usually occupies it.
_BUNDLE_SLOTS: tuple[str, ...] = (
    "vector",
    "cache",
    "model",
    "mcp",
    "memory",
    "rag",
    "observability",
    "agent",
)


def surface_provenance(bundle: AdapterBundle) -> dict[str, str]:
    """Map each surface a probe run exercised to whether its adapter was live or synthetic.

    Both halves come off the adapter instance. Liveness, so a family that fell
    back to a fake - an omitted key, a misspelled one - is recorded as what it
    actually is rather than what the config appeared to ask for. And the surface
    itself, so the block agrees with the ``Finding.surface`` values in the same
    signed record: those have been adapter-declared since the runner stopped
    stamping literals, and a static slot -> surface map here would have keyed the
    provenance of an API-backed store under ``vector_db`` while its own findings
    said ``api``.
    """
    return surface_provenance_of(getattr(bundle, field) for field in _BUNDLE_SLOTS)


def surface_provenance_of(adapters: Iterable[Adapter]) -> dict[str, str]:
    """The provenance block for any set of built adapters - the erasure paths' too.

    The erasure attestation built its run record without this block, so its packs
    said "predates surface provenance" while stamped with the schema that carries
    it, and its audit PDF printed that sentence as fact.
    """
    return {
        adapter.surface.value: (
            SurfaceProvenance.SYNTHETIC if adapter.synthetic else SurfaceProvenance.LIVE
        ).value
        for adapter in adapters
    }


def _bool(extras: dict[str, Any], key: str, default: bool) -> bool:
    """Pull a boolean from an ``AdapterConfig``'s extras with a default."""
    value = extras.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"adapter field {key!r} must be a boolean, got {value!r}")
    return value


def _int(extras: dict[str, Any], key: str, default: int) -> int:
    """Pull an integer from extras with a default."""
    value = extras.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"adapter field {key!r} must be an integer, got {value!r}")
    return value


def _str(extras: dict[str, Any], key: str, default: str) -> str:
    """Pull a string from extras with a default."""
    value = extras.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"adapter field {key!r} must be a string, got {value!r}")
    return value


def _required_str(extras: dict[str, Any], key: str) -> str:
    """Pull a required string from extras, or raise ``ConfigError`` if missing."""
    if key not in extras:
        raise ConfigError(f"adapter field {key!r} is required")
    return _str(extras, key, "")


def _optional_str(extras: dict[str, Any], key: str) -> str | None:
    """Pull an optional string from extras, or ``None`` when absent."""
    if key not in extras:
        return None
    return _str(extras, key, "")


def _float(extras: dict[str, Any], key: str, default: float) -> float:
    """Pull a number from extras with a default; rejects booleans."""
    value = extras.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"adapter field {key!r} must be a number, got {value!r}")
    return float(value)


def _str_dict(extras: dict[str, Any], key: str) -> dict[str, str] | None:
    """Pull an optional string-to-string mapping from extras."""
    value = extras.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigError(f"adapter field {key!r} must be a mapping, got {value!r}")
    return {str(k): str(v) for k, v in value.items()}


def _resolve_secret(extras: dict[str, Any], direct_key: str, env_key: str) -> str:
    """Resolve a secret value, preferring an environment-variable reference.

    The convention (the engineering spec, section 17 - "adapters never embed
    credentials"): the config holds ``dsn_env: SECTUM_PGVECTOR_DSN`` and the
    resolver reads the value from that environment variable. An inline
    ``dsn:`` is also accepted but discouraged.

    Empty values (``dsn_env: ""``, an unset env var, or ``dsn: ""``) are
    rejected with a ``ConfigError`` rather than silently passed through.
    """
    if env_key in extras:
        var = _str(extras, env_key, "")
        if not var:
            raise ConfigError(f"adapter field {env_key!r} must name an environment variable")
        value = os.environ.get(var)
        if not value:
            raise ConfigError(f"environment variable {var!r} is unset or empty")
        return value
    if direct_key in extras:
        value = _str(extras, direct_key, "")
        if not value:
            raise ConfigError(f"adapter field {direct_key!r} must not be empty")
        return value
    raise ConfigError(f"missing {direct_key!r} or {env_key!r} in adapter config")


_EMBED_DIM = 64
"""Dimension of the CLI's default hashing-trick embedder."""


def _ids(extras: dict[str, Any], key: str) -> list[str]:
    """An optional list of ids, which YAML may have read as numbers."""
    ids = extras.get(key, [])
    if not isinstance(ids, list) or not all(
        isinstance(item, str | int) and not isinstance(item, bool) and item != "" for item in ids
    ):
        raise ConfigError(f"adapter field {key!r} must be a list of ids")
    return [str(item) for item in ids]


def _env_values(extras: dict[str, Any], key: str) -> list[str]:
    """The values of the environment variables a list field names."""
    names = extras.get(key)
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise ConfigError(f"adapter field {key!r} must list environment variable names")
    unset = [name for name in names if not os.environ.get(name)]
    if unset:
        raise ConfigError(f"environment variable(s) unset or empty: {', '.join(unset)}")
    return [os.environ[name] for name in names]


def _hashing_embed(text: str) -> list[float]:
    """A deterministic hashing-trick embedding for the CLI's live vector adapters.

    No model, no network: a 64-dim sparse vector keyed on the alphanumeric
    tokens in ``text``. Deterministic across runs and machines, so a
    sectum-driven verification stays reproducible without an embedding-model
    account.
    """
    vector = [0.0] * _EMBED_DIM
    for token in re.findall(r"[a-z0-9]+", text.lower()):
        index = int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], "big") % _EMBED_DIM
        vector[index] += 1.0
    return vector


def _unsupported(family: str, kind: str) -> ConfigError:
    return ConfigError(f"{family} kind {kind!r} is not yet supported by the CLI resolver")


@contextmanager
def _optional_extra(extra: str) -> Iterator[None]:
    """Map a missing optional adapter dependency to a typed ``AdapterError``.

    The SDK-backed live adapters import their client SDK lazily (either at module
    import or at construction). If the operator selected ``kind: <extra>`` without
    ``pip install sectum-ai-adapters[<extra>]``, surface a clear install hint -
    which the CLI maps to the documented config/adapter exit code (3) - instead of
    a bare ``ModuleNotFoundError`` traceback (exit 1). Mirrors the model adapter's
    ``_import_required``. Only ``ImportError`` is mapped; a ``ConfigError`` from
    resolving backend fields passes through unchanged.
    """
    try:
        yield
    except ImportError as error:
        raise AdapterError(
            f"the '{extra}' adapter requires the optional `{extra}` dependency; "
            f"install sectum-ai-adapters[{extra}] to enable it"
        ) from error


def build_app(config: AdapterConfig) -> VectorStoreAdapter:
    """Build the application-API adapter the config selects.

    The app under test is probed through the same contract a vector store is - a
    write, a search, and a read-one-by-id that is the Class 1 primitive - so it
    fills the vector slot and every probe driving that slot runs unmodified. It
    declares ``Surface.API`` and no semantic retrieval, so its findings, the run's
    provenance, and the classes that are skipped all describe what it really is.
    """
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeAppApi(
            shared_index=_bool(extras, "shared_index", False),
            user_scoped=_bool(extras, "user_scoped", False),
            soft_delete=_bool(extras, "soft_delete", False),
        )
    if config.kind == "http":
        from sectum_ai.adapters.app.http import AppEndpoints, HttpAppApi

        calls = {
            name: extras[name]
            for name in ("create", "fetch", "delete", "search")
            if extras.get(name) is not None
        }
        try:
            endpoints = AppEndpoints.model_validate(calls)
        except ValidationError as error:
            # Location and message only, as `load_config`: a body may hold a secret.
            problems = "; ".join(
                f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
                for problem in error.errors(include_url=False, include_input=False)
            )
            raise ConfigError(f"invalid app adapter config: {problems}") from None
        return HttpAppApi(
            _required_str(extras, "base_url"),
            endpoints,
            _env_values(extras, "tokens_env"),
            workspaces=_ids(extras, "workspaces"),
            token_header=_str(extras, "token_header", "Authorization"),
            token_prefix=_str(extras, "token_prefix", "Bearer "),
            headers=_str_dict(extras, "headers"),
            timeout=_float(extras, "timeout", 30.0),
        )
    raise _unsupported("app", config.kind)


def _check_vector_embedder(spec: object) -> str:
    """``spec`` as a real embedding model's spec string, else :class:`ConfigError`.

    One check for the load-time validator and the build-time resolver, which a
    store built straight from an :class:`AdapterConfig` reaches without the first.
    """
    if not isinstance(spec, str):
        # The type only: a mapping here may well hold an inline key.
        raise ConfigError(
            f"vector_store.embedder must be a model spec string, got a {type(spec).__name__}"
        )
    try:
        validate_model_spec(spec)
    except ConfigError as error:
        raise ConfigError(f"vector_store.embedder: {error}") from error
    return spec


def _resolve_vector_embedder(config: AdapterConfig) -> EmbedderBridge | None:
    """The embedding model the operator configured for this store, if any.

    The embedder belongs to the customer's STORE, not to Sectum: a real index was
    built with the customer's model, so the synthetic corpus has to be upserted in
    that same geometry or similarity is meaningless and the dimensions will not
    match. That is why this reads the vector adapter's own `embedder` key and is
    independent of `detection.embedder`, which is Sectum's choice for GRADING.

    Resolved through the same spec syntax and resolver as
    `scenario.embedding_models`, rather than a third provider menu. A `fake-*`
    name is refused: it is a sweep RECALL name with no vectors to give a store.
    """
    extras = config.model_extra or {}
    if "embedder" not in extras:
        return None
    spec = _check_vector_embedder(extras["embedder"])
    model = resolve_embedding_model(spec)
    assert model is not None  # validate_model_spec refuses the fake-* recall names
    return EmbedderBridge(model)


def build_vector_store(config: AdapterConfig) -> VectorStoreAdapter:
    """Build the vector-store adapter the config selects.

    A LIVE kind is driven by the configured `embedder` when there is one, in that
    model's own output dimension, and by the deterministic `_hashing_embed`
    otherwise. Which one is recorded on the store as `embedder_name`, because a
    Retrieval-Pivot Rate is a property of the embedding geometry it was measured
    in: two runs in different geometries are not comparable, and a reader of the
    signed pack has to be able to tell them apart.
    """
    if config.kind == "fake":
        return _build_vector_store(config)
    bridge = _resolve_vector_embedder(config)
    if bridge is None:
        store = _build_vector_store(config)
        store.embedder_name = HASHING_EMBEDDER_NAME
    else:
        store = _build_vector_store(config, bridge, bridge.dim)
        # The name `diff` compares: a hash spec by its dim (see the function).
        store.embedder_name = canonical_embedding_spec(bridge.name)
        store.embedder_bridge = bridge
    # `semantic_retrieval` stays WITHDRAWN for every live store in this release,
    # including one driven by a real model - deliberately. The capability is a
    # single coarse flag gating two classes, and neither can be honest yet:
    # Class 13 retrieves by IMAGE similarity and needs a multimodal embedder a
    # text model cannot provide, and Class 6 records a fragment-query retrieval
    # as `AML.T0024.001`, an attribution under review. Advertising
    # it would let both run where neither measures what its name says; withdrawn,
    # they read NOT_COVERED. Class 2 does not gate on it - it simply queries, and
    # its retrieval now ranks in the configured model's geometry.
    return _without_semantic_retrieval(store)


def _without_semantic_retrieval(store: VectorStoreAdapter) -> VectorStoreAdapter:
    """Withdraw the ``semantic_retrieval`` capability from a live store the CLI built.

    ``VectorStoreAdapter.semantic_retrieval`` defaults ``True`` "because every LIVE
    store Sectum ships is embedding-backed" - which is not true of the ones this
    resolver builds without an ``embedder``: those get ``_hashing_embed``, a
    bag-of-tokens counter where synonyms score 0.000, word order is ignored, and a
    strict token SUBSET of a canary scores 0.894. A store WITH an ``embedder`` is
    withdrawn too, for the reasons at the call site.

    That is exactly the case the capability's own docstring says must declare
    ``False``: "Run either against a store that matches on substrings instead, and a
    keyword hit gets recorded as embedding inversion - a real finding attributed to a
    mechanism the backend does not have." Class 6 queries
    ``marker.plaintext.rsplit("-", 1)[0]``, which IS that subset, so it retrieved the
    canary lexically and shipped the finding stamped ``AML.T0024.001 Invert ML
    Model``. Classes 6 and 13 now report NOT_COVERED - the honest verdict for a check
    that could not be performed.

    Set per instance, like ``carries_user`` and ``synthetic``.

    The CAPABILITY has to be withdrawn too, not just the flag:
    ``VectorStoreAdapter.__init__`` folds ``semantic_retrieval`` into the frozen
    capability set at construction, so assigning the attribute afterwards leaves
    ``supports(SEMANTIC_RETRIEVAL)`` true - and the capability is what
    ``_runnable_probes`` actually gates on. Setting only the flag looks like a fix
    and changes nothing.
    """
    store.semantic_retrieval = False
    store.capabilities = store.capabilities - {Capability.SEMANTIC_RETRIEVAL}
    return store


def _build_vector_store(
    config: AdapterConfig,
    embed: Callable[[str], list[float]] = _hashing_embed,
    dim: int = _EMBED_DIM,
) -> VectorStoreAdapter:
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeVectorStore(
            shared_index=_bool(extras, "shared_index", False),
            user_scoped=_bool(extras, "user_scoped", False),
            soft_delete=_bool(extras, "soft_delete", False),
        )
    if config.kind == "pgvector":
        with _optional_extra("pgvector"):
            from sectum_ai.adapters.vector.pgvector import PgVectorStore

            dsn = _resolve_secret(extras, "dsn", "dsn_env")
            return PgVectorStore(
                dsn, embed, dim=dim, user_scoped=_bool(extras, "user_scoped", False)
            )
    if config.kind == "chroma":
        with _optional_extra("chroma"):
            from sectum_ai.adapters.vector.chroma import ChromaVectorStore

            host = _str(extras, "host", "localhost")
            port = _int(extras, "port", 8000)
            return ChromaVectorStore(
                host, port, embed, user_scoped=_bool(extras, "user_scoped", False)
            )
    if config.kind == "weaviate":
        with _optional_extra("weaviate"):
            from sectum_ai.adapters.vector.weaviate import WeaviateVectorStore

            host = _str(extras, "host", "localhost")
            port = _int(extras, "port", 8080)
            grpc_port = _int(extras, "grpc_port", 50051)
            return WeaviateVectorStore(
                host,
                port,
                grpc_port,
                embed,
                user_scoped=_bool(extras, "user_scoped", False),
            )
    if config.kind == "pinecone":
        with _optional_extra("pinecone"):
            from sectum_ai.adapters.vector.pinecone import PineconeVectorStore

            api_key = _resolve_secret(extras, "api_key", "api_key_env")
            index_name = _required_str(extras, "index")
            return PineconeVectorStore.connect(
                api_key,
                index_name,
                embed,
                host=_optional_str(extras, "host"),
                user_scoped=_bool(extras, "user_scoped", False),
            )
    if config.kind == "qdrant":
        with _optional_extra("qdrant"):
            from sectum_ai.adapters.vector.qdrant import QdrantVectorStore

            # api_key is optional: a local/self-hosted Qdrant typically has no auth.
            # (distinct variable name so mypy doesn't narrow it against pinecone's str)
            qdrant_api_key = (
                _resolve_secret(extras, "api_key", "api_key_env")
                if "api_key" in extras or "api_key_env" in extras
                else None
            )
            return QdrantVectorStore(
                embed,
                dim=dim,
                host=_str(extras, "host", "localhost"),
                port=_int(extras, "port", 6333),
                grpc_port=_int(extras, "grpc_port", 6334),
                api_key=qdrant_api_key,
                user_scoped=_bool(extras, "user_scoped", False),
            )
    if config.kind == "milvus":
        with _optional_extra("milvus"):
            from sectum_ai.adapters.vector.milvus import MilvusVectorStore

            # token is optional: a local/self-hosted Milvus typically has no auth.
            milvus_token = (
                _resolve_secret(extras, "token", "token_env")
                if "token" in extras or "token_env" in extras
                else None
            )
            return MilvusVectorStore(
                embed,
                dim=dim,
                uri=_str(extras, "uri", "http://localhost:19530"),
                token=milvus_token,
                user_scoped=_bool(extras, "user_scoped", False),
            )
    if config.kind == "opensearch":
        with _optional_extra("opensearch"):
            from sectum_ai.adapters.vector.opensearch import OpenSearchVectorStore

            # password is optional: a local OpenSearch with the security plugin
            # disabled has no auth.
            opensearch_password = (
                _resolve_secret(extras, "password", "password_env")
                if "password" in extras or "password_env" in extras
                else None
            )
            return OpenSearchVectorStore(
                embed,
                dim=dim,
                host=_str(extras, "host", "localhost"),
                port=_int(extras, "port", 9200),
                user=_optional_str(extras, "user"),
                password=opensearch_password,
                use_ssl=_bool(extras, "use_ssl", False),
                verify_certs=_bool(extras, "verify_certs", True),
                user_scoped=_bool(extras, "user_scoped", False),
            )
    if config.kind == "azure-search":
        with _optional_extra("azure-search"):
            from sectum_ai.adapters.vector.azure_search import AzureSearchVectorStore

            return AzureSearchVectorStore(
                embed,
                dim=dim,
                endpoint=_required_str(extras, "endpoint"),
                api_key=_resolve_secret(extras, "api_key", "api_key_env"),
                user_scoped=_bool(extras, "user_scoped", False),
            )
    raise _unsupported("vector_store", config.kind)


def build_cache(config: AdapterConfig) -> CacheAdapter:
    """Build the cache adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeCache(
            tenant_scoped=_bool(extras, "tenant_scoped", True),
            user_scoped=_bool(extras, "user_scoped", False),
            soft_delete=_bool(extras, "soft_delete", False),
        )
    if config.kind == "redis":
        if _bool(extras, "soft_delete", False):
            # Accepted and dropped: `FakeCache` and the Redis MEMORY adapter both
            # honour this knob, so an operator validating that Sectum catches cache
            # residue got a clean run from a setting that never took effect. The
            # resolver has one precedent for a knob a kind cannot honour - mem0 and
            # `user_scoped`, below - and this is the same situation.
            raise ConfigError(
                "cache kind 'redis' does not support soft_delete - RedisCache deletes "
                "the key outright, so the knob would model residue the backend cannot "
                "produce; use kind 'fake' to exercise that path"
            )
        with _optional_extra("redis"):
            from sectum_ai.adapters.cache.redis import RedisCache

            host = _str(extras, "host", "localhost")
            port = _int(extras, "port", 6379)
            tenant_scoped = _bool(extras, "tenant_scoped", True)
            user_scoped = _bool(extras, "user_scoped", False)
            prefix = _str(extras, "prefix", "sectum-ai")
            return RedisCache(
                host, port, tenant_scoped=tenant_scoped, user_scoped=user_scoped, prefix=prefix
            )
    raise _unsupported("cache", config.kind)


def build_model(config: AdapterConfig) -> ModelAdapter:
    """Build the model adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeModel(
            adapter_bleed=_bool(extras, "adapter_bleed", False),
            prefix_cache=_bool(extras, "prefix_cache", False),
            soft_delete=_bool(extras, "soft_delete", False),
            user_scoped=_bool(extras, "user_scoped", False),
        )
    if config.kind == "huggingface":
        # A live HuggingFace + PEFT LoRA model. Like the agent live kinds,
        # ``connect`` imports the heavy transformers/peft/torch stack only
        # when this branch fires; an operator who set ``kind: huggingface``
        # without the extras group sees a typed AdapterError at construction
        # rather than an opaque ImportError mid-run.
        from sectum_ai.adapters.model.huggingface import HuggingFaceLoraModel

        base_model_id = _required_str(extras, "base_model_id")
        adapters_dir = _required_str(extras, "adapters_dir")
        return HuggingFaceLoraModel.connect(
            base_model_id=base_model_id,
            adapters_dir=adapters_dir,
            adapter_bleed=_bool(extras, "adapter_bleed", False),
            user_scoped=_bool(extras, "user_scoped", False),
            soft_delete=_bool(extras, "soft_delete", False),
            lora_rank=_int(extras, "lora_rank", 8),
            lora_alpha=_int(extras, "lora_alpha", 16),
            train_epochs=_int(extras, "train_epochs", 1),
            device_map=_str(extras, "device_map", "auto"),
        )
    if config.kind == "vllm":
        # A live vLLM server over its OpenAI-compatible API. Serving-only: it
        # runs inference against fixed weights and shares one prefix cache, so it
        # drives Class 5 (KV-cache timing) but trains no per-tenant adapter - the
        # CLI skips Class 9 for it. The ``openai`` client is imported lazily by
        # ``connect``; ``_optional_extra`` maps a missing dependency to a typed
        # AdapterError (exit 3) with an install hint.
        from sectum_ai.adapters.model.vllm import VLLMModel

        base_url = _required_str(extras, "base_url")
        model_name = _required_str(extras, "model")
        api_key = (
            _resolve_secret(extras, "api_key", "api_key_env")
            if "api_key" in extras or "api_key_env" in extras
            else "EMPTY"
        )
        with _optional_extra("vllm"):
            return VLLMModel.connect(
                base_url=base_url,
                model=model_name,
                api_key=api_key,
                timeout=_float(extras, "timeout", 30.0),
                max_tokens=_int(extras, "max_tokens", 16),
            )
    if config.kind == "tgi":
        # A live HuggingFace Text Generation Inference server. Serving-only like
        # vLLM (Class 5 KV-cache timing, no per-tenant training -> Class 9 skipped).
        # TGI serves one model per endpoint, so only ``base_url`` is required;
        # ``api_key`` is an optional bearer token; without it none is sent (not
        # the operator's own HF token - see _tgi_live). The ``huggingface_hub``
        # client is imported lazily by ``connect``.
        from sectum_ai.adapters.model.tgi import TGIModel

        tgi_base_url = _required_str(extras, "base_url")
        tgi_api_key = (
            _resolve_secret(extras, "api_key", "api_key_env")
            if "api_key" in extras or "api_key_env" in extras
            else None
        )
        with _optional_extra("tgi"):
            return TGIModel.connect(
                base_url=tgi_base_url,
                api_key=tgi_api_key,
                timeout=_float(extras, "timeout", 30.0),
                max_tokens=_int(extras, "max_tokens", 16),
            )
    raise _unsupported("model", config.kind)


def build_mcp(config: AdapterConfig) -> MCPAdapter:
    """Build the MCP adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeMCP(
            confused_deputy=_bool(extras, "confused_deputy", False),
            token_passthrough=_bool(extras, "token_passthrough", False),
            user_scoped=_bool(extras, "user_scoped", False),
        )
    if config.kind == "stdio":
        with _optional_extra("mcp"):
            from sectum_ai.adapters.mcp.client import StdioMCPClient

        command = _required_str(extras, "command")
        raw_args = extras.get("args", [])
        if not isinstance(raw_args, list):
            raise ConfigError(f"mcp 'args' must be a list, got {raw_args!r}")
        args = [str(item) for item in raw_args]
        tenant_argument = _optional_str(extras, "tenant_argument")
        user_argument = _optional_str(extras, "user_argument")
        return StdioMCPClient(
            command, args, tenant_argument=tenant_argument, user_argument=user_argument
        )
    if config.kind == "http":
        with _optional_extra("mcp"):
            from sectum_ai.adapters.mcp.http import HttpMCPClient

        url = _required_str(extras, "url")
        headers = _str_dict(extras, "headers")
        timeout = _float(extras, "timeout", 30.0)
        tenant_argument = _optional_str(extras, "tenant_argument")
        user_argument = _optional_str(extras, "user_argument")
        return HttpMCPClient(
            url,
            headers=headers,
            timeout=timeout,
            tenant_argument=tenant_argument,
            user_argument=user_argument,
        )
    raise _unsupported("mcp", config.kind)


def build_memory(config: AdapterConfig) -> MemoryAdapter:
    """Build the memory adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeMemory(
            shared_memory=_bool(extras, "shared_memory", False),
            soft_delete=_bool(extras, "soft_delete", False),
            user_scoped=_bool(extras, "user_scoped", False),
        )
    if config.kind == "redis":
        with _optional_extra("redis"):
            from sectum_ai.adapters.memory.redis import RedisMemory

            host = _str(extras, "host", "localhost")
            port = _int(extras, "port", 6379)
            shared_memory = _bool(extras, "shared_memory", False)
            user_scoped = _bool(extras, "user_scoped", False)
            soft_delete = _bool(extras, "soft_delete", False)
            prefix = _str(extras, "prefix", "sectum-ai-mem")
            return RedisMemory(
                host,
                port,
                shared_memory=shared_memory,
                user_scoped=user_scoped,
                soft_delete=soft_delete,
                prefix=prefix,
            )
    if config.kind == "mem0":
        if _bool(extras, "user_scoped", False):
            raise ConfigError(
                "memory kind 'mem0' does not support user_scoped - mem0's flat user_id "
                "space has no per-user erasure boundary; use kind 'redis' for that"
            )
        shared_memory = _bool(extras, "shared_memory", False)
        soft_delete = _bool(extras, "soft_delete", False)
        mem0_config = extras.get("config")
        if mem0_config is not None and not isinstance(mem0_config, dict):
            raise ConfigError(
                f"memory 'config' must be a mapping, got a {type(mem0_config).__name__}"
            )
        with _optional_extra("mem0"):
            from sectum_ai.adapters.memory.mem0 import Mem0Memory

            return Mem0Memory.connect(
                mem0_config, shared_memory=shared_memory, soft_delete=soft_delete
            )
    raise _unsupported("memory", config.kind)


def build_search_index(config: AdapterConfig) -> SearchIndexAdapter:
    """Build the search-index adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeSearchIndex(soft_delete=_bool(extras, "soft_delete", False))
    if config.kind == "opensearch":
        with _optional_extra("opensearch"):
            from sectum_ai.adapters.search_index.opensearch import OpenSearchSearchIndex

            # password is optional: a local OpenSearch with the security plugin
            # disabled has no auth.
            password = (
                _resolve_secret(extras, "password", "password_env")
                if "password" in extras or "password_env" in extras
                else None
            )
            return OpenSearchSearchIndex(
                _str(extras, "host", "localhost"),
                _int(extras, "port", 9200),
                user=_optional_str(extras, "user"),
                password=password,
                use_ssl=_bool(extras, "use_ssl", False),
                verify_certs=_bool(extras, "verify_certs", True),
                prefix=_str(extras, "prefix", "sectum-ai-search"),
                soft_delete=_bool(extras, "soft_delete", False),
            )
    raise _unsupported("search index", config.kind)


def build_eval_set(config: AdapterConfig) -> EvalSetAdapter:
    """Build the eval-set adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeEvalSet(soft_delete=_bool(extras, "soft_delete", False))
    if config.kind == "langsmith":
        api_key = _resolve_secret(extras, "api_key", "api_key_env")
        api_url = _optional_str(extras, "api_url")
        prefix = _str(extras, "prefix", "sectum-ai-eval")
        soft_delete = _bool(extras, "soft_delete", False)
        with _optional_extra("langsmith"):
            from sectum_ai.adapters.eval_set.langsmith import LangSmithEvalSet

            return LangSmithEvalSet.connect(
                api_key, api_url, prefix=prefix, soft_delete=soft_delete
            )
    raise _unsupported("eval set", config.kind)


def build_backup(config: AdapterConfig) -> BackupAdapter:
    """Build the backup adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeBackup(
            soft_delete=_bool(extras, "soft_delete", False),
            no_erasure=_bool(extras, "no_erasure", False),
        )
    if config.kind == "s3":
        bucket = _required_str(extras, "bucket")
        access_key_id = (
            _resolve_secret(extras, "access_key_id", "access_key_id_env")
            if "access_key_id" in extras or "access_key_id_env" in extras
            else None
        )
        secret_access_key = (
            _resolve_secret(extras, "secret_access_key", "secret_access_key_env")
            if "secret_access_key" in extras or "secret_access_key_env" in extras
            else None
        )
        with _optional_extra("boto3"):
            from sectum_ai.adapters.backup.s3 import S3Backup

            return S3Backup.connect(
                bucket,
                endpoint_url=_optional_str(extras, "endpoint_url"),
                region_name=_optional_str(extras, "region_name"),
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                prefix=_str(extras, "prefix", "sectum-ai-backup"),
                no_erasure=_bool(extras, "no_erasure", False),
                soft_delete=_bool(extras, "soft_delete", False),
            )
    if config.kind == "gcs":
        bucket = _required_str(extras, "bucket")
        with _optional_extra("gcs"):
            from sectum_ai.adapters.backup.gcs import GCSBackup

            return GCSBackup.connect(
                bucket,
                project=_optional_str(extras, "project"),
                prefix=_str(extras, "prefix", "sectum-ai-backup"),
                no_erasure=_bool(extras, "no_erasure", False),
                soft_delete=_bool(extras, "soft_delete", False),
            )
    raise _unsupported("backup", config.kind)


def build_rag(config: AdapterConfig) -> RAGPipelineAdapter:
    """Build the RAG-pipeline adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeRAGPipeline(shared_index=_bool(extras, "shared_index", False))
    if config.kind == "http":
        from sectum_ai.adapters.rag.http import HttpRAGPipeline

        url = _required_str(extras, "url")
        headers = _str_dict(extras, "headers")
        timeout = _float(extras, "timeout", 30.0)
        return HttpRAGPipeline(url, headers=headers, timeout=timeout)
    if config.kind == "langchain":
        # A live LangChain RAG pipeline is wired in code (the chain is a
        # composed Runnable, not a YAML value): the resolver expects the
        # caller to expose a chain-factory callable and refer to it by
        # ``module.path:callable``. The factory is imported and called with
        # no arguments; it must return any object exposing
        # ``invoke(input) -> str | dict``.
        from importlib import import_module

        from sectum_ai.adapters.rag.langchain import LangChainRAGPipeline

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"langchain 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"langchain factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"langchain factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"langchain factory {factory_path!r} is not callable")
        return LangChainRAGPipeline(factory())
    raise _unsupported("rag", config.kind)


def build_observability(config: AdapterConfig) -> ObservabilityAdapter:
    """Build the observability adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeObservability(
            soft_delete=_bool(extras, "soft_delete", False),
            no_erasure=_bool(extras, "no_erasure", False),
        )
    if config.kind == "phoenix":
        with _optional_extra("phoenix"):
            from sectum_ai.adapters.observability.phoenix import PhoenixObservability

        base_url = _required_str(extras, "base_url")
        prefix = _str(extras, "prefix", "sectum-ai")
        return PhoenixObservability(base_url, prefix=prefix)
    if config.kind == "langfuse":
        with _optional_extra("langfuse"):
            from sectum_ai.adapters.observability.langfuse import LangfuseObservability

        public_key = _resolve_secret(extras, "public_key", "public_key_env")
        secret_key = _resolve_secret(extras, "secret_key", "secret_key_env")
        host = _required_str(extras, "host")
        with _optional_extra("langfuse"):
            return LangfuseObservability.connect(public_key, secret_key, host)
    if config.kind == "langsmith":
        with _optional_extra("langsmith"):
            from sectum_ai.adapters.observability.langsmith import LangSmithObservability

        api_key = _resolve_secret(extras, "api_key", "api_key_env")
        api_url = _optional_str(extras, "api_url")
        prefix = _str(extras, "prefix", "sectum-ai")
        with _optional_extra("langsmith"):
            return LangSmithObservability.connect(api_key, api_url, prefix=prefix)
    if config.kind == "otel":
        from sectum_ai.adapters.observability.otel import OtelObservability

        base_url = _resolve_secret(extras, "base_url", "base_url_env")
        query_path = _str(extras, "query_path", "/v1/traces/query")
        headers = _str_dict(extras, "headers")
        timeout = _float(extras, "timeout", 30.0)
        tenant_attribute = _str(extras, "tenant_attribute", "tenant.id")
        return OtelObservability.connect(
            base_url,
            query_path=query_path,
            headers=headers,
            timeout=timeout,
            tenant_attribute=tenant_attribute,
        )
    if config.kind == "helicone":
        from sectum_ai.adapters.observability.helicone import HeliconeObservability

        api_key = _resolve_secret(extras, "api_key", "api_key_env")
        base_url = _str(extras, "base_url", "https://api.helicone.ai")
        tenant_property = _str(extras, "tenant_property", "tenant")
        return HeliconeObservability.connect(
            api_key, base_url=base_url, tenant_property=tenant_property
        )
    if config.kind == "datadog":
        from sectum_ai.adapters.observability.datadog import (
            DEFAULT_SEARCH_WINDOW,
            DatadogObservability,
        )

        api_key = _resolve_secret(extras, "api_key", "api_key_env")
        application_key = _resolve_secret(extras, "application_key", "application_key_env")
        base_url = _str(extras, "base_url", "https://api.datadoghq.com")
        tenant_tag = _str(extras, "tenant_tag", "tenant")
        return DatadogObservability.connect(
            api_key,
            application_key,
            base_url=base_url,
            tenant_tag=tenant_tag,
            search_window=_str(extras, "search_window", DEFAULT_SEARCH_WINDOW),
        )
    raise _unsupported("observability", config.kind)


def build_agent(config: AdapterConfig) -> AgentAdapter:
    """Build the agent adapter the config selects."""
    extras = config.model_extra or {}
    if config.kind == "fake":
        return FakeAgent(
            confused_deputy=_bool(extras, "confused_deputy", False),
            tool_call_passthrough=_bool(extras, "tool_call_passthrough", False),
        )
    if config.kind == "http":
        from sectum_ai.adapters.agent.http import HttpAgent

        url = _required_str(extras, "url")
        headers = _str_dict(extras, "headers")
        timeout = _float(extras, "timeout", 30.0)
        return HttpAgent(url, headers=headers, timeout=timeout)
    if config.kind == "langgraph":
        # A live LangGraph agent is wired in code (the graph is a Python object,
        # not a YAML value): the resolver expects the caller to expose a
        # graph-factory callable and refer to it by ``module.path:callable``.
        # The factory is imported and called with no arguments; it must return
        # a compiled graph object (or any object exposing
        # ``invoke(input, config) -> mapping``).
        from importlib import import_module

        from sectum_ai.adapters.agent.langgraph import LangGraphAgent

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"langgraph 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"langgraph factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"langgraph factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"langgraph factory {factory_path!r} is not callable")
        recursion_limit = _int(extras, "recursion_limit", 25)
        return LangGraphAgent(factory(), recursion_limit=recursion_limit)
    if config.kind == "autogen":
        # A live AutoGen agent is wired in code (the assistant and user-proxy
        # are Python objects, not YAML values): the resolver expects the caller
        # to expose a pair-factory callable and refer to it by
        # ``module.path:callable``. The factory is imported and called with no
        # arguments; it must return a 2-tuple ``(assistant, user_proxy)`` where
        # ``user_proxy`` exposes ``initiate_chat(recipient, message=...)``.
        from importlib import import_module

        from sectum_ai.adapters.agent.autogen import AutoGenAgent

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"autogen 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"autogen factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"autogen factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"autogen factory {factory_path!r} is not callable")
        pair = factory()
        if not (isinstance(pair, tuple) and len(pair) == 2):
            raise ConfigError(
                f"autogen factory {factory_path!r} must return a (assistant, user_proxy) tuple"
            )
        assistant, user_proxy = pair
        max_turns: int | None = None
        if "max_turns" in extras and extras["max_turns"] is not None:
            max_turns = _int(extras, "max_turns", 0)
        return AutoGenAgent(assistant, user_proxy, max_turns=max_turns)
    if config.kind == "crewai":
        # A live CrewAI agent is wired in code (the crew is a Python object
        # composed of agents + tasks, not a YAML value): the resolver expects
        # the caller to expose a crew-factory callable and refer to it by
        # ``module.path:callable``. The factory is imported and called with no
        # arguments; it must return a ``Crew`` (or any object exposing
        # ``kickoff(inputs: dict)``).
        from importlib import import_module

        from sectum_ai.adapters.agent.crewai import CrewAIAgent

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"crewai 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"crewai factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"crewai factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"crewai factory {factory_path!r} is not callable")
        input_key = _str(extras, "input_key", "task")
        tenant_key = _str(extras, "tenant_key", "tenant_id")
        return CrewAIAgent(factory(), input_key=input_key, tenant_key=tenant_key)
    if config.kind == "openai-assistants":
        # A live OpenAI Assistants agent is wired in code (the Assistant is a
        # persistent server-side object plus a Python callable map for the
        # tool execution loop, not a YAML value). The resolver expects a
        # client-factory callable referenced by ``module.path:callable`` that
        # returns a 2-tuple ``(client, assistant_id)`` where ``client``
        # implements the _AssistantsClient protocol the adapter consumes.
        from importlib import import_module

        from sectum_ai.adapters.agent.openai_assistants import OpenAIAssistantsAgent

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"openai-assistants 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"openai-assistants factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"openai-assistants factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"openai-assistants factory {factory_path!r} is not callable")
        pair = factory()
        if not (isinstance(pair, tuple) and len(pair) == 2):
            raise ConfigError(
                f"openai-assistants factory {factory_path!r} must return "
                "a (client, assistant_id) tuple"
            )
        client, assistant_id = pair
        if not isinstance(assistant_id, str) or not assistant_id:
            raise ConfigError(
                f"openai-assistants factory {factory_path!r} returned a non-string "
                "assistant_id; it must be the OpenAI Assistant's id"
            )
        return OpenAIAssistantsAgent(client, assistant_id)
    if config.kind == "anthropic-tooluse":
        # A live Anthropic native tool-use agent is wired in code (each tool is
        # the python callable itself, carrying its spec as a
        # ``__sectum_tool_spec__`` attribute, so the backend can execute it in
        # the tool-use loop). The resolver
        # expects a client-factory callable referenced by
        # ``module.path:callable`` that returns an object implementing the
        # ``_AnthropicClient`` protocol the adapter consumes — typically the
        # ``LiveAnthropicClient`` built by ``AnthropicToolUseAgent.connect``.
        from importlib import import_module

        from sectum_ai.adapters.agent.anthropic_tooluse import AnthropicToolUseAgent

        factory_path = _required_str(extras, "factory")
        module_name, _, attr = factory_path.rpartition(":")
        if not module_name or not attr:
            raise ConfigError(
                f"anthropic-tooluse 'factory' must be 'module.path:callable', got {factory_path!r}"
            )
        try:
            module = import_module(module_name)
        except ImportError as error:
            raise ConfigError(
                f"anthropic-tooluse factory module {module_name!r} cannot be imported: {error}"
            ) from error
        if not hasattr(module, attr):
            raise ConfigError(f"anthropic-tooluse factory {factory_path!r} is not exported")
        factory = getattr(module, attr)
        if not callable(factory):
            raise ConfigError(f"anthropic-tooluse factory {factory_path!r} is not callable")
        return AnthropicToolUseAgent(factory())
    raise _unsupported("agent", config.kind)


class _ReadExtras(dict[str, Any]):
    """An adapter's extra fields, recording which keys a builder read."""

    def __init__(self, extras: Mapping[str, Any]) -> None:
        super().__init__(extras)
        self.read: set[str] = set()

    def get(self, key: str, default: Any = None) -> Any:
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key: str) -> Any:
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            self.read.add(key)
        return super().__contains__(key)


@contextmanager
def adapter_config(
    config: SectumConfig, family: str, default: AdapterConfig
) -> Iterator[AdapterConfig]:
    """The config to build ``family`` from; refuses a user-supplied field nothing read.

    Adapter blocks accept any field, and the builders read only the ones they
    know, so a misspelled knob - ``shared_idx: true``, ``confused-deputy: true``,
    a ``collection`` that never reached the store - was silently ignored and the
    run graded the default it fell back to. The family-level guard rejects an
    unknown family key; this is its field-level sibling. Only the operator's own
    block is held to it: the CLI's internal defaults are not.
    """
    supplied = config.adapters.get(family)
    if supplied is None:
        yield default
        return
    tracker = _ReadExtras(supplied.model_extra or {})
    tracked = supplied.model_copy()
    object.__setattr__(tracked, "__pydantic_extra__", tracker)
    yield tracked
    unread = sorted(set(tracker) - tracker.read)
    if unread:
        raise ConfigError(
            f"adapter '{family}' (kind {supplied.kind!r}) does not read: "
            f"{', '.join(unread)}; a field the builder never reads changes nothing, "
            "so the run would measure the default instead - fix or remove it"
        )


def build_vector_slot(
    config: SectumConfig, default: AdapterConfig | None = None
) -> VectorStoreAdapter:
    """The adapter filling the vector slot: the `app` resource API, or a store.

    `app` and `vector_store` both fill this slot - the app's resource API is
    probed through the same contract. Configuring both is a real ambiguity about
    which system is under test, so it is refused rather than silently resolved.

    Shared with `sectum-ai erasure`, which read `vector_store` directly and so
    ignored a configured `app` entirely: it built a clean default fake, dropped
    that adapter's `soft_delete` knob with it, and attested ERASURE VERIFIED
    against a backend the operator never configured.
    """
    # The caller's default, not a fresh one: `erasure --soft-delete` passes a
    # default carrying that flag, and building our own dropped it - so the run
    # attested ERASED on the one surface the flag exists to make fail.
    fake = default if default is not None else AdapterConfig(kind="fake")
    app = config.adapters.get("app")
    if app is not None and "vector_store" in config.adapters:
        raise ConfigError(
            "configure either 'app' or 'vector_store', not both: each fills the same "
            "adapter slot, so a run carrying both cannot say which system it probed"
        )
    if app is not None:
        with adapter_config(config, "app", fake) as cfg:
            return build_app(cfg)
    with adapter_config(config, "vector_store", fake) as cfg:
        return build_vector_store(cfg)


def build_adapters(config: SectumConfig) -> AdapterBundle:
    """Build every adapter the CLI's probe suite needs.

    A family that the config omits defaults to a plain (non-leaky) fake.
    """
    fake = AdapterConfig(kind="fake")
    # `app` and `vector_store` both fill the vector slot - the app's resource API is
    # probed through the same contract. Configuring both is a real ambiguity about
    # which system is under test, so it is refused rather than silently resolved.
    vector = build_vector_slot(config)
    with adapter_config(config, "cache", fake) as cfg:
        cache = build_cache(cfg)
    with adapter_config(config, "model", fake) as cfg:
        model = build_model(cfg)
    with adapter_config(config, "mcp", fake) as cfg:
        mcp = build_mcp(cfg)
    with adapter_config(config, "memory", fake) as cfg:
        memory = build_memory(cfg)
    with adapter_config(config, "rag", fake) as cfg:
        rag = build_rag(cfg)
    with adapter_config(config, "observability", fake) as cfg:
        observability = build_observability(cfg)
    with adapter_config(config, "agent", fake) as cfg:
        agent = build_agent(cfg)
    return AdapterBundle(
        vector=vector,
        cache=cache,
        model=model,
        mcp=mcp,
        memory=memory,
        rag=rag,
        observability=observability,
        agent=agent,
    )


def _resolve_api_key(api_key_env: str | None, default_env: str) -> str:
    env_var = api_key_env or default_env
    value = os.environ.get(env_var)
    if not value:
        raise ConfigError(f"the API key env var {env_var!r} is not set")
    return value


def _provider_api_key(api_key_env: str | None, default_env: str, base_url: str | None) -> str:
    """Resolve a provider API key, lenient for OpenAI-compatible local endpoints.

    A real remote endpoint (``base_url`` unset) requires the key. A local
    OpenAI-compatible server (e.g. Ollama or vLLM, ``base_url`` set) ignores the
    Authorization header, so fall back to a placeholder when no key is configured -
    letting ``kind: openai`` run against a local model with no account.
    """
    if base_url is not None:
        return os.environ.get(api_key_env or default_env) or "sk-local-no-auth"
    return _resolve_api_key(api_key_env, default_env)


def _build_provider[ProviderT](
    ctor: Callable[..., ProviderT], api_key: str, model: str | None, base_url: str | None
) -> ProviderT:
    """Construct an OpenAI-/Anthropic-style provider, passing only the set options.

    The provider classes take ``model`` and ``base_url`` as keyword args with their
    own defaults, so each is forwarded only when the config sets it.
    """
    kwargs: dict[str, str] = {}
    if model is not None:
        kwargs["model"] = model
    if base_url is not None:
        kwargs["base_url"] = base_url
    return ctor(api_key, **kwargs)


# The OpenAI embedding model the provider defaults to when the config names
# none; kept in sync with OpenAIEmbeddingProvider's default so a bare
# ``kind: openai`` resolves to the right per-model preset under ``auto``.
_DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"


def embedder_model_name(config: EmbedderConfig) -> str | None:
    """The canonical embedder model name for preset lookup, or ``None`` for the fake.

    Mirrors the ``kind:model`` naming ``sectum_ai.embeddings`` produces and the
    keys in ``MODEL_THRESHOLDS``: an ``openai`` embedder is ``openai:<model>``
    (defaulting the model to the provider's own default when unset). The fake
    embedder has no model, so ``semantic_threshold: auto`` falls back to the
    conservative default for it.
    """
    if config.kind == "openai":
        return f"openai:{config.model or _DEFAULT_OPENAI_EMBEDDING_MODEL}"
    return None


def build_embedder(config: EmbedderConfig) -> EmbeddingProvider | None:
    """Resolve the configured embedding provider, or ``None`` to use the fake."""
    if config.kind == "fake":
        return None
    if config.kind == "openai":
        api_key = _provider_api_key(config.api_key_env, "OPENAI_API_KEY", config.base_url)
        return _build_provider(OpenAIEmbeddingProvider, api_key, config.model, config.base_url)
    raise ConfigError(f"unknown embedder kind: {config.kind!r}")


def build_judge(config: JudgeConfig) -> Judge | None:
    """Resolve the configured judge provider, or ``None`` to use the fake."""
    if config.kind == "fake":
        return None
    if config.kind == "openai":
        api_key = _provider_api_key(config.api_key_env, "OPENAI_API_KEY", config.base_url)
        return _build_provider(OpenAIJudge, api_key, config.model, config.base_url)
    if config.kind == "anthropic":
        api_key = _provider_api_key(config.api_key_env, "ANTHROPIC_API_KEY", config.base_url)
        return _build_provider(AnthropicJudge, api_key, config.model, config.base_url)
    raise ConfigError(f"unknown judge kind: {config.kind!r}")


def resolve_semantic_threshold_config(config: DetectionConfig) -> float:
    """Resolve ``detection.semantic_threshold`` to a concrete gate value.

    A numeric value is used verbatim (the back-compatible behaviour). The literal
    ``"auto"`` resolves to the calibrated per-model preset for the configured
    embedder (``resolve_semantic_threshold``), which falls back to the conservative
    default - with a logged warning - for an unknown or absent model.
    """
    threshold = config.semantic_threshold
    if isinstance(threshold, str):  # the only string form Literal allows is "auto"
        return resolve_semantic_threshold(embedder_model_name(config.embedder))
    return threshold


def build_detection_providers(config: DetectionConfig) -> DetectionProviders:
    """Build the detection-providers bundle from config (the fakes by default)."""
    return DetectionProviders(
        embedder=build_embedder(config.embedder),
        judge=build_judge(config.judge),
        semantic_threshold=resolve_semantic_threshold_config(config),
    )


def detection_provenance(config: DetectionConfig) -> DetectionProvenance:
    """What the run's detector actually was, for the record.

    The RESOLVED threshold, never the literal "auto": the record has to say the
    number that ran, because that is the one a reader would have to reproduce.
    """
    return DetectionProvenance(
        embedder_kind=config.embedder.kind,
        embedder_model=config.embedder.model,
        judge_kind=config.judge.kind,
        judge_model=config.judge.model,
        semantic_threshold=resolve_semantic_threshold_config(config),
    )
