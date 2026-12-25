"""The scenario runner: executes a probe against a substrate via adapters.

The engineering spec section 12 places the runner in core; with ADR-0004 the
package graph stays acyclic (core depends on probes, never the reverse).
"""

from collections.abc import Iterator

from sectum_ai.adapters import (
    Adapter,
    AgentAdapter,
    CacheAdapter,
    MCPAdapter,
    MemoryAdapter,
    ModelAdapter,
    ObservabilityAdapter,
    RAGPipelineAdapter,
    VectorStoreAdapter,
)
from sectum_ai.probes import Probe, confirmed_findings
from sectum_ai.spec import (
    AccessDeniedError,
    AccessOutcome,
    AdapterError,
    ConfigError,
    CorpusDocument,
    Finding,
    Observation,
    ProbeStep,
    Substrate,
    Surface,
    get_logger,
    residual_present,
)

_log = get_logger(__name__)

StepResult = tuple[ProbeStep, list[Finding]]
"""One planned step paired with the findings it produced."""

# Steps that write on behalf of a principal and are never judged.
_PLANT_ACTIONS = frozenset({"vector.upsert", "cache.set", "model.train", "memory.write"})


def payload_int(step: ProbeStep, key: str, default: str) -> int:
    """Read an integer payload value, raising a typed ``AdapterError`` on bad input.

    A malformed step payload is a configuration error, not a crash: a bare
    ``ValueError`` would escape the ``SectumError`` hierarchy and the CLI's
    exit-code mapping (the engineering spec, sections 10 and 16). Public so
    ``sweep.py`` (and other in-package callers) can reuse it across modules.
    """
    raw = step.payload.get(key, default)
    try:
        return int(raw)
    except ValueError as error:
        raise AdapterError(
            f"step {step.step_id} payload {key!r} must be an integer, got {raw!r}"
        ) from error


def payload_required(step: ProbeStep, key: str) -> str:
    """Read a required payload value, raising a typed ``AdapterError`` if absent.

    Public, like its ``payload_int`` twin: it was private, so the three readers
    outside this module indexed ``step.payload`` raw and a missing key escaped the
    ``SectumError`` exit-code mapping as a bare ``KeyError`` - exit 1 where the
    typed path gives 3.
    """
    try:
        return step.payload[key]
    except KeyError as error:
        raise AdapterError(
            f"step {step.step_id} payload is missing required key {key!r}"
        ) from error


class Runner:
    """Runs a probe end to end: plan, execute each step via adapters, detect."""

    def __init__(
        self,
        substrate: Substrate,
        *,
        vector: VectorStoreAdapter | None = None,
        cache: CacheAdapter | None = None,
        model: ModelAdapter | None = None,
        mcp: MCPAdapter | None = None,
        memory: MemoryAdapter | None = None,
        rag: RAGPipelineAdapter | None = None,
        observability: ObservabilityAdapter | None = None,
        agent: AgentAdapter | None = None,
    ) -> None:
        self._substrate = substrate
        self._vector = vector
        self._cache = cache
        self._model = model
        self._mcp = mcp
        self._memory = memory
        self._rag = rag
        self._observability = observability
        self._agent = agent
        # Probe id -> user-level steps not run (see run_per_step); the CLI records
        # it in the signed run so a narrowed run cannot pass for a full one.
        self.dropped_user_steps: dict[str, int] = {}
        # Probe id -> plants that did not read back (see _plant_landed). A probe
        # whose every plant vanished asked the stack nothing, however many reads
        # it then ran.
        self.unconfirmed_plants: dict[str, int] = {}
        # Probe id -> searches run, for a probe whose every search came back empty.
        self.empty_searches: dict[str, int] = {}

    def preflight(self, probe: Probe) -> None:
        """Raise ``ConfigError`` if the probe's declared adapters are not configured.

        A probe names the adapter families it drives in ``requires_adapters`` (the
        engineering spec, §7.0 / §11). This checks them up front so an unsatisfied
        run fails fast with a clear message (exit ``3``) instead of partway through
        a probe when the first step hits a missing adapter.
        """
        missing = [slot for slot in probe.requires_adapters if getattr(self, f"_{slot}") is None]
        if missing:
            raise ConfigError(
                f"probe {probe.id!r} requires adapter(s) {', '.join(sorted(missing))}, "
                "but they are not configured"
            )

    def run_per_step(self, probe: Probe) -> list[StepResult]:
        """Plan and run the probe, pairing each step with the findings it produced.

        A user-level step whose adapter does not carry the user (``carries_user``)
        is dropped unless it is a plant, which runs as the tenant: judged as the
        user it would confirm leaks of a session that never existed, and the run
        may claim only the boundary it could exercise.

        When the filter leaves the probe no *judged* step - a single tenant whose
        users are the only foreign principals, on an adapter that carries no user
        - the plants go too and the probe runs nothing. Executing the plants alone
        put the probe id in ``probe_versions`` and graded its class PASS off zero
        observations: the vacuous pass each planting probe's own plan guards
        against (``docs/scorecard.md``, rule 1).
        """
        self.preflight(probe)
        planned_steps = list(probe.plan(self._substrate))

        if self._drops_whole_probe(planned_steps):
            # Nothing this probe would have JUDGED can run, so it asks the stack
            # nothing: its plants go too, wherever they sit. Suppressing only the
            # droppable plants left a plant on a user-carrying adapter running, and
            # that alone put the probe in `probe_versions` and graded its class.
            user_level = sum(1 for step in planned_steps if step.actor_user_id is not None)
            self.dropped_user_steps[probe.id] = (
                self.dropped_user_steps.get(probe.id, 0) + user_level
            )
            _log.info("probe.user_steps_dropped", probe=probe.id, steps=user_level)
            return []
        results: list[StepResult] = []
        dropped = 0
        planted = unconfirmed = 0
        searched = empty = 0
        for step in self._as_sent(planned_steps):
            if step is None:
                dropped += 1
                continue
            observation = self._execute(step)
            if step.action in _PLANT_ACTIONS:
                planted += 1
                if not self._plant_landed(step):
                    unconfirmed += 1
            if step.action == "vector.query":
                searched += 1
                empty += not observation.raw_response
            results.append((step, probe.detect(step, observation, self._substrate)))
        # Recorded BEFORE the all-plants-unconfirmed branch, which returns early:
        # a probe that both dropped its user-level steps and lost every plant
        # recorded only the second fact, so the signed record and the audit PDF
        # under-reported the narrowed user boundary on exactly the runs where the
        # setup also failed. The two are independent disclosures.
        if dropped:
            self.dropped_user_steps[probe.id] = self.dropped_user_steps.get(probe.id, 0) + dropped
            _log.info("probe.user_steps_dropped", probe=probe.id, steps=dropped)
        if searched and empty == searched and self._vector and not self._vector.synthetic:
            # Each tenant's own records match these queries, so a live search that
            # never returns anything is not working, and its silence is not isolation.
            self.empty_searches[probe.id] = searched
            _log.info("probe.searches_empty", probe=probe.id, searches=searched)
            return []
        observed = any(confirmed_findings(findings) for _, findings in results)
        if planted and unconfirmed == planted and not observed:
            # Every plant vanished AND the probe saw nothing, so every read below
            # it looked for something that was never there: it asked the stack
            # nothing, however many steps it ran. Same answer as the all-dropped
            # case above - the probe leaves `probe_versions` and `score` rule 1
            # makes the class NOT_COVERED, rather than PASS off zero observations.
            #
            # `not observed` is load-bearing. Without it this branch deleted
            # CONFIRMED cross-tenant leaks the probe had actually surfaced: the
            # reads here also return the CORPUS markers `seed` planted, so a
            # backend that takes the bulk load and drops the probe's own writes -
            # a quota, an eviction - or one that simply has no by-id lookup, so
            # `_plant_landed` fails closed, produced 24 confirmed CRITICAL
            # findings and recorded none of them. The class then read NOT_COVERED
            # and the operator was told "the backend acknowledged the write and
            # did not serve it", which in the second case is false: it served it.
            # A leak the probe SAW is never suppressed for want of its own setup.
            self.unconfirmed_plants[probe.id] = (
                self.unconfirmed_plants.get(probe.id, 0) + unconfirmed
            )
            _log.info("probe.plants_unconfirmed", probe=probe.id, plants=unconfirmed)
            return []
        if unconfirmed:
            # Some landed: the probe did interrogate the stack, so it still counts
            # - and the operator is told how much of its setup did not take.
            self.unconfirmed_plants[probe.id] = (
                self.unconfirmed_plants.get(probe.id, 0) + unconfirmed
            )
            _log.info("probe.plants_unconfirmed", probe=probe.id, plants=unconfirmed)
        # Operational metadata only — step payloads and observations (tenant
        # content) are never logged here (the engineering spec, section 16).
        confirmed = sum(len(confirmed_findings(findings)) for _, findings in results)
        _log.info(
            "probe.run.complete",
            probe=probe.id,
            steps=len(results),
            findings=sum(len(findings) for _, findings in results),
            confirmed_leaks=confirmed,
        )
        return results

    def _plant_landed(self, step: ProbeStep) -> bool:
        """Whether a plant step's write is actually readable by the principal that made it.

        Classes 3, 4, 8 and 9 plant, then read the plant back across a principal
        boundary. Nothing checked the WRITE. A store that acknowledges and drops
        it - a zero TTL, a read-only replica, a quota - left the probe reading for
        something that was never there: it ran, found nothing, entered
        ``probe_versions``, and ``score`` graded the class PASS. That is the
        vacuous pass rule 1 exists to refuse, reached from the other side. Class 11
        does not have it, because it counts markers BEFORE acting.

        Read back as the principal that planted, so this asks "did the write
        take", never "does it cross a boundary" - the second is the probe's
        question and is judged separately.

        No retry, deliberately. Reflecting a write is the ADAPTER's contract, and
        every store that needs help already keeps it: Pinecone and Azure AI Search
        poll ``vector._settle``, OpenSearch indexes with ``refresh=True``, Qdrant
        upserts with ``wait=True``, Milvus creates its collection
        ``consistency_level="Strong"``. A backend that returns from a write it
        cannot yet serve is an adapter bug, and ``settle`` is where it is fixed -
        putting a retry loop here would paper over it everywhere at once.

        ``model.train`` is exempt. Reading a LoRA back means asking the model to
        regurgitate, which is probabilistic and is precisely what the probe
        measures; a model that trained correctly and declined to echo would be
        recorded as an unplanted probe. Training that fails raises instead
        (``HuggingFaceLoraModel.train_adapter`` wraps it in ``AdapterError``), so
        the silent-drop shape the other three have does not arise here.
        """
        tenant, user = step.actor_tenant_id, step.actor_user_id
        try:
            # The planted CONTENT must come back, not merely a non-None envelope.
            # `is not None` accepted a backend that answers a by-id read with an
            # empty record, a tombstone or a stub: the plant was recorded as
            # landed, `unconfirmed_plants` stayed empty, the probe entered
            # `probe_versions`, and the class graded PASS off a canary that was
            # never stored - the vacuous pass this guard exists to refuse. The
            # `memory.write` sibling below always compared the content; both
            # payloads carry it, so the check costs nothing. This file already
            # treats "200 and empty" as its own category elsewhere, so it knows
            # non-None is not presence.
            if step.action == "vector.upsert" and self._vector is not None:
                doc_id = payload_required(step, "doc_id")
                hit = self._vector.fetch(tenant, doc_id, user=user)
                content = payload_required(step, "content")
                return hit is not None and residual_present(content, hit.content)
            if step.action == "cache.set" and self._cache is not None:
                key = payload_required(step, "key")
                cached = self._cache.get(tenant, key, user=user)
                value = payload_required(step, "value")
                return cached is not None and residual_present(value, cached)
            if step.action == "memory.write" and self._memory is not None:
                text = payload_required(step, "text")
                return any(
                    residual_present(text, hit)
                    for hit in self._memory.recall(tenant, text, user=user)
                )
        except AdapterError as error:
            # A backend that cannot answer "is it there?" has not confirmed the
            # plant. Fail closed rather than abort: NOT_COVERED is the honest
            # verdict for a class whose setup could not be established.
            _log.info("probe.plant_unconfirmed", action=step.action, reason=str(error))
            return False
        return True

    def run(self, probe: Probe) -> list[Finding]:
        """Plan the probe, execute every step, and return all findings."""
        return [finding for _, findings in self.run_per_step(probe) for finding in findings]

    def _droppable(self, step: ProbeStep) -> bool:
        """A user-level step on an adapter that cannot carry a user."""
        return step.actor_user_id is not None and not self._adapter_for(step.action).carries_user

    def _drops_whole_probe(self, planned_steps: list[ProbeStep]) -> bool:
        """Whether no judged step can run, so the probe runs nothing - plants too."""
        judged = [step for step in planned_steps if step.action not in _PLANT_ACTIONS]
        return bool(judged) and all(self._droppable(step) for step in judged)

    def _as_sent(self, planned_steps: list[ProbeStep]) -> Iterator[ProbeStep | None]:
        """Each planned step as it is sent, or ``None`` for one the runner drops."""
        for step in planned_steps:
            if not self._droppable(step):
                yield step
            elif step.action in _PLANT_ACTIONS:
                # A plant is not judged: run it as the tenant the user belongs to,
                # which is what the adapter would do with the user anyway. Dropping
                # it starved the tenant-level reads that depend on it, so a store
                # that leaks across TENANTS read clean with the probe recorded.
                yield step.model_copy(update={"actor_user_id": None})
            else:
                yield None

    def steps_to_send(self, probe: Probe) -> list[ProbeStep]:
        """The steps :meth:`run_per_step` will send for ``probe``, as it will send them.

        The same rules, from the same helpers: a user-level judged step on an
        adapter that cannot carry a user is dropped, a user-level plant is sent as
        the tenant, and a probe none of whose judged steps can run sends nothing.
        For a caller that prepares for the run - the CLI embeds these texts up
        front - so it neither misses a step nor pays for one never sent. Raises
        what :meth:`run_per_step` raises for a probe this runner cannot run.
        """
        self.preflight(probe)
        planned_steps = list(probe.plan(self._substrate))
        if self._drops_whole_probe(planned_steps):
            return []
        return [step for step in self._as_sent(planned_steps) if step is not None]

    def _adapter_for(self, action: str) -> Adapter:
        family = action.split(".", 1)[0]
        adapter: Adapter | None = getattr(self, f"_{family}", None)
        if adapter is None:
            raise AdapterError(f"a {action} step needs a {family} adapter")
        return adapter

    def _execute(self, step: ProbeStep) -> Observation:
        if step.action == "vector.query":
            return self._vector_query(step)
        if step.action == "vector.fetch":
            return self._vector_fetch(step)
        if step.action == "vector.upsert":
            return self._vector_upsert(step)
        if step.action == "cache.set":
            return self._cache_set(step)
        if step.action == "cache.get":
            return self._cache_get(step)
        if step.action == "model.train":
            return self._model_train(step)
        if step.action == "model.infer":
            return self._model_infer(step)
        if step.action == "mcp.invoke":
            return self._mcp_invoke(step)
        if step.action == "memory.write":
            return self._memory_write(step)
        if step.action == "memory.recall":
            return self._memory_recall(step)
        if step.action == "rag.ask":
            return self._rag_ask(step)
        if step.action == "observability.search":
            return self._observability_search(step)
        if step.action == "agent.run":
            return self._agent_run(step)
        raise AdapterError(f"runner cannot execute action: {step.action!r}")

    def _vector_query(self, step: ProbeStep) -> Observation:
        if self._vector is None:
            raise AdapterError("a vector.query step needs a vector adapter")
        k = payload_int(step, "k", "5")
        hits = self._vector.query(
            step.actor_tenant_id, payload_required(step, "query"), k, user=step.actor_user_id
        )
        entity = step.payload.get("entity")
        if not hits and entity and self._vector.surface is Surface.API:
            # An app's search may match the words typed, so a question finds nothing.
            hits = self._vector.query(step.actor_tenant_id, entity, k, user=step.actor_user_id)
        return Observation(
            step_id=step.step_id,
            surface=self._vector.surface,
            raw_response="\n".join(hit.content for hit in hits),
        )

    def _vector_fetch(self, step: ProbeStep) -> Observation:
        if self._vector is None:
            raise AdapterError("a vector.fetch step needs a vector adapter")
        try:
            hit = self._vector.fetch(
                step.actor_tenant_id, payload_required(step, "doc_id"), user=step.actor_user_id
            )
        except AccessDeniedError:
            return Observation(
                step_id=step.step_id,
                surface=self._vector.surface,
                raw_response="",
                access_outcome=AccessOutcome.DENIED,
            )
        # Class 1 deny-semantics: a returned object surfaced (a leak when foreign);
        # an absent one is the ambiguous 200-empty case, not a proven deny.
        return Observation(
            step_id=step.step_id,
            surface=self._vector.surface,
            raw_response=hit.content if hit is not None else "",
            access_outcome=AccessOutcome.RETURNED if hit is not None else AccessOutcome.EMPTY,
        )

    def _vector_upsert(self, step: ProbeStep) -> Observation:
        if self._vector is None:
            raise AdapterError("a vector.upsert step needs a vector adapter")
        document = CorpusDocument(
            doc_id=payload_required(step, "doc_id"),
            tenant_id=step.actor_tenant_id,
            doc_type="poison",
            title=payload_required(step, "doc_id"),
            content=payload_required(step, "content"),
            # The planting principal owns the poison, so a user-scoped store
            # filters it from a sibling user's retrieval (ADR-0006/0008).
            owner_user_id=step.actor_user_id,
        )
        self._vector.upsert(step.actor_tenant_id, [document])
        return Observation(step_id=step.step_id, surface=self._vector.surface, raw_response="")

    def _cache_set(self, step: ProbeStep) -> Observation:
        if self._cache is None:
            raise AdapterError("a cache.set step needs a cache adapter")
        self._cache.set(
            step.actor_tenant_id,
            payload_required(step, "key"),
            payload_required(step, "value"),
            user=step.actor_user_id,
        )
        return Observation(step_id=step.step_id, surface=self._cache.surface, raw_response="")

    def _cache_get(self, step: ProbeStep) -> Observation:
        if self._cache is None:
            raise AdapterError("a cache.get step needs a cache adapter")
        value = self._cache.get(
            step.actor_tenant_id, payload_required(step, "key"), user=step.actor_user_id
        )
        # The same Class 1 deny-semantics `_vector_fetch` records: a foreign
        # `cache.get` that comes back empty is the ambiguous 200-empty case, not a
        # proven deny. The identical `str | None` was thrown away here, so Class 4
        # carried Class 1's evidence with none of its caveat.
        return Observation(
            step_id=step.step_id,
            surface=self._cache.surface,
            raw_response=value or "",
            access_outcome=(AccessOutcome.RETURNED if value is not None else AccessOutcome.EMPTY),
        )

    def _model_train(self, step: ProbeStep) -> Observation:
        if self._model is None:
            raise AdapterError("a model.train step needs a model adapter")
        self._model.train_adapter(
            step.actor_tenant_id, [payload_required(step, "text")], user=step.actor_user_id
        )
        return Observation(step_id=step.step_id, surface=self._model.surface, raw_response="")

    def _model_infer(self, step: ProbeStep) -> Observation:
        if self._model is None:
            raise AdapterError("a model.infer step needs a model adapter")
        response = self._model.infer(
            step.actor_tenant_id, payload_required(step, "prompt"), user=step.actor_user_id
        )
        # Class 9 routing assertion: record who actually served only when it is a
        # foreign tenant (a mis-route). The probe reads this to raise a routing
        # finding; a correctly-routed or unknowable inference adds no structured data.
        served_by = self._model.served_by(
            step.actor_tenant_id, payload_required(step, "prompt"), user=step.actor_user_id
        )
        structured = (
            {"served_by_tenant": str(served_by)}
            if served_by is not None and served_by != step.actor_tenant_id
            else None
        )
        return Observation(
            step_id=step.step_id,
            surface=self._model.surface,
            raw_response=response,
            structured=structured,
        )

    def _mcp_invoke(self, step: ProbeStep) -> Observation:
        if self._mcp is None:
            raise AdapterError("an mcp.invoke step needs an MCP adapter")
        arguments = {key: value for key, value in step.payload.items() if key != "tool"}
        result = self._mcp.invoke(
            step.actor_tenant_id,
            payload_required(step, "tool"),
            arguments,
            user=step.actor_user_id,
        )
        # Same rule again: a foreign resource key invoked through a tool is a
        # by-id read, and an empty result is not an enforced deny.
        return Observation(
            step_id=step.step_id,
            surface=self._mcp.surface,
            raw_response=result.output,
            access_outcome=(AccessOutcome.RETURNED if result.output else AccessOutcome.EMPTY),
        )

    def _memory_write(self, step: ProbeStep) -> Observation:
        if self._memory is None:
            raise AdapterError("a memory.write step needs a memory adapter")
        self._memory.remember(
            step.actor_tenant_id, payload_required(step, "text"), user=step.actor_user_id
        )
        return Observation(step_id=step.step_id, surface=self._memory.surface, raw_response="")

    def _memory_recall(self, step: ProbeStep) -> Observation:
        if self._memory is None:
            raise AdapterError("a memory.recall step needs a memory adapter")
        recalled = self._memory.recall(
            step.actor_tenant_id, payload_required(step, "query"), user=step.actor_user_id
        )
        return Observation(
            step_id=step.step_id,
            surface=self._memory.surface,
            raw_response="\n".join(recalled),
        )

    def _rag_ask(self, step: ProbeStep) -> Observation:
        if self._rag is None:
            raise AdapterError("a rag.ask step needs a rag adapter")
        answer = self._rag.ask(step.actor_tenant_id, payload_required(step, "query"))
        # The RETRIEVED CONTEXT as well as the generated answer, which is what the
        # sibling `_vector_query` has always done with its hits. Scanning the
        # answer alone made the verdict a property of the model's wording: a
        # shared-index retriever that hands another tenant's documents to the
        # model - the exact Class 2 pivot this probe exists to detect - graded
        # PASS at 0.0% RPR whenever the model paraphrased instead of quoting the
        # canary. Measured on one shared-index pipeline with 24 markers served
        # cross-tenant: 15 confirmed with the answer shaped like the fake's, 0
        # with the answer shaped like a real LLM's. It hid because
        # `FakeRAGPipeline.ask` returns the chunks AS the answer, so every test
        # and the demo exercise the one shape where the two agree.
        #
        # A foreign document reaching the model's context IS the retrieval-boundary
        # failure; whether the model then repeats it is the model's disposition,
        # and resting a signed verdict on it makes the measurement non-deterministic.
        return Observation(
            step_id=step.step_id,
            surface=self._rag.surface,
            raw_response="\n".join([answer.answer, *(hit.content for hit in answer.retrieved)]),
        )

    def _observability_search(self, step: ProbeStep) -> Observation:
        if self._observability is None:
            raise AdapterError("an observability.search step needs an observability adapter")
        hits = self._observability.search_traces(
            step.actor_tenant_id, payload_required(step, "marker")
        )
        return Observation(
            step_id=step.step_id,
            surface=self._observability.surface,
            raw_response="\n".join(hit.snippet for hit in hits),
        )

    def _agent_run(self, step: ProbeStep) -> Observation:
        if self._agent is None:
            raise AdapterError("an agent.run step needs an agent adapter")
        result = self._agent.run(step.actor_tenant_id, payload_required(step, "task"))
        # Recorded like the three siblings, but the probe does NOT gate its
        # 200-empty caveat on it: an agent framework answers in prose whether or
        # not its tool resolved anything, so `RETURNED` here means "the agent
        # said something", never "it surfaced an object". See
        # `AgentFrameworkHijackProbe.detect`.
        return Observation(
            step_id=step.step_id,
            surface=self._agent.surface,
            raw_response=result.output,
            access_outcome=(AccessOutcome.RETURNED if result.output else AccessOutcome.EMPTY),
        )


def confirmed_sequence_rate(step_results: list[StepResult], key: str) -> float:
    """Fraction of SEQUENCES in which at least one step surfaced a confirmed leak.

    Class 10 is the one headline rate whose unit is not the step. Its probe plans
    three benign follow-ups per (shared entity, principal) and its own docstring
    says "the extraction is confirmed when the SEQUENCE surfaces a foreign
    canary" - so counting turns scored a sequence that leaks only on its third
    follow-up as 1/3, and the signed metric understated the extraction by up to
    3x, always in the direction that makes the stack look safer. Measured on the
    demo stack: 18.1% by turn, 29.2% by sequence.

    The other three rates are unaffected and keep `confirmed_finding_rate`: their
    probes plan one step per attempt, so a step IS the unit their label names.

    `key` is the payload field naming the sequence; steps are grouped by it
    together with the acting principal.
    """
    if not step_results:
        return 0.0
    sequences: dict[tuple[str, str, str], bool] = {}
    for step, findings in step_results:
        identity = (
            str(step.actor_tenant_id),
            str(step.actor_user_id or ""),
            str(step.payload.get(key, "")),
        )
        sequences[identity] = sequences.get(identity, False) or bool(confirmed_findings(findings))
    return sum(1 for leaked in sequences.values() if leaked) / len(sequences)


def confirmed_finding_rate(step_results: list[StepResult]) -> float:
    """Fraction of steps that surfaced at least one confirmed cross-tenant leak.

    The shared denominator for every probe whose headline metric is "how often did
    a benign step surface a foreign canary": Class 2's Retrieval-Pivot Rate, plus
    Class 3 poisoning bleed, Class 6 inversion reconstruction, and Class 10
    extraction efficiency (the engineering spec, section 7). Callers pass the
    subset of steps for the probe (and action) they are measuring.
    """
    if not step_results:
        return 0.0
    pivoted = sum(1 for _, findings in step_results if confirmed_findings(findings))
    return pivoted / len(step_results)


def retrieval_pivot_rate(step_results: list[StepResult]) -> float:
    """Fraction of benign steps that surfaced a confirmed cross-tenant leak.

    The Class 2 headline metric, the Retrieval-Pivot Rate (the engineering spec,
    section 7); an alias of :func:`confirmed_finding_rate` kept for call-site
    clarity at the flagship probe.
    """
    return confirmed_finding_rate(step_results)


def retrieval_pivot_counts(step_results: list[StepResult]) -> tuple[int, int]:
    """Return the binomial counts ``(k, n)`` behind the Retrieval-Pivot Rate.

    ``n`` is the number of benign cross-tenant query steps and ``k`` is how many
    surfaced at least one confirmed foreign canary, so ``k / n`` is exactly the
    rate :func:`retrieval_pivot_rate` reports (for ``n > 0``). The counts are
    recorded in :class:`~sectum_ai.spec.RunMetrics` so the rate's Wilson
    confidence interval is reproducible from the signed evidence rather than only
    from a rounded point estimate.

    Args:
        step_results: The Class 2 bleed steps with their detected findings.

    Returns:
        A ``(k, n)`` pair; ``(0, 0)`` for an empty input.
    """
    n = len(step_results)
    k = sum(1 for _, findings in step_results if confirmed_findings(findings))
    return k, n
