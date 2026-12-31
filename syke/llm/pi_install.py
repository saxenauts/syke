"""Pi and Node installation owned by Syke."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("syke.llm.pi_client")

PI_PACKAGE = "@earendil-works/pi-coding-agent"

PI_PACKAGE_VERSION = "0.87.1"

PI_MIN_VERSION = "0.87.1"

PI_PACKAGE_SPEC = f"{PI_PACKAGE}@{PI_PACKAGE_VERSION}"

_TARGET_VERSION_RE = re.compile(r"\A(?:latest|\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\Z")

_REQUIRED_PI_EXPORTS = (
    "SessionManager",
    "SettingsManager",
    "compact",
    "createAgentSessionFromServices",
    "createAgentSessionRuntime",
    "createAgentSessionServices",
    "getAgentDir",
    "resolveCliModel",
    "ModelRuntime",
)

PI_SCHEMA_PACKAGE = "typebox"

PI_SCHEMA_VERSION = "1.3.27"

PI_SCHEMA_SPEC = f"{PI_SCHEMA_PACKAGE}@{PI_SCHEMA_VERSION}"

_IS_WINDOWS = sys.platform == "win32"

PI_LOCAL_PREFIX = Path.home() / ".syke" / "pi"

PI_BIN = Path.home() / ".syke" / "bin" / ("pi.cmd" if _IS_WINDOWS else "pi")

PI_NODE_BIN = Path.home() / ".syke" / "bin" / ("node.exe" if _IS_WINDOWS else "node")

PI_PACKAGE_ROOT = PI_LOCAL_PREFIX / "node_modules" / "@earendil-works" / "pi-coding-agent"

PI_CLI_JS = PI_PACKAGE_ROOT / "dist" / "cli.js"

PI_BUNDLE_INDEX = PI_PACKAGE_ROOT / "dist" / "bundle" / "index.js"

PI_TOOL_EXTENSION = PI_LOCAL_PREFIX / "syke-tools.mjs"

PI_TOOL_EXTENSION_SOURCE = Path(__file__).resolve().parents[1] / "runtime" / "pi_tools.mjs"

PI_HOST_SCRIPT = PI_LOCAL_PREFIX / "pi_host.mjs"

PI_HOST_SOURCE = Path(__file__).resolve().parents[1] / "runtime" / "pi_host.mjs"

_NODE_CANDIDATES = [
    Path("/opt/homebrew/bin/node"),
    Path("/usr/local/bin/node"),
    Path("/usr/bin/node"),
]

_NPM_CANDIDATES = [
    Path("/opt/homebrew/bin/npm"),
    Path("/usr/local/bin/npm"),
    Path("/usr/bin/npm"),
]

_MINIMUM_NODE_VERSION = (22, 19, 0)

_NODE_REQUIREMENT = "Node.js 22.19+ with Zstandard support"


def _is_windows() -> bool:
    return sys.platform == "win32"


def _windows_node_candidates() -> list[Path]:
    candidates: list[Path] = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_var)
        if not base:
            continue
        base_path = Path(base)
        candidates.append(base_path / "nodejs" / "node.exe")
        if env_var == "LOCALAPPDATA":
            candidates.append(base_path / "Programs" / "nodejs" / "node.exe")
    return candidates


def _windows_npm_candidates() -> list[Path]:
    candidates: list[Path] = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_var)
        if not base:
            continue
        base_path = Path(base)
        candidates.append(base_path / "nodejs" / "npm.cmd")
        if env_var == "LOCALAPPDATA":
            candidates.append(base_path / "Programs" / "nodejs" / "npm.cmd")
    return candidates


def _find_executable(name: str, candidates: list[Path]) -> Path | None:
    resolved = shutil.which(name)
    if resolved:
        path = Path(resolved).expanduser().resolve()
        if path.exists() and os.access(path, os.X_OK):
            return path

    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    return None


def _ensure_windows_copy(dest_path: Path, target_path: Path) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    source = target_path.resolve()

    if dest_path.is_symlink():
        dest_path.unlink()
    elif dest_path.exists():
        try:
            src_stat = source.stat()
            dst_stat = dest_path.stat()
            if (
                dest_path.is_file()
                and src_stat.st_size == dst_stat.st_size
                and int(src_stat.st_mtime_ns) == int(dst_stat.st_mtime_ns)
            ):
                return dest_path
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest_path.name}.",
        suffix=".tmp",
        dir=dest_path.parent,
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(source, tmp_path)
        os.replace(tmp_path, dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest_path


def _ensure_symlink(link_path: Path, target_path: Path) -> Path:
    if _is_windows():
        return _ensure_windows_copy(link_path, target_path)

    link_path.parent.mkdir(parents=True, exist_ok=True)

    if link_path.is_symlink():
        try:
            if link_path.resolve() == target_path.resolve() and os.access(link_path, os.X_OK):
                return link_path
        except OSError:
            pass
        link_path.unlink()
    elif link_path.exists():
        if link_path.resolve() == target_path.resolve() and os.access(link_path, os.X_OK):
            return link_path
        link_path.unlink()

    link_path.symlink_to(target_path)
    return link_path


def _node_version_text(node: Path) -> str:
    try:
        result = subprocess.run(
            [str(node), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return "unknown version"
    version = (result.stdout or result.stderr).strip()
    return version or "unknown version"


def _node_supports_pi_runtime(node: Path) -> tuple[bool, str]:
    version_text = _node_version_text(node)
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", version_text)
    if match is None:
        return False, version_text
    version = tuple(int(part) for part in match.groups())
    if version < _MINIMUM_NODE_VERSION:
        return False, version_text

    try:
        result = subprocess.run(
            [
                str(node),
                "-e",
                "new RegExp('', 'v');"
                "const zlib = require('node:zlib');"
                "if (typeof zlib.createZstdDecompress !== 'function') {"
                "throw new Error('Node.js Zstandard support is unavailable');"
                "}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return False, str(exc)
    if result.returncode == 0:
        return True, version_text
    detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()
    return False, f"{version_text}: {detail[:300]}"


def ensure_node_binary() -> Path:
    """Return a stable absolute Node path Syke can use outside shell-managed PATH."""
    if PI_NODE_BIN.exists() and os.access(PI_NODE_BIN, os.X_OK):
        supported, detail = _node_supports_pi_runtime(PI_NODE_BIN)
        if supported:
            return PI_NODE_BIN
        if PI_NODE_BIN.is_symlink() or _is_windows():
            PI_NODE_BIN.unlink()
        else:
            raise RuntimeError(f"Syke's Pi runtime requires {_NODE_REQUIREMENT}. Found {detail}")

    candidates: list[Path] = []
    node_names = ("node.exe", "node") if _is_windows() else ("node",)
    for name in node_names:
        resolved = shutil.which(name)
        if resolved:
            candidates.append(Path(resolved).expanduser().resolve())
    platform_candidates = _windows_node_candidates() if _is_windows() else _NODE_CANDIDATES
    candidates.extend(
        candidate.resolve() for candidate in platform_candidates if candidate.exists()
    )

    seen: set[Path] = set()
    unsupported: list[str] = []
    for node in candidates:
        if node in seen or not os.access(node, os.X_OK):
            continue
        seen.add(node)
        supported, detail = _node_supports_pi_runtime(node)
        if supported:
            return _ensure_symlink(PI_NODE_BIN, node)
        unsupported.append(detail)

    if unsupported:
        raise RuntimeError(
            f"Syke's Pi runtime requires {_NODE_REQUIREMENT}. Found {', '.join(unsupported)}"
        )
    raise RuntimeError(
        f"Syke's Pi runtime requires {_NODE_REQUIREMENT}. Install from https://nodejs.org"
    )


def _resolve_npm_binary() -> str:
    if _is_windows():
        npm = _find_executable("npm.cmd", _windows_npm_candidates()) or _find_executable(
            "npm", _windows_npm_candidates()
        )
    else:
        npm = _find_executable("npm", _NPM_CANDIDATES)
    if npm is None:
        raise RuntimeError(
            "Syke's Pi runtime requires npm to install Pi locally. Install Node.js from "
            "https://nodejs.org"
        )
    return str(npm)


def _cmd_quote(value: str | Path) -> str:
    escaped = str(value).replace("%", "%%").replace('"', '""')
    return f'"{escaped}"'


def _write_pi_launcher(node_bin: Path) -> Path:
    """Write the stable Pi launcher Syke uses for shell and daemon paths."""
    if not PI_CLI_JS.exists():
        raise RuntimeError(f"Pi CLI entrypoint not found at {PI_CLI_JS}")

    PI_BIN.parent.mkdir(parents=True, exist_ok=True)
    if PI_BIN.is_symlink():
        PI_BIN.unlink()
    elif PI_BIN.exists() and not PI_BIN.is_file():
        PI_BIN.unlink()
    if _is_windows():
        launcher = f"@echo off\r\n{_cmd_quote(node_bin)} {_cmd_quote(PI_CLI_JS)} %*\r\n"
        PI_BIN.write_text(launcher, encoding="utf-8", newline="")
    else:
        launcher = f'#!/bin/sh\nexec "{node_bin}" "{PI_CLI_JS}" "$@"\n'
        PI_BIN.write_text(launcher, encoding="utf-8")
        PI_BIN.chmod(PI_BIN.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return PI_BIN


def _package_path(prefix: Path, package: str) -> Path:
    return prefix / "node_modules" / Path(*package.split("/"))


def _read_package_manifest(package_root: Path) -> dict[str, Any]:
    manifest_path = package_root / "package.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid package metadata at {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError(f"Invalid package metadata at {manifest_path}")
    return manifest


def _validate_pi_install(prefix: Path) -> None:
    root_manifest = _read_package_manifest(prefix)
    dependencies = root_manifest.get("dependencies")
    if not isinstance(dependencies, dict):
        raise RuntimeError(f"Pi runtime dependencies are missing at {prefix / 'package.json'}")
    for package in (PI_PACKAGE, PI_SCHEMA_PACKAGE):
        dep_spec = dependencies.get(package)
        if not isinstance(dep_spec, str) or not dep_spec.strip():
            raise RuntimeError(
                f"Pi runtime dependency {package} is missing in {prefix / 'package.json'}"
            )

    pi_manifest = _read_package_manifest(_package_path(prefix, PI_PACKAGE))
    pi_version = pi_manifest.get("version")
    installed_tuple = _version_tuple(pi_version) if isinstance(pi_version, str) else None
    min_tuple = _version_tuple(PI_MIN_VERSION)
    if (
        pi_manifest.get("name") != PI_PACKAGE
        or installed_tuple is None
        or min_tuple is None
        or installed_tuple < min_tuple
    ):
        raise RuntimeError(
            f"Pi runtime package {PI_PACKAGE} must be >= {PI_MIN_VERSION} "
            f"(minimum floor at {PI_MIN_VERSION}); "
            f"found {pi_manifest.get('name')!r} {pi_version!r}"
        )

    schema_manifest = _read_package_manifest(_package_path(prefix, PI_SCHEMA_PACKAGE))
    schema_version = schema_manifest.get("version")
    if (
        schema_manifest.get("name") != PI_SCHEMA_PACKAGE
        or not isinstance(schema_version, str)
        or not schema_version.strip()
    ):
        raise RuntimeError(
            f"Pi runtime package {PI_SCHEMA_PACKAGE} is invalid; "
            f"found {schema_manifest.get('name')!r} {schema_version!r}"
        )

    cli = _package_path(prefix, PI_PACKAGE) / "dist" / "cli.js"
    if not cli.is_file():
        raise RuntimeError(f"Pi CLI entrypoint not found at {cli}")


def _installed_pi_version(prefix: Path) -> str | None:
    try:
        manifest = _read_package_manifest(_package_path(prefix, PI_PACKAGE))
    except RuntimeError:
        return None
    version = manifest.get("version")
    return version if manifest.get("name") == PI_PACKAGE and isinstance(version, str) else None


def get_installed_pi_version() -> str | None:
    """Return the currently installed Pi package version, or None if absent."""
    return _installed_pi_version(PI_LOCAL_PREFIX)


def _version_tuple(version: str) -> tuple[int, int, int] | None:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:$|[-+])", version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _build_npm_env(node_bin: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    resolved_node = node_bin
    if resolved_node is None:
        try:
            resolved_node = ensure_node_binary()
        except RuntimeError:
            resolved_node = None
    path_parts: list[str] = []
    if resolved_node is not None:
        path_parts.append(str(resolved_node.parent))
        try:
            real_parent = str(resolved_node.resolve().parent)
            if real_parent not in path_parts:
                path_parts.append(real_parent)
        except OSError:
            pass
    existing_path = env.get("PATH", "")
    if existing_path:
        path_parts.append(existing_path)
    if path_parts:
        env["PATH"] = os.pathsep.join(path_parts)
    return env


def check_pi_updates(*, timeout_s: float = 10.0) -> dict[str, Any]:
    """Query npm for the latest published Pi release and compare against installed."""
    installed = get_installed_pi_version()
    try:
        npm = _resolve_npm_binary()
    except (RuntimeError, OSError) as exc:
        return {
            "ok": False,
            "installed": installed,
            "latest": None,
            "update_available": False,
            "dist_tags": {},
            "error": str(exc),
        }

    try:
        result = subprocess.run(
            [npm, "view", PI_PACKAGE, "version", "dist-tags", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=_build_npm_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "installed": installed,
            "latest": None,
            "update_available": False,
            "dist_tags": {},
            "error": str(exc)[:500],
        }

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()
        return {
            "ok": False,
            "installed": installed,
            "latest": None,
            "update_available": False,
            "dist_tags": {},
            "error": detail[:500],
        }

    try:
        raw = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "installed": installed,
            "latest": None,
            "update_available": False,
            "dist_tags": {},
            "error": f"Invalid npm view JSON: {exc}",
        }

    dist_tags: dict[str, str] = {}
    latest: str | None = None
    if isinstance(raw, dict):
        raw_tags = raw.get("dist-tags")
        if isinstance(raw_tags, dict):
            dist_tags = {
                str(k): str(v)
                for k, v in raw_tags.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
        raw_version = raw.get("version")
        latest = dist_tags.get("latest") or (
            raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
        )
    elif isinstance(raw, str) and raw.strip():
        latest = raw.strip()
        dist_tags = {"latest": latest}
    else:
        return {
            "ok": False,
            "installed": installed,
            "latest": None,
            "update_available": False,
            "dist_tags": {},
            "error": "Unexpected npm view output format",
        }

    installed_tuple = _version_tuple(installed) if installed else None
    latest_tuple = _version_tuple(latest) if latest else None
    update_available = bool(
        latest_tuple is not None and installed_tuple is not None and latest_tuple > installed_tuple
    )
    return {
        "ok": True,
        "installed": installed,
        "latest": latest,
        "update_available": update_available,
        "dist_tags": dist_tags,
        "error": None,
    }


def _smoke_test_staged_pi(staging: Path, node_bin: Path) -> tuple[bool, str]:
    """Validate a staged Pi prefix before swapping it into PI_LOCAL_PREFIX."""
    try:
        _validate_pi_install(staging)
    except RuntimeError as exc:
        return False, str(exc)

    staging_pkg_root = _package_path(staging, PI_PACKAGE)
    staging_cli_js = staging_pkg_root / "dist" / "cli.js"
    try:
        ver_result = subprocess.run(
            [str(node_bin), str(staging_cli_js), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(staging),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Staged Pi --version failed: {exc}"

    if ver_result.returncode != 0:
        detail = (ver_result.stderr or ver_result.stdout or f"exit {ver_result.returncode}").strip()
        return False, f"Staged Pi --version failed: {detail[:300]}"

    try:
        if PI_TOOL_EXTENSION_SOURCE.is_file():
            (staging / PI_TOOL_EXTENSION.name).write_bytes(PI_TOOL_EXTENSION_SOURCE.read_bytes())
        if PI_HOST_SOURCE.is_file():
            (staging / PI_HOST_SCRIPT.name).write_bytes(PI_HOST_SOURCE.read_bytes())
    except OSError as exc:
        return False, f"Failed to stage Syke Pi host files: {exc}"

    required_json = json.dumps(list(_REQUIRED_PI_EXPORTS))
    smoke_script = f"""
import fs from "node:fs";
import path from "node:path";
import {{ pathToFileURL }} from "node:url";

const pkgRoot = path.resolve("./node_modules/@earendil-works/pi-coding-agent");
const bundlePath = path.join(pkgRoot, "dist/bundle/index.js");
const entryPath = fs.existsSync(bundlePath)
  ? bundlePath
  : path.join(pkgRoot, "dist/index.js");
if (!fs.existsSync(entryPath)) {{
  throw new Error(`Pi ESM entrypoint not found at ${{entryPath}}`);
}}
const mod = await import(pathToFileURL(entryPath).href);
const required = {required_json};
const missing = required.filter((name) => mod[name] === undefined);
if (missing.length > 0) {{
  throw new Error(`Missing required Pi exports: ${{missing.join(", ")}}`);
}}
const runtime = await mod.ModelRuntime.create({{
  allowModelNetwork: false,
  refreshOnCreate: false,
}});
if (!runtime || typeof runtime.getModels !== "function") {{
  throw new Error("ModelRuntime.create did not return a valid runtime");
}}
process.stdout.write("OK\\n");
"""

    with tempfile.TemporaryDirectory(prefix="syke-pi-smoke-agent-") as smoke_agent_dir:
        smoke_env = dict(os.environ)
        smoke_env["PI_CODING_AGENT_DIR"] = smoke_agent_dir
        try:
            esm_result = subprocess.run(
                [str(node_bin), "--input-type=module", "-e", smoke_script],
                capture_output=True,
                text=True,
                timeout=20,
                cwd=str(staging),
                env=smoke_env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Staged Pi ESM smoke check failed: {exc}"

    if esm_result.returncode != 0:
        detail = (esm_result.stderr or esm_result.stdout or f"exit {esm_result.returncode}").strip()
        return False, f"Staged Pi ESM smoke check failed: {detail[:400]}"
    return True, "ok"


def _query_pi_typebox_version(
    npm: str,
    resolved_version: str,
    *,
    env: dict[str, str],
    timeout_s: float = 15.0,
) -> str:
    """Query npm for the typebox dependency version matching the target Pi release."""
    try:
        result = subprocess.run(
            [npm, "view", f"{PI_PACKAGE}@{resolved_version}", "dependencies.typebox", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return PI_SCHEMA_VERSION

    if result.returncode != 0 or not result.stdout.strip():
        return PI_SCHEMA_VERSION

    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError:
        return PI_SCHEMA_VERSION

    if isinstance(raw, str):
        candidate = raw.strip().lstrip("^~")
        if re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", candidate):
            return candidate
    return PI_SCHEMA_VERSION


def _invalidate_caches_and_pools() -> None:
    try:
        from syke.llm.pi_catalog import invalidate_pi_catalog_cache

        invalidate_pi_catalog_cache()
    except Exception:
        logger.debug("Catalog cache invalidation skipped after Pi upgrade", exc_info=True)
    try:
        from syke.runtime.pool import get_runtime_pools

        get_runtime_pools().evict_idle_all()
    except Exception:
        logger.debug("Idle pool eviction skipped after Pi upgrade", exc_info=True)


def upgrade_pi_runtime(target_version: str = "latest") -> dict[str, Any]:
    """Stage, smoke-test, and atomically upgrade Syke's local Pi runtime."""
    prev = get_installed_pi_version()
    if not isinstance(target_version, str):
        err = f"Invalid Pi version spec: {target_version!r}"
        return {
            "ok": False,
            "previous_version": prev,
            "version": prev,
            "rolled_back": False,
            "message": err,
            "error": err,
        }

    clean_target = target_version.strip(" \t")
    if (
        "\n" in target_version
        or "\r" in target_version
        or not _TARGET_VERSION_RE.match(clean_target)
    ):
        err = f"Invalid Pi version spec: {target_version!r}"
        return {
            "ok": False,
            "previous_version": prev,
            "version": prev,
            "rolled_back": False,
            "message": err,
            "error": err,
        }

    min_tuple = _version_tuple(PI_MIN_VERSION)
    if clean_target != "latest":
        target_tuple = _version_tuple(clean_target)
        if target_tuple is None or (min_tuple is not None and target_tuple < min_tuple):
            err = f"Pi version {clean_target} is below minimum supported version {PI_MIN_VERSION}"
            return {
                "ok": False,
                "previous_version": prev,
                "version": prev,
                "rolled_back": False,
                "message": err,
                "error": err,
            }

    try:
        node_bin = ensure_node_binary()
        npm = _resolve_npm_binary()
    except (RuntimeError, OSError) as exc:
        err = str(exc)[:500]
        return {
            "ok": False,
            "previous_version": prev,
            "version": prev,
            "rolled_back": False,
            "message": err,
            "error": err,
        }

    resolved_version = clean_target
    if clean_target == "latest":
        updates = check_pi_updates(timeout_s=15.0)
        latest = updates.get("latest") if updates.get("ok") else None
        if isinstance(latest, str) and _TARGET_VERSION_RE.match(latest) and latest != "latest":
            latest_tuple = _version_tuple(latest)
            if latest_tuple is not None and min_tuple is not None and latest_tuple < min_tuple:
                err = f"Latest Pi version {latest} is below minimum supported {PI_MIN_VERSION}"
                return {
                    "ok": False,
                    "previous_version": prev,
                    "version": prev,
                    "rolled_back": False,
                    "message": err,
                    "error": err,
                }
            resolved_version = latest

    install_env = _build_npm_env(node_bin)
    typebox_version = _query_pi_typebox_version(npm, resolved_version, env=install_env)

    PI_LOCAL_PREFIX.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            prefix=f".{PI_LOCAL_PREFIX.name}.staging-",
            dir=PI_LOCAL_PREFIX.parent,
        )
    )
    backup = PI_LOCAL_PREFIX.with_name(
        f".{PI_LOCAL_PREFIX.name}.backup-{os.getpid()}-{time.time_ns()}"
    )

    try:
        try:
            result = subprocess.run(
                [
                    npm,
                    "install",
                    "--prefix",
                    str(staging),
                    "--save-exact",
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    f"{PI_PACKAGE}@{resolved_version}",
                    f"{PI_SCHEMA_PACKAGE}@{typebox_version}",
                ],
                capture_output=True,
                text=True,
                timeout=180,
                env=install_env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            err = f"Failed to install Pi runtime: {exc}"[:500]
            return {
                "ok": False,
                "previous_version": prev,
                "version": prev,
                "rolled_back": False,
                "message": err,
                "error": err,
            }

        if result.returncode != 0:
            detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()[:500]
            err = f"Failed to install Pi runtime: {detail}"
            return {
                "ok": False,
                "previous_version": prev,
                "version": prev,
                "rolled_back": False,
                "message": err,
                "error": err,
            }

        smoke_ok, smoke_detail = _smoke_test_staged_pi(staging, node_bin)
        if not smoke_ok:
            return {
                "ok": False,
                "previous_version": prev,
                "version": prev,
                "rolled_back": False,
                "message": f"Staged Pi smoke test failed; kept {prev or 'existing runtime'}",
                "error": smoke_detail,
            }

        had_existing = PI_LOCAL_PREFIX.exists() or PI_LOCAL_PREFIX.is_symlink()
        swapped = False
        try:
            if had_existing:
                PI_LOCAL_PREFIX.rename(backup)
            staging.rename(PI_LOCAL_PREFIX)
            swapped = True
            _validate_pi_install(PI_LOCAL_PREFIX)
            _write_pi_launcher(node_bin)
            if PI_TOOL_EXTENSION_SOURCE.is_file():
                _install_pi_tool_extension()
            if PI_HOST_SOURCE.is_file() and PI_BUNDLE_INDEX.is_file():
                _install_pi_host()
        except Exception as exc:
            rolled_back = False
            if swapped or (had_existing and (backup.exists() or backup.is_symlink())):
                try:
                    _remove_install_path(PI_LOCAL_PREFIX)
                    if had_existing and (backup.exists() or backup.is_symlink()):
                        backup.rename(PI_LOCAL_PREFIX)
                        rolled_back = True
                except Exception:
                    logger.exception("Failed to roll back Pi runtime after upgrade failure")
            current_ver = get_installed_pi_version() if rolled_back else prev
            return {
                "ok": False,
                "previous_version": prev,
                "version": current_ver,
                "rolled_back": rolled_back,
                "message": (
                    f"Pi upgrade failed and rolled back to {prev or 'previous runtime'}"
                    if rolled_back
                    else f"Pi upgrade failed: {exc}"
                ),
                "error": str(exc)[:500],
            }
        else:
            _remove_install_path(backup)

        new_ver = get_installed_pi_version() or resolved_version
        _invalidate_caches_and_pools()
        return {
            "ok": True,
            "previous_version": prev,
            "version": new_ver,
            "rolled_back": False,
            "message": f"Upgraded Pi {prev or 'none'} → {new_ver}",
            "error": None,
        }
    finally:
        _remove_install_path(staging)


def _remove_install_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _install_pi_runtime(node_bin: Path) -> None:
    installed_version = _installed_pi_version(PI_LOCAL_PREFIX)
    installed_tuple = _version_tuple(installed_version) if installed_version else None
    pinned_tuple = _version_tuple(PI_PACKAGE_VERSION)
    if installed_tuple and pinned_tuple and installed_tuple > pinned_tuple:
        raise RuntimeError(
            f"Pi {installed_version} is newer than Syke's tested version {PI_PACKAGE_VERSION}. "
            "Syke will not replace it with an older version automatically."
        )

    npm = _resolve_npm_binary()
    PI_LOCAL_PREFIX.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            prefix=f".{PI_LOCAL_PREFIX.name}.staging-",
            dir=PI_LOCAL_PREFIX.parent,
        )
    )
    backup = PI_LOCAL_PREFIX.with_name(
        f".{PI_LOCAL_PREFIX.name}.backup-{os.getpid()}-{time.time_ns()}"
    )
    install_env = dict(os.environ)
    install_env["PATH"] = os.pathsep.join(
        part for part in (str(node_bin.parent), install_env.get("PATH", "")) if part
    )

    try:
        result = subprocess.run(
            [
                npm,
                "install",
                "--prefix",
                str(staging),
                "--save-exact",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                PI_PACKAGE_SPEC,
                PI_SCHEMA_SPEC,
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=install_env,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to install Pi runtime: {result.stderr.strip()[:500]}")
        _validate_pi_install(staging)

        if PI_LOCAL_PREFIX.exists() or PI_LOCAL_PREFIX.is_symlink():
            PI_LOCAL_PREFIX.rename(backup)
        try:
            staging.rename(PI_LOCAL_PREFIX)
        except Exception:
            if backup.exists() or backup.is_symlink():
                backup.rename(PI_LOCAL_PREFIX)
            raise
        _remove_install_path(backup)
    finally:
        _remove_install_path(staging)


def ensure_pi_binary() -> str:
    """Install Pi locally under ~/.syke/ and return a stable launcher path."""
    node_bin = ensure_node_binary()

    try:
        _validate_pi_install(PI_LOCAL_PREFIX)
    except RuntimeError:
        logger.info("Installing Pi %s to %s", PI_PACKAGE_VERSION, PI_LOCAL_PREFIX)
        _install_pi_runtime(node_bin)
        _validate_pi_install(PI_LOCAL_PREFIX)

    if PI_CLI_JS.exists():
        _write_pi_launcher(node_bin)
        return str(PI_BIN)
    raise RuntimeError(f"Pi CLI entrypoint not found after install at {PI_CLI_JS}")


def _install_pi_tool_extension() -> Path:
    """Install Syke's trusted tool broker beside Pi for package resolution."""
    if not PI_TOOL_EXTENSION_SOURCE.is_file():
        raise RuntimeError(f"Syke Pi tool extension not found at {PI_TOOL_EXTENSION_SOURCE}")
    PI_LOCAL_PREFIX.mkdir(parents=True, exist_ok=True)
    source = PI_TOOL_EXTENSION_SOURCE.read_bytes()
    if not PI_TOOL_EXTENSION.exists() or PI_TOOL_EXTENSION.read_bytes() != source:
        PI_TOOL_EXTENSION.write_bytes(source)
    return PI_TOOL_EXTENSION


def _install_pi_host() -> tuple[Path, Path] | None:
    """Install Syke's bundled Pi host beside Pi when the pre-bundled ESM bundle exists.

    Returns ``(node_bin, host_script)`` when bundled Pi host launch is available,
    or ``None`` if the environment does not have ``dist/bundle/index.js``.
    """
    if not PI_HOST_SOURCE.is_file() or not PI_BUNDLE_INDEX.is_file():
        return None
    node_bin = ensure_node_binary()
    _install_pi_tool_extension()
    PI_LOCAL_PREFIX.mkdir(parents=True, exist_ok=True)
    source = PI_HOST_SOURCE.read_bytes()
    if not PI_HOST_SCRIPT.exists() or PI_HOST_SCRIPT.read_bytes() != source:
        PI_HOST_SCRIPT.write_bytes(source)
    return node_bin, PI_HOST_SCRIPT


def resolve_pi_binary() -> str:
    """Find or install the Pi binary at ~/.syke/bin/pi."""
    return ensure_pi_binary()


def _minimal_probe_env() -> dict[str, str]:
    home = str(Path.home())
    if _is_windows():
        system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
        comspec = os.environ.get("COMSPEC") or str(Path(system_root) / "System32" / "cmd.exe")
        env = {
            "HOME": home,
            "USERPROFILE": home,
            "SYSTEMROOT": system_root,
            "WINDIR": system_root,
            "COMSPEC": comspec,
            "PATH": str(Path(system_root) / "System32"),
        }
        for key in ("PATHEXT", "TEMP", "TMP", "SYSTEMDRIVE"):
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env
    return {
        "HOME": home,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }


def get_pi_version(*, install: bool = False, minimal_env: bool = False) -> str:
    """Return Pi version through Syke's stable launcher.

    When ``minimal_env`` is false, read the validated installed package manifest
    directly instead of launching the full Pi CLI. When ``minimal_env`` is true,
    execute the launcher in a stripped cold-start environment to catch
    shell-dependent runtime failures.
    """
    launcher = PI_BIN
    _validate_pi_install(PI_LOCAL_PREFIX)
    if not launcher.exists():
        raise FileNotFoundError(f"Pi launcher not found at {launcher}")

    if not minimal_env:
        installed = _installed_pi_version(PI_LOCAL_PREFIX)
        if installed:
            return installed

    env = _minimal_probe_env() if minimal_env else None
    result = subprocess.run(
        [str(launcher), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise RuntimeError(detail[:500])
    return result.stdout.strip() or result.stderr.strip() or "unknown"
