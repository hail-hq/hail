import base64
import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from hailhq.core.config import settings
from hailhq.core.files_cdn import sign_file_url

_KEY = "knowledge-documents/org/file.attempt"
_TYPES = {
    "response_content_type": "application/pdf",
    "response_content_disposition": "inline; filename*=UTF-8''H%C3%A4llo%20*.pdf",
}


def _encoded(key) -> str:
    return base64.b64encode(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    ).decode()


@pytest.fixture
def cdn_key(monkeypatch: pytest.MonkeyPatch) -> rsa.RSAPrivateKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(settings, "hail_files_cdn_domain", "files.example.test")
    monkeypatch.setattr(settings, "hail_files_cdn_key_pair_id", "KEXAMPLE")
    monkeypatch.setattr(settings, "hail_files_cdn_private_key", _encoded(key))
    return key


def test_link_is_signed_for_this_file_these_headers_and_this_time(cdn_key) -> None:
    before = int(time.time())
    url = sign_file_url(_KEY, ttl_seconds=300, **_TYPES)
    assert url is not None
    resource, signed = url.split("&Expires=")
    parts = urlsplit(url)
    query = parse_qs(parts.query, strict_parsing=True)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "files.example.test",
        f"/{_KEY}",
    )
    assert query["response-content-type"] == [_TYPES["response_content_type"]]
    assert query["response-content-disposition"] == [
        _TYPES["response_content_disposition"]
    ]
    # CloudFront reads a bare * in a signed address as "anything".
    assert "*" not in url
    assert query["Key-Pair-Id"] == ["KEXAMPLE"]
    expires = int(query["Expires"][0])
    assert before + 299 <= expires <= int(time.time()) + 300

    policy = json.dumps(
        {
            "Statement": [
                {
                    "Resource": resource,
                    "Condition": {"DateLessThan": {"AWS:EpochTime": expires}},
                }
            ]
        },
        separators=(",", ":"),
    )
    signature = base64.b64decode(
        query["Signature"][0].translate(str.maketrans("-_~", "+=/"))
    )
    cdn_key.public_key().verify(
        signature, policy.encode(), padding.PKCS1v15(), hashes.SHA1()
    )


@pytest.mark.parametrize(
    "missing",
    [
        "hail_files_cdn_domain",
        "hail_files_cdn_key_pair_id",
        "hail_files_cdn_private_key",
    ],
)
def test_no_link_until_every_setting_is_there(cdn_key, monkeypatch, missing) -> None:
    monkeypatch.setattr(settings, missing, "")
    assert sign_file_url(_KEY, ttl_seconds=300, **_TYPES) is None


@pytest.mark.parametrize("key", ["raw/message", "attachments/a/b", "x/" + _KEY])
def test_no_link_for_anything_but_knowledge_files(cdn_key, key) -> None:
    assert sign_file_url(key, ttl_seconds=300, **_TYPES) is None


def test_a_key_of_another_kind_is_refused(cdn_key, monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "hail_files_cdn_private_key",
        _encoded(ec.generate_private_key(ec.SECP256R1())),
    )
    with pytest.raises(ValueError, match="RSA"):
        sign_file_url(_KEY, ttl_seconds=300, **_TYPES)
