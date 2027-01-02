from itertools import pairwise
from uuid import uuid4

import pytest
from hailhq.core import call_flows
from hailhq.core.call_flows import (
    NOT_AVAILABLE_YET,
    can_answer,
    check_graph,
    is_plain_agent_flow,
    ring_kind,
    start_agent,
)
from hailhq.core.schemas import FlowEdgeIn, FlowIn, FlowNodeIn, FlowNodeOut
from pydantic import ValidationError

AGENT = uuid4()
TARGET = "member:" + str(uuid4())


def n(key, kind, **kw):
    if kind == "ring":
        kw.setdefault("targets", [TARGET])
        kw.setdefault("ring_seconds", 30)
    if kind == "agent":
        kw.setdefault("agent_id", AGENT)
    return FlowNodeIn(key=key, kind=kind, **kw)


def e(a, b, kind):
    return FlowEdgeIn(from_key=a, to_key=b, kind=kind)


def flow(nodes, edges, **kw):
    return FlowIn(nodes=nodes, edges=edges, **kw)


def t1():
    return flow([n("s", "start"), n("a", "agent")], [e("s", "a", "next")])


def t2():
    return flow(
        [n("s", "start"), n("r", "ring", ring_seconds=30), n("x", "end")],
        [e("s", "r", "next"), e("r", "x", "no_answer")],
    )


def t3():
    return flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring")],
        [e("s", "a", "next"), e("a", "r", "handover")],
    )


@pytest.fixture
def rings_on(monkeypatch):
    monkeypatch.setattr(call_flows, "RING_NODES_ENABLED", True)


def keys(f):
    return [(x.key, x.msg) for x in check_graph(f)]


def only(f, key):
    errs = check_graph(f)
    assert errs, "expected an error"
    assert key in [x.key for x in errs], errs
    for x in errs:
        assert x.msg and x.msg[0].isupper() and x.msg.endswith(".")
    return errs


def test_template_1_ok():
    assert check_graph(t1()) == []


def test_templates_ok_with_rings_on(rings_on):
    assert check_graph(t1()) == []
    assert check_graph(t2()) == []
    assert check_graph(t3()) == []


def test_no_start():
    f = flow([n("a", "agent")], [])
    only(f, None)


def test_two_starts():
    f = flow(
        [n("s", "start"), n("s2", "start"), n("a", "agent")],
        [e("s", "a", "next"), e("s2", "a", "next")],
    )
    assert "This flow needs exactly one start. Keep one start step." in [
        x.msg for x in only(f, None)
    ]


def test_start_zero_edges():
    f = flow([n("s", "start")], [])
    only(f, "s")


def test_start_two_edges():
    f = flow(
        [n("s", "start"), n("a", "agent"), n("x", "end")],
        [e("s", "a", "next"), e("s", "x", "next")],
    )
    only(f, "s")


def test_start_handover_edge(rings_on):
    f = flow([n("s", "start"), n("r", "ring")], [e("s", "r", "handover")])
    only(f, "s")


def test_agent_next_edge():
    f = flow(
        [n("s", "start"), n("a", "agent"), n("x", "end")],
        [e("s", "a", "next"), e("a", "x", "next")],
    )
    only(f, "a")


def test_two_handover_edges(rings_on):
    f = flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring"), n("r2", "ring")],
        [e("s", "a", "next"), e("a", "r", "handover"), e("a", "r2", "handover")],
    )
    only(f, "a")


def test_handover_to_non_ring():
    f = flow(
        [n("s", "start"), n("a", "agent"), n("x", "end")],
        [e("s", "a", "next"), e("a", "x", "handover")],
    )
    only(f, "a")


def test_end_with_edge():
    f = flow(
        [n("s", "start"), n("x", "end"), n("a", "agent")],
        [e("s", "x", "next"), e("x", "a", "next")],
    )
    only(f, "x")


def test_cycle(rings_on):
    f = flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring")],
        [e("s", "a", "next"), e("a", "r", "handover"), e("r", "a", "no_answer")],
    )
    msgs = [x.msg for x in only(f, "a")]
    assert "This step leads back to an earlier step." in msgs or any(
        "leads back" in m for m in msgs
    )


def test_cycle_forward_rings(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring"), n("r2", "ring")],
        [e("s", "r", "next"), e("r", "r2", "no_answer"), e("r2", "r", "failed")],
    )
    assert {"r"} == {x.key for x in check_graph(f) if "leads back" in x.msg}


def test_unreachable():
    f = flow([n("s", "start"), n("a", "agent"), n("x", "end")], [e("s", "a", "next")])
    errs = only(f, "x")
    assert any("cannot be reached" in x.msg for x in errs)


def test_unreachable_chain_reports_every_step(rings_on):
    f = flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring"), n("x", "end")],
        [e("s", "a", "next"), e("r", "x", "no_answer")],
    )
    unreached = sorted(x.key for x in check_graph(f) if "cannot be reached" in x.msg)
    assert unreached == ["r", "x"]


def test_eleven_nodes():
    nodes = [n("s", "start"), n("a", "agent")] + [n(f"x{i}", "end") for i in range(9)]
    f = flow(nodes, [e("s", "a", "next")])
    assert len(nodes) == 11
    assert None in [x.key for x in check_graph(f)]


def test_ten_nodes_not_too_many():
    nodes = [n("s", "start"), n("a", "agent")] + [n(f"x{i}", "end") for i in range(8)]
    f = flow(nodes, [e("s", "a", "next")])
    assert not any("at most" in x.msg for x in check_graph(f))


def test_ring_zero_targets(rings_on):
    f = flow([n("s", "start"), n("r", "ring", targets=[])], [e("s", "r", "next")])
    only(f, "r")


def test_ring_six_targets(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring", targets=[str(uuid4()) for _ in range(6)])],
        [e("s", "r", "next")],
    )
    only(f, "r")


@pytest.mark.parametrize("secs", [9, 61])
def test_ring_seconds_out_of_range(rings_on, secs):
    f = flow(
        [n("s", "start"), n("r", "ring", ring_seconds=secs)], [e("s", "r", "next")]
    )
    only(f, "r")
    # The rule names its field, so a client marks the ring time box.
    assert [x.field for x in check_graph(f)] == ["ring_seconds"]


def test_ring_needs_ring_seconds(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring", ring_seconds=None)], [e("s", "r", "next")]
    )
    assert keys(f) == [("r", "A ring step needs a ring time. Set one.")]
    assert [x.field for x in check_graph(f)] == ["ring_seconds"]


def test_handover_ring_outgoing_edge(rings_on):
    f = flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring"), n("x", "end")],
        [e("s", "a", "next"), e("a", "r", "handover"), e("r", "x", "no_answer")],
    )
    only(f, "r")


def test_ring_handover_and_forward_parent(rings_on):
    f = flow(
        [n("s", "start"), n("a", "agent"), n("r", "ring"), n("r0", "ring")],
        [
            e("s", "r0", "next"),
            e("r0", "a", "no_answer"),
            e("a", "r", "handover"),
            e("r0", "r", "failed"),
        ],
    )
    only(f, "r")


def test_forward_ring_wrong_edge_kind(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring"), n("x", "end")],
        [e("s", "r", "next"), e("r", "x", "next")],
    )
    only(f, "r")


def test_ring_allowed_by_default():
    assert check_graph(t2()) == []
    assert check_graph(t3()) == []


def test_forward_ring_two_targets_refused():
    f = flow(
        [n("s", "start"), n("r", "ring", targets=[TARGET, "member:x"]), n("x", "end")],
        [e("s", "r", "next"), e("r", "x", "no_answer")],
    )
    errs = only(f, "r")
    assert any("rings one person" in x.msg for x in errs)


def test_handover_ring_two_targets_allowed():
    f = flow(
        [
            n("s", "start"),
            n("a", "agent"),
            n("r", "ring", targets=[TARGET, "member:x"]),
        ],
        [e("s", "a", "next"), e("a", "r", "handover")],
    )
    assert check_graph(f) == []


def test_detect_refused(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring", answer_check="detect")],
        [e("s", "r", "next")],
    )
    assert ("r", NOT_AVAILABLE_YET) in keys(f)


def test_detect_allowed_when_on(rings_on, monkeypatch):
    monkeypatch.setattr(call_flows, "DETECT_ENABLED", True)
    f = flow(
        [n("s", "start"), n("r", "ring", answer_check="detect")],
        [e("s", "r", "next")],
    )
    assert check_graph(f) == []


def test_show_caller_number_allowed():
    # Saved on every number: at dial time an unlisted carrier shows the
    # Hail number (hailhq.core.forward_dial.caller_id).
    f = t1().model_copy(update={"show_caller_number": True})
    assert check_graph(f) == []


def test_default_is_true():
    assert FlowIn(nodes=[], edges=[]).show_caller_number is True


def test_recording_allowed():
    f = t1().model_copy(update={"recording_enabled": True})
    assert check_graph(f) == []


def test_both_settings_allowed():
    f = t1().model_copy(update={"show_caller_number": True, "recording_enabled": True})
    assert check_graph(f) == []


def test_unknown_edge_key():
    f = flow(
        [n("s", "start"), n("a", "agent")],
        [e("s", "a", "next"), e("a", "zz", "handover")],
    )
    only(f, "a")
    f2 = flow(
        [n("s", "start"), n("a", "agent")], [e("s", "a", "next"), e("zz", "a", "next")]
    )
    # The arrow's start is not a step, so the error names no step.
    assert [x.key for x in check_graph(f2)] == [None]


def test_duplicate_keys():
    f = flow([n("s", "start"), n("a", "agent"), n("a", "end")], [e("s", "a", "next")])
    only(f, "a")


def test_field_placement_errors(rings_on):
    f = flow(
        [
            n("s", "start", targets=["x"], ring_seconds=20),
            n("a", "agent", answer_check="press_1"),
            n("x", "end", agent_id=AGENT),
        ],
        [e("s", "a", "next")],
    )
    errs = check_graph(f)
    assert {"s", "a", "x"} <= {x.key for x in errs}


def test_agent_without_agent_id():
    f = flow(
        [n("s", "start"), FlowNodeIn(key="a", kind="agent")], [e("s", "a", "next")]
    )
    only(f, "a")


def test_unknown_language_is_validation_error():
    with pytest.raises(ValidationError):
        FlowIn(nodes=[], edges=[], language="xx")


def test_ring_kind(rings_on):
    assert ring_kind(t3(), "r") == "handover"
    assert ring_kind(t2(), "r") == "forward"


def test_start_agent():
    assert start_agent(t1()) == AGENT
    assert start_agent(t2()) is None


def test_start_agent_needs_a_next_arrow():
    f = flow([n("s", "start"), n("a", "agent")], [e("s", "a", "handover")])
    assert start_agent(f) is None


def test_ring_time_message_says_what_to_do(rings_on):
    f = flow([n("s", "start"), n("r", "ring", ring_seconds=5)], [e("s", "r", "next")])
    msgs = [x.msg for x in check_graph(f) if x.key == "r"]
    assert "Ring time must be between 10 and 60 seconds. Change it." in msgs


def test_edge_keys_are_bounded():
    with pytest.raises(ValidationError):
        FlowEdgeIn(from_key="s" * 65, to_key="a", kind="next")
    with pytest.raises(ValidationError):
        FlowEdgeIn(from_key="s", to_key="a" * 65, kind="next")


def test_unknown_fields_are_refused():
    with pytest.raises(ValidationError):
        FlowEdgeIn(from_key="s", to_key="a", kind="next", knd="next")
    with pytest.raises(ValidationError):
        FlowIn(nodes=[], edges=[], show_caller_numbr=True)
    with pytest.raises(ValidationError):
        FlowNodeIn(key="s", kind="start", agentid=str(AGENT))


def test_node_ignores_needs_targets_sent_back():
    """A GET body can be sent back as is: ``needs_targets`` is read only."""
    node = FlowNodeIn.model_validate(
        {"key": "s", "kind": "start", "needs_targets": True, "skipped_targets": []}
    )
    assert not {"needs_targets", "skipped_targets"} & node.model_dump().keys()
    out = FlowNodeOut.model_validate(
        {"key": "s", "kind": "start", "needs_targets": True, "skipped_targets": []}
    )
    assert out.needs_targets is True


def test_can_answer_agent():
    assert can_answer(t1(), {AGENT}, set()) is True
    assert can_answer(t1(), set(), set()) is False


def test_can_answer_end_only():
    f = flow([n("s", "start"), n("x", "end")], [e("s", "x", "next")])
    assert can_answer(f, {AGENT}, {"r"}) is False


def test_can_answer_ring():
    assert can_answer(t2(), set(), {"r"}) is True
    assert can_answer(t2(), set(), set()) is False


def test_can_answer_ring_falls_through_to_agent():
    f = flow(
        [n("s", "start"), n("r", "ring"), n("a", "agent")],
        [e("s", "r", "next"), e("r", "a", "no_answer")],
    )
    assert can_answer(f, {AGENT}, set()) is True
    assert can_answer(f, set(), set()) is False


def test_can_answer_stops_at_dead_agent():
    f = t3()
    assert can_answer(f, set(), {"r"}) is False


def test_plain_agent_flow():
    assert is_plain_agent_flow(t1()) is True


def test_plain_agent_flow_false_variants():
    assert is_plain_agent_flow(t3()) is False
    assert is_plain_agent_flow(t2()) is False
    assert (
        is_plain_agent_flow(t1().model_copy(update={"recording_enabled": True}))
        is False
    )
    # The caller number setting is read by forward rings only.
    for show in (True, False):
        flow = t1().model_copy(update={"show_caller_number": show})
        assert is_plain_agent_flow(flow) is True


def test_edge_into_start():
    f = flow(
        [n("s", "start"), n("a", "agent")],
        [e("s", "a", "next"), e("a", "s", "handover")],
    )
    assert "s" in [x.key for x in only(f, "s")]


def test_self_loop(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring")],
        [e("s", "r", "next"), e("r", "r", "no_answer")],
    )
    errs = check_graph(f)
    assert "r" in [x.key for x in errs if "leads back" in x.msg]


def test_duplicate_arrow_kind(rings_on):
    f = flow(
        [n("s", "start"), n("r", "ring"), n("x", "end"), n("y", "end")],
        [
            e("s", "r", "next"),
            e("r", "x", "no_answer"),
            e("r", "y", "no_answer"),
        ],
    )
    only(f, "r")


def test_long_chain_no_crash(rings_on):
    count = 2500
    nodes = [n("s", "start")] + [n(f"r{i}", "ring") for i in range(count)]
    edges = [e("s", "r0", "next")] + [
        e(f"r{i}", f"r{i + 1}", "no_answer") for i in range(count - 1)
    ]
    f = FlowIn.model_construct(
        nodes=nodes,
        edges=edges,
        layout={},
        show_caller_number=False,
        recording_enabled=False,
        language="en",
        version=None,
    )
    errs = check_graph(f)
    assert errs and errs[0].key is None


def test_long_chain_walk_is_iterative(rings_on, monkeypatch):
    monkeypatch.setattr(call_flows, "MAX_NODES", 5000)
    monkeypatch.setattr(call_flows, "MAX_EDGES", 5000)
    count = 2500
    nodes = [n("s", "start")] + [n(f"r{i}", "ring") for i in range(count)]
    edges = [e("s", "r0", "next")] + [
        e(f"r{i}", f"r{i + 1}", "no_answer") for i in range(count - 1)
    ]
    f = FlowIn.model_construct(
        nodes=nodes,
        edges=edges,
        layout={},
        show_caller_number=False,
        recording_enabled=False,
        language="en",
        version=None,
    )
    assert check_graph(f) == []


def test_input_size_limits():
    with pytest.raises(ValidationError):
        FlowIn(nodes=[n("s", "start")] * 65, edges=[])
    with pytest.raises(ValidationError):
        FlowIn(nodes=[], edges=[e("a", "b", "next")] * 257)
    with pytest.raises(ValidationError):
        FlowNodeIn(key="r", kind="ring", targets=["t"] * 33)
    with pytest.raises(ValidationError, match="layout is too large"):
        FlowIn(nodes=[], edges=[], layout={"x": "a" * 40000})
    assert FlowIn(nodes=[], edges=[], layout={"x": "a" * 1000}).layout


OTHER = "member:" + str(uuid4())


def _left(found) -> tuple | None:
    """The steps with who is on them, and the arrows."""
    return found and (
        {node.key: node.targets or node.agent_id for node in found.nodes},
        {(edge.from_key, edge.to_key, edge.kind) for edge in found.edges},
    )


def _phone_first(*rings):
    """Each ring after the one before on no answer, then the agent."""
    keys = [ring.key for ring in rings] + ["a"]
    return flow(
        [n("s", "start"), *rings, n("a", "agent")],
        [
            e("s", keys[0], "next"),
            *(
                e(a, b, kind)
                for a, b in pairwise(keys)
                for kind in ("no_answer", "failed")
            ),
        ],
    )


@pytest.mark.parametrize(
    ("saved", "agents", "people", "want"),
    [
        # Everyone is there: as saved, also a flow that only hangs up.
        (t2(), set(), {TARGET}, _left(t2())),
        (
            flow([n("s", "start"), n("x", "end")], [e("s", "x", "next")]),
            set(),
            set(),
            ({"s": None, "x": None}, {("s", "x", "next")}),
        ),
        # The person left: the agent after them answers.
        (
            _phone_first(n("r", "ring")),
            {AGENT},
            set(),
            ({"s": None, "a": AGENT}, {("s", "a", "next")}),
        ),
        # A call that rings nobody follows ``failed`` first.
        (
            flow(
                [n("s", "start"), n("r", "ring"), n("a", "agent"), n("x", "end")],
                [
                    e("s", "r", "next"),
                    e("r", "x", "no_answer"),
                    e("r", "a", "failed"),
                ],
            ),
            {AGENT},
            set(),
            ({"s": None, "a": AGENT}, {("s", "a", "next")}),
        ),
        # Two in a row left.
        (
            _phone_first(n("r", "ring"), n("q", "ring")),
            {AGENT},
            set(),
            ({"s": None, "a": AGENT}, {("s", "a", "next")}),
        ),
        # The agent was deleted: the phone still rings.
        (
            _phone_first(n("r", "ring")),
            set(),
            {TARGET},
            ({"s": None, "r": [TARGET]}, {("s", "r", "next")}),
        ),
        # One of two people an agent hands over to left, then both.
        (
            flow(
                [
                    n("s", "start"),
                    n("a", "agent"),
                    n("r", "ring", targets=[TARGET, OTHER]),
                ],
                [e("s", "a", "next"), e("a", "r", "handover")],
            ),
            {AGENT},
            {OTHER},
            (
                {"s": None, "a": AGENT, "r": [OTHER]},
                {("s", "a", "next"), ("a", "r", "handover")},
            ),
        ),
        (t3(), {AGENT}, set(), ({"s": None, "a": AGENT}, {("s", "a", "next")})),
        # Nobody is left: also when a ring only the agent leads to stays.
        (t1(), set(), set(), None),
        (t2(), set(), set(), None),
        (t3(), set(), {TARGET}, None),
    ],
)
def test_a_saved_flow_goes_on_without_who_left(saved, agents, people, want) -> None:
    found = call_flows.flow_without_missing(saved, agents, people)
    assert _left(found) == want
    if found is not None:
        assert check_graph(found) == []
