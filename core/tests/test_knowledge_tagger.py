"""Automatic document tags: what the model gets, the write rule, the daily
count, and the ingest hook failing open."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from hailhq.core.knowledge import backfill_tags, tagger
from hailhq.core.knowledge import ingest as ingest_module
from hailhq.core.knowledge import tag_parts as tag_parts_module
from hailhq.core.knowledge.ingest import KnowledgeIngestWorker
from hailhq.core.knowledge.tag_parts import PART_CHARS, tag_parts
from hailhq.core.models import AgentSendLog, KnowledgeDocument
from hailhq.core.testing.knowledge import NORTHGATE_MANUAL, FakeEmbedder
from sqlalchemy import func, select, text

from .test_knowledge_ingest import FakeS3, add_document


@pytest.fixture()
def store() -> FakeS3:
    return FakeS3()


@pytest.fixture()
def ingest(session_factory, store) -> KnowledgeIngestWorker:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    embedder = FakeEmbedder()
    return KnowledgeIngestWorker(
        session_factory=scope, s3_factory=lambda: store, embedder=lambda: embedder
    )


def _units(rows: int) -> dict:
    return {
        "tables": [
            {
                "name": "Units",
                "header": ["Serial", "Model", "Brand"],
                "rows": [
                    {
                        "r": i + 2,
                        "c": [
                            f"SN{i:05d}",
                            "NX-3600" if i % 2 else "NX-5000",
                            "Northgate Solar",
                        ],
                    }
                    for i in range(rows)
                ],
            }
        ]
    }


def test_a_serial_list_sends_no_unit_serials() -> None:
    (part,) = tag_parts("units.xlsx", _units(5000))
    assert "SN0" not in part
    assert "different on almost every row (5000 values in 5000 rows); not tags" in part
    assert "NX-3600 (2500)" in part and "Northgate Solar (5000)" in part
    assert part.startswith("File name: units.xlsx\nSheet: Units")


def test_a_short_column_sends_every_value_and_a_long_one_its_most_common() -> None:
    rows = [{"r": i, "c": [f"Model {i % 40}", f"Kind {i % 3}"]} for i in range(400)]
    (part,) = tag_parts(
        "list.csv",
        {"tables": [{"name": None, "header": ["Model", "Kind"], "rows": rows}]},
    )
    assert "Kind 0 (134), Kind 1 (133), Kind 2 (133)" in part
    assert "; 40 different values" in part
    # The whole-file search also sends the values the summary cut.
    full = tag_parts(
        "list.csv",
        {"tables": [{"name": None, "header": ["Model", "Kind"], "rows": rows}]},
        full=True,
    )
    rest = "\n".join(full[1:])
    assert len(full) == 2 and "More values of column Model" in rest
    assert all(f"Model {i} (10)" in "\n".join(full) for i in range(40))


def _late_brand(rows: int = 400) -> dict:
    """Serials fill the room for values; a brand comes only after that."""
    return {
        "name": None,
        "header": ["Serial", "Brand"],
        "rows": [
            {"r": i, "c": [f"SN{i}", "Solmark" if i > 300 else "Northgate"]}
            for i in range(rows)
        ],
    }


def test_serials_make_room_for_a_value_that_comes_late(monkeypatch) -> None:
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 100)
    monkeypatch.setattr(tag_parts_module, "COLUMN_VALUES", 20)
    (part,) = tag_parts("units.csv", {"tables": [_late_brand()]})
    assert "(more than 99 values in 400 rows); not tags" in part
    assert "Northgate (301), Solmark (99)" in part


def test_a_search_that_would_miss_values_says_so(monkeypatch) -> None:
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 100)
    monkeypatch.setattr(tag_parts_module, "COLUMN_VALUES", 20)
    rows = [{"r": i, "c": [f"Model {i // 2 % 200}"]} for i in range(2_000)]
    table = {"name": None, "header": ["Model"], "rows": rows}
    (part,) = tag_parts("list.csv", {"tables": [table]})
    assert "; more than 100 different values" in part
    with pytest.raises(tag_parts_module.TooManyValues):
        tag_parts("list.csv", {"tables": [table]}, full=True)


@pytest.mark.parametrize(
    "cells",
    [
        # Each ID twice: no column to let go, and a brand after the room is full.
        lambda i: [f"SN{i // 2}", "Northgate" if i < 1_000 else "Solmark"],
        # The brand column is empty until then.
        lambda i: [f"SN{i // 2}", "" if i < 1_000 else "Solmark"],
        # A few brands, each once at first, then one on every row.
        lambda i: [f"SN{i}", f"B{i}" if i < 12 else "" if i < 1_000 else "Solmark"],
    ],
)
def test_a_short_column_is_whole_however_long_the_others(monkeypatch, cells) -> None:
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 100)
    monkeypatch.setattr(tag_parts_module, "COLUMN_VALUES", 20)
    rows = [{"r": i, "c": cells(i)} for i in range(2_000)]
    table = {"name": None, "header": ["Serial", "Brand"], "rows": rows}
    (part,) = tag_parts("units.csv", {"tables": [table]})
    assert "Solmark (1000)" in part


def test_values_that_come_again_later_are_not_one_per_row(monkeypatch) -> None:
    """All different at first, so let go, and too many to read again; a
    whole-file search then says it misses them, and never calls them serials."""
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 100)
    monkeypatch.setattr(tag_parts_module, "COLUMN_VALUES", 20)
    rows = [{"r": i, "c": [f"Model {i % 200}"]} for i in range(2_000)]
    table = {"name": None, "header": ["Model"], "rows": rows}
    (part,) = tag_parts("list.csv", {"tables": [table]})
    assert "- Model: more than 100 different values" in part
    with pytest.raises(tag_parts_module.TooManyValues):
        tag_parts("list.csv", {"tables": [table]}, full=True)


def test_a_column_let_go_too_early_is_read_again(monkeypatch) -> None:
    """Codes that come again for each store look one per row in the first
    store. Real serials beside them fill the room."""
    monkeypatch.setattr(tag_parts_module, "MAX_VALUES", 100)
    monkeypatch.setattr(tag_parts_module, "COLUMN_VALUES", 20)
    rows = [
        {"r": i, "c": [f"SN{i}", f"Model {i % 80}", f"Store {i // 80}"]}
        for i in range(240)
    ]
    table = {"name": None, "header": ["Serial", "Model", "Store"], "rows": rows}
    (part,) = tag_parts("stock.csv", {"tables": [table]})
    assert "values in 240 rows); not tags" in part
    assert "Model 0 (3), Model 1 (3)" in part and "; 80 different values" in part
    assert "Store 0 (80), Store 1 (80), Store 2 (80)" in part
    whole = "\n".join(tag_parts("stock.csv", {"tables": [table]}, full=True))
    assert all(f"Model {i} (3)" in whole for i in range(80))


def test_prose_sends_the_start_and_the_whole_file_every_part() -> None:
    blocks = [{"t": "Install guide", "h": True, "p": 1}] + [
        {"t": f"Paragraph {i} " + "word " * 200, "p": 2 + i // 10} for i in range(100)
    ]
    first = tag_parts("guide.pdf", {"blocks": blocks})
    every = tag_parts("guide.pdf", {"blocks": blocks}, full=True)
    assert len(first) == 1 and len(every) > 1
    assert first[0].startswith("File name: guide.pdf\n[page 1]\n# Install guide")
    assert all(len(part) <= PART_CHARS for part in every)
    assert "Paragraph 99" in every[-1] and "Paragraph 99" not in first[0]
    assert tag_parts("empty.txt", {"blocks": []}) == []


async def _tags(session, doc_id) -> list[tuple[str, str, bool]]:
    rows = await session.execute(
        text(
            "SELECT t.type, v.value, t.is_manual FROM knowledge_document_tags t "
            "JOIN knowledge_tag_values v USING (organization_id, type, value_key) "
            "WHERE t.document_id = :doc ORDER BY t.type, v.value"
        ),
        {"doc": doc_id},
    )
    return [tuple(r) for r in rows]


async def test_the_write_replaces_automatic_tags_and_skips_a_type_a_person_set(
    async_session, session_factory
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, FakeS3(), org, b"# a\n\nb\n")
    found = {
        "brand": ["Northgate Solar"],
        "serial_id": ["NX-3600", "nx 3600", "NX-5000"],
    }
    async with session_factory() as db:
        assert await tagger.write_auto_tags(db, org, doc_id, found) == {
            "brand": 1,
            "serial_id": 2,
        }
    assert await _tags(async_session, doc_id) == [
        ("brand", "Northgate Solar", False),
        ("serial_id", "NX-3600", False),
        ("serial_id", "NX-5000", False),
    ]
    # A person sets the brands: the next automatic write keeps them.
    for statement in (
        "DELETE FROM knowledge_document_tags WHERE document_id = :doc AND type = 'brand'",
        (
            "INSERT INTO knowledge_tag_values VALUES (:org, 'brand', 'ardent', 'Ardent') "
            "ON CONFLICT DO NOTHING"
        ),
        (
            "INSERT INTO knowledge_document_tags (organization_id, document_id, type, "
            "value_key, is_manual) VALUES (:org, :doc, 'brand', 'ardent', true)"
        ),
    ):
        await async_session.execute(text(statement), {"doc": doc_id, "org": org})
    await async_session.commit()
    async with session_factory() as db:
        written = await tagger.write_auto_tags(
            db, org, doc_id, {"brand": ["Coast"], "serial_id": ["NX-7000"]}
        )
    assert written == {"serial_id": 1}
    assert await _tags(async_session, doc_id) == [
        ("brand", "Ardent", True),
        ("serial_id", "NX-7000", False),
    ]
    # Values no file uses are gone.
    assert (
        await async_session.execute(text("SELECT count(*) FROM knowledge_tag_values"))
    ).scalar_one() == 2


async def test_the_write_does_nothing_for_a_deleted_document(
    async_session, session_factory
) -> None:
    async with session_factory() as db:
        assert (
            await tagger.write_auto_tags(
                db, uuid.uuid4(), uuid.uuid4(), {"brand": ["Coast"]}
            )
            is None
        )


async def test_the_daily_count_is_all_or_none(
    async_session, session_factory, monkeypatch
) -> None:
    monkeypatch.setattr(tagger, "DAILY_TAG_CALLS", 3)
    org, doc = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as db:
        assert len(await tagger.reserve_tag_calls(db, org, doc, 2)) == 2
    async with session_factory() as db:
        assert await tagger.reserve_tag_calls(db, org, doc, 2) is None
    async with session_factory() as db:
        ids = await tagger.reserve_tag_calls(db, org, doc, 1)
    count = select(func.count()).where(AgentSendLog.channel == tagger.TAG_CHANNEL)
    assert (await async_session.execute(count)).scalar_one() == 3
    async with session_factory() as db:
        await tagger.release_tag_calls(db, ids)
    assert (await async_session.execute(count)).scalar_one() == 2


@pytest.fixture()
def model(monkeypatch):
    monkeypatch.setattr(tagger, "tagging_configured", lambda: True)
    answer = AsyncMock(
        return_value={
            "brands": ["Northgate Solar", "  ", 7],
            "serial_ids": ["NS-5000", "--"],
        }
    )
    monkeypatch.setattr(tagger, "read_text", answer)
    return answer


async def test_a_ready_file_gets_automatic_tags(
    async_session, ingest, store, model
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    assert await ingest.tick() == 1
    await ingest.wait_for_tags()
    assert await _tags(async_session, doc_id) == [
        ("brand", "Northgate Solar", False),
        ("serial_id", "NS-5000", False),
    ]
    prompt = model.call_args.kwargs["prompt"]
    assert "File name: manual.md" in prompt and "Existing brands: none" in prompt
    count = select(func.count()).where(
        AgentSendLog.channel == tagger.TAG_CHANNEL, AgentSendLog.organization_id == org
    )
    assert (await async_session.execute(count)).scalar_one() == 1


@pytest.mark.parametrize("failure", ["no answer", "raises", "count used"])
async def test_tagging_never_fails_a_file(
    async_session, ingest, store, model, monkeypatch, failure
) -> None:
    if failure == "no answer":
        model.return_value = None
    elif failure == "raises":
        monkeypatch.setattr(
            tagger, "write_auto_tags", AsyncMock(side_effect=RuntimeError("db"))
        )
    else:
        monkeypatch.setattr(tagger, "DAILY_TAG_CALLS", 0)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    assert await ingest.tick() == 1
    await ingest.wait_for_tags()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready" and doc.error is None and doc.piece_count >= 1
    assert await _tags(async_session, doc_id) == []
    if failure == "count used":
        model.assert_not_called()


async def test_backfill_tags_ready_files_with_no_tags_once(
    async_session, session_factory, store, model, monkeypatch
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(backfill_tags, "session_scope", scope)
    org, off = uuid.uuid4(), uuid.uuid4()
    untagged = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    tagged = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    switched_off = await add_document(
        async_session, store, off, NORTHGATE_MANUAL.encode(), enable=False
    )
    for doc_id in (untagged, tagged, switched_off):
        doc = await async_session.get(KnowledgeDocument, doc_id)
        doc.status = "ready"
    await async_session.commit()
    async with session_factory() as db:
        await tagger.write_auto_tags(
            db, org, tagged, {"brand": ["Ardent"], "serial_id": ["NX-1"]}
        )

    dry = await backfill_tags.backfill(store, dry_run=True)
    assert dry["to_tag"] == 1 and model.call_count == 0
    done = await backfill_tags.backfill(store)
    assert done["tagged"] == 1 and model.call_count == 1
    assert await _tags(async_session, untagged) == [
        ("brand", "Northgate Solar", False),
        ("serial_id", "NS-5000", False),
    ]
    assert await _tags(async_session, tagged) == [
        ("brand", "Ardent", False),
        ("serial_id", "NX-1", False),
    ]
    assert (await backfill_tags.backfill(store)) == {}


def test_a_column_name_with_braces_is_summarized() -> None:
    rows = [{"r": i, "c": [f"SN{i}", "NX-3600"]} for i in range(50)]
    table = {
        "name": "Units {2026}",
        "header": ["Serial {unit}", "Model {a"],
        "rows": rows,
    }
    (part,) = tag_parts("units.csv", {"tables": [table]})
    assert (
        "- Serial {unit}: different on almost every row (50 values in 50 rows)" in part
    )


def _answers(*outcomes):
    """A fake ``read_text``: each outcome is an answer, or why it failed."""
    queue = list(outcomes)

    async def read_text(**kwargs):
        outcome = queue.pop(0)
        if isinstance(outcome, str):
            kwargs["failures"].append(outcome)
            return None
        return outcome

    return AsyncMock(side_effect=read_text)


async def test_a_failed_call_is_tried_once_more_when_counted(monkeypatch) -> None:
    answer = _answers("error", {"brands": ["Coast"], "serial_ids": []})
    monkeypatch.setattr(tagger, "read_text", answer)
    counted = AsyncMock(return_value=True)
    found = await tagger._find(
        ["File name: a\nx"], {"brand": [], "serial_id": []}, counted
    )
    assert found == {"brand": ["Coast"], "serial_id": []}
    assert answer.call_count == 2 and counted.await_count == 1
    assert answer.call_args.kwargs["max_tokens"] == tagger.ANSWER_TOKENS


@pytest.mark.parametrize(
    ("why", "counted"), [("stopped", True), ("json", True), ("error", False)]
)
async def test_no_try_again_after_an_early_stop_or_past_the_count(
    monkeypatch, why, counted
) -> None:
    answer = _answers(why, {"brands": ["Coast"], "serial_ids": []})
    monkeypatch.setattr(tagger, "read_text", answer)
    found = await tagger._find(
        ["File name: a\nx"],
        {"brand": [], "serial_id": []},
        AsyncMock(return_value=counted),
    )
    assert found is None and answer.call_count == 1


async def test_calls_come_back_when_nothing_was_sent(
    async_session, session_factory, monkeypatch
) -> None:
    org, doc = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as db:
        reserved = await tagger.reserve_tag_calls(db, org, doc, 2)
    monkeypatch.setattr(
        tagger, "existing_values", AsyncMock(side_effect=RuntimeError("db"))
    )
    with pytest.raises(RuntimeError):
        await tagger.find_and_write_tags(
            session_factory, org, doc, ["a", "b"], reserved
        )
    count = select(func.count()).where(AgentSendLog.organization_id == org)
    assert (await async_session.execute(count)).scalar_one() == 0


async def test_a_partial_answer_adds_to_automatic_tags(
    async_session, session_factory, store, monkeypatch
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, b"# a\n\nb\n")
    async with session_factory() as db:
        await tagger.write_auto_tags(db, org, doc_id, {"serial_id": ["NX-1"]})
    answer = _answers("stopped", {"brands": [], "serial_ids": ["NX-2"]})
    monkeypatch.setattr(tagger, "read_text", answer)
    monkeypatch.setattr(tagger, "PARALLEL_CALLS", 1)
    written = await tagger.find_and_write_tags(session_factory, org, doc_id, ["a", "b"])
    assert written == {"brand": 0, "serial_id": 1}
    assert await _tags(async_session, doc_id) == [
        ("serial_id", "NX-1", False),
        ("serial_id", "NX-2", False),
    ]


async def test_ingest_never_waits_for_tags_past_the_cap(
    async_session, ingest, store, model, monkeypatch
) -> None:
    monkeypatch.setattr(ingest_module, "MAX_PENDING_TAGS", 0)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    assert await ingest.tick() == 1
    await ingest.wait_for_tags()
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready"
    assert await _tags(async_session, doc_id) == []
    model.assert_not_called()


async def test_stop_cancels_tag_tasks(async_session, ingest, store, model) -> None:
    started = asyncio.Event()

    async def slow(**_kwargs):
        started.set()
        await asyncio.sleep(3600)

    model.side_effect = slow
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    assert await ingest.tick() == 1
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(ingest.stop(), 5)
    assert not ingest._tag_tasks
    doc = await async_session.get(KnowledgeDocument, doc_id)
    await async_session.refresh(doc)
    assert doc.status == "ready"
    assert await _tags(async_session, doc_id) == []


async def test_backfill_leaves_the_last_calls_for_new_uploads(
    async_session, session_factory, store, model, monkeypatch
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(backfill_tags, "session_scope", scope)
    monkeypatch.setattr(tagger, "DAILY_TAG_CALLS", tagger.WORKER_RESERVE)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status = "ready"
    await async_session.commit()
    outcome = await backfill_tags.backfill(store)
    assert outcome == {"skipped": 1}
    model.assert_not_called()


def test_existing_values_sent_are_capped_by_length(monkeypatch) -> None:
    monkeypatch.setattr(tagger, "EXISTING_CHARS", 20)
    assert tagger._listed(["Northgate Solar", "Coast", "Ardent"]) == "Northgate Solar"
    assert tagger._listed([]) == "none"


async def test_a_retry_that_cannot_be_counted_is_not_tried(monkeypatch) -> None:
    answer = _answers("error", {"brands": ["Coast"], "serial_ids": []})
    monkeypatch.setattr(tagger, "read_text", answer)
    found = await tagger._find(
        ["File name: a\nx"],
        {"brand": [], "serial_id": []},
        AsyncMock(side_effect=RuntimeError("db")),
    )
    assert found is None and answer.call_count == 1


async def test_a_stop_gives_back_the_calls_not_sent(
    async_session, session_factory, monkeypatch
) -> None:
    started = asyncio.Event()

    async def slow(**_kwargs):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(tagger, "read_text", AsyncMock(side_effect=slow))
    monkeypatch.setattr(tagger, "PARALLEL_CALLS", 1)
    org, doc = uuid.uuid4(), uuid.uuid4()
    async with session_factory() as db:
        reserved = await tagger.reserve_tag_calls(db, org, doc, 3)
    task = asyncio.create_task(
        tagger.find_and_write_tags(session_factory, org, doc, ["a", "b", "c"], reserved)
    )
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    count = select(func.count()).where(AgentSendLog.organization_id == org)
    assert (await async_session.execute(count)).scalar_one() == 1


async def test_the_start_of_file_read_never_replaces_tags(
    async_session, session_factory, store
) -> None:
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, b"# a\n\nb\n")
    # A whole-file search wrote serial IDs first.
    async with session_factory() as db:
        assert await tagger.write_auto_tags(
            db, org, doc_id, {"serial_id": ["NX-1", "NX-2"]}
        ) == {"serial_id": 2}
    # The start-of-file read finishes later: it only fills the empty type.
    async with session_factory() as db:
        assert await tagger.write_auto_tags(
            db, org, doc_id, {"brand": ["Coast"], "serial_id": ["NX-9"]}, fill=True
        ) == {"brand": 1}
    assert await _tags(async_session, doc_id) == [
        ("brand", "Coast", False),
        ("serial_id", "NX-1", False),
        ("serial_id", "NX-2", False),
    ]


async def test_backfill_writes_only_the_missing_type(
    async_session, session_factory, store, model, monkeypatch
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(backfill_tags, "session_scope", scope)
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status = "ready"
    await async_session.commit()
    async with session_factory() as db:
        await tagger.write_auto_tags(db, org, doc_id, {"brand": ["Ardent", "Coast"]})
    assert (await backfill_tags.backfill(store))["tagged"] == 1
    assert await _tags(async_session, doc_id) == [
        ("brand", "Ardent", False),
        ("brand", "Coast", False),
        ("serial_id", "NS-5000", False),
    ]


async def test_no_tag_task_starts_after_stop(ingest, model) -> None:
    await ingest.stop()
    ingest._tag(uuid.uuid4(), uuid.uuid4(), ["x"])
    assert not ingest._tag_tasks
    model.assert_not_called()


async def test_backfill_sends_each_file_once(
    async_session, session_factory, store, model, monkeypatch
) -> None:
    @asynccontextmanager
    async def scope():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(backfill_tags, "session_scope", scope)
    model.return_value = {"brands": [], "serial_ids": []}
    org = uuid.uuid4()
    doc_id = await add_document(async_session, store, org, NORTHGATE_MANUAL.encode())
    doc = await async_session.get(KnowledgeDocument, doc_id)
    doc.status = "ready"
    await async_session.commit()
    # Hail finds nothing: no tag rows, but the file was sent once.
    assert (await backfill_tags.backfill(store))["tagged"] == 1
    assert await _tags(async_session, doc_id) == []
    assert (await backfill_tags.backfill(store)) == {}
    assert model.call_count == 1
