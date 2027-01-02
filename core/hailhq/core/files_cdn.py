"""Signed CloudFront links to knowledge files.

Optional: Terraform creates the distribution (infra/terraform/
cloudfront_files.tf) when HAIL_FILES_CDN_PRIVATE_KEY is set. It can read
``knowledge-documents/`` only. Without it, files go out as presigned S3 URLs.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from urllib.parse import quote

from botocore.signers import CloudFrontSigner
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from hailhq.core.config import settings

__all__ = ["sign_file_url"]

_PREFIX = "knowledge-documents/"


@lru_cache(maxsize=1)
def _signer(key_pair_id: str, private_key: str) -> CloudFrontSigner:
    key = load_pem_private_key(base64.b64decode(private_key), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("HAIL_FILES_CDN_PRIVATE_KEY is not an RSA key")
    # CloudFrontSigner builds links for CloudFront's default hash, SHA-1.
    return CloudFrontSigner(
        key_pair_id,
        lambda message: key.sign(message, padding.PKCS1v15(), hashes.SHA1()),
    )


def sign_file_url(
    key: str,
    *,
    ttl_seconds: int,
    response_content_type: str,
    response_content_disposition: str,
) -> str | None:
    """A CloudFront URL for ``key`` that works for ``ttl_seconds``, or None
    when the CDN is not set up or does not serve this key."""
    domain = settings.hail_files_cdn_domain
    key_pair_id = settings.hail_files_cdn_key_pair_id
    private_key = settings.hail_files_cdn_private_key
    if not (domain and key_pair_id and private_key and key.startswith(_PREFIX)):
        return None
    # Every reserved character is percent-encoded and the names are in order:
    # the same form S3 uses to check the signature CloudFront adds.
    query = "&".join(
        f"{name}={quote(value, safe='')}"
        for name, value in (
            ("response-content-disposition", response_content_disposition),
            ("response-content-type", response_content_type),
        )
    )
    return _signer(key_pair_id, private_key).generate_presigned_url(
        f"https://{domain}/{quote(key)}?{query}",
        date_less_than=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
