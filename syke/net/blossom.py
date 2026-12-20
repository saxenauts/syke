"""HTTP client for Blossom encrypted blob lockers and owner-signed public snapshot edge."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import httpx

from syke.net.keys import MAX_HTTP_AUTH_TTL_S, SykeIdentity, sign_nostr_http_auth

MIN_BLOB_TTL_SECONDS = 3600
MAX_BLOB_TTL_SECONDS = 90 * 24 * 3600


class BlossomError(RuntimeError):
    """Raised when the blind relay/Blossom locker rejects or fails a request."""


class BlossomSizeLimitError(BlossomError):
    """Raised when a downloaded blob exceeds the configured byte limit."""


@dataclass(frozen=True)
class UploadReceipt:
    sha256: str
    size: int
    blob_url: str
    relay_url: str


class BlossomClient:
    """Thin HTTPS client for Blossom BUD-01/02 blobs + Syke /public/{slug} + /healthz."""

    def __init__(self, relay_url: str, *, timeout: float = 30.0) -> None:
        self.relay_url = relay_url.rstrip("/")
        self.timeout = timeout

    def healthz(self) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=min(self.timeout, 10.0)) as client:
                resp = client.get(f"{self.relay_url}/healthz")
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else {"ok": False}
        except (httpx.HTTPError, ValueError) as exc:
            raise BlossomError(f"Relay health check failed ({self.relay_url}): {exc}") from exc

    def upload_blob(
        self,
        identity: SykeIdentity,
        ciphertext: bytes,
        *,
        ttl_seconds: int = 30 * 24 * 3600,
    ) -> UploadReceipt:
        sha256_hex = hashlib.sha256(ciphertext).hexdigest()
        clamped_ttl = max(MIN_BLOB_TTL_SECONDS, min(MAX_BLOB_TTL_SECONDS, int(ttl_seconds)))
        # Auth bearer token MUST be short-lived (<= 5 min); blob retention passes via X-Syke-TTL.
        auth_hdr = sign_nostr_http_auth(
            identity,
            action="upload",
            sha256_hex=sha256_hex,
            ttl_seconds=MAX_HTTP_AUTH_TTL_S,
        )
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.put(
                    f"{self.relay_url}/upload",
                    content=ciphertext,
                    headers={
                        "Authorization": auth_hdr,
                        "Content-Type": "application/octet-stream",
                        "X-SHA-256": sha256_hex,
                        "X-Syke-TTL": str(clamped_ttl),
                    },
                )
        except httpx.HTTPError as exc:
            raise BlossomError(f"Blob upload network error ({self.relay_url}): {exc}") from exc

        if resp.status_code not in {200, 201}:
            detail = resp.text.strip()[:240] or resp.reason_phrase
            raise BlossomError(f"Blob upload rejected ({resp.status_code}): {detail}")

        return UploadReceipt(
            sha256=sha256_hex,
            size=len(ciphertext),
            blob_url=f"{self.relay_url}/blob/{sha256_hex}",
            relay_url=self.relay_url,
        )

    def download_blob(self, sha256_hex: str, *, max_bytes: int | None = None) -> bytes:
        h = sha256_hex.lower().strip()
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")

        def _stream_url(client: httpx.Client, url: str) -> tuple[int, bytes]:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return resp.status_code, b""
                if max_bytes is not None:
                    raw_cl = resp.headers.get("content-length")
                    if raw_cl is not None:
                        try:
                            cl_val = int(raw_cl.strip())
                        except ValueError:
                            cl_val = -1
                        if cl_val > max_bytes:
                            raise BlossomSizeLimitError(
                                f"Blob Content-Length ({cl_val} bytes) exceeds "
                                f"limit ({max_bytes} bytes)"
                            )
                chunks = bytearray()
                for chunk in resp.iter_bytes():
                    if not chunk:
                        continue
                    if max_bytes is not None and len(chunks) + len(chunk) > max_bytes:
                        raise BlossomSizeLimitError(
                            f"Blob download exceeded limit ({max_bytes} bytes)"
                        )
                    chunks.extend(chunk)
                return 200, bytes(chunks)

        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
                status, raw = _stream_url(client, f"{self.relay_url}/{h}")
                if status == 404:
                    status, raw = _stream_url(client, f"{self.relay_url}/blob/{h}")
        except BlossomError:
            raise
        except httpx.HTTPError as exc:
            raise BlossomError(f"Blob download failed ({self.relay_url}): {exc}") from exc

        if status != 200:
            raise BlossomError(f"Blob not found or unreadable ({status})")

        actual = hashlib.sha256(raw).hexdigest()
        if actual != h:
            raise BlossomError(f"Downloaded blob failed SHA-256 check ({actual} != {h})")
        return raw

    def delete_blob(self, identity: SykeIdentity, sha256_hex: str) -> None:
        h = sha256_hex.lower().strip()
        auth_hdr = sign_nostr_http_auth(
            identity, action="delete", sha256_hex=h, ttl_seconds=MAX_HTTP_AUTH_TTL_S
        )
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.delete(
                    f"{self.relay_url}/{h}",
                    headers={"Authorization": auth_hdr},
                )
        except httpx.HTTPError as exc:
            raise BlossomError(f"Blob delete failed: {exc}") from exc
        if resp.status_code not in {200, 204, 404}:
            raise BlossomError(f"Blob delete rejected ({resp.status_code}): {resp.text.strip()}")

    def publish_public_html(
        self,
        identity: SykeIdentity,
        slug: str,
        html: str,
    ) -> dict[str, Any]:
        body = html.encode("utf-8")
        body_sha = hashlib.sha256(body).hexdigest()
        auth_hdr = sign_nostr_http_auth(
            identity,
            action="public",
            slug=slug,
            sha256_hex=body_sha,
            ttl_seconds=MAX_HTTP_AUTH_TTL_S,
        )
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.put(
                    f"{self.relay_url}/public/{slug}",
                    content=body,
                    headers={
                        "Authorization": auth_hdr,
                        "Content-Type": "text/html; charset=utf-8",
                    },
                )
        except httpx.HTTPError as exc:
            raise BlossomError(f"Public snapshot upload failed: {exc}") from exc
        if resp.status_code != 200:
            raise BlossomError(f"Public publish rejected ({resp.status_code}): {resp.text.strip()}")
        data = resp.json()
        return data if isinstance(data, dict) else {"ok": True, "slug": slug}

    def delete_public_html(self, identity: SykeIdentity, slug: str) -> None:
        auth_hdr = sign_nostr_http_auth(
            identity, action="public_delete", slug=slug, ttl_seconds=MAX_HTTP_AUTH_TTL_S
        )
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.delete(
                    f"{self.relay_url}/public/{slug}",
                    headers={"Authorization": auth_hdr},
                )
        except httpx.HTTPError as exc:
            raise BlossomError(f"Public delete failed: {exc}") from exc
        if resp.status_code not in {200, 204, 404}:
            raise BlossomError(f"Public delete rejected ({resp.status_code}): {resp.text.strip()}")
