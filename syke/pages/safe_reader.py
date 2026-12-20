"""TOCTOU-safe, symlink-blocking in-place file reader, SSRF guard, and secret scanner."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import stat
import sys
from pathlib import Path
from urllib.parse import urlsplit

MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB

# Non-overridable path segment and filename denylist.
_DENIED_SEGMENTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".git",
        ".kube",
        ".docker",
        ".claude",
        ".codex",
        ".syke",
        "pi-agent",
    }
)
_DENIED_EXACT_NAMES = frozenset(
    {
        ".env",
        ".envrc",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "syke.db",
        "syke.db-wal",
        "syke.db-shm",
        "auth.json",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "owner.nsec",
        "device.nsec",
    }
)
_DENIED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".nsec", ".kdbx")

# Post-bundle secret-content patterns (matches are reported by label only, never value).
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{24,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("Nostr private key (nsec)", re.compile(r"\bnsec1[02-9ac-hj-np-z]{58}\b")),
    ("Stripe live secret key", re.compile(r"\bsk_live_[0-9a-zA-Z]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    (
        "JWT token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "Bearer authorization token",
        re.compile(r"(?i)Authorization\s*:\s*Bearer\s+[A-Za-z0-9._\-]{20,}"),
    ),
    (
        "Raw hex private key",
        re.compile(
            r"(?i)\b(?:nsec|privkey|private_key|secret_key|sk_hex|skHex)\s*[:=]\s*[\"']?[0-9a-f]{64}[\"']?"
        ),
    ),
)


class SafeReadError(ValueError):
    """Raised when a file violates root containment, symlink, or secret-path rules."""


class SecretLeakError(ValueError):
    """Raised when bundled output appears to contain live credentials or private keys."""

    def __init__(self, labels: list[str]) -> None:
        self.labels = labels
        joined = ", ".join(labels)
        super().__init__(f"Refused: bundled content matched sensitive secret pattern(s): {joined}")


def _is_windows_reparse_point(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def _is_real_dir_no_symlink(path: Path) -> bool:
    """Return True iff ``path`` exists as a real directory (never a symlink/reparse point)."""
    try:
        lst = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or _is_windows_reparse_point(lst):
        return False
    return stat.S_ISDIR(lst.st_mode)


def _workspace_pages_roots() -> tuple[Path, ...]:
    """Return resolved, non-symlinked ``workspace/pages`` roots allowed to bypass ``.syke``.

    Resolves dynamically from ``syke.config`` and ``SYKE_WORKSPACE_ROOT`` (plus ``Path.home()``)
    so runtime overrides and test monkeypatching work without creating directories on disk.
    """
    import syke.config as syke_config

    raw_candidates: list[Path] = []
    ws_env = os.environ.get("SYKE_WORKSPACE_ROOT", "").strip()
    if ws_env:
        raw_candidates.append(Path(ws_env).expanduser() / "pages")
    raw_candidates.append(Path(syke_config.SYKE_HOME).expanduser() / "workspace" / "pages")
    raw_candidates.append(Path.home() / ".syke" / "workspace" / "pages")

    resolved: list[Path] = []
    seen: set[Path] = set()
    for cand in raw_candidates:
        # Reject if pages/, workspace/, or .syke/ itself is a symlink/junction.
        if not _is_real_dir_no_symlink(cand):
            continue
        ws_dir = cand.parent
        if not _is_real_dir_no_symlink(ws_dir):
            continue
        if ws_dir.parent.name.lower() == ".syke" and not _is_real_dir_no_symlink(ws_dir.parent):
            continue
        try:
            rp = cand.resolve(strict=True)
        except OSError:
            continue
        if rp not in seen:
            seen.add(rp)
            resolved.append(rp)
    return tuple(resolved)


def _matching_workspace_pages_root(path: Path) -> Path | None:
    """Return the allowed ``workspace/pages`` root strictly containing ``path``, or None."""
    for pages_root in _workspace_pages_roots():
        try:
            rel = path.relative_to(pages_root)
        except ValueError:
            continue
        if rel.parts:
            return pages_root
    return None


def _check_segment_list(parts: list[str], *, allow_dot_syke: bool = False) -> None:
    for i, part in enumerate(parts):
        if i > 0 and parts[i - 1] == ".config" and (part == "gh" or part.startswith("gh-")):
            raise SafeReadError(f"Refusing denied GitHub CLI config path: .config/{part}")
        if i > 0 and parts[i - 1] == ".syke" and part == "network":
            raise SafeReadError("Refusing Syke network directory")
        if part in _DENIED_SEGMENTS and not (allow_dot_syke and part == ".syke"):
            raise SafeReadError(f"Refusing denied sensitive directory segment: {part}")
        if part == "keys" and i > 0 and parts[i - 1] == "network":
            raise SafeReadError("Refusing Syke network keys directory")


def _check_denied_path(path: Path, *, pages_root: Path | None = None) -> None:
    matched_pages = pages_root if pages_root is not None else _matching_workspace_pages_root(path)
    if matched_pages is not None:
        try:
            rel = path.relative_to(matched_pages)
        except ValueError:
            matched_pages = None
        else:
            if not rel.parts:
                matched_pages = None
            else:
                # Carve-out applies ONLY to the Syke installation's own `.syke` prefix above
                # `workspace/pages/`. Any denied segment (including nested `.syke`, `.git`,
                # `.ssh`, `pi-agent`, `network/keys`) inside `workspace/pages/` remains denied.
                _check_segment_list(
                    [p.lower() for p in matched_pages.parts],
                    allow_dot_syke=True,
                )
                _check_segment_list([p.lower() for p in rel.parts], allow_dot_syke=False)

    if matched_pages is None:
        _check_segment_list([p.lower() for p in path.parts], allow_dot_syke=False)

    name = path.name.lower()
    if name in _DENIED_EXACT_NAMES or name.startswith(".env.") or name.startswith("credentials"):
        raise SafeReadError(f"Refusing denied sensitive filename: {path.name}")
    if any(name.endswith(sfx) for sfx in _DENIED_SUFFIXES):
        raise SafeReadError(f"Refusing denied sensitive extension: {path.name}")
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        raise SafeReadError(f"Refusing SSH key file: {path.name}")


_MACOS_SYSTEM_SYMLINK_PREFIXES: dict[Path, Path] = {
    Path("/tmp"): Path("/private/tmp"),
    Path("/var"): Path("/private/var"),
    Path("/etc"): Path("/private/etc"),
}


def _is_allowed_system_symlink(cur: Path) -> bool:
    if sys.platform != "darwin":
        return False
    expected = _MACOS_SYSTEM_SYMLINK_PREFIXES.get(cur)
    if expected is None:
        return False
    try:
        return cur.resolve(strict=True) == expected
    except OSError:
        return False


def verify_no_symlink_components(path: Path) -> None:
    """Verify no symlink or reparse-point components exist anywhere along ``path``.

    Allows only standard macOS system root aliases (/var -> /private/var,
    /tmp -> /private/tmp, /etc -> /private/etc).
    """
    abs_path = Path(os.path.abspath(os.path.expanduser(str(path))))
    parts = abs_path.parts
    if not parts:
        return
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        try:
            lst = os.lstat(cur)
        except FileNotFoundError as exc:
            raise SafeReadError(f"File not found: {path}") from exc
        except OSError as exc:
            raise SafeReadError(f"Cannot inspect path {cur}: {exc}") from exc
        if stat.S_ISLNK(lst.st_mode) or _is_windows_reparse_point(lst):
            if _is_allowed_system_symlink(cur):
                continue
            raise SafeReadError(f"Refusing symlink or junction in path: {cur}")


def _verify_no_symlinks_between(root: Path, target: Path) -> None:
    """Walk every path segment from root down to target, rejecting symlinks/reparse points."""
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise SafeReadError(f"Path escapes allowed root directory: {target}") from exc

    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            lst = os.lstat(cur)
        except OSError as exc:
            raise SafeReadError(f"Cannot inspect path {cur}: {exc}") from exc
        if stat.S_ISLNK(lst.st_mode) or _is_windows_reparse_point(lst):
            raise SafeReadError(f"Refusing symlink or junction inside asset tree: {cur}")


def safe_read_under_root(
    root: Path,
    candidate: Path,
    *,
    max_bytes: int = MAX_SINGLE_FILE_BYTES,
) -> bytes:
    """Safely read a regular file strictly contained inside ``root`` without following symlinks."""
    resolved_root = root.expanduser().resolve(strict=True)
    # Build un-followed lexical path relative to resolved_root if candidate is relative.
    raw_target = (resolved_root / candidate) if not candidate.is_absolute() else candidate
    # Normalize '..' lexically BEFORE checking symlinks so '..' escapes fail immediately.
    lexical_target = Path(os.path.normpath(str(raw_target)))
    try:
        lexical_target.relative_to(resolved_root)
    except ValueError as exc:
        raise SafeReadError(f"Path escapes allowed root directory: {candidate}") from exc

    lexical_pages_root = _matching_workspace_pages_root(lexical_target)
    _check_denied_path(lexical_target, pages_root=lexical_pages_root)
    _verify_no_symlinks_between(resolved_root, lexical_target)
    if lexical_pages_root is not None:
        _verify_no_symlinks_between(lexical_pages_root, lexical_target)

    # Also verify resolved path remains inside root (catches tricky case/mount aliases)
    resolved_target = lexical_target.resolve(strict=True)
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise SafeReadError(f"Resolved path escapes allowed root: {candidate}") from exc
    if lexical_pages_root is not None:
        try:
            resolved_target.relative_to(lexical_pages_root)
        except ValueError as exc:
            raise SafeReadError(
                f"Resolved path escapes workspace pages directory: {candidate}"
            ) from exc
    resolved_pages_root = _matching_workspace_pages_root(resolved_target)
    _check_denied_path(resolved_target, pages_root=resolved_pages_root)

    lst = os.lstat(resolved_target)
    if not stat.S_ISREG(lst.st_mode):
        raise SafeReadError(f"Refusing non-regular file: {resolved_target}")
    if lst.st_nlink > 1:
        raise SafeReadError(f"Refusing hardlinked file: {resolved_target}")
    if lst.st_size > max_bytes:
        raise SafeReadError(
            f"File exceeds size cap ({lst.st_size} bytes > {max_bytes} bytes): {resolved_target}"
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(resolved_target), flags)
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise SafeReadError(f"TOCTOU mismatch while opening {resolved_target}")
        if not stat.S_ISREG(fst.st_mode):
            raise SafeReadError(f"Opened descriptor is not a regular file: {resolved_target}")
        if fst.st_nlink > 1:
            raise SafeReadError(f"Refusing hardlinked file: {resolved_target}")
        if fst.st_size > max_bytes:
            raise SafeReadError(f"File grew past size cap: {resolved_target}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1  # owned by file handle now
            data = fh.read(max_bytes + 1)
    finally:
        if fd != -1:
            os.close(fd)

    if len(data) > max_bytes:
        raise SafeReadError(f"File exceeded {max_bytes} bytes while reading: {resolved_target}")
    return data


def scan_text_for_secrets(text: str) -> list[str]:
    """Return unique labels of any credential/key patterns detected in ``text``."""
    found: list[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            found.append(label)
    return found


def validate_external_url_no_ssrf(url: str) -> str:
    """Validate an external asset URL is public HTTPS only (blocks localhost/LAN/metadata IPs)."""
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https":
        raise SafeReadError(f"Refusing non-HTTPS external asset URL: {url}")
    host = parsed.hostname
    if not host:
        raise SafeReadError(f"Missing hostname in external URL: {url}")
    if host.lower() in {"localhost", "localhost.localdomain"} or host.lower().endswith(".local"):
        raise SafeReadError(f"Refusing local hostname in external URL: {host}")

    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SafeReadError(f"Cannot resolve external host {host}: {exc}") from exc
    if not infos:
        raise SafeReadError(f"No IP addresses resolved for {host}")

    for _family, _socktype, _proto, _canon, sockaddr in infos:
        raw_ip = sockaddr[0]
        ip = ipaddress.ip_address(raw_ip)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise SafeReadError(f"SSRF blocked: {host} resolved to non-public IP {raw_ip}")
    return url.strip()
