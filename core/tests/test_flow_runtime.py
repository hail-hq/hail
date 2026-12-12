"""The call flow snapshot a live call walks (hailhq.core.flow_runtime)."""

from __future__ import annotations

import json
import uuid

from hailhq.core.call_flows import agent_flow
from hailhq.core.flow_runtime import (
    FlowSnapshot,
    first_step,
    handover_ring,
    next_step,
    snapshot_of,
)
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn

AGENT = uuid.UUID("11111111-1111-1111-1111-111111111111")
CONTACT = "22222222-2222-2222-2222-222222222222"
MEMBER = "member:33333333-3333-3333-3333-333333333333"


def _ring(key: str = "ring", targets=(CONTACT, MEMBER)) -> FlowNodeIn:
    return FlowNodeIn(
        key=key,
        kind="ring",
        ring_seconds=25,
        answer_check="press_1",
        targets=list(targets),
    )


def ring_my_phone() -> FlowIn:
    """Template 2: ``start -> ring``, ``no_answer -> end``."""
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            _ring(),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="no_answer"),
        ],
    )


def ai_then_phone() -> FlowIn:
    """Template 3: ``start -> agent``, ``handover -> ring``."""
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="desk", kind="agent", agent_id=AGENT),
            _ring("people"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="desk", kind="next"),
            FlowEdgeIn(from_key="desk", to_key="people", kind="handover"),
        ],
        language="de",
        show_caller_number=True,
        recording_enabled=True,
    )


def phone_then_ai() -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            _ring(),
            FlowNodeIn(key="desk", kind="agent", agent_id=AGENT),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="desk", kind="no_answer"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="failed"),
        ],
    )


def test_snapshot_round_trip():
    for flow in (agent_flow(AGENT), ring_my_phone(), ai_then_phone(), phone_then_ai()):
        snap = snapshot_of(flow, version=7)
        meta = json.loads(json.dumps(snap.to_meta()))
        assert FlowSnapshot.from_meta(meta) == snap
    snap = snapshot_of(ai_then_phone(), version=3)
    assert snap.version == 3
    assert snap.language == "de"
    assert snap.show_caller_number is True
    assert snap.recording_enabled is True
    assert snap.nodes["people"].targets == (CONTACT, MEMBER)


def test_first_step_each_template():
    assert first_step(snapshot_of(agent_flow(AGENT), version=1)).kind == "agent"
    assert first_step(snapshot_of(agent_flow(AGENT), version=1)).agent_id == AGENT
    ring = first_step(snapshot_of(ring_my_phone(), version=1))
    assert (ring.kind, ring.ring_kind, ring.ring_seconds) == ("ring", "forward", 25)
    assert ring.answer_check == "press_1"
    desk = first_step(snapshot_of(ai_then_phone(), version=1))
    assert (desk.key, desk.kind) == ("desk", "agent")


def test_next_step_follows_edges():
    snap = snapshot_of(phone_then_ai(), version=1)
    assert next_step(snap, "ring", "no_answer").key == "desk"
    assert next_step(snap, "ring", "failed").kind == "end"


def test_next_step_missing_edge_is_hang_up():
    snap = snapshot_of(ring_my_phone(), version=1)
    assert next_step(snap, "ring", "no_answer").kind == "end"
    assert next_step(snap, "ring", "failed") is None


def test_handover_ring_of_agent():
    snap = snapshot_of(ai_then_phone(), version=1)
    ring = handover_ring(snap, "desk")
    assert ring is not None
    assert ring.ring_kind == "handover"
    assert ring.targets == (CONTACT, MEMBER)
    assert handover_ring(snapshot_of(agent_flow(AGENT), version=1), "agent") is None
