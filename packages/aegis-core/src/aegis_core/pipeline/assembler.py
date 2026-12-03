"""PipelineAssembler — compiles a LangGraph StateGraph from ordered PipelineNode lists.

This is the only module in aegis-core that imports langgraph directly.
"""

from __future__ import annotations

import operator
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from aegis_core.pipeline.nodes import ExecuteNode
from aegis_core.pipeline.protocol import PipelineNode
from aegis_core.pipeline.state import APPROVAL_LABEL, RunEvent, RunState, RunStateDelta
from aegis_core.providers.models import Message, UsageInfo
from aegis_core.providers.protocol import ModelProvider

# ---------------------------------------------------------------------------
# Streaming capability
# ---------------------------------------------------------------------------


class StreamCapability(StrEnum):
    """Compile-time streaming capability for a route (PROJECT_SPEC D12).

    ``TRUE_STREAMING`` — all egress guards are incremental; the server can
    forward chunks to the client as they arrive.

    ``BUFFERED`` — at least one egress guard is non-incremental; the server
    must complete the full response before egress scanning, then replay it as
    OpenAI SSE frames.
    """

    TRUE_STREAMING = "true_streaming"
    BUFFERED = "buffered"


def _compute_stream_capability(egress_nodes: list[PipelineNode]) -> StreamCapability:
    """Return TRUE_STREAMING only when every egress node explicitly reports it.

    Fail-safe: an egress node that does not declare ``stream_capability``
    (e.g. a transformation node such as PII unmasking) cannot run on the
    true-streaming path, where only incremental guards see the output — so
    the route buffers and the node runs over the complete response.
    """
    for node in egress_nodes:
        cap = getattr(node, "stream_capability", "buffered")
        if cap != "true_streaming":
            return StreamCapability.BUFFERED
    return StreamCapability.TRUE_STREAMING


def _collect_incremental_guards(egress_nodes: list[PipelineNode]) -> list[Any]:
    """Flatten all IncrementalGuardrail instances out of egress GuardNodes."""
    from aegis_core.guardrails.incremental import IncrementalGuardrail

    guards: list[Any] = []
    for node in egress_nodes:
        node_guards = getattr(node, "guards", None)
        if node_guards is not None:
            guards.extend(g for g in node_guards if isinstance(g, IncrementalGuardrail))
    return guards


# ---------------------------------------------------------------------------
# LangGraph state schema
# ---------------------------------------------------------------------------


def _merge_labels(current: dict[str, str], update: dict[str, str]) -> dict[str, str]:
    return {**(current or {}), **(update or {})}


class _PipelineStateDict(TypedDict):
    run_id: str
    route: str
    messages: list[dict[str, str]]
    principal: str | None
    # Merged, not replaced: several packs write labels (classification,
    # content, …) and one must not erase another's.
    labels: Annotated[dict[str, str], _merge_labels]
    mask_map: dict[str, str]
    events: Annotated[list[dict[str, Any]], operator.add]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost: float
    response: str | None
    status: str


# ---------------------------------------------------------------------------
# Conversion helpers
# ---------------------------------------------------------------------------


def _state_to_run_state(s: _PipelineStateDict) -> RunState:
    return RunState(
        run_id=s["run_id"],
        route=s["route"],
        messages=[Message(role=m["role"], content=m["content"]) for m in s["messages"]],
        principal=s.get("principal"),
        labels=dict(s.get("labels") or {}),
        mask_map=dict(s.get("mask_map") or {}),
        usage=UsageInfo(
            prompt_tokens=s.get("prompt_tokens") or 0,
            completion_tokens=s.get("completion_tokens") or 0,
            total_tokens=s.get("total_tokens") or 0,
            cost=float(s.get("cost") or 0.0),
        ),
        response=s.get("response"),
        status=s.get("status") or "running",
    )


def _delta_to_partial(node_name: str, stage: str, delta: RunStateDelta) -> dict[str, Any]:
    result: dict[str, Any] = {}
    new_events: list[dict[str, Any]] = []

    if delta.labels is not None:
        result["labels"] = delta.labels
    if delta.mask_map is not None:
        result["mask_map"] = delta.mask_map
    if delta.messages is not None:
        result["messages"] = [{"role": m.role, "content": m.content} for m in delta.messages]
    if delta.response is not None:
        result["response"] = delta.response
    if delta.status is not None:
        result["status"] = delta.status
    if delta.usage is not None:
        result["prompt_tokens"] = delta.usage.prompt_tokens
        result["completion_tokens"] = delta.usage.completion_tokens
        result["total_tokens"] = delta.usage.total_tokens
        result["cost"] = delta.usage.cost
    if delta.events:
        new_events.extend(e.to_dict() for e in delta.events)

    result["events"] = new_events
    return result


# ---------------------------------------------------------------------------
# Node wrapper
# ---------------------------------------------------------------------------


def _make_short_circuit_router(next_node: str) -> Callable[[_PipelineStateDict], str]:
    """Return a conditional-edge router that goes to END when blocked, paused, or denied."""

    def _router(state: _PipelineStateDict) -> str:
        if state.get("status") in ("blocked", "paused", "denied"):
            return END
        return next_node

    return _router


def _end_data(status: str | None, started: float) -> dict[str, Any]:
    """``node_end`` payload: how long the node took, and the status it set."""
    data: dict[str, Any] = {"duration_ms": round((time.perf_counter() - started) * 1000, 2)}
    if status:
        data["status"] = status
    return data


def _wrap_node(node: PipelineNode, stage: str) -> Callable[..., Any]:
    """Wrap a PipelineNode in a LangGraph-compatible async function."""

    async def _fn(state: _PipelineStateDict) -> dict[str, Any]:
        start_evt: dict[str, Any] = {
            "stage": stage,
            "node": node.name,
            "event_type": "node_start",
            "data": {},
        }
        run_state = _state_to_run_state(state)
        started = time.perf_counter()
        delta = await node.run(run_state)
        end_evt: dict[str, Any] = {
            "stage": stage,
            "node": node.name,
            "event_type": "node_end",
            "data": _end_data(delta.status, started),
        }
        partial = _delta_to_partial(node.name, stage, delta)
        partial["events"] = [start_evt, *partial.get("events", []), end_evt]

        if delta.status == "paused":
            # interrupt() raises GraphInterrupt on first call (state saved by checkpointer).
            # On resume, it returns the decision dict passed via Command(resume=...).
            # interrupt() raises before this node's partial update is saved, so the
            # verdict that caused the pause travels in the interrupt payload —
            # otherwise a paused run would carry no record of *why* it paused.
            decision: object = interrupt(
                {
                    "requires_approval": True,
                    "run_id": state["run_id"],
                    "events": partial["events"],
                }
            )
            # ── Reached only after resume ──────────────────────────────────
            if isinstance(decision, dict) and decision.get("decision") == "denied":
                partial["status"] = "denied"
                partial["events"] = [
                    *partial.get("events", []),
                    {
                        "stage": stage,
                        "node": node.name,
                        "event_type": "verdict",
                        "data": {
                            "verdict": "denied",
                            "guard": node.name,
                            "reason": "run denied by reviewer",
                        },
                    },
                ]
            elif getattr(node, "rerun_on_approval", False):
                # The node paused *before* doing its work (e.g. a tool call awaiting
                # sign-off): run it again with the approval visible so it proceeds.
                approved_state = _state_to_run_state(state)
                approved_state.labels = {**approved_state.labels, APPROVAL_LABEL: "approved"}
                started = time.perf_counter()
                rerun_delta = await node.run(approved_state)
                rerun = _delta_to_partial(node.name, stage, rerun_delta)
                rerun["events"] = [
                    *partial["events"],
                    {
                        "stage": stage,
                        "node": node.name,
                        "event_type": "verdict",
                        "data": {
                            "verdict": "approved",
                            "guard": node.name,
                            "reason": "approved by reviewer",
                        },
                    },
                    *rerun.get("events", []),
                    {
                        "stage": stage,
                        "node": node.name,
                        "event_type": "node_end",
                        "data": _end_data(rerun_delta.status, started),
                    },
                ]
                rerun.setdefault("status", "running")
                partial = rerun
            else:
                # Approved — clear paused status so the pipeline continues.
                partial["status"] = "running"

        return partial

    _fn.__name__ = node.name
    return _fn


# ---------------------------------------------------------------------------
# Compiled pipeline
# ---------------------------------------------------------------------------


class CompiledPipeline:
    """A compiled LangGraph app ready to execute.

    Produced by :class:`PipelineAssembler`. Instances are cached per route
    and reused across requests.

    Attributes:
        stream_capability: Compile-time negotiated streaming mode
            (:class:`StreamCapability`).  Used by the server to decide
            whether to true-stream or buffer before emitting SSE.
    """

    def __init__(
        self,
        app: Any,
        route: str,
        node_names: list[str],
        stream_capability: StreamCapability = StreamCapability.BUFFERED,
        provider: ModelProvider | None = None,
        incremental_egress_guards: list[Any] | None = None,
        checkpointer: Any | None = None,
        ingress_nodes: list[PipelineNode] | None = None,
    ) -> None:
        self._app = app
        self.route = route
        self.node_names = node_names
        self.stream_capability = stream_capability
        self._provider = provider
        self._incremental_egress_guards: list[Any] = incremental_egress_guards or []
        self._checkpointer = checkpointer
        self._ingress_nodes: list[PipelineNode] = ingress_nodes or []

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_config(self, run_id: str) -> dict[str, Any] | None:
        """Return a LangGraph config dict with thread_id, or None if no checkpointer."""
        if self._checkpointer is None:
            return None
        return {"configurable": {"thread_id": run_id}}

    @staticmethod
    def _final_to_run_state(final: dict[str, Any], run_id: str) -> RunState:
        """Convert a LangGraph final-state dict to a RunState."""
        interrupt_value: dict[str, object] | None = None
        status = final.get("status") or "completed"

        events: list[dict[str, Any]] = list(final.get("events") or [])
        interrupts = final.get("__interrupt__")
        if interrupts:
            status = "paused"
            first = interrupts[0]
            raw = first.value if hasattr(first, "value") else {}
            interrupt_value = dict(raw) if isinstance(raw, dict) else {"value": raw}
            paused_events = interrupt_value.pop("events", None)
            if isinstance(paused_events, list):
                events.extend(paused_events)

        return RunState(
            run_id=final.get("run_id", run_id),
            route=final.get("route", ""),
            messages=[
                Message(role=m["role"], content=m["content"]) for m in final.get("messages") or []
            ],
            principal=final.get("principal"),
            labels=final.get("labels") or {},
            mask_map=final.get("mask_map") or {},
            events=[
                RunEvent(
                    stage=e["stage"],
                    node=e["node"],
                    event_type=e["event_type"],
                    data=e.get("data") or {},
                )
                for e in events
            ],
            usage=UsageInfo(
                prompt_tokens=final.get("prompt_tokens") or 0,
                completion_tokens=final.get("completion_tokens") or 0,
                total_tokens=final.get("total_tokens") or 0,
                cost=float(final.get("cost") or 0.0),
            ),
            response=final.get("response"),
            status=status,
            interrupt_value=interrupt_value,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(self, state: RunState) -> RunState:
        """Execute the compiled graph and return the final RunState."""
        initial: _PipelineStateDict = {
            "run_id": state.run_id,
            "route": state.route,
            "messages": [{"role": m.role, "content": m.content} for m in state.messages],
            "principal": state.principal,
            "labels": state.labels,
            "mask_map": state.mask_map,
            "events": [],
            "prompt_tokens": state.usage.prompt_tokens,
            "completion_tokens": state.usage.completion_tokens,
            "total_tokens": state.usage.total_tokens,
            "cost": state.usage.cost,
            "response": state.response,
            "status": state.status,
        }
        cfg = self._build_config(state.run_id)
        final: dict[str, Any] = (
            await self._app.ainvoke(initial, config=cfg)
            if cfg is not None
            else await self._app.ainvoke(initial)
        )
        return self._final_to_run_state(final, state.run_id)

    async def run_ingress(self, state: RunState) -> RunState:
        """Run only the ingress stage, outside the graph, and return the resulting state.

        Used by the true-streaming path, which calls the provider's ``stream()``
        itself but must still apply every ingress node first (masking, residency,
        budgets, …).  Stops at the first node that blocks or pauses.  A paused
        result here is *not* checkpointed — callers that need a resumable pause
        must re-run the request through :meth:`run`.
        """
        current = RunState(
            run_id=state.run_id,
            route=state.route,
            messages=list(state.messages),
            principal=state.principal,
            labels=dict(state.labels),
            mask_map=dict(state.mask_map),
            usage=state.usage,
            response=state.response,
            status=state.status,
        )
        for node in self._ingress_nodes:
            current.events.append(RunEvent("ingress", node.name, "node_start"))
            started = time.perf_counter()
            delta = await node.run(current)
            if delta.labels is not None:
                current.labels = _merge_labels(current.labels, delta.labels)
            if delta.mask_map is not None:
                current.mask_map = delta.mask_map
            if delta.messages is not None:
                current.messages = list(delta.messages)
            if delta.response is not None:
                current.response = delta.response
            if delta.usage is not None:
                current.usage = delta.usage
            if delta.events:
                current.events.extend(delta.events)
            if delta.status is not None:
                current.status = delta.status
            current.events.append(
                RunEvent("ingress", node.name, "node_end", _end_data(delta.status, started))
            )
            if current.status in ("blocked", "paused", "denied"):
                break
        return current

    async def resume(self, run_id: str, decision: dict[str, object]) -> RunState:
        """Resume a paused run with an approve/deny decision.

        Args:
            run_id: The run ID (must match the *thread_id* used in :meth:`run`).
            decision: Dict with at least ``{"decision": "approved" | "denied"}``.

        Returns:
            The final :class:`~aegis_core.pipeline.state.RunState` after resuming.

        Raises:
            RuntimeError: If the pipeline was compiled without a checkpointer.
        """
        if self._checkpointer is None:
            raise RuntimeError(
                "Cannot resume a run without a checkpointer. "
                "Compile the pipeline with a checkpointer via PipelineExecutor(checkpointer=...)."
            )
        cfg = self._build_config(run_id)
        final: dict[str, Any] = await self._app.ainvoke(Command(resume=decision), config=cfg)
        return self._final_to_run_state(final, run_id)


# ---------------------------------------------------------------------------
# Assembler
# ---------------------------------------------------------------------------


class PipelineAssembler:
    """Compiles a LangGraph StateGraph from ordered PipelineNode lists.

    Staged spine: ingress → execute → egress (PROJECT_SPEC §2b / D2).
    """

    def compile(
        self,
        ingress: list[PipelineNode] | None = None,
        execute: PipelineNode | None = None,
        egress: list[PipelineNode] | None = None,
        route: str = "default",
        provider: ModelProvider | None = None,
        custom_graph: Any | None = None,
        checkpointer: Any | None = None,
    ) -> CompiledPipeline:
        """Compile and return a :class:`CompiledPipeline`.

        Args:
            ingress: Nodes to run before the execute stage, in order.
            execute: Explicit execute node. If *None* and *provider* is given,
                an :class:`ExecuteNode` is created automatically.
            egress: Nodes to run after the execute stage, in order.
            route: Route identifier (stored on the compiled pipeline).
            provider: ModelProvider used when *execute* is not given.
            custom_graph: Pre-compiled LangGraph app (escape hatch, D2).
                When supplied, all other arguments except *route* are ignored.

        Returns:
            A :class:`CompiledPipeline` wrapping the compiled graph.
        """
        if custom_graph is not None:
            return CompiledPipeline(
                custom_graph,
                route=route,
                node_names=[],
                stream_capability=StreamCapability.BUFFERED,
            )

        ingress_nodes = ingress or []
        egress_nodes = egress or []

        # True streaming calls provider.stream() itself in place of the execute
        # stage, which is only equivalent for the plain ExecuteNode. A custom
        # execute node (e.g. the governed tool loop) must run, so it buffers.
        custom_execute = execute is not None
        if execute is None and provider is not None:
            execute = ExecuteNode(provider=provider)

        # Build ordered list: (node, stage_name)
        ordered: list[tuple[PipelineNode, str]] = []
        for n in ingress_nodes:
            ordered.append((n, "ingress"))
        if execute is not None:
            ordered.append((execute, "execute"))
        for n in egress_nodes:
            ordered.append((n, "egress"))

        if not ordered:
            raise ValueError(
                "PipelineAssembler.compile() requires at least one node. "
                "Supply a *provider*, an explicit *execute* node, or *ingress*/*egress* nodes."
            )

        graph: StateGraph = StateGraph(_PipelineStateDict)
        node_names: list[str] = []

        for node, stage in ordered:
            graph.add_node(node.name, _wrap_node(node, stage))
            node_names.append(node.name)

        # Chain: START → node_0 → (conditional) → node_1 → … → END
        # After each non-final node, short-circuit to END if blocked or paused.
        graph.add_edge(START, node_names[0])
        for i in range(len(node_names) - 1):
            graph.add_conditional_edges(
                node_names[i],
                _make_short_circuit_router(node_names[i + 1]),
            )
        graph.add_edge(node_names[-1], END)

        stream_cap = (
            StreamCapability.BUFFERED
            if custom_execute
            else _compute_stream_capability(egress_nodes)
        )
        inc_guards = (
            _collect_incremental_guards(egress_nodes)
            if stream_cap == StreamCapability.TRUE_STREAMING
            else []
        )

        compiled_app = (
            graph.compile(checkpointer=checkpointer)
            if checkpointer is not None
            else graph.compile()
        )
        return CompiledPipeline(
            compiled_app,
            route=route,
            node_names=node_names,
            stream_capability=stream_cap,
            provider=provider,
            incremental_egress_guards=inc_guards,
            checkpointer=checkpointer,
            ingress_nodes=ingress_nodes,
        )
