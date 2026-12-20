"""OS-level sandbox for model-invoked tools.

Generates a macOS Seatbelt profile with deny-default access. The current
user's home directory is readable so Syke can inspect computer evidence at
its authoritative path. Ordinary home files remain non-writable.

Persistent write access is restricted to the supplied workspace and durable
runtime subtree. Sessions, receipts, records, and recovery state remain
read-only.
"""

from __future__ import annotations

import functools
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from syke.config import DEFAULT_USER, user_control_dir
from syke.runtime.child_env import child_temp_paths

logger = logging.getLogger(__name__)

# System paths Node.js needs to start and run.
_SYSTEM_READ_PATHS = [
    "/usr",
    "/bin",
    "/sbin",
    "/etc",
    "/private/etc",
    "/System",
    "/Library",
    "/opt/homebrew",
    "/dev",
    "/private/var/db",  # dyld shared cache
    "/private/var/select",  # shell symlinks (sh → bash)
]


def sandbox_read_paths() -> tuple[str, ...]:
    """Return the computer read roots configured for model-invoked tools."""
    return (str(Path.home().expanduser().resolve()),)


_CLAUDE_CODE_CREDENTIAL_FILES: tuple[str, ...] = (
    ".credentials.json",
    ".credentials.json.sealed",
    "credentials.json",
    "auth.json",
)

_CLAUDE_DESKTOP_CREDENTIAL_ENTRIES: tuple[str, ...] = (
    "Cookies",
    "Cookies-journal",
    "config.json",
    "claude_desktop_config.json",
    "buddy-tokens.json",
    "cli-session-handles.key",
    "Local Storage",
    "Session Storage",
    "Network Persistent State",
    "Partitions",
)

_SEATBELT_ERE_META = frozenset(r"\.^$*+?()[]{}|")


def _escape_seatbelt_regex(literal: str) -> str:
    """Escape a filesystem path prefix for use inside a Seatbelt SBPL ERE literal."""
    out: list[str] = []
    for ch in literal:
        if ch == '"':
            out.append(r"\"")
        elif ch in _SEATBELT_ERE_META:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _credential_deny_paths() -> list[str]:
    """Paths under the readable home that model tools must never read.

    Home is readable so Syke can observe the computer, but credentials are not
    evidence. The Pi host process reads its own auth outside the sandbox.
    """
    from syke.pi_state import get_pi_agent_dir

    home = Path.home().expanduser().resolve()
    candidates: list[Path] = [
        Path(get_pi_agent_dir()),
        home / ".syke" / "pi-agent",
        home / ".syke" / "network",
        home / ".syke" / "network" / "keys",
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".netrc",
        home / ".config" / "gh",
        home / ".codex" / "auth.json",
        home / ".pi" / "agent" / "auth.json",
        home / ".local" / "share" / "opencode" / "auth.json",
        *(home / ".claude" / name for name in _CLAUDE_CODE_CREDENTIAL_FILES),
        home / ".claude.json",
        home / ".kube",
        home / ".docker",
        home / ".npmrc",
        home / ".pypirc",
    ]
    config_dir = home / ".config"
    try:
        if config_dir.is_dir():
            for match in sorted(config_dir.iterdir()):
                low = match.name.lower()
                if low == "gh" or low.startswith("gh-"):
                    candidates.append(match)
    except OSError:
        pass
    claude_dir = home / ".claude"
    try:
        if claude_dir.is_dir():
            for match in sorted(claude_dir.glob("settings-*.json")):
                candidates.append(match)
    except OSError:
        pass
    claude_desktop_roots: list[Path] = [
        home / "Library" / "Application Support" / "Claude",
        home / ".config" / "Claude",
        home / "AppData" / "Roaming" / "Claude",
    ]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        appdata_path = Path(appdata)
        candidates.append(appdata_path / "GitHub CLI")
        claude_desktop_roots.append(appdata_path / "Claude")
    for desktop_root in claude_desktop_roots:
        for entry in _CLAUDE_DESKTOP_CREDENTIAL_ENTRIES:
            candidates.append(desktop_root / entry)
    return list(dict.fromkeys(str(Path(c).expanduser().resolve()) for c in candidates))


def _local_web_port() -> int:
    raw = os.environ.get("SYKE_WEB_PORT", "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    from syke.config import WEB_PORT

    return int(WEB_PORT)


def is_restricted_daemon_socket_path(path: Path) -> bool:
    """Return True only for restricted token-scoped sockets (daemon-*-ro.sock / r-*.sock)."""
    name = path.name
    return name.endswith("-ro.sock") or (name.startswith("r-") and name.endswith(".sock"))


def _privileged_daemon_socket_rules(
    daemon_socket_path: Path | None,
) -> tuple[list[str], list[str], Path | None]:
    """Compute IPC dirs/paths to DENY and the single optional restricted RO socket to ALLOW.

    Privileged host daemon sockets (`daemon-<user>.sock` / `d-<digest>.sock`) are
    NEVER allowed inside any tool sandbox.
    """
    from syke.daemon.ipc import IPC_DIR, _private_runtime_dir, socket_path_for_user

    home = Path.home().expanduser().resolve()
    deny_dirs_raw: list[Path] = [
        home / ".config" / "syke",
        home / ".syke" / "run",
        IPC_DIR,
        _private_runtime_dir(),
    ]
    deny_literals_raw: list[Path] = [
        socket_path_for_user(DEFAULT_USER),
        home / ".config" / "syke" / f"daemon-{DEFAULT_USER}.sock",
    ]

    allowed_ro_socket: Path | None = None
    if daemon_socket_path is not None:
        resolved_sock = daemon_socket_path.expanduser().resolve()
        deny_dirs_raw.append(resolved_sock.parent)
        if is_restricted_daemon_socket_path(resolved_sock):
            allowed_ro_socket = resolved_sock
            if resolved_sock.name.endswith("-ro.sock"):
                sibling_priv = resolved_sock.with_name(
                    resolved_sock.name.removesuffix("-ro.sock") + ".sock"
                )
                deny_literals_raw.append(sibling_priv)
        else:
            # Caller passed a non-restricted socket (e.g., privileged daemon-<user>.sock):
            # explicitly deny it and NEVER allow it.
            deny_literals_raw.append(resolved_sock)

    deny_dirs: list[str] = []
    for d in deny_dirs_raw:
        deny_dirs.extend(_path_aliases(str(d.expanduser().resolve())))
    deny_literals: list[str] = []
    for p in deny_literals_raw:
        deny_literals.extend(_path_aliases(str(p.expanduser().resolve())))
    return (
        list(dict.fromkeys(deny_dirs)),
        list(dict.fromkeys(deny_literals)),
        allowed_ro_socket,
    )


def _parent_listing_paths(paths: list[str]) -> list[str]:
    """Generate literal (directory-listing-only) rules for parent directories.

    Node.js needs to list parent directories during module resolution.
    Using 'literal' instead of 'subpath' allows directory listing without
    granting access to file contents.
    """
    parents: set[str] = set()
    for p in paths:
        current = Path(p)
        for parent in current.parents:
            s = str(parent)
            if s == "/":
                parents.add("/")
            else:
                parents.update(_path_aliases(s))
    return sorted(parents)


def _path_aliases(path: str) -> list[str]:
    """Return macOS aliases for symlinked roots like /tmp and /private/tmp."""
    if path in {"/", "/private"}:
        return [path]
    aliases = [path]
    if path.startswith("/private/"):
        aliases.append(path.removeprefix("/private"))
    elif not path.startswith("/dev"):
        aliases.append(f"/private{path}")
    return list(dict.fromkeys(aliases))


def _node_runtime_paths() -> list[str]:
    """Runtime files needed by the sandboxed one-shot tool worker."""
    node_link = Path.home() / ".syke" / "bin" / "node"
    paths = [str(node_link.parent.resolve())]
    if node_link.exists():
        paths.append(str(node_link.resolve().parent.parent))
    return list(dict.fromkeys(paths))


def _write_paths(
    workspace_root: Path,
    runtime_root: Path,
    *,
    remote_readonly: bool = False,
    workspace_ro: bool | None = None,
) -> list[str]:
    """Persistent paths the controller can write to."""
    runtime = str(runtime_root.expanduser().resolve())
    effective_ro = remote_readonly if workspace_ro is None else bool(workspace_ro)
    if effective_ro:
        runtime_tmp = str((runtime_root / "tmp").expanduser().resolve())
        targets = (runtime_tmp, "/dev")
    else:
        workspace = str(workspace_root.expanduser().resolve())
        targets = (workspace, runtime, "/dev")
    aliased: list[str] = []
    for p in targets:
        aliased.extend(_path_aliases(p))
    return list(dict.fromkeys(aliased))


def generate_seatbelt_profile(
    workspace_root: Path,
    *,
    control_root: Path | None = None,
    runtime_root: Path | None = None,
    extra_temp_dirs: tuple[str, ...] | None = None,
    remote_readonly: bool = False,
    workspace_ro: bool | None = None,
    deny_network: bool | None = None,
    extra_deny_paths: tuple[str, ...] | list[str] | None = None,
    allow_ro_socket: bool = True,
    daemon_socket_path: Path | None = None,
) -> str:
    """Generate a macOS Seatbelt profile for Syke's model tools.

    deny-default: everything is blocked unless explicitly allowed.
    The user's home and protected Syke history are readable. Only the workspace
    and control/runtime are writable (or runtime/tmp only when workspace_ro=True).
    """
    effective_workspace_ro = bool(remote_readonly) if workspace_ro is None else bool(workspace_ro)
    effective_deny_network = bool(remote_readonly) if deny_network is None else bool(deny_network)
    workspace_path = workspace_root.expanduser().resolve()
    control_path = (
        control_root.expanduser().resolve()
        if control_root is not None
        else user_control_dir("").resolve()
    )
    runtime_path = (
        runtime_root.expanduser().resolve()
        if runtime_root is not None
        else control_path / "runtime"
    )
    if runtime_path == control_path or not runtime_path.is_relative_to(control_path):
        raise ValueError("Syke runtime must be inside the control boundary")
    if (
        workspace_path == control_path
        or workspace_path.is_relative_to(control_path)
        or control_path.is_relative_to(workspace_path)
    ):
        raise ValueError("Syke workspace and control boundaries must not overlap")

    workspace = str(workspace_path)
    temp_paths = child_temp_paths(extra_temp_dirs=extra_temp_dirs)

    deny_ipc_dirs, deny_priv_sockets, allowed_ro_socket = _privileged_daemon_socket_rules(
        daemon_socket_path if allow_ro_socket else None
    )
    if not allow_ro_socket:
        allowed_ro_socket = None

    model_read_paths = list(sandbox_read_paths())
    protected_paths = [str(control_path)]
    protected_write_paths = [
        str(control_path / name) for name in ("sessions", "receipts", "records", "recovery")
    ]
    # Installed Syke code is inspectable but never writable.
    core_paths = [str(Path(__file__).resolve().parents[1])]
    ro_socket_scope = [str(allowed_ro_socket)] if allowed_ro_socket is not None else []
    all_scoped_paths = (
        [workspace, *temp_paths]
        + model_read_paths
        + _node_runtime_paths()
        + core_paths
        + protected_paths
        + ro_socket_scope
    )
    parent_paths = _parent_listing_paths(all_scoped_paths)

    lines: list[str] = []

    # Deny everything by default
    lines.append("(version 1)")
    lines.append("(deny default)")
    lines.append("(deny file-read*)")
    lines.append("")

    # Process lifecycle
    lines.append("; Process lifecycle")
    lines.append("(allow process-exec)")
    lines.append("(allow process-fork)")
    lines.append("(allow signal (target same-sandbox))")
    lines.append("")

    # System calls Node.js needs
    lines.append("; System")
    lines.append("(allow sysctl-read)")
    lines.append("(allow mach-lookup)")
    lines.append("(allow mach-register)")
    lines.append("(allow file-ioctl)")
    lines.append("")

    if effective_deny_network:
        # Network DENIED for sandboxed tools (Pi host calls LLM API outside sandbox).
        # Privileged daemon socket is DENIED; optional narrow allowlist ONLY for the
        # token-scoped restricted socket (`daemon-<user>-ro.sock`) when enabled.
        lines.append("; Network — DENIED for sandboxed tools")
        lines.append("(deny network*)")
        for priv_alias in deny_priv_sockets:
            lines.append(
                f'(deny network-outbound (remote unix-socket (path-literal "{priv_alias}")))'
            )
        if allowed_ro_socket is not None:
            sock_str = str(allowed_ro_socket)
            lines.append("; Local daemon restricted IPC socket — token-scoped peer delegation")
            for alias in _path_aliases(sock_str):
                lines.append(
                    f'(allow network-outbound (remote unix-socket (path-literal "{alias}")))'
                )
        lines.append("")
    else:
        # Network — outbound allowed for local tools, EXCEPT local web server & privileged sockets.
        web_port = _local_web_port()
        lines.append("; Network — outbound for API calls")
        lines.append("(allow network-outbound)")
        lines.append("(allow system-socket)")
        lines.append("; Local timeline/pairing web server — DENIED inside tool sandboxes")
        # In Seatbelt SBPL, "localhost:<port>" matches both 127.0.0.1 and [::1].
        lines.append(f'(deny network-outbound (remote ip "localhost:{web_port}"))')
        lines.append("; Privileged host daemon IPC sockets — DENIED inside all tool sandboxes")
        for ipc_dir in deny_ipc_dirs:
            lines.append(f'(deny network-outbound (remote unix-socket (subpath "{ipc_dir}")))')
        for priv_alias in deny_priv_sockets:
            lines.append(
                f'(deny network-outbound (remote unix-socket (path-literal "{priv_alias}")))'
            )
        if allowed_ro_socket is not None:
            sock_str = str(allowed_ro_socket)
            lines.append("; Local daemon restricted IPC socket — token-scoped only")
            for alias in _path_aliases(sock_str):
                lines.append(
                    f'(allow network-outbound (remote unix-socket (path-literal "{alias}")))'
                )
        lines.append("")

    # System read paths (subpath = full read access)
    lines.append("; System paths (Node.js runtime)")
    for p in _SYSTEM_READ_PATHS:
        lines.append(f'(allow file-read* (subpath "{p}"))')
        lines.append(f'(allow file-map-executable (subpath "{p}"))')
    lines.append("")

    # Temp dirs are readable. Durable Pi spill output is redirected into the
    # separately writable runtime subtree below.
    lines.append("; Temp directories")
    for temp_path in temp_paths:
        for p in _path_aliases(temp_path):
            lines.append(f'(allow file-read* (subpath "{p}"))')
    lines.append("")

    # Workspace (full read + write)
    lines.append("; Workspace — full access")
    for p in _path_aliases(workspace):
        lines.append(f'(allow file-read* (subpath "{p}"))')
        lines.append(f'(allow file-map-executable (subpath "{p}"))')
    lines.append("")

    lines.append("; Node runtime for sandboxed tool workers")
    for p in _node_runtime_paths():
        lines.append(f'(allow file-read* (subpath "{p}"))')
        lines.append(f'(allow file-map-executable (subpath "{p}"))')
    lines.append("")

    lines.append("; Installed Syke core — inspectable, never writable")
    for p in core_paths:
        for alias in _path_aliases(p):
            lines.append(f'(allow file-read* (subpath "{alias}"))')
    lines.append("")

    # Computer evidence stays authoritative at its original path.
    if model_read_paths:
        lines.append("; Current user home — read only")
        for p in model_read_paths:
            for alias in _path_aliases(p):
                lines.append(f'(allow file-read* (subpath "{alias}"))')
        lines.append("")

    lines.append("; Syke control state — inspectable; writes scoped below")
    for p in protected_paths:
        for alias in _path_aliases(p):
            lines.append(f'(allow file-read* (subpath "{alias}"))')
    lines.append("")

    # Parent directory traversal — literal (listing only, not content)
    lines.append("; Parent directory traversal (listing only)")
    for p in parent_paths:
        lines.append(f'(allow file-read* (literal "{p}"))')
    lines.append("")

    # Later Seatbelt rules win, so placing credential & extra space denies after all read allows
    # ensures secrets, .env files, and restricted local_only spaces are never readable.
    lines.append("; Credentials — never readable by model tools")
    all_deny_read = list(_credential_deny_paths())
    if extra_deny_paths:
        for p in extra_deny_paths:
            if isinstance(p, str) and p.strip():
                resolved = str(Path(p).expanduser().resolve())
                if resolved not in all_deny_read:
                    all_deny_read.append(resolved)
    for p in all_deny_read:
        for alias in _path_aliases(p):
            lines.append(f'(deny file-read* (subpath "{alias}"))')
    home_resolved = str(Path.home().expanduser().resolve())
    for alias in _path_aliases(home_resolved):
        escaped_home = _escape_seatbelt_regex(alias)
        lines.append(
            f'(deny file-read* (regex #"^{escaped_home}/\\.claude/settings-[^/]+\\.json$"))'
        )
    lines.append('(deny file-read* (regex #"/\\.env($|\\.|/|rc$)"))')
    lines.append("")

    if allowed_ro_socket is not None:
        lines.append("; Restricted daemon IPC socket metadata (stat/exists)")
        for alias in _path_aliases(str(allowed_ro_socket)):
            lines.append(f'(allow file-read-metadata (literal "{alias}"))')
        lines.append("")

    # Write access — controller-owned learned state (or tmp-only when workspace_ro=True).
    if effective_workspace_ro:
        lines.append("; Write access — read-only workspace mode (tmp + /dev only)")
    else:
        lines.append("; Write access — workspace and durable runtime")
    for p in _write_paths(
        workspace_path,
        runtime_path,
        remote_readonly=remote_readonly,
        workspace_ro=effective_workspace_ro,
    ):
        lines.append(f'(allow file-write* (subpath "{p}"))')
    lines.append("")

    # Stock macOS /bin/bash 3.2.57 (and Homebrew bash when TMPDIR is unset)
    # checks /tmp or /var/tmp writeability and creates/reads/unlinks sh-thd-*
    # (or sh-thd.*) scratch files for heredocs. Keep ordinary /tmp listing and
    # arbitrary file creation denied.
    lines.append("; Bash heredoc scratch files — scoped sh-thd temp files only")
    lines.append("(allow file-read-metadata")
    for tmp_dir in ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp"):
        lines.append(f'    (literal "{tmp_dir}")')
    lines[-1] += ")"
    lines.append("(allow file-write-data")
    for tmp_dir in ("/private/tmp", "/private/var/tmp"):
        lines.append(f'    (literal "{tmp_dir}")')
    lines[-1] += ")"
    for heredoc_regex in (
        r"^/private/tmp/sh-thd-[^/]+$",
        r"^/private/tmp/sh-thd\.[^/]+$",
        r"^/private/var/tmp/sh-thd-[^/]+$",
        r"^/private/var/tmp/sh-thd\.[^/]+$",
    ):
        lines.append(f'(allow file-read* (regex #"{heredoc_regex}"))')
        lines.append(f'(allow file-write* (regex #"{heredoc_regex}"))')
    lines.append("")

    lines.append("; Protected Syke evidence — explicit write deny")
    for p in protected_write_paths:
        for alias in _path_aliases(p):
            lines.append(f'(deny file-write* (subpath "{alias}"))')
    lines.append("")

    # Prevent renaming/modifying/deleting .env files inside writable roots (e.g. `mv .env x.txt`).
    lines.append("; .env files — never writable, movable, or deletable")
    lines.append('(deny file-write* (regex #"/\\.env($|\\.|/|rc$)"))')
    lines.append("")

    # The -wal file holds saved memories not yet folded into syke.db, so
    # deleting or renaming it loses them. SQLite still writes all three.
    lines.append("; syke.db and its WAL — writable, never deleted or renamed")
    for name in ("syke.db", "syke.db-wal", "syke.db-shm"):
        for alias in _path_aliases(str(workspace_path / name)):
            lines.append(f'(deny file-write-unlink (literal "{alias}"))')
    lines.append("")

    logger.info(
        "Sandbox profile: %d computer read roots, %d parent listing paths",
        len(model_read_paths),
        len(parent_paths),
    )
    return "\n".join(lines)


def is_sandbox_disabled() -> bool:
    """Return True only when SYKE_DISABLE_SANDBOX is explicitly enabled."""
    return os.environ.get("SYKE_DISABLE_SANDBOX", "").strip().lower() in {"1", "true", "yes"}


def sandbox_available() -> bool:
    """Check if macOS Seatbelt OS sandbox is available on this platform."""
    if sys.platform != "darwin":
        return False
    return Path("/usr/bin/sandbox-exec").exists()


@functools.lru_cache(maxsize=4)
def _probe_bwrap_usable(bwrap_bin: str) -> bool:
    """Verify bwrap can create a namespace (handles Ubuntu 24.04 AppArmor / Docker)."""
    try:
        res = subprocess.run(
            [bwrap_bin, "--ro-bind", "/", "/", "--", "true"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sandbox_backend() -> str:
    """Return the cross-platform sandbox backend for model tools.

    - ``"seatbelt"`` on macOS when ``/usr/bin/sandbox-exec`` is available
    - ``"bwrap"`` on Linux when ``bwrap`` is on PATH and userns probe succeeds
    - ``"restricted_js"`` fail-closed Node fallback on Windows or Linux without usable ``bwrap``
    """
    if sandbox_available():
        return "seatbelt"
    if sys.platform.startswith("linux"):
        bwrap_bin = shutil.which("bwrap")
        if bwrap_bin and _probe_bwrap_usable(bwrap_bin):
            return "bwrap"
    return "restricted_js"


def sandbox_enabled() -> bool:
    """Return whether Syke will apply a model-tool sandbox on this platform."""
    if is_sandbox_disabled():
        return False
    return sandbox_backend() in {"seatbelt", "bwrap", "restricted_js"}


def sandbox_runtime_identity(
    *,
    remote_readonly: bool = False,
    workspace_ro: bool | None = None,
    deny_network: bool | None = None,
    extra_deny_paths: tuple[str, ...] | list[str] | None = None,
    allow_ro_socket: bool = True,
) -> str:
    """Return the stable sandbox binding used for Pi runtime reuse."""
    effective_workspace_ro = bool(remote_readonly) if workspace_ro is None else bool(workspace_ro)
    effective_deny_network = bool(remote_readonly) if deny_network is None else bool(deny_network)
    if (
        is_sandbox_disabled()
        and not remote_readonly
        and not effective_workspace_ro
        and not effective_deny_network
    ):
        return "disabled"
    backend = sandbox_backend()
    if effective_workspace_ro and effective_deny_network:
        mode = "ro" if allow_ro_socket else "untrusted"
    elif effective_workspace_ro and not effective_deny_network:
        mode = "fg_ro" if allow_ro_socket else "fg_ro_noipc"
    elif not effective_workspace_ro and effective_deny_network:
        mode = "rw_nonet"
    else:
        mode = "rw"
    suffix = ""
    if extra_deny_paths:
        import hashlib

        norm = sorted(str(Path(p).expanduser().resolve()) for p in extra_deny_paths if p)
        if norm:
            digest = hashlib.sha256("\0".join(norm).encode("utf-8")).hexdigest()[:12]
            suffix = f":deny={digest}"
    if backend == "seatbelt":
        return f"enabled:{mode}:{os.pathsep.join(sandbox_read_paths())}{suffix}"
    return f"backend:{backend}:{mode}:{os.pathsep.join(sandbox_read_paths())}{suffix}"


def write_sandbox_profile(
    workspace_root: Path,
    *,
    control_root: Path | None = None,
    runtime_root: Path | None = None,
    extra_temp_dirs: tuple[str, ...] | None = None,
    remote_readonly: bool = False,
    workspace_ro: bool | None = None,
    deny_network: bool | None = None,
    extra_deny_paths: tuple[str, ...] | list[str] | None = None,
    allow_ro_socket: bool = True,
    daemon_socket_path: Path | None = None,
) -> Path | None:
    """Write the seatbelt profile to a unique temp file. Returns the path."""
    if not sandbox_available():
        return None
    profile = generate_seatbelt_profile(
        workspace_root,
        control_root=control_root,
        runtime_root=runtime_root,
        extra_temp_dirs=extra_temp_dirs,
        remote_readonly=remote_readonly,
        workspace_ro=workspace_ro,
        deny_network=deny_network,
        extra_deny_paths=extra_deny_paths,
        allow_ro_socket=allow_ro_socket,
        daemon_socket_path=daemon_socket_path,
    )
    fd, path_str = tempfile.mkstemp(suffix=".sb", prefix="syke-sandbox-")
    os.write(fd, profile.encode("utf-8"))
    os.close(fd)
    profile_path = Path(path_str)
    logger.info("Sandbox profile written to %s", profile_path)
    return profile_path
