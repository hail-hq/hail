"""Call flow graph rules. Pure functions: no database, no network."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn

MAX_NODES = 10
MAX_RING_TARGETS = 5
RING_SECONDS = (10, 60)
# Ring nodes, `detect`, the caller number and recording stay refused until
# the call runtime runs them.
RING_NODES_ENABLED = False
DETECT_ENABLED = False
SHOW_CALLER_NUMBER_ENABLED = False
FLOW_RECORDING_ENABLED = False
NOT_AVAILABLE_YET = "This step is not available yet."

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
        if src and dst and src.kind == "start" and dst.kind == "agent":
            return dst.agent_id
    return None


def is_plain_agent_flow(flow: FlowIn) -> bool:
    """Just `start -> agent` with every setting at its default."""
    if flow.show_caller_number or flow.recording_enabled or flow.language != "en":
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
            errs.append(FlowError(k, "Choose an agent for this step."))
    elif node.agent_id is not None:
        errs.append(FlowError(k, "Only an agent step can have an agent."))
    if node.kind == "ring":
        if not RING_NODES_ENABLED:
            errs.append(FlowError(k, NOT_AVAILABLE_YET))
        if not 1 <= len(node.targets) <= MAX_RING_TARGETS:
            errs.append(FlowError(k, "A ring step needs between 1 and 5 people."))
        lo, hi = RING_SECONDS
        if node.ring_seconds is not None and not lo <= node.ring_seconds <= hi:
            errs.append(
                FlowError(k, f"Ring time must be between {lo} and {hi} seconds.")
            )
        if node.answer_check == "detect" and not DETECT_ENABLED:
            errs.append(FlowError(k, NOT_AVAILABLE_YET))
    else:
        if node.targets:
            errs.append(FlowError(k, "Only a ring step can have people to ring."))
        if node.ring_seconds is not None:
            errs.append(FlowError(k, "Only a ring step can have a ring time."))
        if node.answer_check is not None:
            errs.append(FlowError(k, "Only a ring step can have an answer check."))
    return errs


def _edge_errors(flow: FlowIn, nodes: dict[str, FlowNodeIn]) -> list[FlowError]:
    errs: list[FlowError] = []
    for e in flow.edges:
        src, dst = nodes.get(e.from_key), nodes.get(e.to_key)
        if src is None:
            errs.append(
                FlowError(None, "An arrow starts at a step that does not exist.")
            )
            continue
        if dst is None:
            errs.append(
                FlowError(src.key, "An arrow leads to a step that does not exist.")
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
                msg = "A ring step the agent hands over to cannot lead anywhere."
            elif src.kind == "end":
                msg = "The end step cannot lead anywhere."
            else:
                msg = "This step cannot have this kind of arrow."
            errs.append(FlowError(src.key, msg))
        if e.kind == "handover" and dst.kind != "ring":
            errs.append(FlowError(src.key, "A handover must lead to a ring step."))
        if dst.kind == "start":
            errs.append(FlowError(dst.key, "No step can lead back to the start."))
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

    def visit(key: str) -> None:
        state[key] = 1
        reached.add(key)
        for nxt in out[key]:
            if state.get(nxt) == 1:
                cyclic.add(nxt)
            elif nxt not in state:
                visit(nxt)
        state[key] = 2

    for s in starts:
        if s not in state:
            visit(s)
    for key in nodes:
        if key not in reached:
            if key not in state:
                visit(key)
            errs.append(FlowError(key, "This step cannot be reached from the start."))
    for key in sorted(cyclic):
        errs.append(FlowError(key, "This step leads back to an earlier step."))
    return errs


def _ring_parent_errors(flow: FlowIn, nodes: dict[str, FlowNodeIn]) -> list[FlowError]:
    errs: list[FlowError] = []
    for key, node in nodes.items():
        if node.kind != "ring":
            continue
        parents = [e for e in flow.edges if e.to_key == key]
        if any(e.kind == "handover" for e in parents) and len(parents) > 1:
            errs.append(
                FlowError(
                    key,
                    "A ring step the agent hands over to cannot have another way in.",
                )
            )
    return errs


def check_graph(flow: FlowIn) -> list[FlowError]:
    """Every rule of the flow model. Returns all errors, not only the first."""
    errs: list[FlowError] = []
    if len(flow.nodes) > MAX_NODES:
        errs.append(FlowError(None, "A flow can have at most 10 steps."))
    counts = Counter(n.key for n in flow.nodes)
    for key, count in counts.items():
        if count > 1:
            errs.append(FlowError(key, "Two steps have the same name."))
    nodes = {n.key: n for n in flow.nodes}
    starts = [n for n in flow.nodes if n.kind == "start"]
    if len(starts) != 1:
        errs.append(FlowError(None, "This flow needs exactly one start."))
    for s in starts:
        n_out = sum(1 for e in flow.edges if e.from_key == s.key)
        if n_out != 1:
            errs.append(FlowError(s.key, "The start needs exactly one arrow out."))
    for node in flow.nodes:
        errs.extend(_node_errors(node))
        handovers = sum(
            1 for e in flow.edges if e.from_key == node.key and e.kind == "handover"
        )
        if handovers > 1:
            errs.append(FlowError(node.key, "A step can hand over to only one ring."))
        for kind in ("no_answer", "failed", "next"):
            if (
                sum(1 for e in flow.edges if e.from_key == node.key and e.kind == kind)
                > 1
            ):
                errs.append(
                    FlowError(node.key, "A step can have only one arrow of each kind.")
                )
    errs.extend(_edge_errors(flow, nodes))
    errs.extend(_ring_parent_errors(flow, nodes))
    errs.extend(_cycle_and_reach_errors(flow, nodes))
    if flow.show_caller_number and not SHOW_CALLER_NUMBER_ENABLED:
        errs.append(FlowError(None, NOT_AVAILABLE_YET))
    if flow.recording_enabled and not FLOW_RECORDING_ENABLED:
        errs.append(FlowError(None, NOT_AVAILABLE_YET))
    return errs
