"""Cross-language syke-blob-v1 AES-256-GCM encryption shared between Python and WebCrypto."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BLOB_VERSION = 0x01
BLOB_AAD = b"syke-blob-v1"
NONCE_LEN = 12
KEY_LEN = 32


@dataclass(frozen=True)
class EncryptedArtifact:
    ciphertext: bytes
    sha256: str
    key: bytes
    key_b64url: str
    plaintext_bytes: int
    ciphertext_bytes: int


def generate_blob_key() -> bytes:
    """Return a fresh cryptographically random 256-bit AES-GCM key."""
    return os.urandom(KEY_LEN)


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(encoded: str) -> bytes:
    pad = "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def encrypt_html_blob(
    html: str,
    *,
    title: str,
    source_ref: str,
    key: bytes | None = None,
    source_machine: str | None = None,
    created_at: int | None = None,
) -> EncryptedArtifact:
    """Gzip, wrap in JSON metadata envelope, and encrypt with syke-blob-v1 AES-256-GCM."""
    aes_key = key if key is not None else generate_blob_key()
    if len(aes_key) != KEY_LEN:
        raise ValueError(f"Expected {KEY_LEN}-byte AES-256 key, got {len(aes_key)}")

    html_bytes = html.encode("utf-8")
    compressed = gzip.compress(html_bytes, compresslevel=6)
    envelope: dict[str, Any] = {
        "v": 1,
        "kind": "html_page",
        "title": title,
        "mime": "text/html; charset=utf-8",
        "encoding": "gzip+base64",
        "created_at": created_at if created_at is not None else int(time.time()),
        "source_machine": source_machine or socket.gethostname(),
        "source_ref": source_ref,
        "body": base64.b64encode(compressed).decode("ascii"),
    }
    plaintext = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    nonce = os.urandom(NONCE_LEN)
    ct_and_tag = AESGCM(aes_key).encrypt(nonce, plaintext, BLOB_AAD)
    framed = bytes([BLOB_VERSION]) + nonce + ct_and_tag
    digest = hashlib.sha256(framed).hexdigest()

    return EncryptedArtifact(
        ciphertext=framed,
        sha256=digest,
        key=aes_key,
        key_b64url=b64url_encode(aes_key),
        plaintext_bytes=len(html_bytes),
        ciphertext_bytes=len(framed),
    )


def decrypt_html_blob(
    framed: bytes,
    *,
    key: bytes,
    expected_sha256: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Verify SHA-256 (if provided), decrypt syke-blob-v1, and return (html, metadata)."""
    if expected_sha256 is not None:
        actual = hashlib.sha256(framed).hexdigest()
        if actual != expected_sha256.lower().strip():
            raise ValueError(f"Blob SHA-256 mismatch: expected {expected_sha256}, got {actual}")

    if len(framed) < 1 + NONCE_LEN + 16:
        raise ValueError("Encrypted blob is truncated")
    if framed[0] != BLOB_VERSION:
        raise ValueError(f"Unsupported syke-blob version: {framed[0]}")

    nonce = framed[1 : 1 + NONCE_LEN]
    ct_and_tag = framed[1 + NONCE_LEN :]
    plaintext = AESGCM(key).decrypt(nonce, ct_and_tag, BLOB_AAD)
    envelope = json.loads(plaintext.decode("utf-8"))
    if not isinstance(envelope, dict) or envelope.get("v") != 1:
        raise ValueError("Invalid syke-blob envelope")

    body_b64 = envelope.get("body")
    if not isinstance(body_b64, str):
        raise ValueError("Missing body in syke-blob envelope")
    raw_body = base64.b64decode(body_b64)
    encoding = envelope.get("encoding")
    if encoding == "gzip+base64":
        html = gzip.decompress(raw_body).decode("utf-8")
    elif encoding == "base64":
        html = raw_body.decode("utf-8")
    else:
        raise ValueError(f"Unsupported syke-blob encoding: {encoding!r}")

    meta = {k: v for k, v in envelope.items() if k != "body"}
    return html, meta


def encrypt_json_blob(
    payload: dict[str, Any],
    *,
    key: bytes | None = None,
    source_machine: str | None = None,
    created_at: int | None = None,
) -> EncryptedArtifact:
    """Encrypt a JSON payload with syke-blob-v1 AES-256-GCM (for >24 KiB spillover)."""
    aes_key = key if key is not None else generate_blob_key()
    if len(aes_key) != KEY_LEN:
        raise ValueError(f"Expected {KEY_LEN}-byte AES-256 key, got {len(aes_key)}")

    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw_json, compresslevel=6)
    envelope: dict[str, Any] = {
        "v": 1,
        "kind": "json_payload",
        "mime": "application/json; charset=utf-8",
        "encoding": "gzip+base64",
        "created_at": created_at if created_at is not None else int(time.time()),
        "source_machine": source_machine or socket.gethostname(),
        "body": base64.b64encode(compressed).decode("ascii"),
    }
    plaintext = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    nonce = os.urandom(NONCE_LEN)
    ct_and_tag = AESGCM(aes_key).encrypt(nonce, plaintext, BLOB_AAD)
    framed = bytes([BLOB_VERSION]) + nonce + ct_and_tag
    digest = hashlib.sha256(framed).hexdigest()

    return EncryptedArtifact(
        ciphertext=framed,
        sha256=digest,
        key=aes_key,
        key_b64url=b64url_encode(aes_key),
        plaintext_bytes=len(raw_json),
        ciphertext_bytes=len(framed),
    )


def decrypt_json_blob(
    framed: bytes,
    *,
    key: bytes,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Decrypt a syke-blob-v1 JSON spillover blob back into a Python dict."""
    text, _meta = decrypt_html_blob(framed, key=key, expected_sha256=expected_sha256)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Decrypted spillover blob is not a JSON object")
    return data
