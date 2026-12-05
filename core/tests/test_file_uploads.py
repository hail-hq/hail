"""Shared rules for uploaded files: type check, keys, link tokens."""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from hailhq.core import file_uploads
from hailhq.core.db import session_scope
from hailhq.core.file_uploads import (
    hash_token,
    matches_declared_type,
    new_token,
    object_key,
    valid_content_type,
)
from hailhq.core.models import CarrierVerification, FileUpload
from hailhq.core.s3_mail import S3MailClient
from hailhq.core.sms_evidence import (
    MAX_EVIDENCE_BYTES,
    new_evidence_token,
    public_evidence_base,
    sniff_evidence_type,
)
from hailhq.core.testing.knowledge import make_test_zip
from sqlalchemy import select


@pytest.mark.parametrize(
    ("content", "content_type", "ok"),
    [
        (b"%PDF-1.4 rest", "application/pdf", True),
        (b"junk" * 10 + b"%PDF-1.7", "application/pdf", True),
        (b"a" * 1024 + b"%PDF-", "application/pdf", False),
        (b"\xff\xd8\xff\xe0 rest", "image/jpeg", True),
        (b"\xff\xd8 rest", "image/jpeg", False),
        (b"\x89PNG\r\n\x1a\n rest", "image/png", True),
        (b"PNG", "image/png", False),
        (b"%PDF-1.4", "image/png", False),
        (b"%PDF-1.4", "application/zip", False),
        # Knowledge documents: UTF-8 text, and DOCX as a zip.
        (b"Part,Name\nNS-1,Bracket\n", "text/csv", True),
        ("Garantía".encode(), "text/plain", True),
        (b"a\x00b", "text/markdown", False),
        (b"caf\xe9", "text/plain", False),
        (
            b"PK\x03\x04rest",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            True,
        ),
        (
            b"%PDF-1.4",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            False,
        ),
    ],
)
def test_matches_declared_type(content: bytes, content_type: str, ok: bool) -> None:
    assert matches_declared_type(content, content_type) is ok


_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_XLSX_MAIN = f"{_XLSX_MIME}.main+xml"
_TRANSITIONAL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"


@pytest.mark.parametrize(
    ("target", "relationship_type", "mode", "types", "valid"),
    [
        (
            "/xl/workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Override PartName="/xl/workbook.xml" ContentType="{_XLSX_MAIN}"/>',
            True,
        ),
        (
            "xl/Workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Override PartName="/XL/workbook.XML" ContentType="{_XLSX_MAIN}"/>',
            True,
        ),
        (
            "xl/workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Override PartName="/XL/WORKBOOK.XML" ContentType="{_XLSX_MAIN}"/><Override PartName="/xl/workbook.xml" ContentType="application/xml"/>',
            False,
        ),
        (
            "xl/workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Override PartName="/xl/workbook.xml" ContentType="application/xml"/><Override PartName="/XL/WORKBOOK.XML" ContentType="{_XLSX_MAIN}"/>',
            False,
        ),
        (
            "./xl/workbook.xml",
            _STRICT,
            "Internal",
            f'<Default Extension="XML" ContentType="{_XLSX_MAIN}"/>',
            True,
        ),
        (
            "xl/workbook.xml",
            _TRANSITIONAL,
            "External",
            f'<Override PartName="/xl/workbook.xml" ContentType="{_XLSX_MAIN}"/>',
            False,
        ),
        (
            "xl/other.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Override PartName="/xl/workbook.xml" ContentType="{_XLSX_MAIN}"/>',
            False,
        ),
        (
            "xl/workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Default Extension="xml" ContentType="{_XLSX_MAIN}"/><Override PartName="/xl/workbook.xml" ContentType="application/xml"/>',
            False,
        ),
        (
            "xl/workbook.xml",
            _TRANSITIONAL,
            "Internal",
            f'<Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="{_XLSX_MAIN}"/>',
            True,
        ),
    ],
)
def test_xlsx_type_applies_to_the_root_workbook(
    target, relationship_type, mode, types, valid
):
    raw = make_test_zip(
        {
            "[Content_Types].xml": f'<Types xmlns="{_PACKAGE}/content-types">{types}</Types>',
            "_rels/.rels": (
                f'<Relationships xmlns="{_PACKAGE}/relationships">'
                f'<Relationship Type="{relationship_type}/officeDocument" Target="{target}" TargetMode="{mode}"/>'
                "</Relationships>"
            ),
            "xl/workbook.xml": "<workbook/>",
            "xl/other.xml": "<not-workbook/>",
        }
    )
    assert matches_declared_type(raw, _XLSX_MIME) is valid


def test_xlsx_metadata_part_names_ignore_case() -> None:
    raw = make_test_zip(
        {
            "[CONTENT_TYPES].XML": (
                f'<Types xmlns="{_PACKAGE}/content-types">'
                f'<Override PartName="/xl/workbook.xml" ContentType="{_XLSX_MAIN}"/>'
                "</Types>"
            ),
            "_RELS/.RELS": (
                f'<Relationships xmlns="{_PACKAGE}/relationships">'
                f'<Relationship Type="{_TRANSITIONAL}/officeDocument" Target="xl/workbook.xml"/>'
                "</Relationships>"
            ),
            "xl/workbook.xml": "<workbook/>",
        }
    )
    assert matches_declared_type(raw, _XLSX_MIME) is True


def test_object_key_by_purpose() -> None:
    org, upload = uuid4(), uuid4()
    assert (
        object_key("email_attachment", org, upload)
        == f"outbound-attachments/{org}/{upload}"
    )
    assert (
        object_key("verification_document", org, upload)
        == f"verification-uploads/{org}/{upload}"
    )


def test_token_is_url_safe_and_only_its_hash_is_kept() -> None:
    token = new_token()
    assert len(token) >= 43
    assert all(c.isalnum() or c in "-_" for c in token)
    assert hash_token(token) == hashlib.sha256(token.encode()).hexdigest()
    assert new_token() != token


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("application/pdf", True),
        ("image/svg+xml", True),
        ("application/vnd.ms-excel", True),
        ("text/plain", True),
        ("text/plain; charset=utf-8", False),
        ("text/plain'; rm -rf ~", False),
        ("nope", False),
        ("", False),
        ("a/" + "b" * 200, False),
    ],
)
def test_valid_content_type(value: str, ok: bool) -> None:
    assert valid_content_type(value) is ok


async def test_delete_org_verification_uploads_deletes_both_prefixes() -> None:
    """The uploads and the copies kept for a resubmit."""
    store = AsyncMock()
    store.delete_prefix.return_value = 2
    org = uuid4()
    assert await file_uploads.delete_org_verification_uploads(org, store) == 4
    assert [c.args for c in store.delete_prefix.await_args_list] == [
        (f"verification-uploads/{org}/",),
        (f"verification-kept/{org}/",),
    ]


def test_kept_files_have_their_own_folder_and_limit() -> None:
    org, upload = uuid4(), uuid4()
    key = file_uploads.object_key(file_uploads.KEPT_PURPOSE, org, upload)
    assert key == f"verification-kept/{org}/{upload}"
    assert file_uploads.max_bytes(file_uploads.KEPT_PURPOSE) == 10 * 1024 * 1024
    # Hail makes kept files itself: no client may upload one.
    assert file_uploads.KEPT_PURPOSE not in file_uploads.PURPOSES


@pytest.mark.parametrize(
    ("name", "shown"),
    [("ada.jpg", "ada.jpg"), ("C:\\scans\\id.pdf", "id.pdf"), ("", "document")],
)
def test_kept_filename(name: str, shown: str) -> None:
    assert file_uploads.kept_filename(name) == shown


async def test_put_attachment_asks_s3_to_encrypt() -> None:
    client = MagicMock()
    store = S3MailClient(client=client, bucket="b")
    await store.put_attachment("k", b"x", "image/png", encrypt=True)
    assert client.put_object.call_args.kwargs["ServerSideEncryption"] == "AES256"
    await store.put_attachment("k", b"x", "image/png")
    assert "ServerSideEncryption" not in client.put_object.call_args.kwargs


def test_object_prefix_drops_the_attempt_suffix() -> None:
    from hailhq.core.file_uploads import object_prefix

    base = "verification-uploads/0b6c2f1e-0000-4000-8000-000000000001/9d7e1c2a-0000-4000-8000-000000000002"
    assert object_prefix(f"{base}.3f9a0c") == base
    # A direct upload has no suffix.
    assert object_prefix(base) == base


def test_object_prefix_of_a_key_with_no_folder() -> None:
    from hailhq.core.file_uploads import object_prefix

    assert object_prefix("id.3f9a0c") == "id"


async def test_store_upload_tracks_bytes_before_storage_write(async_session):
    payload = b"the original bytes"
    row = FileUpload(
        organization_id=uuid4(),
        purpose="email_attachment",
        filename="original.txt",
        content_type="text/plain",
    )
    s3 = AsyncMock()

    async def put(key, content, content_type):
        async with session_scope() as other:
            tracked = await other.get(FileUpload, row.id)
            assert tracked is not None and tracked.first_used_at is None
            assert tracked.sha256 == hashlib.sha256(payload).hexdigest()
        assert content == payload

    s3.put_attachment.side_effect = put
    assert await file_uploads.store_upload(async_session, s3, row, payload) is row
    assert row.s3_key == object_key("email_attachment", row.organization_id, row.id)
    assert row.uploaded_at is not None and row.size_bytes == len(payload)


async def test_failed_storage_write_leaves_a_tracked_unused_upload(async_session):
    row = FileUpload(
        organization_id=uuid4(),
        purpose="email_attachment",
        filename="original.txt",
        content_type="text/plain",
    )
    s3 = AsyncMock()
    s3.put_attachment.side_effect = OSError("storage unavailable")
    with pytest.raises(OSError):
        await file_uploads.store_upload(async_session, s3, row, b"original")
    async with session_scope() as other:
        tracked = await other.get(FileUpload, row.id)
        assert tracked is not None and tracked.first_used_at is None
        assert tracked.uploaded_at is not None


async def test_a_failed_keep_deletes_only_the_files_not_written() -> None:
    """The copies already written stay kept."""
    store = AsyncMock()
    store.put_attachment.side_effect = [None, RuntimeError("s3 down")]
    org = uuid4()
    async with session_scope() as db:
        row = CarrierVerification(
            organization_id=org,
            provider="twilio",
            country_code="GB",
            number_type="mobile",
            subject_type="person",
            state="rejected",
            requirements_version="v1",
        )
        db.add(row)
        await db.commit()
        files = [
            file_uploads.KeptFile("a", "a.jpg", "image/jpeg", b"\xff\xd8a"),
            file_uploads.KeptFile("b", "b.jpg", "image/jpeg", b"\xff\xd8b"),
        ]
        with pytest.raises(RuntimeError):
            await file_uploads.keep_verification_files(db, store, org, row.id, files)
        kept = (
            (
                await db.execute(
                    select(FileUpload.slot).where(FileUpload.verification_id == row.id)
                )
            )
            .scalars()
            .all()
        )
        assert kept == ["a"]


async def test_touch_copies_the_object_onto_itself() -> None:
    client = MagicMock()
    store = S3MailClient(client=client, bucket="b")
    await store.touch("k", "image/png", encrypt=True)
    kwargs = client.copy_object.call_args.kwargs
    assert kwargs["CopySource"] == {"Bucket": "b", "Key": "k"}
    assert kwargs["MetadataDirective"] == "REPLACE"
    assert kwargs["ServerSideEncryption"] == "AES256"


def test_sms_evidence_links_follow_the_evidence_rules() -> None:
    org, upload = uuid4(), uuid4()
    assert "sms_evidence" in file_uploads.PURPOSES
    assert file_uploads.max_bytes("sms_evidence") == MAX_EVIDENCE_BYTES
    key = object_key("sms_evidence", org, upload)
    assert key == f"sms-evidence/{org}/{upload}"
    # The link sweep deletes this prefix. A link id is 36 characters and an
    # evidence token 32, so no real file of the organization starts with it.
    assert file_uploads.object_prefix(key) == key
    token = new_evidence_token()
    assert len(token) == 32 and len(str(upload)) == 36
    assert not f"sms-evidence/{org}/{token}".startswith(key)


async def test_store_upload_refuses_sms_evidence(async_session) -> None:
    row = FileUpload(
        organization_id=uuid4(),
        purpose="sms_evidence",
        filename="shot.png",
        content_type="image/png",
    )
    with pytest.raises(ValueError):
        await file_uploads.store_upload(async_session, AsyncMock(), row, b"x")


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (b"\x89PNG\r\n\x1a\n rest", "image/png"),
        (b"\xff\xd8\xff\xe0 rest", "image/jpeg"),
        (b"%PDF-1.4", "application/pdf"),
        # Stricter than verification documents: the header comes first.
        (b"junk %PDF-1.4", None),
        (b"<svg></svg>", None),
        (b"", None),
    ],
)
def test_sniff_evidence_type(content: bytes, kind: str | None) -> None:
    assert sniff_evidence_type(content) == kind


@pytest.mark.parametrize(
    ("base", "public"),
    [
        ("https://api.example.com", True),
        ("https://203.0.113.7", False),  # documentation range: not global
        ("https://8.8.8.8", True),
        ("http://api.example.com", False),
        ("https://localhost", False),
        ("https://hail.local", False),
        ("https://api", False),
    ],
)
def test_public_evidence_base(monkeypatch, base: str, public: bool) -> None:
    monkeypatch.setattr("hailhq.core.sms_evidence.settings.hail_api_url", base)
    assert (public_evidence_base() == base) is public


async def test_the_database_takes_an_sms_evidence_link(async_session) -> None:
    org = uuid4()
    row = FileUpload(
        organization_id=org,
        purpose="sms_evidence",
        filename="shot.png",
        content_type="image/png",
        s3_key=object_key("sms_evidence", org, uuid4()),
    )
    async_session.add(row)
    await async_session.commit()
    assert (
        await async_session.execute(
            select(FileUpload.purpose).where(FileUpload.id == row.id)
        )
    ).scalar_one() == "sms_evidence"
