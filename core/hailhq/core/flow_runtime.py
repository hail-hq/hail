"""The call flow a live call walks: a snapshot taken when the call opens.

``open_inbound_call`` takes the snapshot and puts it in the job metadata, so
a save during the call changes only later calls. The walk functions are
pure: they read the snapshot, never the database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from hailhq.core.call_flows import agent_flow, load_flow, ring_kind
from hailhq.core.models import PhoneNumber
from hailhq.core.schemas import FlowIn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

NodeKind = Literal["start", "agent", "ring", "end"]
RingKind = Literal["handover", "forward"]
Outcome = Literal["no_answer", "failed"]


@dataclass(frozen=True)
class SnapNode:
    key: str
    kind: NodeKind
    agent_id: UUID | None = None
    ring_kind: RingKind | None = None
    ring_seconds: int | None = None
    answer_check: str | None = None
    # Wire ids (a contact id, or ``member:<id>``) in saved order.
    targets: tuple[str, ...] = ()

    def to_meta(self) -> dict:
        return {
            "key": self.key,
            "kind": self.kind,
            "agent_id": str(self.agent_id) if self.agent_id else None,
            "ring_kind": self.ring_kind,
            "ring_seconds": self.ring_seconds,
            "answer_check": self.answer_check,
            "targets": list(self.targets),
        }

    @classmethod
    def from_meta(cls, d: dict) -> SnapNode:
        return cls(
            key=d["key"],
            kind=d["kind"],
            agent_id=UUID(d["agent_id"]) if d.get("agent_id") else None,
            ring_kind=d.get("ring_kind"),
            ring_seconds=d.get("ring_seconds"),
            answer_check=d.get("answer_check"),
            targets=tuple(d.get("targets") or ()),
        )


@dataclass(frozen=True)
class FlowSnapshot:
    version: int
    language: str
    show_caller_number: bool
    recording_enabled: bool
    nodes: dict[str, SnapNode]
    # (from step, edge kind) -> to step.
    edges: dict[tuple[str, str], str]

    def to_meta(self) -> dict:
        """JSON-safe: the job metadata is a JSON string."""
        return {
            "version": self.version,
            "language": self.language,
            "show_caller_number": self.show_caller_number,
            "recording_enabled": self.recording_enabled,
            "nodes": [n.to_meta() for n in self.nodes.values()],
            "edges": [[src, kind, dst] for (src, kind), dst in self.edges.items()],
        }

    @classmethod
    def from_meta(cls, d: dict) -> FlowSnapshot:
        nodes = [SnapNode.from_meta(n) for n in d["nodes"]]
        return cls(
            version=int(d["version"]),
            language=d.get("language") or "en",
            show_caller_number=bool(d.get("show_caller_number")),
            recording_enabled=bool(d.get("recording_enabled")),
            nodes={n.key: n for n in nodes},
            edges={(src, kind): dst for src, kind, dst in d["edges"]},
        )


def snapshot_of(flow: FlowIn, *, version: int) -> FlowSnapshot:
    """The snapshot of a flow as the API reads or writes it."""
    nodes = {}
    for n in flow.nodes:
        ring = n.kind == "ring"
        nodes[n.key] = SnapNode(
            key=n.key,
            kind=n.kind,
            agent_id=n.agent_id if n.kind == "agent" else None,
            ring_kind=ring_kind(flow, n.key) if ring else None,
            ring_seconds=n.ring_seconds if ring else None,
            answer_check=n.answer_check if ring else None,
            targets=tuple(n.targets) if ring else (),
        )
    return FlowSnapshot(
        version=version,
        language=flow.language,
        show_caller_number=flow.show_caller_number,
        recording_enabled=flow.recording_enabled,
        nodes=nodes,
        edges={(e.from_key, e.kind): e.to_key for e in flow.edges},
    )


async def snapshot_flow(db: AsyncSession, number: PhoneNumber) -> FlowSnapshot | None:
    """The number's flow as stored now. A number with no flow and a
    ``voice_agent_id`` (a row an older API wrote) gets ``start -> agent``.
    None when neither exists."""
    flow = await load_flow(db, number.id)
    if flow is not None:
        return snapshot_of(flow, version=flow.version)
    if number.voice_agent_id is not None:
        return snapshot_of(agent_flow(number.voice_agent_id), version=0)
    return None


def _step(snap: FlowSnapshot, key: str | None) -> SnapNode | None:
    return snap.nodes.get(key) if key is not None else None


def first_step(snap: FlowSnapshot) -> SnapNode | None:
    """The step after ``start``. None only for a flow with no such edge,
    which the API never saves."""
    start = next((n.key for n in snap.nodes.values() if n.kind == "start"), None)
    if start is None:
        return None
    return _step(snap, snap.edges.get((start, "next")))


def next_step(snap: FlowSnapshot, key: str, outcome: Outcome) -> SnapNode | None:
    """Where a forward ring goes after ``outcome``. None: hang up."""
    return _step(snap, snap.edges.get((key, outcome)))


def handover_ring(snap: FlowSnapshot, agent_key: str) -> SnapNode | None:
    """The ring the agent step may hand over to, or None (the agent's own
    handover contacts apply)."""
    ring = _step(snap, snap.edges.get((agent_key, "handover")))
    return ring if ring is not None and ring.kind == "ring" else None


async def caller_forwards(db: AsyncSession, caller_e164: str | None) -> bool:
    """Loop guard 1: the caller is a live Hail number whose own flow has a
    forward ring. A call from such a number may be that ring coming back
    into Hail, so forward rings are skipped on it."""
    if not caller_e164 or not caller_e164.startswith("+"):
        return False
    numbers = (
        (
            await db.execute(
                select(PhoneNumber).where(
                    PhoneNumber.e164 == caller_e164,
                    PhoneNumber.released_at.is_(None),
                    PhoneNumber.provisioning_state.not_in(("released", "failed")),
                )
            )
        )
        .scalars()
        .all()
    )
    for number in numbers:
        flow = await load_flow(db, number.id)
        if flow is None:
            continue
        if any(
            n.kind == "ring" and ring_kind(flow, n.key) == "forward" for n in flow.nodes
        ):
            return True
    return False
