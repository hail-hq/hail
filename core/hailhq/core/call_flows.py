"""Call flows: the graph rules, storage, and inbound registration.

The graph rules (``check_graph``, ``can_answer``...) are pure functions. The
storage functions below take a session; the caller holds the org lock and
commits.
"""

import logging
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from hailhq.core import inbound_routing
from hailhq.core.config import SELF_HOSTED_ORG_ID
from hailhq.core.contact_ids import contact_wire_id, parse_contact_id
from hailhq.core.db import org_lock
from hailhq.core.handover import pbx_extension, resolve_people
from hailhq.core.livekit import LiveKitClient
from hailhq.core.models import (
    Agent,
    CallFlow,
    CallFlowEdge,
    CallFlowNode,
    CallFlowTarget,
    Contact,
    OrgClosure,
    PhoneNumber,
)
from hailhq.core.phone_checks import verified_phones
from hailhq.core.schemas import (
    FlowEdgeIn,
    FlowIn,
    FlowNodeIn,
    FlowNodeOut,
    FlowOut,
    PendingCallFlow,
)
from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_NODES = 10
MAX_RING_TARGETS = 5
# A ring that forwards the call (no agent hands over to it) rings one
# person; a handover ring rings up to MAX_RING_TARGETS.
MAX_FORWARD_TARGETS = 1
RING_SECONDS = (10, 60)
# How long a person who picked up has to press 1 (``answer_check:
# press_1``), counted from the end of the first prompt, so the time does not
# shrink with a long caller number or a slow language.
ANSWER_KEY_SECONDS = 10
# After pickup the prompt waits for the person to speak (their "hello", or
# any sound from their phone), at most this long: a phone still on its way
# to the ear would miss the start of the prompt.
ANSWER_PICKUP_SECONDS = 2
# The most the recording notice and the first prompt may take after that
# before the time to press starts. A pickup waits at most the sum
# (``ANSWER_WAIT_SECONDS``); the dial hold's pickup window covers it.
ANSWER_PROMPT_SECONDS = 15
ANSWER_WAIT_SECONDS = ANSWER_PICKUP_SECONDS + ANSWER_PROMPT_SECONDS + ANSWER_KEY_SECONDS
# `detect` stays refused until its measurement meets the bar (the call
# flows runbook).
RING_NODES_ENABLED = True
DETECT_ENABLED = False
FLOW_RECORDING_ENABLED = True
# The carriers (``PhoneNumber.provider``) that showed the caller's number on
# a forwarded leg in a real test call (see the call flows runbook). A flow's
# ``show_caller_number`` is saved on every number; at dial time a number on
# any other carrier shows the Hail number.
CALLER_NUMBER_CARRIERS: frozenset[str] = frozenset()
NOT_AVAILABLE_YET = "This step is not available yet. Remove it for now."
NOT_AVAILABLE_YET_SETTING = "This setting is not available yet. Turn it off for now."
MAX_EDGES = 30

# Edge kinds each node kind may send out. A ring's set depends on its kind.
_OUT_KINDS = {
    "start": {"next"},
    "agent": {"handover"},
    "end": set(),
}
_FORWARD_RING_OUT = {"no_answer", "failed"}


@dataclass(frozen=True)
class FlowError:
    key: str | None
    msg: str
    # The step's field the rule is about (``ring_seconds``), when it is one
    # field: the 422 names it in ``loc`` so a client marks that field.
    field: str | None = None


def ring_kind(flow: FlowIn, key: str) -> Literal["handover", "forward"]:
    """A ring is a handover ring when any parent edge is `handover`."""
    if any(e.to_key == key and e.kind == "handover" for e in flow.edges):
        return "handover"
    return "forward"


def start_agent(flow: FlowIn) -> UUID | None:
    """The agent of the `start -> agent` edge, if there is one."""
    nodes = {n.key: n for n in flow.nodes}
    for e in flow.edges:
        src, dst = nodes.get(e.from_key), nodes.get(e.to_key)
        if (
            src
            and dst
            and src.kind == "start"
            and dst.kind == "agent"
            and e.kind == "next"
        ):
            return dst.agent_id
    return None


def is_plain_agent_flow(flow: FlowIn) -> bool:
    """Just `start -> agent` with recording at its default. The language
    is not read: only ring step lines use it, and this flow has none."""
    # show_caller_number is not read either: only forward rings use it.
    if flow.recording_enabled:
        return False
    if len(flow.nodes) != 2 or len(flow.edges) != 1:
        return False
    kinds = Counter(n.kind for n in flow.nodes)
    if kinds != Counter({"start": 1, "agent": 1}):
        return False
    edge = flow.edges[0]
    nodes = {n.key: n.kind for n in flow.nodes}
    return (
        edge.kind == "next"
        and nodes.get(edge.from_key) == "start"
        and nodes.get(edge.to_key) == "agent"
    )


def can_answer(flow: FlowIn, live_agents: set[UUID], dialable_rings: set[str]) -> bool:
    """Some path from `start` reaches a live agent or a dialable forward ring.

    A path stops at an `agent` node with no live agent.
    """
    nodes = {n.key: n for n in flow.nodes}
    out: dict[str, list[FlowEdgeIn]] = defaultdict(list)
    for e in flow.edges:
        out[e.from_key].append(e)
    stack = [n.key for n in flow.nodes if n.kind == "start"]
    seen: set[str] = set()
    while stack:
        key = stack.pop()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        node = nodes[key]
        if node.kind == "agent":
            if node.agent_id in live_agents:
                return True
            continue
        if node.kind == "ring":
            if ring_kind(flow, key) == "handover":
                continue
            if key in dialable_rings:
                return True
        stack.extend(e.to_key for e in out[key])
    return False


def _node_errors(node: FlowNodeIn) -> list[FlowError]:
    errs: list[FlowError] = []
    k = node.key
    if node.kind == "agent":
        if node.agent_id is None:
            errs.append(
                FlowError(k, "This agent step has no agent. Choose one.", "agent_id")
            )
    elif node.agent_id is not None:
        errs.append(
            FlowError(
                k,
                "Only an agent step can have an agent. Remove it from this step.",
                "agent_id",
            )
        )
    if node.kind == "ring":
        if not RING_NODES_ENABLED:
            errs.append(FlowError(k, NOT_AVAILABLE_YET))
        if not 1 <= len(node.targets) <= MAX_RING_TARGETS:
            errs.append(
                FlowError(
                    k,
                    "A ring step needs between 1 and 5 people. Add or remove people.",
                    "targets",
                )
            )
        lo, hi = RING_SECONDS
        if node.ring_seconds is None:
            # The database refuses a ring step without one.
            errs.append(
                FlowError(k, "A ring step needs a ring time. Set one.", "ring_seconds")
            )
        elif not lo <= node.ring_seconds <= hi:
            errs.append(
                FlowError(
                    k,
                    f"Ring time must be between {lo} and {hi} seconds. Change it.",
                    "ring_seconds",
                )
            )
        if node.answer_check == "detect" and not DETECT_ENABLED:
            errs.append(FlowError(k, NOT_AVAILABLE_YET, "answer_check"))
    else:
        if node.targets:
            errs.append(
                FlowError(
                    k,
                    "Only a ring step can have people to ring. Remove them from this step.",
                    "targets",
                )
            )
        if node.ring_seconds is not None:
            errs.append(
                FlowError(
                    k,
                    "Only a ring step can have a ring time. Remove it from this step.",
                    "ring_seconds",
                )
            )
        if node.answer_check is not None:
            errs.append(
                FlowError(
                    k,
                    "Only a ring step can have an answer check. Remove it from this step.",
                    "answer_check",
                )
            )
    return errs


def _edge_errors(flow: FlowIn, nodes: dict[str, FlowNodeIn]) -> list[FlowError]:
    errs: list[FlowError] = []
    for e in flow.edges:
        src, dst = nodes.get(e.from_key), nodes.get(e.to_key)
        if src is None:
            errs.append(
                FlowError(
                    None,
                    "An arrow starts at a step that does not exist. Remove the arrow or add the step.",
                )
            )
            continue
        if dst is None:
            errs.append(
                FlowError(
                    src.key,
                    "An arrow leads to a step that does not exist. Remove the arrow or add the step.",
                )
            )
            continue
        if src.kind == "ring":
            allowed = (
                set() if ring_kind(flow, src.key) == "handover" else _FORWARD_RING_OUT
            )
        else:
            allowed = _OUT_KINDS[src.kind]
        if e.kind not in allowed:
            if src.kind == "ring" and not allowed:
                msg = "A ring step the agent hands over to cannot lead anywhere. Remove its arrow."
            elif src.kind == "end":
                msg = "The end step cannot lead anywhere. Remove its arrow."
            else:
                msg = "This step cannot have this kind of arrow. Use a different kind."
            errs.append(FlowError(src.key, msg))
        if e.kind == "handover" and dst.kind != "ring":
            errs.append(
                FlowError(
                    src.key,
                    "A handover must lead to a ring step. Point it at a ring step.",
                )
            )
        if dst.kind == "start":
            errs.append(
                FlowError(
                    dst.key, "No step can lead back to the start. Remove the arrow."
                )
            )
    return errs


def _cycle_and_reach_errors(
    flow: FlowIn, nodes: dict[str, FlowNodeIn]
) -> list[FlowError]:
    errs: list[FlowError] = []
    out: dict[str, list[str]] = defaultdict(list)
    for e in flow.edges:
        if e.from_key in nodes and e.to_key in nodes:
            out[e.from_key].append(e.to_key)
    starts = [n.key for n in flow.nodes if n.kind == "start"]
    reached: set[str] = set()
    state: dict[str, int] = {}
    cyclic: set[str] = set()

    def visit(root: str) -> None:
        # Iterative depth-first walk: a long chain must not hit the recursion limit.
        state[root] = 1
        reached.add(root)
        stack = [(root, iter(out[root]))]
        while stack:
            key, it = stack[-1]
            for nxt in it:
                if state.get(nxt) == 1:
                    cyclic.add(nxt)
                elif nxt not in state:
                    state[nxt] = 1
                    reached.add(nxt)
                    stack.append((nxt, iter(out[nxt])))
                    break
            else:
                state[key] = 2
                stack.pop()

    for s in starts:
        if s not in state:
            visit(s)
    # Walked again below only to find loops: what those walks reach is
    # still unreachable from the start.
    from_start = set(reached)
    for key in nodes:
        if key not in from_start:
            if key not in state:
                visit(key)
            errs.append(
                FlowError(
                    key,
                    "This step cannot be reached from the start. Connect it or remove it.",
                )
            )
    for key in sorted(cyclic):
        errs.append(
            FlowError(
                key,
                "This step leads back to an earlier step. Remove one arrow in the loop.",
            )
        )
    return errs


def _ring_parent_errors(flow: FlowIn, nodes: dict[str, FlowNodeIn]) -> list[FlowError]:
    errs: list[FlowError] = []
    for key, node in nodes.items():
        if node.kind != "ring":
            continue
        parents = [e for e in flow.edges if e.to_key == key]
        handover = any(e.kind == "handover" for e in parents)
        if handover and len(parents) > 1:
            errs.append(
                FlowError(
                    key,
                    "A ring step the agent hands over to cannot have another way in. Remove the other arrow into it.",
                )
            )
        if not handover and len(node.targets) > MAX_FORWARD_TARGETS:
            errs.append(
                FlowError(
                    key,
                    "A ring step that forwards the call rings one person. Keep one, or ring the others from an agent's handover.",
                    "targets",
                )
            )
    return errs


def check_graph(flow: FlowIn) -> list[FlowError]:
    """Every rule of the flow model. Returns all errors, not only the first."""
    errs: list[FlowError] = []
    if len(flow.nodes) > MAX_NODES:
        # Return early: the other rules scan the lists and need bounded input.
        return [FlowError(None, "A flow can have at most 10 steps. Remove some.")]
    if len(flow.edges) > MAX_EDGES:
        return [FlowError(None, "This flow has too many arrows. Remove some.")]
    counts = Counter(n.key for n in flow.nodes)
    for key, count in counts.items():
        if count > 1:
            errs.append(FlowError(key, "Two steps have the same name. Rename one."))
    nodes = {n.key: n for n in flow.nodes}
    starts = [n for n in flow.nodes if n.kind == "start"]
    if len(starts) != 1:
        errs.append(
            FlowError(None, "This flow needs exactly one start. Keep one start step.")
        )
    for s in starts:
        n_out = sum(1 for e in flow.edges if e.from_key == s.key)
        if n_out != 1:
            errs.append(
                FlowError(s.key, "The start needs exactly one arrow out. Keep one.")
            )
    for node in flow.nodes:
        errs.extend(_node_errors(node))
        handovers = sum(
            1 for e in flow.edges if e.from_key == node.key and e.kind == "handover"
        )
        if handovers > 1:
            errs.append(
                FlowError(
                    node.key,
                    "A step can hand over to only one ring. Remove one handover.",
                )
            )
        for kind in ("no_answer", "failed", "next"):
            if (
                sum(1 for e in flow.edges if e.from_key == node.key and e.kind == kind)
                > 1
            ):
                errs.append(
                    FlowError(
                        node.key,
                        "A step can have only one arrow of each kind. Remove the extra one.",
                    )
                )
    errs.extend(_edge_errors(flow, nodes))
    errs.extend(_ring_parent_errors(flow, nodes))
    errs.extend(_cycle_and_reach_errors(flow, nodes))
    if flow.recording_enabled and not FLOW_RECORDING_ENABLED:
        errs.append(FlowError(None, NOT_AVAILABLE_YET_SETTING))
    return errs


def flow_without_missing(
    flow: FlowIn, agents: set[UUID], people: set[str]
) -> FlowIn | None:
    """The flow without the agents not in ``agents`` and the people not in
    ``people`` (wire ids): for a flow saved before its number exists, which
    they can leave meanwhile. A ring step keeps its other people. One with
    nobody left goes, and the step a call that rings nobody goes to takes its
    place. An agent step goes with its agent, and a call that gets there ends, as on a
    number's own flow. None when nothing that answers is left."""
    nodes: dict[str, FlowNodeIn] = {}
    gone: set[str] = set()
    for node in flow.nodes:
        if node.kind == "agent" and node.agent_id not in agents:
            gone.add(node.key)
        elif node.kind == "ring":
            left = [t for t in node.targets if _wire_or_none(t) in people]
            if left:
                nodes[node.key] = node.model_copy(update={"targets": left})
            else:
                gone.add(node.key)
        else:
            nodes[node.key] = node
    if not gone:
        return flow.model_copy(update={"nodes": list(nodes.values())})
    # As a call leaves a ring with nobody to ring: ``failed``, else
    # ``no_answer``.
    after = {
        e.from_key: e.to_key
        for kind in ("no_answer", "failed")
        for e in flow.edges
        if e.kind == kind
    }

    def lands(key: str) -> str | None:
        seen: set[str] = set()
        while key in gone and key not in seen:
            seen.add(key)
            key = after.get(key, "")
        return key if key in nodes else None

    edges = [
        e.model_copy(update={"to_key": to})
        for e in flow.edges
        if e.from_key in nodes and (to := lands(e.to_key)) is not None
    ]
    # What nothing leads to any more goes too.
    reached: set[str] = set()
    todo = [n.key for n in flow.nodes if n.kind == "start"]
    while todo:
        key = todo.pop()
        if key not in reached:
            reached.add(key)
            todo.extend(e.to_key for e in edges if e.from_key == key)
    kept = [n for k, n in nodes.items() if k in reached]
    if not any(n.kind in ("agent", "ring") for n in kept):
        return None
    return flow.model_copy(
        update={"nodes": kept, "edges": [e for e in edges if e.from_key in reached]}
    )


def _wire_or_none(wire: str) -> str | None:
    try:
        return contact_wire_id(*parse_contact_id(wire))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Storage and inbound registration.
# ---------------------------------------------------------------------------

DEFAULT_ANSWER_CHECK = "press_1"
BAD_TARGET_ID = (
    "A person to ring has an unknown id. Choose them again from your contacts."
)
FOREIGN_TARGET = (
    "A person to ring is not in your workspace. Choose them again from your contacts."
)
FOREIGN_AGENT = "This agent is not in your workspace. Choose another agent."
MISSING_STEP = (
    "An arrow leads to a step that does not exist. Remove the arrow or add the step."
)
DUPLICATE_KEY = "Two steps have the same name. Rename one."
DUPLICATE_TARGET = "This ring step lists the same person twice. Remove one."


class FlowSaveError(ValueError):
    """``replace_flow`` refused the flow before writing anything. ``key`` is
    the step it is about, or None; ``field`` is that step's field, as in
    :class:`FlowError`. Routes answer 422."""

    def __init__(self, key: str | None, msg: str, field: str | None = None) -> None:
        super().__init__(msg)
        self.key = key
        self.msg = msg
        self.field = field


class InboundNotConfigured(Exception):
    """The number's registration must change, but this server has no
    LiveKit settings. Routes answer 503."""

    def __init__(self) -> None:
        super().__init__("inbound calls are not configured on this server")


def agent_flow(agent_id: UUID) -> FlowIn:
    """Template 1, "AI agent answers": ``start -> agent``."""
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="agent", kind="agent", agent_id=agent_id),
        ],
        edges=[FlowEdgeIn(from_key="start", to_key="agent", kind="next")],
    )


def with_agent(flow: FlowIn, agent_id: UUID) -> FlowIn:
    """A plain agent flow (:func:`is_plain_agent_flow`) with another agent.
    The step names, the layout and the flow's settings stay, so the
    console's drawing and settings still match."""
    return FlowIn(
        nodes=[
            FlowNodeIn(
                key=n.key,
                kind=n.kind,
                agent_id=agent_id if n.kind == "agent" else None,
            )
            for n in flow.nodes
        ],
        edges=[
            FlowEdgeIn(from_key=e.from_key, to_key=e.to_key, kind=e.kind)
            for e in flow.edges
        ],
        layout=flow.layout,
        show_caller_number=flow.show_caller_number,
        recording_enabled=flow.recording_enabled,
        language=flow.language,
    )


def _parse_target(key: str, wire: str) -> tuple[Literal["contact", "member"], UUID]:
    try:
        return parse_contact_id(wire)
    except ValueError as exc:
        raise FlowSaveError(key, BAD_TARGET_ID, "targets") from exc


async def check_flow_ids(db: AsyncSession, org_id: UUID, flow: FlowIn) -> None:
    """What :func:`replace_flow` checks before it writes, for a flow whose
    number does not exist yet. Raises :class:`FlowSaveError`."""
    await _check_flow_ids(db, org_id, flow, _parsed_targets(flow))


def _parsed_targets(
    flow: FlowIn,
) -> dict[str, list[tuple[Literal["contact", "member"], UUID]]]:
    return {n.key: [_parse_target(n.key, w) for w in n.targets] for n in flow.nodes}


async def _check_flow_ids(
    db: AsyncSession,
    org_id: UUID | None,
    flow: FlowIn,
    targets: dict[str, list[tuple[Literal["contact", "member"], UUID]]],
) -> None:
    """Refuse duplicate step names, a person listed twice on one ring step,
    edges to missing steps, and agents or people outside the workspace.
    Writes nothing."""
    counts = Counter(n.key for n in flow.nodes)
    for key, count in counts.items():
        if count > 1:
            raise FlowSaveError(key, DUPLICATE_KEY)
    for key, parsed in targets.items():
        # Parsed ids, so the same id written two ways still counts as one.
        if len(set(parsed)) != len(parsed):
            raise FlowSaveError(key, DUPLICATE_TARGET, "targets")
    for e in flow.edges:
        if e.from_key not in counts or e.to_key not in counts:
            raise FlowSaveError(
                e.from_key if e.from_key in counts else None, MISSING_STEP
            )
    agent_ids = {n.agent_id for n in flow.nodes if n.agent_id is not None}
    owned = await _owned_agents(db, org_id, agent_ids) if org_id is not None else set()
    for node in flow.nodes:
        if node.agent_id is not None and node.agent_id not in owned:
            raise FlowSaveError(node.key, FOREIGN_AGENT, "agent_id")
    wires = {
        key: [contact_wire_id(kind, value) for kind, value in parsed]
        for key, parsed in targets.items()
    }
    all_wires = [w for ws in wires.values() for w in ws]
    people = (
        await resolve_people(db, org_id, all_wires)
        if all_wires and org_id is not None
        else {}
    )
    for node in flow.nodes:
        if any(w not in people for w in wires[node.key]):
            raise FlowSaveError(node.key, FOREIGN_TARGET, "targets")


async def _owned_agents(
    db: AsyncSession, org_id: UUID, agent_ids: set[UUID]
) -> set[UUID]:
    if not agent_ids:
        return set()
    return set(
        await db.scalars(
            select(Agent.id).where(
                Agent.id.in_(agent_ids), Agent.organization_id == org_id
            )
        )
    )


async def fitting_flows(
    db: AsyncSession, org_id: UUID, flows: Sequence[FlowIn]
) -> list[FlowIn | None]:
    """Each flow saved before its number exists, without the agents and
    people that left the workspace since (:func:`flow_without_missing`)."""
    nodes = [n for flow in flows for n in flow.nodes]
    agents = await _owned_agents(
        db, org_id, {n.agent_id for n in nodes if n.agent_id is not None}
    )
    wires = [t for n in nodes for t in n.targets]
    people = set(await resolve_people(db, org_id, wires)) if wires else set()
    return [flow_without_missing(flow, agents, people) for flow in flows]


async def pending_flows(
    db: AsyncSession, org_id: UUID, flows: Sequence[FlowIn]
) -> list[PendingCallFlow | None]:
    """Each flow saved for a number Hail buys later, as :func:`load_flow`
    shows a number's own: who is skipped until their phone is confirmed, and
    which agent is paused."""
    fitting = await fitting_flows(db, org_id, flows)
    nodes = [n for flow in fitting if flow is not None for n in flow.nodes]
    wires = [t for n in nodes for t in n.targets]
    dialable = (
        set(await dialable_targets(db, org_id, wires, extensions=False))
        if wires
        else set()
    )
    paused = await _paused_agents(
        db, {n.agent_id for n in nodes if n.agent_id is not None}
    )
    return [
        flow
        and PendingCallFlow(
            nodes=[
                FlowNodeOut(
                    **n.model_dump(),
                    needs_targets=n.kind == "ring" and dialable.isdisjoint(n.targets),
                    skipped_targets=[t for t in n.targets if t not in dialable],
                    agent_paused=n.agent_id in paused,
                )
                for n in flow.nodes
            ],
            **flow.model_dump(exclude={"nodes"}),
        )
        for flow in fitting
    ]


async def _paused_agents(db: AsyncSession, agent_ids: set[UUID]) -> set[UUID]:
    if not agent_ids:
        return set()
    return set(
        await db.scalars(
            select(Agent.id).where(Agent.id.in_(agent_ids), Agent.status == "paused")
        )
    )


async def replace_flow(db: AsyncSession, number: PhoneNumber, flow: FlowIn) -> CallFlow:
    """Write ``flow`` as the number's whole flow: version 1 on create, +1 on
    each save. Also writes ``number.voice_agent_id``.

    The caller holds the org lock, compared the version and ran
    ``check_graph``. Before anything is written, raises
    :class:`FlowSaveError` on a duplicate step name, an edge to a missing
    step, a malformed target id, or an agent, contact or member outside the
    number's workspace."""
    targets = _parsed_targets(flow)
    await _check_flow_ids(db, number.organization_id, flow, targets)

    row = (
        await db.execute(
            select(CallFlow)
            .where(CallFlow.phone_number_id == number.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        row = CallFlow(
            organization_id=number.organization_id,
            phone_number_id=number.id,
            version=1,
        )
        db.add(row)
    else:
        # The database cascade removes the edges and targets.
        await db.execute(delete(CallFlowNode).where(CallFlowNode.flow_id == row.id))
        row.version += 1
        row.updated_at = datetime.now(UTC)
    row.layout = flow.layout
    row.show_caller_number = flow.show_caller_number
    row.recording_enabled = flow.recording_enabled
    row.language = flow.language
    await db.flush()

    node_ids: dict[str, UUID] = {}
    for node in flow.nodes:
        node_id = uuid4()
        node_ids[node.key] = node_id
        db.add(
            CallFlowNode(
                id=node_id,
                flow_id=row.id,
                key=node.key,
                kind=node.kind,
                agent_id=node.agent_id,
                ring_seconds=node.ring_seconds,
                answer_check=(
                    node.answer_check or DEFAULT_ANSWER_CHECK
                    if node.kind == "ring"
                    else node.answer_check
                ),
            )
        )
    await db.flush()
    for e in flow.edges:
        db.add(
            CallFlowEdge(
                flow_id=row.id,
                from_id=node_ids[e.from_key],
                to_id=node_ids[e.to_key],
                kind=e.kind,
            )
        )
    for key, parsed in targets.items():
        for position, (kind, value) in enumerate(parsed):
            db.add(
                CallFlowTarget(
                    node_id=node_ids[key],
                    contact_id=value if kind == "contact" else None,
                    user_id=value if kind == "member" else None,
                    position=position,
                )
            )
    number.voice_agent_id = start_agent(flow)
    await db.flush()
    return row


async def delete_flow(db: AsyncSession, number: PhoneNumber) -> bool:
    """Remove the number's flow and its agent. True when there was one.
    The flow row leaves the session too, so no stale copy is read later."""
    result = await db.execute(
        delete(CallFlow).where(CallFlow.phone_number_id == number.id)
    )
    for obj in list(db.identity_map.values()):
        if isinstance(obj, CallFlow) and obj.phone_number_id == number.id and obj in db:
            db.expunge(obj)
    number.voice_agent_id = None
    await db.flush()
    return bool(result.rowcount)


async def dialable_targets(
    db: AsyncSession,
    organization_id: UUID,
    wire_ids: Iterable[str],
    *,
    extensions: bool,
) -> list[str]:
    """The targets Hail can ring, in input order: the person is a contact or
    member of the workspace, and their current phone has a verified, not
    stopped check. With ``extensions`` (a handover ring on a phone system
    number), a contact with only a phone system extension counts too: its
    phone system passed its own check. A forward ring, or a number that is
    not on a phone system, cannot ring an extension."""
    wires = list(wire_ids)
    people = await resolve_people(db, organization_id, wires)
    phones = {p.phone_e164 for p in people.values() if p.phone_e164}
    checked = await verified_phones(db, organization_id, phones)
    kept: list[str] = []
    for wire in wires:
        try:
            person = people.get(contact_wire_id(*parse_contact_id(wire)))
        except ValueError:
            continue
        if person is None:
            continue
        if person.phone_e164:
            if person.phone_e164 in checked:
                kept.append(wire)
        elif extensions and pbx_extension(person.extension):
            kept.append(wire)
    return kept


async def load_flow(db: AsyncSession, number_id: UUID) -> FlowOut | None:
    """The number's flow, or None. Nodes come sorted by key, edges by their
    step, kind and target step; targets keep their order. A ring step lists the
    targets Hail cannot ring now in ``skipped_targets``, and has
    ``needs_targets`` when that is all of them. An agent step whose agent is
    paused has ``agent_paused``."""
    row = (
        await db.execute(
            select(CallFlow)
            .where(CallFlow.phone_number_id == number_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    # populate_existing: the database clears a deleted agent's id.
    nodes = (
        (
            await db.execute(
                select(CallFlowNode)
                .where(CallFlowNode.flow_id == row.id)
                .order_by(CallFlowNode.key)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    keys = {n.id: n.key for n in nodes}
    paused = await _paused_agents(
        db, {n.agent_id for n in nodes if n.agent_id is not None}
    )
    edges = (
        (await db.execute(select(CallFlowEdge).where(CallFlowEdge.flow_id == row.id)))
        .scalars()
        .all()
    )
    wires: dict[UUID, list[str]] = defaultdict(list)
    if keys:
        for t in (
            await db.execute(
                select(CallFlowTarget)
                .where(CallFlowTarget.node_id.in_(keys))
                .order_by(CallFlowTarget.node_id, CallFlowTarget.position)
            )
        ).scalars():
            wires[t.node_id].append(
                contact_wire_id("contact", t.contact_id)
                if t.contact_id is not None
                else contact_wire_id("member", t.user_id)
            )
    every = [w for ws in wires.values() for w in ws]
    phones_only = set(
        await dialable_targets(db, row.organization_id, every, extensions=False)
    )
    # A handover ring on a phone system number may ring an extension; any
    # other ring rings phone numbers only.
    pbx = (
        await db.scalar(
            select(PhoneNumber.sip_connection_id).where(PhoneNumber.id == number_id)
        )
        is not None
    )
    handover = {keys[e.to_id] for e in edges if e.kind == "handover"}
    with_extensions = (
        set(await dialable_targets(db, row.organization_id, every, extensions=True))
        if pbx and handover
        else phones_only
    )

    def _dialable(n: CallFlowNode) -> set[str]:
        return with_extensions if n.key in handover else phones_only

    return FlowOut(
        nodes=[
            FlowNodeOut(
                key=n.key,
                kind=n.kind,
                agent_id=n.agent_id,
                ring_seconds=n.ring_seconds,
                answer_check=n.answer_check,
                targets=wires[n.id],
                needs_targets=n.kind == "ring"
                and not any(w in _dialable(n) for w in wires[n.id]),
                skipped_targets=[w for w in wires[n.id] if w not in _dialable(n)],
                agent_paused=n.agent_id in paused,
            )
            for n in nodes
        ],
        edges=sorted(
            (
                FlowEdgeIn(from_key=keys[e.from_id], to_key=keys[e.to_id], kind=e.kind)
                for e in edges
            ),
            key=lambda e: (e.from_key, e.kind, e.to_key),
        ),
        layout=row.layout,
        show_caller_number=row.show_caller_number,
        recording_enabled=row.recording_enabled,
        language=row.language,
        version=row.version,
    )


async def flow_can_answer(
    db: AsyncSession, number: PhoneNumber, *, without_agent: UUID | None = None
) -> bool:
    """The number's flow, as stored now, can answer a call. An agent step
    can answer while its agent row exists. ``without_agent`` counts that
    agent as gone: an agent delete asks this before it deletes."""
    flow = await load_flow(db, number.id)
    if flow is None:
        return False
    agent_ids = {n.agent_id for n in flow.nodes if n.agent_id is not None}
    agent_ids.discard(without_agent)
    live: set[UUID] = set()
    if agent_ids:
        live = set(
            (
                await db.execute(
                    select(Agent.id).where(
                        Agent.id.in_(agent_ids),
                        Agent.organization_id == number.organization_id,
                    )
                )
            ).scalars()
        )
    rings = {n.key for n in flow.nodes if n.kind == "ring" and not n.needs_targets}
    return can_answer(flow, live, rings)


async def _org_closed(db: AsyncSession, organization_id: UUID | None) -> bool:
    """Same rule as ``retention.org_is_closed`` (retention imports this
    module, so the two conditions are repeated): closed by now, and the
    self-hosted org is never closed."""
    if organization_id is None:
        return False
    found = await db.execute(
        select(OrgClosure.organization_id).where(
            OrgClosure.organization_id == organization_id,
            OrgClosure.organization_id != SELF_HOSTED_ORG_ID,
            OrgClosure.closed_at <= datetime.now(UTC),
        )
    )
    return found.first() is not None


async def refresh_registration(
    db: AsyncSession,
    lk: LiveKitClient | None,
    number: PhoneNumber,
    *,
    allow_register: bool = True,
) -> None:
    """Register the number for inbound calls while its flow can answer,
    else unregister it. ``lk`` may be None only when nothing changes: else
    this raises :class:`InboundNotConfigured`.
    :class:`inbound_routing.InboundRoutingError` passes through.

    It never registers a number when ``allow_register`` is False (a re-check
    after an erasure or a purge only takes answering away) or when the
    number's workspace is closed (its release may have been refused). It
    still unregisters."""
    want = await flow_can_answer(db, number)
    if want == (number.inbound_registered_at is not None):
        return
    if want and (not allow_register or await _org_closed(db, number.organization_id)):
        return
    if lk is None:
        raise InboundNotConfigured()
    if want:
        await inbound_routing.register(db, lk, number)
    else:
        await inbound_routing.unregister(db, lk, number)


@asynccontextmanager
async def undo_registration_on_error(
    db: AsyncSession,
    lk: LiveKitClient | None,
    number: PhoneNumber,
    *,
    was_registered: bool,
) -> AsyncIterator[None]:
    """Wrap the work after :func:`refresh_registration` up to its commit.

    The carrier and LiveKit step runs before the commit. If that work fails,
    the row rolls back while the carrier keeps the new state. This puts the
    carrier back, then re-raises. ``was_registered`` is the row's state
    before the refresh."""
    number_id = number.id
    did = (number.inbound_registered_at is not None) != was_registered
    try:
        yield
    except Exception:
        await db.rollback()
        if did and lk is not None:
            await _undo_registration(db, lk, number_id, registered=not was_registered)
        raise


async def _undo_registration(
    db: AsyncSession, lk: LiveKitClient, number_id: UUID, *, registered: bool
) -> None:
    """Undo a carrier step whose row change rolled back: ``registered`` is
    what the step did. Under the workspace lock, and only while the row
    still shows the old state (a save in between wins). Best effort: logs
    a failure."""
    try:
        number = await db.get(PhoneNumber, number_id, populate_existing=True)
        if number is None:
            return
        if number.organization_id is not None:
            await org_lock(db, number.organization_id)
            await db.refresh(number)
        if (number.inbound_registered_at is not None) == registered:
            return  # A later save already made the row match the carrier.
        if registered:
            # The step registered: take it off again. The row says
            # unregistered, so tell unregister it is registered.
            number.inbound_registered_at = datetime.now(UTC)
            await inbound_routing.unregister(db, lk, number)
        else:
            number.inbound_registered_at = None
            await inbound_routing.register(db, lk, number)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.warning(
            "number %s: could not undo the inbound registration after a failed save",
            number_id,
            exc_info=True,
        )


async def numbers_using(
    db: AsyncSession,
    *,
    organization_id: UUID,
    agent_id: UUID | None = None,
    contact_id: UUID | None = None,
    user_id: UUID | None = None,
    phone_e164: str | None = None,
) -> list[UUID]:
    """Ids of the workspace's numbers whose flow uses the agent, the
    contact, the member, or a person with that phone.

    Call it before deleting an agent or a contact: the database then clears
    the node's agent and removes the contact's targets, so nothing matches
    after."""
    found: set[UUID] = set()
    base = (
        select(CallFlow.phone_number_id)
        .join(CallFlowNode, CallFlowNode.flow_id == CallFlow.id)
        .where(CallFlow.organization_id == organization_id)
    )
    with_targets = base.join(CallFlowTarget, CallFlowTarget.node_id == CallFlowNode.id)
    if agent_id is not None:
        found.update(
            (await db.execute(base.where(CallFlowNode.agent_id == agent_id))).scalars()
        )
    if contact_id is not None:
        found.update(
            (
                await db.execute(
                    with_targets.where(CallFlowTarget.contact_id == contact_id)
                )
            ).scalars()
        )
    if user_id is not None:
        found.update(
            (
                await db.execute(with_targets.where(CallFlowTarget.user_id == user_id))
            ).scalars()
        )
    if phone_e164 is not None:
        rows = (
            await db.execute(
                with_targets.add_columns(
                    CallFlowTarget.contact_id, CallFlowTarget.user_id
                )
            )
        ).all()
        uses = [
            (
                number_id,
                (
                    contact_wire_id("contact", cid)
                    if cid is not None
                    else contact_wire_id("member", uid)
                ),
            )
            for number_id, cid, uid in rows
        ]
        people = await resolve_people(db, organization_id, [w for _, w in uses])
        for number_id, wire in uses:
            person = people.get(wire)
            if person is not None and person.phone_e164 == phone_e164:
                found.add(number_id)
    return sorted(found)


async def refresh_number_ids(
    db: AsyncSession,
    lk: LiveKitClient | None,
    number_ids: Iterable[UUID],
    *,
    allow_register: bool = True,
) -> list[UUID]:
    """:func:`refresh_registration` for each number, in id order, with
    ``allow_register``. Returns the ids whose carrier or LiveKit step
    failed.

    Commits per number: the carrier and LiveKit work is done once it
    returns, so a later failure must not roll it back. It first commits the
    caller's pending work (and so ends the caller's transaction and its
    locks). Each number is checked under its workspace lock, held until
    that number's commit, so a flow save or routing change in between is
    seen, never undone. A failed number (a carrier, LiveKit or database
    error) is rolled back, logged and skipped; the others go on.
    :class:`InboundNotConfigured` is raised at once (it hits every number
    the same way); numbers before it stay committed."""
    ids = sorted(set(number_ids))
    failed: list[UUID] = []
    if not ids:
        return failed
    await db.commit()
    for number_id in ids:
        try:
            number = await db.get(PhoneNumber, number_id, populate_existing=True)
            if number is None:
                continue
            if number.organization_id is not None:
                await org_lock(db, number.organization_id)
                # Read again under the lock: a save may have committed meanwhile.
                await db.refresh(number)
            await refresh_registration(db, lk, number, allow_register=allow_register)
            await db.commit()
        except InboundNotConfigured:
            raise
        except Exception as exc:
            # Rollback expires the row: read nothing from it after.
            await db.rollback()
            stage = (
                exc.stage
                if isinstance(exc, inbound_routing.InboundRoutingError)
                else None
            )
            logger.warning(
                "number %s: inbound registration refresh failed stage=%s",
                number_id,
                stage,
                exc_info=True,
            )
            failed.append(number_id)
    return failed


async def numbers_targeting(
    db: AsyncSession, *where: ColumnElement[bool]
) -> list[UUID]:
    """Ids of numbers in any workspace whose flow rings a target matching
    ``where``: conditions on :class:`CallFlowTarget` or on the target's
    :class:`Contact`. For changes that span workspaces (a member's phone is
    on the user, shared by every workspace) or many contacts at once (a
    DSAR erasure). Call it before a delete."""
    rows = await db.execute(
        select(CallFlow.phone_number_id)
        .join(CallFlowNode, CallFlowNode.flow_id == CallFlow.id)
        .join(CallFlowTarget, CallFlowTarget.node_id == CallFlowNode.id)
        .outerjoin(Contact, Contact.id == CallFlowTarget.contact_id)
        .where(*where)
        .distinct()
    )
    return sorted(rows.scalars())


async def registered_numbers(
    db: AsyncSession, number_ids: Iterable[UUID]
) -> list[UUID]:
    """The numbers among ``number_ids`` registered for inbound calls now.
    A re-check after a delete only takes answering away, so it need not
    look at the others. It must still pass ``allow_register=False``: a
    number can be unregistered between this read and its re-check."""
    ids = set(number_ids)
    if not ids:
        return []
    rows = await db.execute(
        select(PhoneNumber.id).where(
            PhoneNumber.id.in_(ids), PhoneNumber.inbound_registered_at.is_not(None)
        )
    )
    return sorted(rows.scalars())


async def recheck_numbers(
    db: AsyncSession,
    lk: LiveKitClient | None,
    number_ids: Iterable[UUID],
    *,
    allow_register: bool = True,
) -> None:
    """:func:`refresh_number_ids` for work that must not fail on it (a
    contact edit, a stopped check, an erasure): logs the numbers it could
    not update and a server without LiveKit settings, never raises for
    them. The voicebot re-checks every target at call time. An erasure or
    a purge passes ``allow_register=False``."""
    ids = sorted(set(number_ids))
    try:
        failed = await refresh_number_ids(db, lk, ids, allow_register=allow_register)
    except InboundNotConfigured:
        # Ends the transaction, and with it the workspace lock it took.
        await db.rollback()
        logger.warning(
            "%d numbers not re-checked for inbound calls: no LiveKit settings",
            len(ids),
        )
        return
    if failed:
        logger.warning(
            "%d numbers failed their inbound re-check: %s",
            len(failed),
            ", ".join(str(i) for i in failed),
        )
