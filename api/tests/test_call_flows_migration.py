"""The call flow migration creates the flow and phone check tables and moves data."""

import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.recreate_schema
spec = importlib.util.spec_from_file_location(
    "call_flows_migration",
    Path(__file__).parents[1] / "migrations/versions/0101_call_flows.py",
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)

ORG = uuid.uuid4()
OTHER_ORG = uuid.uuid4()


def _run(fn_name):
    def apply(sync):
        migration.op = Operations(MigrationContext.configure(sync))
        getattr(migration, fn_name)()

    return apply


async def _downgrade(conn):
    await conn.run_sync(_run("downgrade"))


async def _upgrade(conn):
    await conn.run_sync(_run("upgrade"))


async def _agent(conn, org=ORG):
    return (
        await conn.execute(
            text(
                "INSERT INTO agents (organization_id, name, system_prompt)"
                " VALUES (:o, :n, 'Be helpful.') RETURNING id"
            ),
            {"o": org, "n": f"Front desk {uuid.uuid4().hex[:8]}"},
        )
    ).scalar_one()


async def _number(conn, e164, agent_id=None, state="active", org=ORG):
    return (
        await conn.execute(
            text(
                "INSERT INTO phone_numbers (organization_id, e164, country_code,"
                " number_type, provisioning_state, voice_agent_id)"
                " VALUES (:o, :e, 'GB', 'local', :s, :a) RETURNING id"
            ),
            {"o": org, "e": e164, "s": state, "a": agent_id},
        )
    ).scalar_one()


async def test_upgrade_moves_routed_numbers(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        routed = await _number(conn, "+442079460001", agent)
        await _number(conn, "+442079460002")
        await _number(conn, "+442079460003", agent, state="released")
        await _number(conn, "+442079460004", agent, state="failed")
        await _upgrade(conn)

        flows = (
            await conn.execute(
                text(
                    "SELECT id, phone_number_id, organization_id, version FROM call_flows"
                )
            )
        ).all()
        assert len(flows) == 1
        flow = flows[0]
        assert flow.phone_number_id == routed
        assert flow.organization_id == ORG
        assert flow.version == 1
        nodes = (
            await conn.execute(
                text(
                    "SELECT key, kind, agent_id FROM call_flow_nodes"
                    " WHERE flow_id = :f ORDER BY key"
                ),
                {"f": flow.id},
            )
        ).all()
        assert [(n.key, n.kind, n.agent_id) for n in nodes] == [
            ("agent", "agent", agent),
            ("start", "start", None),
        ]
        edges = (
            await conn.execute(
                text(
                    "SELECT s.key AS frm, t.key AS to_key, e.kind"
                    " FROM call_flow_edges e"
                    " JOIN call_flow_nodes s ON s.id = e.from_id"
                    " JOIN call_flow_nodes t ON t.id = e.to_id"
                )
            )
        ).all()
        assert [(e.frm, e.to_key, e.kind) for e in edges] == [
            ("start", "agent", "next")
        ]


async def test_upgrade_skips_a_pool_number_with_an_agent(db):
    """No database rule stops a pool row (no workspace) from holding an
    agent. A flow needs a workspace, so the data move leaves it out."""
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        await conn.execute(
            text(
                "INSERT INTO phone_numbers (organization_id, e164, country_code,"
                " number_type, provisioning_state, voice_agent_id, is_pool)"
                " VALUES (NULL, '+442079460005', 'GB', 'local', 'active', :a, true)"
            ),
            {"a": agent},
        )
        routed = await _number(conn, "+442079460006", agent)
        await _upgrade(conn)
        flows = (
            (await conn.execute(text("SELECT phone_number_id FROM call_flows")))
            .scalars()
            .all()
        )
        assert flows == [routed]


async def test_upgrade_marks_existing_handover_phones(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent_a = await _agent(conn)
        agent_b = await _agent(conn)
        other_agent = await _agent(conn, OTHER_ORG)
        contact = (
            await conn.execute(
                text(
                    "INSERT INTO contacts (organization_id, name, phone_e164)"
                    " VALUES (:o, 'Sam Lee', '+442079460010') RETURNING id"
                ),
                {"o": ORG},
            )
        ).scalar_one()
        ext_contact = (
            await conn.execute(
                text(
                    "INSERT INTO contacts (organization_id, name, extension)"
                    " VALUES (:o, 'Desk', '204') RETURNING id"
                ),
                {"o": ORG},
            )
        ).scalar_one()
        member = (
            await conn.execute(
                text(
                    "INSERT INTO users (id, name, email, phone_number, created_at)"
                    " VALUES (gen_random_uuid(), 'Kim Park', 'kim@example.com',"
                    " '+442079460011', now()) RETURNING id"
                )
            )
        ).scalar_one()
        no_phone_member = (
            await conn.execute(
                text(
                    "INSERT INTO users (id, name, email, created_at)"
                    " VALUES (gen_random_uuid(), 'No Phone', 'np@example.com', now())"
                    " RETURNING id"
                )
            )
        ).scalar_one()
        former_member = (
            await conn.execute(
                text(
                    "INSERT INTO users (id, name, email, phone_number, created_at)"
                    " VALUES (gen_random_uuid(), 'Ex Member', 'ex@example.com',"
                    " '+442079460012', now()) RETURNING id"
                )
            )
        ).scalar_one()
        for uid in (member, no_phone_member):
            await conn.execute(
                text(
                    "INSERT INTO members (id, user_id, organization_id, role,"
                    " created_at) VALUES (gen_random_uuid(), :u, :o, 'member', now())"
                ),
                {"u": uid, "o": ORG},
            )
        # The former member belongs to the other workspace only.
        await conn.execute(
            text(
                "INSERT INTO members (id, user_id, organization_id, role,"
                " created_at) VALUES (gen_random_uuid(), :u, :o, 'member', now())"
            ),
            {"u": former_member, "o": OTHER_ORG},
        )
        for agent, cid, uid, pos in [
            (agent_a, contact, None, 0),
            (agent_b, contact, None, 0),
            (agent_a, ext_contact, None, 1),
            (agent_a, None, member, 2),
            (agent_a, None, no_phone_member, 3),
            (agent_a, None, former_member, 4),
            (other_agent, contact, None, 0),
        ]:
            await conn.execute(
                text(
                    "INSERT INTO agent_handover_contacts"
                    " (agent_id, contact_id, user_id, note, position)"
                    " VALUES (:a, :c, :u, 'Ask for them', :p)"
                ),
                {"a": agent, "c": cid, "u": uid, "p": pos},
            )
        await _upgrade(conn)

        rows = (
            await conn.execute(
                text(
                    "SELECT organization_id, phone_e164, method, verified_at"
                    " FROM phone_checks ORDER BY organization_id, phone_e164"
                )
            )
        ).all()
        got = {(r.organization_id, r.phone_e164) for r in rows}
        # The contact is in two agents of ORG: one row. The member's phone is
        # a row; the extension, the member with no phone and the user who is not
        # a member of the workspace are not. The
        # other workspace's agent reads the same contact: its own row.
        assert got == {
            (ORG, "+442079460010"),
            (ORG, "+442079460011"),
            (OTHER_ORG, "+442079460010"),
        }
        assert len(rows) == 3
        assert all(r.method == "existing" and r.verified_at for r in rows)


async def test_edge_to_other_flow_refused(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        await _number(conn, "+442079460021", agent)
        await _number(conn, "+442079460022", agent)
        await _upgrade(conn)
        flows = (await conn.execute(text("SELECT id FROM call_flows"))).scalars().all()
        assert len(flows) == 2
        start_a = (
            await conn.execute(
                text(
                    "SELECT id FROM call_flow_nodes WHERE flow_id = :f AND key = 'start'"
                ),
                {"f": flows[0]},
            )
        ).scalar_one()
        agent_b = (
            await conn.execute(
                text(
                    "SELECT id FROM call_flow_nodes WHERE flow_id = :f AND key = 'agent'"
                ),
                {"f": flows[1]},
            )
        ).scalar_one()
        with pytest.raises(IntegrityError, match="call_flow_edges_to_fk"):
            async with conn.begin_nested():
                await conn.execute(
                    text(
                        "INSERT INTO call_flow_edges (flow_id, from_id, to_id, kind)"
                        " VALUES (:f, :a, :b, 'handover')"
                    ),
                    {"f": flows[0], "a": start_a, "b": agent_b},
                )


async def test_downgrade_then_upgrade_and_forward_role(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        for table in (
            "call_flows",
            "call_flow_nodes",
            "call_flow_edges",
            "call_flow_targets",
            "phone_checks",
        ):
            assert (
                await conn.execute(text("SELECT to_regclass(:t)"), {"t": table})
            ).scalar_one() is None
        await _upgrade(conn)
        for table in (
            "call_flows",
            "call_flow_nodes",
            "call_flow_edges",
            "call_flow_targets",
            "phone_checks",
        ):
            assert (
                await conn.execute(text("SELECT to_regclass(:t)"), {"t": table})
            ).scalar_one() is not None
        definition = (
            await conn.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                    " WHERE conname = 'call_legs_role_check'"
                )
            )
        ).scalar_one()
        assert "forward" in definition
        # The named constraints exist.
        names = set(
            (
                await conn.execute(
                    text("SELECT conname FROM pg_constraint WHERE conname = ANY(:n)"),
                    {
                        "n": [
                            "call_flow_nodes_kind_check",
                            "call_flow_nodes_settings_check",
                            "call_flow_edges_kind_check",
                            "call_flow_targets_one_target",
                            "phone_checks_method_check",
                            "phone_checks_e164_check",
                        ]
                    },
                )
            )
            .scalars()
            .all()
        )
        assert len(names) == 6
        assert (
            await conn.execute(
                text(
                    "SELECT 1 FROM pg_indexes WHERE indexname = 'call_flow_nodes_one_start'"
                )
            )
        ).scalar_one_or_none() == 1
        # The send counts filter by phone: send_log needs no index of its own.
        assert (
            await conn.execute(
                text(
                    "SELECT 1 FROM pg_indexes WHERE tablename = 'phone_checks'"
                    " AND indexdef LIKE '%send_log%'"
                )
            )
        ).scalar_one_or_none() is None


async def test_start_node_unique_per_flow(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        await _number(conn, "+442079460041", agent)
        await _upgrade(conn)
        flow = (await conn.execute(text("SELECT id FROM call_flows"))).scalar_one()
        with pytest.raises(IntegrityError, match="call_flow_nodes_one_start"):
            async with conn.begin_nested():
                await conn.execute(
                    text(
                        "INSERT INTO call_flow_nodes (flow_id, key, kind)"
                        " VALUES (:f, 'start2', 'start')"
                    ),
                    {"f": flow},
                )


async def test_agent_id_only_on_agent_nodes(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        await _number(conn, "+442079460051", agent)
        await _upgrade(conn)
        flow = (await conn.execute(text("SELECT id FROM call_flows"))).scalar_one()
        with pytest.raises(IntegrityError, match="call_flow_nodes_settings_check"):
            async with conn.begin_nested():
                await conn.execute(
                    text(
                        "INSERT INTO call_flow_nodes"
                        " (flow_id, key, kind, agent_id, ring_seconds, answer_check)"
                        " VALUES (:f, 'ring1', 'ring', :a, 20, 'press_1')"
                    ),
                    {"f": flow, "a": agent},
                )


async def test_target_needs_exactly_one_of_contact_and_user(db):
    async with db.begin() as conn:
        await _downgrade(conn)
        agent = await _agent(conn)
        await _number(conn, "+442079460061", agent)
        await _upgrade(conn)
        node = (
            await conn.execute(
                text("SELECT id FROM call_flow_nodes WHERE key = 'agent'")
            )
        ).scalar_one()
        contact = (
            await conn.execute(
                text(
                    "INSERT INTO contacts (organization_id, name, phone_e164)"
                    " VALUES (:o, 'Sam Lee', '+442079460062') RETURNING id"
                ),
                {"o": ORG},
            )
        ).scalar_one()
        with pytest.raises(IntegrityError, match="call_flow_targets_one_target"):
            async with conn.begin_nested():
                await conn.execute(
                    text(
                        "INSERT INTO call_flow_targets"
                        " (node_id, contact_id, user_id, position)"
                        " VALUES (:n, :c, gen_random_uuid(), 0)"
                    ),
                    {"n": node, "c": contact},
                )
