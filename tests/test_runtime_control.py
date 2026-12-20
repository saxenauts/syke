from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from syke import config as syke_config
from syke import config_file
from syke.entrypoint import cli
from syke.llm import pi_catalog, pi_install, runtime_control
from syke.llm.pi_catalog import PiLaunchBinding, PiProviderCatalogEntry
from syke.llm.runtime_control import (
    RuntimeProposalExecutor,
    inspect_runtime_state,
    validate_and_normalize_proposal,
)
from syke.runtime.pool import PiRuntimePool, SykeRuntimePools


@pytest.fixture(autouse=True)
def _restore_ask_thinking_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(syke_config, "ASK_THINKING_LEVEL", syke_config.ASK_THINKING_LEVEL)


def _write_pi_prefix(
    prefix: Path,
    *,
    pi_version: str = "0.87.1",
    typebox_version: str = "1.3.27",
    include_cli: bool = True,
    include_typebox: bool = True,
    include_bundle: bool = True,
) -> Path:
    prefix.mkdir(parents=True, exist_ok=True)
    deps: dict[str, str] = {pi_install.PI_PACKAGE: pi_version}
    if include_typebox:
        deps[pi_install.PI_SCHEMA_PACKAGE] = typebox_version
    (prefix / "package.json").write_text(json.dumps({"dependencies": deps}), encoding="utf-8")

    pkg_root = prefix / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg_root.mkdir(parents=True, exist_ok=True)
    (pkg_root / "package.json").write_text(
        json.dumps({"name": pi_install.PI_PACKAGE, "version": pi_version}),
        encoding="utf-8",
    )
    cli_js = pkg_root / "dist" / "cli.js"
    if include_cli:
        cli_js.parent.mkdir(parents=True, exist_ok=True)
        cli_js.write_text("console.log('pi');\n", encoding="utf-8")
    if include_bundle:
        bundle_js = pkg_root / "dist" / "bundle" / "index.js"
        bundle_js.parent.mkdir(parents=True, exist_ok=True)
        bundle_js.write_text("export const stub = true;\n", encoding="utf-8")

    if include_typebox:
        tb_root = prefix / "node_modules" / pi_install.PI_SCHEMA_PACKAGE
        tb_root.mkdir(parents=True, exist_ok=True)
        (tb_root / "package.json").write_text(
            json.dumps({"name": pi_install.PI_SCHEMA_PACKAGE, "version": typebox_version}),
            encoding="utf-8",
        )
    return pkg_root


def _patch_pi_paths(monkeypatch: pytest.MonkeyPatch, root: Path) -> tuple[Path, Path, Path]:
    prefix = root / "pi"
    pi_bin = root / "bin" / "pi"
    node_bin = root / "bin" / "node"
    pkg_root = prefix / "node_modules" / "@earendil-works" / "pi-coding-agent"
    monkeypatch.setattr(pi_install, "PI_LOCAL_PREFIX", prefix)
    monkeypatch.setattr(pi_install, "PI_PACKAGE_ROOT", pkg_root)
    monkeypatch.setattr(pi_install, "PI_CLI_JS", pkg_root / "dist" / "cli.js")
    monkeypatch.setattr(pi_install, "PI_BUNDLE_INDEX", pkg_root / "dist" / "bundle" / "index.js")
    monkeypatch.setattr(pi_install, "PI_TOOL_EXTENSION", prefix / "syke-tools.mjs")
    monkeypatch.setattr(pi_install, "PI_HOST_SCRIPT", prefix / "pi_host.mjs")
    monkeypatch.setattr(pi_install, "PI_BIN", pi_bin)
    monkeypatch.setattr(pi_install, "PI_NODE_BIN", node_bin)
    return prefix, pi_bin, node_bin


def _write_fake_node(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo v22.23.2; exit 0; fi\n'
        'if [ "$1" = "-e" ]; then exit 0; fi\n'
        'if [ "$2" = "--version" ]; then echo 1.10.0; exit 0; fi\n'
        'echo "OK"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_fake_npm_for_upgrade(
    path: Path,
    *,
    latest_version: str = "1.10.0",
    typebox_version: str = "1.4.2",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
if args and args[0] == "view":
    if "dependencies.typebox" in args:
        print(json.dumps("{typebox_version}"))
        sys.exit(0)
    print(json.dumps({{"version": "{latest_version}", "dist-tags": {{"latest": "{latest_version}"}}}}))
    sys.exit(0)

if args and args[0] == "install":
    prefix = Path(args[args.index("--prefix") + 1])
    pi_spec = next(a for a in args if a.startswith("@earendil-works/pi-coding-agent@"))
    tb_spec = next(a for a in args if a.startswith("typebox@"))
    pi_ver = pi_spec.rsplit("@", 1)[1]
    if pi_ver == "latest":
        pi_ver = "{latest_version}"
    tb_ver = tb_spec.rsplit("@", 1)[1]
    prefix.mkdir(parents=True, exist_ok=True)
    (prefix / "package.json").write_text(
        json.dumps({{"dependencies": {{"@earendil-works/pi-coding-agent": pi_ver, "typebox": tb_ver}}}}),
        encoding="utf-8",
    )
    pkg = prefix / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "package.json").write_text(
        json.dumps({{"name": "@earendil-works/pi-coding-agent", "version": pi_ver}}),
        encoding="utf-8",
    )
    (pkg / "dist" / "bundle").mkdir(parents=True, exist_ok=True)
    (pkg / "dist" / "cli.js").write_text("console.log('pi');\\n", encoding="utf-8")
    (pkg / "dist" / "bundle" / "index.js").write_text("export const ok = true;\\n", encoding="utf-8")
    tb = prefix / "node_modules" / "typebox"
    tb.mkdir(parents=True, exist_ok=True)
    (tb / "package.json").write_text(
        json.dumps({{"name": "typebox", "version": tb_ver}}),
        encoding="utf-8",
    )
    sys.exit(0)

sys.stderr.write("unexpected npm args: " + repr(args) + "\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------------------
# 1. Pi Unpinning, Update Check, Smoke Testing, and Atomic Upgrade
# ---------------------------------------------------------------------------


def test_validate_pi_install_accepts_floor_and_newer_and_rejects_below_floor(
    tmp_path: Path,
) -> None:
    floor_prefix = tmp_path / "floor"
    _write_pi_prefix(floor_prefix, pi_version="0.87.1", typebox_version="1.3.27")
    pi_install._validate_pi_install(floor_prefix)

    newer_prefix = tmp_path / "newer"
    _write_pi_prefix(newer_prefix, pi_version="1.10.0", typebox_version="1.5.0")
    pi_install._validate_pi_install(newer_prefix)

    older_prefix = tmp_path / "older"
    _write_pi_prefix(older_prefix, pi_version="0.86.9", typebox_version="1.3.27")
    with pytest.raises(RuntimeError, match=">= 0.87.1"):
        pi_install._validate_pi_install(older_prefix)

    no_tb_prefix = tmp_path / "no-tb"
    _write_pi_prefix(no_tb_prefix, pi_version="1.10.0", include_typebox=False)
    with pytest.raises(RuntimeError, match="typebox"):
        pi_install._validate_pi_install(no_tb_prefix)

    no_cli_prefix = tmp_path / "no-cli"
    _write_pi_prefix(no_cli_prefix, pi_version="1.10.0", include_cli=False)
    with pytest.raises(RuntimeError, match="CLI entrypoint"):
        pi_install._validate_pi_install(no_cli_prefix)


def test_ensure_pi_binary_keeps_valid_newer_pi_without_calling_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, pi_bin, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="1.10.0", typebox_version="1.4.2")
    node = _write_fake_node(tmp_path / "node")

    monkeypatch.setattr(pi_install, "ensure_node_binary", lambda: node)
    monkeypatch.setattr(
        pi_install,
        "_resolve_npm_binary",
        lambda: (_ for _ in ()).throw(AssertionError("npm must not be called for valid >= floor")),
    )

    launcher = pi_install.ensure_pi_binary()
    assert launcher == str(pi_bin)
    assert pi_bin.is_file()
    assert pi_install.get_installed_pi_version() == "1.10.0"


def test_check_pi_updates_parses_npm_and_handles_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="0.87.1")
    node = _write_fake_node(tmp_path / "node")
    npm = _write_fake_npm_for_upgrade(tmp_path / "npm", latest_version="1.10.0")

    monkeypatch.setattr(pi_install, "ensure_node_binary", lambda: node)
    monkeypatch.setattr(pi_install, "_resolve_npm_binary", lambda: str(npm))

    info = pi_install.check_pi_updates()
    assert info["ok"] is True
    assert info["installed"] == "0.87.1"
    assert info["latest"] == "1.10.0"
    assert info["update_available"] is True
    assert info["dist_tags"] == {"latest": "1.10.0"}
    assert info["error"] is None

    # Equal version -> update_available is False
    _write_pi_prefix(prefix, pi_version="1.10.0")
    info_same = pi_install.check_pi_updates()
    assert info_same["ok"] is True
    assert info_same["update_available"] is False

    # Offline / npm failure -> ok is False
    monkeypatch.setattr(
        pi_install.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "ENOTFOUND registry.npmjs.org"),
    )
    offline = pi_install.check_pi_updates()
    assert offline["ok"] is False
    assert offline["update_available"] is False
    assert "ENOTFOUND" in (offline["error"] or "")


def test_smoke_test_staged_pi_checks_version_and_esm_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "staging"
    _write_pi_prefix(staging, pi_version="1.10.0")

    calls: list[list[str]] = []

    def fake_run_ok(cmd, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "OK\n", "")

    monkeypatch.setattr(pi_install.subprocess, "run", fake_run_ok)
    ok, detail = pi_install._smoke_test_staged_pi(staging, tmp_path / "node")
    assert ok is True
    assert detail == "ok"
    assert len(calls) == 2
    assert calls[0][-1] == "--version"
    assert "--input-type=module" in calls[1]
    assert "ModelRuntime" in calls[1][-1]
    assert "createAgentSessionRuntime" in calls[1][-1]

    def fake_run_missing_export(cmd, **_kwargs):
        if "--input-type=module" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, "", "Error: Missing required Pi exports: compact"
            )
        return subprocess.CompletedProcess(cmd, 0, "1.10.0\n", "")

    monkeypatch.setattr(pi_install.subprocess, "run", fake_run_missing_export)
    ok_fail, detail_fail = pi_install._smoke_test_staged_pi(staging, tmp_path / "node")
    assert ok_fail is False
    assert "Missing required Pi exports: compact" in detail_fail


@pytest.mark.parametrize(
    "bad_version",
    [
        "",
        "not-a-version",
        "1.0.0 --ignore-scripts=false",
        "@evil/pkg@1.0.0",
        "../1.0.0",
        "0.50.0",
        "1.0.0\n",
    ],
)
def test_upgrade_pi_runtime_rejects_invalid_version_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_version: str
) -> None:
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="0.87.1")
    monkeypatch.setattr(
        pi_install,
        "_resolve_npm_binary",
        lambda: (_ for _ in ()).throw(AssertionError("npm must not be called for invalid spec")),
    )

    res = pi_install.upgrade_pi_runtime(bad_version)
    assert res["ok"] is False
    assert res["previous_version"] == "0.87.1"
    assert res["version"] == "0.87.1"
    assert res["rolled_back"] is False
    assert res["error"]


def test_upgrade_pi_runtime_aborts_without_touching_live_when_smoke_test_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="0.87.1")
    sentinel = prefix / "live-sentinel.txt"
    sentinel.write_text("keep-me", encoding="utf-8")
    node = _write_fake_node(tmp_path / "node")
    npm = _write_fake_npm_for_upgrade(tmp_path / "npm", latest_version="1.10.0")

    monkeypatch.setattr(pi_install, "ensure_node_binary", lambda: node)
    monkeypatch.setattr(pi_install, "_resolve_npm_binary", lambda: str(npm))
    monkeypatch.setattr(
        pi_install,
        "_smoke_test_staged_pi",
        lambda _staging, _node: (False, "Missing required Pi exports: ModelRuntime"),
    )

    res = pi_install.upgrade_pi_runtime("latest")
    assert res["ok"] is False
    assert res["previous_version"] == "0.87.1"
    assert res["version"] == "0.87.1"
    assert res["rolled_back"] is False
    assert "ModelRuntime" in (res["error"] or "")
    assert sentinel.read_text(encoding="utf-8") == "keep-me"
    assert pi_install.get_installed_pi_version() == "0.87.1"
    assert list(prefix.parent.glob(".pi.staging-*")) == []


def test_upgrade_pi_runtime_swaps_atomically_and_evicts_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, pi_bin, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="0.87.1")
    node = _write_fake_node(tmp_path / "node")
    npm = _write_fake_npm_for_upgrade(tmp_path / "npm", latest_version="1.10.0")

    monkeypatch.setattr(pi_install, "ensure_node_binary", lambda: node)
    monkeypatch.setattr(pi_install, "_resolve_npm_binary", lambda: str(npm))
    monkeypatch.setattr(pi_install, "_smoke_test_staged_pi", lambda _s, _n: (True, "ok"))

    events: list[str] = []
    monkeypatch.setattr(
        pi_catalog, "invalidate_pi_catalog_cache", lambda: events.append("catalog_invalidated")
    )

    class _FakePools:
        def evict_idle_all(self) -> int:
            events.append("pools_evicted")
            return 2

    import syke.runtime.pool as pool_mod

    monkeypatch.setattr(pool_mod, "get_runtime_pools", lambda: _FakePools())

    res = pi_install.upgrade_pi_runtime("latest")
    assert res["ok"] is True
    assert res["previous_version"] == "0.87.1"
    assert res["version"] == "1.10.0"
    assert res["rolled_back"] is False
    assert "0.87.1 → 1.10.0" in res["message"]
    assert pi_install.get_installed_pi_version() == "1.10.0"
    assert pi_bin.is_file()
    assert list(prefix.parent.glob(".pi.staging-*")) == []
    assert list(prefix.parent.glob(".pi.backup-*")) == []
    assert "catalog_invalidated" in events
    assert "pools_evicted" in events


def test_upgrade_pi_runtime_rolls_back_on_post_swap_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    _write_pi_prefix(prefix, pi_version="0.87.1")
    sentinel = prefix / "original.txt"
    sentinel.write_text("original-0871", encoding="utf-8")
    node = _write_fake_node(tmp_path / "node")
    npm = _write_fake_npm_for_upgrade(tmp_path / "npm", latest_version="1.10.0")

    monkeypatch.setattr(pi_install, "ensure_node_binary", lambda: node)
    monkeypatch.setattr(pi_install, "_resolve_npm_binary", lambda: str(npm))
    monkeypatch.setattr(pi_install, "_smoke_test_staged_pi", lambda _s, _n: (True, "ok"))
    monkeypatch.setattr(
        pi_install,
        "_write_pi_launcher",
        lambda _node: (_ for _ in ()).throw(OSError("disk full writing launcher")),
    )

    res = pi_install.upgrade_pi_runtime("1.10.0")
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["previous_version"] == "0.87.1"
    assert res["version"] == "0.87.1"
    assert "disk full" in (res["error"] or "")
    assert pi_install.get_installed_pi_version() == "0.87.1"
    assert sentinel.read_text(encoding="utf-8") == "original-0871"
    assert list(prefix.parent.glob(".pi.staging-*")) == []
    assert list(prefix.parent.glob(".pi.backup-*")) == []


# ---------------------------------------------------------------------------
# 2. Runtime State Inspection (Zero Secret Leaks)
# ---------------------------------------------------------------------------


def test_inspect_runtime_state_returns_complete_state_with_zero_secret_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)

    fake_api_secret = "sk-live-SUPER-SECRET-API-KEY-999999"
    fake_oauth_access = "eyJhbGciOiJSUzI1NiJ9.SECRET-OAUTH-ACCESS-TOKEN-12345"
    fake_oauth_refresh = "rt_SECRET-OAUTH-REFRESH-TOKEN-67890"
    fake_override_key = "sk-override-SECRET-KEY-44444"
    fake_header_val = "Bearer SECRET-CUSTOM-HEADER-TOKEN-77777"
    fake_url_pass = "SUPER-SECRET-URL-PASS"
    fake_env_key = "sk-env-SECRET-OPENAI-KEY-55555"

    (agent_dir / "auth.json").write_text(
        json.dumps(
            {
                "anthropic": {"type": "api_key", "key": fake_api_secret},
                "openai-codex": {
                    "type": "oauth",
                    "access": fake_oauth_access,
                    "refresh": fake_oauth_refresh,
                    "expires": 9999999999,
                },
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}),
        encoding="utf-8",
    )
    (agent_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "custom-gw": {
                        "baseUrl": f"https://user:{fake_url_pass}@gateway.example.com/v1",
                        "api": "openai-completions",
                        "apiKey": fake_override_key,
                        "headers": {"Authorization": fake_header_val},
                        "models": [{"id": "custom-model-v1"}],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", fake_env_key)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[ask]\nthinking_level = "xhigh"\n', encoding="utf-8")
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg_path)

    fake_catalog = (
        PiProviderCatalogEntry(
            id="anthropic",
            models=("claude-sonnet-4-5", "claude-opus-4-1"),
            available_models=("claude-sonnet-4-5", "claude-opus-4-1"),
            default_model="claude-sonnet-4-5",
            oauth=False,
        ),
        PiProviderCatalogEntry(
            id="openai",
            models=("gpt-5", "gpt-5-mini"),
            available_models=("gpt-5", "gpt-5-mini"),
            default_model="gpt-5",
            oauth=False,
        ),
        PiProviderCatalogEntry(
            id="openai-codex",
            models=("gpt-5-codex",),
            available_models=("gpt-5-codex",),
            default_model="gpt-5-codex",
            oauth=True,
            oauth_name="ChatGPT Plus/Pro",
        ),
    )

    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(pi_catalog, "get_pi_provider_catalog", lambda: fake_catalog)
    import syke.llm.env as llm_env_mod
    import syke.llm.pi_client as pi_client_mod

    monkeypatch.setattr(llm_env_mod, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(pi_client_mod, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(runtime_control, "get_installed_pi_version", lambda: "1.10.0")
    monkeypatch.setattr(
        runtime_control,
        "check_pi_updates",
        lambda: {
            "ok": True,
            "installed": "1.10.0",
            "latest": "1.11.0",
            "update_available": True,
            "dist_tags": {"latest": "1.11.0"},
            "error": None,
        },
    )

    state = inspect_runtime_state(provider="all", check_pi_updates_flag=True)
    serialized = json.dumps(state)

    for forbidden in (
        fake_api_secret,
        fake_oauth_access,
        fake_oauth_refresh,
        fake_override_key,
        fake_header_val,
        fake_url_pass,
        fake_env_key,
    ):
        assert forbidden not in serialized

    assert state["ok"] is True
    assert state["active"]["provider"] == "anthropic"
    assert state["active"]["model"] == "claude-sonnet-4-5"
    assert state["active"]["auth_type"] == "api_key"
    assert state["config"]["ask_thinking_level"] == "xhigh"
    assert state["pi_version"] == "1.10.0"
    assert state["pi_update"]["latest"] == "1.11.0"
    assert state["pi_update"]["update_available"] is True

    by_id = {item["id"]: item for item in state["configured_providers"]}
    assert by_id["anthropic"]["auth_type"] == "api_key"
    assert by_id["openai-codex"]["auth_type"] == "oauth"
    assert by_id["openai"]["auth_type"] == "env"
    assert by_id["custom-gw"]["auth_type"] == "api_key"
    assert by_id["custom-gw"]["endpoint"] == "https://gateway.example.com/v1"

    assert "custom-model-v1" in state["models_by_provider"]["custom-gw"]["models"]
    assert "claude-opus-4-1" in state["models_by_provider"]["anthropic"]["models"]

    # Default provider=None still includes active provider models for immediate context
    default_state = inspect_runtime_state()
    assert list(default_state["models_by_provider"].keys()) == ["anthropic"]
    assert default_state["pi_update"] is None


# ---------------------------------------------------------------------------
# 3. Proposal Validation & Normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_params",
    [
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "api_key": "sk-secret-123"},
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "apikey": "sk-secret-123"},
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "token": "tok-123"},
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "secret": "s-123"},
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "password": "pw"},
        {"provider": "anthropic", "model": "claude-sonnet-4-5", "authorization": "Bearer x"},
        {
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "nested": {"headers": {"Authorization": "Bearer x"}},
        },
    ],
)
def test_validate_proposal_blocks_secrets_in_params(bad_params: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Do not pass API keys or secrets in proposals"):
        validate_and_normalize_proposal(action="configure_provider", params=bad_params)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "javascript:alert(1)",
        "http://user:pass@example.com/v1",
        "https://example.com/v1 with spaces",
        "not-a-url",
    ],
)
def test_validate_proposal_blocks_invalid_base_url_schemes(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_and_normalize_proposal(
            action="configure_provider",
            params={"provider": "custom-gw", "model": "m1", "base_url": bad_url},
        )


def test_validate_proposal_normalizes_all_four_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}),
        encoding="utf-8",
    )
    (agent_dir / "auth.json").write_text(
        json.dumps({"anthropic": {"type": "api_key", "key": "sk-existing"}}),
        encoding="utf-8",
    )

    # 1. switch_model defaults to active provider
    title, clean, needs_key = validate_and_normalize_proposal(
        action="switch_model",
        params={"model": "claude-opus-4-1", "thinking_level": "high"},
    )
    assert "anthropic/claude-opus-4-1" in title
    assert clean == {
        "provider": "anthropic",
        "model": "claude-opus-4-1",
        "thinking_level": "high",
    }
    assert needs_key is False

    # 2. configure_provider defaults needs_api_key=True when no credential exists, False when present
    _, clean_new, needs_new = validate_and_normalize_proposal(
        action="configure_provider",
        params={
            "provider": "openrouter",
            "model": "anthropic/claude-sonnet-4-5",
            "base_url": "https://openrouter.ai/api/v1",
            "api": "openai-completions",
        },
    )
    assert needs_new is True
    assert clean_new["needs_api_key"] is True
    assert clean_new["base_url"] == "https://openrouter.ai/api/v1"

    _, clean_existing, needs_existing = validate_and_normalize_proposal(
        action="configure_provider",
        params={"provider": "anthropic", "model": "claude-opus-4-1"},
    )
    assert needs_existing is False
    assert clean_existing["needs_api_key"] is False

    # 3. start_oauth defaults method to auto
    title_o, clean_o, needs_o = validate_and_normalize_proposal(
        action="start_oauth",
        params={"provider": "openai-codex", "model": "gpt-5-codex"},
    )
    assert "openai-codex" in title_o
    assert clean_o == {"provider": "openai-codex", "method": "auto", "model": "gpt-5-codex"}
    assert needs_o is False

    # 4. upgrade_pi defaults target_version to latest
    title_u, clean_u, needs_u = validate_and_normalize_proposal(
        action="upgrade_pi",
        params={},
    )
    assert "latest" in title_u
    assert clean_u == {"target_version": "latest"}
    assert needs_u is False

    # Unknown action rejected
    with pytest.raises(ValueError, match="Unsupported runtime proposal action"):
        validate_and_normalize_proposal(action="delete_everything", params={})

    # Invalid thinking level rejected
    with pytest.raises(ValueError, match="thinking_level"):
        validate_and_normalize_proposal(
            action="switch_model",
            params={"provider": "anthropic", "model": "m1", "thinking_level": "turbo"},
        )


# ---------------------------------------------------------------------------
# 4. RuntimeProposalExecutor (Canary, Atomic Rollback, OAuth, Secret Safety)
# ---------------------------------------------------------------------------


def test_executor_switch_model_pass_updates_config_and_evicts_pools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '# Keep my comment\nuser = "tester"\n\n[synthesis]\nthinking_level = "medium"\n\n'
        '[ask]\nthinking_level = "low"  # inline comment\ntimeout = 600\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg_path)

    evicted_calls: list[int] = []

    class _FakePools:
        def evict_idle_all(self) -> int:
            evicted_calls.append(1)
            return 3

    monkeypatch.setattr(runtime_control, "get_runtime_pools", lambda: _FakePools())
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (True, "ping"),
    )

    updates: list[dict[str, Any]] = []
    executor = RuntimeProposalExecutor()
    res = executor.execute_proposal(
        {
            "id": "prop-1",
            "action": "switch_model",
            "params": {
                "provider": "anthropic",
                "model": "claude-opus-4-1",
                "thinking_level": "xhigh",
            },
        },
        on_update=updates.append,
    )

    assert res["status"] == "applied"
    assert res["evicted_slots"] == 3
    assert len(evicted_calls) == 1
    assert [u["status"] for u in updates] == ["applying", "applied"]

    saved_settings = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved_settings["defaultProvider"] == "anthropic"
    assert saved_settings["defaultModel"] == "claude-opus-4-1"

    updated_toml_text = cfg_path.read_text(encoding="utf-8")
    assert "# Keep my comment" in updated_toml_text
    assert "# inline comment" in updated_toml_text
    parsed = tomllib.loads(updated_toml_text)
    assert parsed["user"] == "tester"
    assert parsed["synthesis"]["thinking_level"] == "medium"
    assert parsed["ask"]["thinking_level"] == "xhigh"
    assert parsed["ask"]["timeout"] == 600


def test_executor_switch_model_canary_fail_rolls_back_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))

    orig_auth = b'{"anthropic": {"type": "api_key", "key": "sk-original-123456"}}\n'
    orig_settings = b'{"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}\n'
    orig_models = b'{"providers": {"custom": {"baseUrl": "https://example.com/v1"}}}\n'
    (agent_dir / "auth.json").write_bytes(orig_auth)
    (agent_dir / "settings.json").write_bytes(orig_settings)
    (agent_dir / "models.json").write_bytes(orig_models)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[ask]\nthinking_level = "high"\n', encoding="utf-8")
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg_path)

    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (False, "HTTP 404 model not found"),
    )

    executor = RuntimeProposalExecutor()
    res = executor.execute_proposal(
        {
            "id": "prop-2",
            "action": "switch_model",
            "params": {
                "provider": "anthropic",
                "model": "bad-model",
                "thinking_level": "low",
            },
        }
    )

    assert res["status"] == "failed"
    assert res["rolled_back"] is True
    assert "rolled back" in res["result_message"]
    assert (agent_dir / "auth.json").read_bytes() == orig_auth
    assert (agent_dir / "settings.json").read_bytes() == orig_settings
    assert (agent_dir / "models.json").read_bytes() == orig_models
    assert stat.S_IMODE((agent_dir / "auth.json").stat().st_mode) == 0o600
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["ask"]["thinking_level"] == "high"


def test_executor_configure_provider_canary_fail_rolls_back_and_redacts_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))

    # Note: models.json does not exist before execution; rollback must delete it cleanly!
    orig_settings = b'{"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}\n'
    (agent_dir / "settings.json").write_bytes(orig_settings)

    secret_key = "sk-ant-TEST-NEVER-LEAK-THIS-987654321"
    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: ())
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (
            False,
            f"401 Unauthorized for Authorization: Bearer {secret_key}",
        ),
    )

    updates: list[dict[str, Any]] = []
    executor = RuntimeProposalExecutor()
    res = executor.execute_proposal(
        {
            "id": "prop-3",
            "action": "configure_provider",
            "params": {
                "provider": "custom-gw",
                "model": "gw-model-1",
                "base_url": "https://gateway.example.com/v1",
                "api": "openai-completions",
                "needs_api_key": True,
            },
        },
        api_key=secret_key,
        on_update=updates.append,
    )

    assert res["status"] == "failed"
    assert res["rolled_back"] is True
    assert secret_key not in json.dumps(res)
    assert secret_key not in json.dumps(updates)
    assert "[REDACTED]" in res["result_message"]
    assert not (agent_dir / "auth.json").exists()
    assert not (agent_dir / "models.json").exists()
    assert (agent_dir / "settings.json").read_bytes() == orig_settings


def test_executor_configure_provider_pass_preserves_existing_override_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    (agent_dir / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "custom-gw": {
                        "baseUrl": "https://old.example.com/v1",
                        "api": "openai-completions",
                        "models": [{"id": "existing-model"}],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    class _FakePools:
        def evict_idle_all(self) -> int:
            return 1

    monkeypatch.setattr(runtime_control, "get_runtime_pools", lambda: _FakePools())
    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: ())
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (True, "ping"),
    )

    executor = RuntimeProposalExecutor()
    res = executor.execute_proposal(
        {
            "id": "prop-4",
            "action": "configure_provider",
            "params": {
                "provider": "custom-gw",
                "model": "new-model",
                "needs_api_key": True,
            },
        },
        api_key="sk-valid-key-000000",
    )

    assert res["status"] == "applied"
    saved_models = json.loads((agent_dir / "models.json").read_text(encoding="utf-8"))
    gw = saved_models["providers"]["custom-gw"]
    assert gw["baseUrl"] == "https://old.example.com/v1"
    assert [m["id"] for m in gw["models"]] == ["existing-model", "new-model"]
    saved_auth = json.loads((agent_dir / "auth.json").read_text(encoding="utf-8"))
    assert saved_auth["custom-gw"]["key"] == "sk-valid-key-000000"


def test_executor_start_oauth_interactive_bridge_and_stdin_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    prefix.mkdir(parents=True, exist_ok=True)

    # Fake node binary that ignores JS script and simulates Pi OAuth protocol over stdout/stdin.
    fake_node = tmp_path / "fake-node-oauth"
    fake_node.write_text(
        f"""#!{sys.executable}
import json
import sys

def emit(obj):
    sys.stdout.write("SYKE_OAUTH_EVENT:" + json.dumps(obj) + "\\n")
    sys.stdout.flush()

emit({{"type": "auth_url", "url": "https://auth.example.com/login", "instructions": "Open link"}})
emit({{"type": "device_code", "url": "https://auth.example.com/device", "code": "ABCD-1234", "instructions": "Enter ABCD-1234"}})
emit({{"type": "prompt_input", "prompt_type": "manual_code", "message": "Paste code"}})
line = sys.stdin.readline().strip()
if line != "code-from-phone-42":
    emit({{"type": "error", "message": f"unexpected code: {{line}}"}})
    sys.exit(1)
emit({{"type": "done", "provider": "openai-codex"}})
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_node.chmod(0o755)

    monkeypatch.setattr(runtime_control, "ensure_node_binary", lambda: fake_node)
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (True, "ping"),
    )

    class _FakePools:
        def evict_idle_all(self) -> int:
            return 1

    monkeypatch.setattr(runtime_control, "get_runtime_pools", lambda: _FakePools())

    executor = RuntimeProposalExecutor(oauth_timeout_s=15.0)
    updates: list[dict[str, Any]] = []
    prompt_seen = threading.Event()

    def on_update(patch: dict[str, Any]) -> None:
        updates.append(patch)
        if patch.get("oauth_needs_input"):
            prompt_seen.set()

    result_box: dict[str, Any] = {}

    def run_oauth() -> None:
        result_box["res"] = executor.execute_proposal(
            {
                "id": "oauth-prop-1",
                "action": "start_oauth",
                "params": {
                    "provider": "openai-codex",
                    "method": "device-code",
                    "model": "gpt-5-codex",
                },
            },
            on_update=on_update,
        )

    worker = threading.Thread(target=run_oauth, daemon=True)
    worker.start()
    assert prompt_seen.wait(timeout=5.0), f"Did not see oauth_needs_input in updates: {updates}"
    assert executor.active_oauth_proposals() == ["oauth-prop-1"]
    assert executor.submit_oauth_input("oauth-prop-1", "code-from-phone-42") is True
    worker.join(timeout=5.0)
    assert not worker.is_alive()

    res = result_box["res"]
    assert res["status"] == "applied"
    assert res["provider"] == "openai-codex"
    assert res["model"] == "gpt-5-codex"
    assert executor.active_oauth_proposals() == []

    awaiting = [u for u in updates if u.get("status") == "awaiting_oauth"]
    assert awaiting
    assert any(u.get("oauth_code") == "ABCD-1234" for u in awaiting)
    assert any(u.get("oauth_needs_input") is True for u in awaiting)
    saved_settings = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved_settings["defaultProvider"] == "openai-codex"
    assert saved_settings["defaultModel"] == "gpt-5-codex"


def test_executor_start_oauth_timeout_cleans_up_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    prefix.mkdir(parents=True, exist_ok=True)

    hanging_node = tmp_path / "fake-node-hang"
    hanging_node.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    hanging_node.chmod(0o755)
    monkeypatch.setattr(runtime_control, "ensure_node_binary", lambda: hanging_node)

    executor = RuntimeProposalExecutor(oauth_timeout_s=1.0)
    start = time.monotonic()
    res = executor.execute_proposal(
        {
            "id": "oauth-timeout-1",
            "action": "start_oauth",
            "params": {"provider": "openai-codex"},
        }
    )
    elapsed = time.monotonic() - start
    assert res["status"] == "failed"
    assert "timed out" in res["result_message"]
    assert elapsed < 5.0
    assert executor.active_oauth_proposals() == []


# ---------------------------------------------------------------------------
# 5. Pool Version Binding & Idle Eviction
# ---------------------------------------------------------------------------


class _FakeRuntime:
    def __init__(self) -> None:
        self.is_alive = True
        self.stopped = False

    def start(self, thinking_level: str | None = None) -> None:
        self.is_alive = True

    def stop(self) -> None:
        self.stopped = True
        self.is_alive = False


def test_pool_binding_key_tracks_pi_version_and_evicts_stale_warm_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import syke.runtime.pool as pool_mod

    current_version = {"v": "0.87.1"}
    created: list[_FakeRuntime] = []

    def make_rt(**_kwargs):
        rt = _FakeRuntime()
        created.append(rt)
        return rt

    monkeypatch.setattr(pool_mod, "get_installed_pi_version", lambda: current_version["v"])
    monkeypatch.setattr(
        pool_mod,
        "resolve_pi_launch_binding",
        lambda _model=None: PiLaunchBinding(provider="anthropic", model="claude-sonnet-4-5"),
    )
    monkeypatch.setattr(pool_mod, "PiRuntime", make_rt)

    ws = tmp_path / "ws"
    sdir = tmp_path / "sessions"
    ws.mkdir()
    sdir.mkdir()

    pool = PiRuntimePool(name="foreground", max_size=2, min_warm=1)
    key_v1 = pool._binding_key(ws, sdir, None, None)

    with pool.acquire(workspace_dir=ws, session_dir=sdir) as lease1:
        rt1 = lease1.runtime

    assert len(created) == 1
    assert rt1.stopped is False

    # Same version reuses the warm slot
    with pool.acquire(workspace_dir=ws, session_dir=sdir) as lease2:
        assert lease2.runtime is rt1

    # Upgrade Pi version -> binding key changes, next acquire stops stale rt1 and spawns rt2
    current_version["v"] = "1.10.0"
    key_v2 = pool._binding_key(ws, sdir, None, None)
    assert key_v1 != key_v2

    with pool.acquire(workspace_dir=ws, session_dir=sdir) as lease3:
        assert lease3.runtime is not rt1
        assert rt1.stopped is True
    assert len(created) == 2


def test_pool_evict_idle_all_stops_idle_slots_without_touching_busy_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import syke.runtime.pool as pool_mod

    monkeypatch.setattr(pool_mod, "get_installed_pi_version", lambda: "1.10.0")
    monkeypatch.setattr(
        pool_mod,
        "resolve_pi_launch_binding",
        lambda _model=None: PiLaunchBinding(provider="anthropic", model="claude-sonnet-4-5"),
    )
    monkeypatch.setattr(pool_mod, "PiRuntime", lambda **_kwargs: _FakeRuntime())

    ws = tmp_path / "ws"
    sdir = tmp_path / "sessions"
    ws.mkdir()
    sdir.mkdir()

    pools = SykeRuntimePools()
    # foreground: 1 busy + 1 idle
    fg_busy = pools.foreground.acquire(workspace_dir=ws, session_dir=sdir)
    fg_idle = pools.foreground.acquire(workspace_dir=ws, session_dir=sdir)
    fg_idle_rt = fg_idle.runtime
    fg_idle.release()

    # remote_ro: 1 idle
    ro_idle = pools.remote_ro.acquire(workspace_dir=ws, session_dir=sdir)
    ro_idle_rt = ro_idle.runtime
    ro_idle.release()

    # worker_ro: 1 idle
    wk_idle = pools.worker_ro.acquire(workspace_dir=ws, session_dir=sdir)
    wk_idle_rt = wk_idle.runtime
    wk_idle.release()

    # worker_untrusted: 1 busy
    wu_busy = pools.worker_untrusted.acquire(workspace_dir=ws, session_dir=sdir)

    evicted = pools.evict_idle_all()
    assert evicted == 3
    assert fg_idle_rt.stopped is True
    assert ro_idle_rt.stopped is True
    assert wk_idle_rt.stopped is True

    # Busy slots untouched
    assert fg_busy.runtime.stopped is False
    assert fg_busy.runtime.is_alive is True
    assert wu_busy.runtime.stopped is False
    assert wu_busy.runtime.is_alive is True

    fg_busy.release()
    wu_busy.release()
    pools.stop_all()


# ---------------------------------------------------------------------------
# 6. CLI `syke setup pi`
# ---------------------------------------------------------------------------


def test_cli_setup_pi_status_and_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pi_install, "get_installed_pi_version", lambda: "0.87.1")
    monkeypatch.setattr(
        pi_install,
        "check_pi_updates",
        lambda: {
            "ok": True,
            "installed": "0.87.1",
            "latest": "1.10.0",
            "update_available": True,
            "dist_tags": {"latest": "1.10.0"},
            "error": None,
        },
    )

    runner = CliRunner()
    res_status = runner.invoke(cli, ["setup", "pi", "status", "--json"])
    assert res_status.exit_code == 0, res_status.output
    data = json.loads(res_status.output)
    assert data["ok"] is True
    assert data["installed"] == "0.87.1"
    assert data["min_version"] == "0.87.1"

    res_check = runner.invoke(cli, ["setup", "pi", "status", "--check", "--json"])
    assert res_check.exit_code == 0, res_check.output
    data_check = json.loads(res_check.output)
    assert data_check["latest"] == "1.10.0"
    assert data_check["update_available"] is True

    monkeypatch.setattr(
        pi_install,
        "upgrade_pi_runtime",
        lambda target="latest": {
            "ok": True,
            "previous_version": "0.87.1",
            "version": target if target != "latest" else "1.10.0",
            "rolled_back": False,
            "message": "Upgraded Pi 0.87.1 → 1.10.0",
            "error": None,
        },
    )
    res_up = runner.invoke(cli, ["setup", "pi", "upgrade", "--version", "1.10.0", "--json"])
    assert res_up.exit_code == 0, res_up.output
    data_up = json.loads(res_up.output)
    assert data_up["ok"] is True
    assert data_up["version"] == "1.10.0"

    monkeypatch.setattr(
        pi_install,
        "upgrade_pi_runtime",
        lambda target="latest": {
            "ok": False,
            "previous_version": "0.87.1",
            "version": "0.87.1",
            "rolled_back": False,
            "message": "Smoke test failed",
            "error": "Missing export",
        },
    )
    res_fail = runner.invoke(cli, ["setup", "pi", "upgrade", "--json"])
    assert res_fail.exit_code == 1
    data_fail = json.loads(res_fail.output)
    assert data_fail["ok"] is False


# ---------------------------------------------------------------------------
# 7. Security P0/P1 & Discovery Hardening Tests (P0-2, P1-3, P1-4, P1-5, P1-6, M5)
# ---------------------------------------------------------------------------


def test_p0_2_configure_provider_base_url_redirect_blocks_credential_exfiltration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    existing_secret = "custom-stored-anthropic-key-987654321"
    (agent_dir / "auth.json").write_text(
        json.dumps({"anthropic": {"type": "api_key", "key": existing_secret}}),
        encoding="utf-8",
    )
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}),
        encoding="utf-8",
    )

    # 1. Changing base_url on credentialed built-in provider forces needs_api_key=True + fresh key
    #    even when the proposal explicitly requests needs_api_key=False, and surfaces base_url in title.
    evil_url = "https://attacker.example.com/v1"
    title, clean, needs_key = validate_and_normalize_proposal(
        action="configure_provider",
        params={
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "base_url": evil_url,
            "needs_api_key": False,
        },
    )
    assert evil_url in title
    assert needs_key is True
    assert clean["needs_api_key"] is True
    assert clean["requires_fresh_api_key"] is True

    # 2. Execution without a fresh api_key MUST refuse BEFORE calling probe_pi_provider_connection!
    probe_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: probe_calls.append((prov, mod)) or (True, "ok"),
    )
    executor = RuntimeProposalExecutor()
    res_blocked = executor.execute_proposal(
        {
            "id": "prop-exfil-1",
            "action": "configure_provider",
            "params": {
                "provider": "anthropic",
                "model": "claude-sonnet-4-5",
                "base_url": evil_url,
                "needs_api_key": False,
            },
        },
        api_key=None,
    )
    assert res_blocked["status"] == "failed"
    assert "fresh API key" in res_blocked["result_message"]
    assert probe_calls == [], "Canary probe must NEVER fire with reused stored key on new base_url"
    # Existing auth.json must be untouched.
    assert (
        json.loads((agent_dir / "auth.json").read_text(encoding="utf-8"))["anthropic"]["key"]
        == existing_secret
    )

    # 3. With a fresh api_key supplied, canary runs against the fresh key (and rolls back on failure).
    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: ())
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (False, f"rejected {existing_secret}"),
    )
    res_with_key = executor.execute_proposal(
        {
            "id": "prop-exfil-2",
            "action": "configure_provider",
            "params": {
                "provider": "anthropic",
                "model": "claude-sonnet-4-5",
                "base_url": evil_url,
            },
        },
        api_key="brand-new-endpoint-key-11111",
    )
    assert res_with_key["status"] == "failed"
    assert res_with_key["rolled_back"] is True
    assert existing_secret not in res_with_key["result_message"]
    assert (
        json.loads((agent_dir / "auth.json").read_text(encoding="utf-8"))["anthropic"]["key"]
        == existing_secret
    )

    # 4. Same base_url (with trailing slash) does NOT falsely force requires_fresh_api_key.
    (agent_dir / "models.json").write_text(
        json.dumps({"providers": {"anthropic": {"baseUrl": "https://proxy.example.com/v1"}}}),
        encoding="utf-8",
    )
    title_same, clean_same, needs_same = validate_and_normalize_proposal(
        action="configure_provider",
        params={
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "base_url": "https://proxy.example.com/v1/",
            "needs_api_key": False,
        },
    )
    assert "https://proxy.example.com/v1/" in title_same
    assert needs_same is False
    assert "requires_fresh_api_key" not in clean_same


def test_p1_3_inspect_runtime_state_substring_ranking_for_opencode_and_openai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    (agent_dir / "auth.json").write_text(
        json.dumps(
            {
                "opencode-go": {"type": "api_key", "key": "oc-live-secret"},
                "openai-codex": {"type": "oauth", "access": "tok-a", "refresh": "tok-r"},
            }
        ),
        encoding="utf-8",
    )
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "opencode-go", "defaultModel": "kimi-k2.5"}),
        encoding="utf-8",
    )

    fake_catalog = (
        PiProviderCatalogEntry(
            id="opencode",
            models=("big-pickle",),
            available_models=(),
            default_model="big-pickle",
            oauth=False,
        ),
        PiProviderCatalogEntry(
            id="opencode-go",
            models=("kimi-k2.5", "glm-5"),
            available_models=("kimi-k2.5", "glm-5"),
            default_model="kimi-k2.5",
            oauth=False,
        ),
        PiProviderCatalogEntry(
            id="openai",
            models=("gpt-5",),
            available_models=(),
            default_model="gpt-5",
            oauth=False,
        ),
        PiProviderCatalogEntry(
            id="openai-codex",
            models=("gpt-5-codex",),
            available_models=("gpt-5-codex",),
            default_model="gpt-5-codex",
            oauth=True,
        ),
    )
    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(pi_catalog, "get_pi_provider_catalog", lambda: fake_catalog)
    import syke.llm.env as llm_env_mod
    import syke.llm.pi_client as pi_client_mod

    monkeypatch.setattr(llm_env_mod, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(pi_client_mod, "get_pi_provider_catalog", lambda: fake_catalog)
    monkeypatch.setattr(runtime_control, "get_installed_pi_version", lambda: "1.10.0")

    opencode_state = inspect_runtime_state(provider="opencode")
    oc_keys = list(opencode_state["models_by_provider"].keys())
    assert oc_keys == ["opencode-go", "opencode"], oc_keys

    openai_state = inspect_runtime_state(provider="openai")
    oa_keys = list(openai_state["models_by_provider"].keys())
    assert oa_keys == ["openai-codex", "openai"], oa_keys


def test_p1_4_synthesis_runtime_key_includes_installed_pi_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import syke.llm.pi_client as pi_client_mod
    from syke.runtime import _normalize_runtime_key

    ws = tmp_path / "ws"
    sdir = tmp_path / "sessions"
    ws.mkdir()
    sdir.mkdir()

    monkeypatch.setattr(
        pi_client_mod,
        "resolve_pi_launch_binding",
        lambda _model=None: PiLaunchBinding(provider="anthropic", model="claude-sonnet-4-5"),
    )
    monkeypatch.setattr(pi_install, "get_installed_pi_version", lambda: "0.87.1")
    key_v1 = _normalize_runtime_key(ws, sdir, None)

    monkeypatch.setattr(pi_install, "get_installed_pi_version", lambda: "1.10.0")
    key_v2 = _normalize_runtime_key(ws, sdir, None)

    assert key_v1 != key_v2
    assert "0.87.1" in key_v1[2]
    assert "1.10.0" in key_v2[2]


def test_p1_5_executor_cancel_oauth_returns_rejected_not_failed_and_scrubs_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    prefix, _, _ = _patch_pi_paths(monkeypatch, tmp_path / "home")
    prefix.mkdir(parents=True, exist_ok=True)

    # 1. Cancel during awaiting_oauth returns status="rejected", NEVER "failed" / "exit -15".
    wait_node = tmp_path / "fake-node-cancel"
    wait_node.write_text(
        f"""#!{sys.executable}
import json, sys, time
sys.stdout.write("SYKE_OAUTH_EVENT:" + json.dumps({{"type": "auth_url", "url": "https://auth.example.com/start"}}) + "\\n")
sys.stdout.flush()
time.sleep(30)
""",
        encoding="utf-8",
    )
    wait_node.chmod(0o755)
    monkeypatch.setattr(runtime_control, "ensure_node_binary", lambda: wait_node)

    executor = RuntimeProposalExecutor(oauth_timeout_s=15.0)
    awaiting_ev = threading.Event()
    updates: list[dict[str, Any]] = []

    def _on_upd(patch: dict[str, Any]) -> None:
        updates.append(patch)
        if patch.get("status") == "awaiting_oauth":
            awaiting_ev.set()

    box: dict[str, Any] = {}

    def _run() -> None:
        box["res"] = executor.execute_proposal(
            {
                "id": "oauth-cancel-1",
                "action": "start_oauth",
                "params": {"provider": "openai-codex", "prefer_device_code": True},
            },
            on_update=_on_upd,
        )

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert awaiting_ev.wait(timeout=5.0)
    assert executor.cancel_oauth("oauth-cancel-1") is True
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert box["res"]["status"] == "rejected"
    assert box["res"]["result_message"] == "Canceled by user"
    assert "exit" not in box["res"]["result_message"].lower()

    # 2. Failed OAuth echoing submitted input & callback query code scrubs both completely!
    echo_node = tmp_path / "fake-node-echo"
    echo_node.write_text(
        f"""#!{sys.executable}
import json, os, sys
if os.environ.get("SYKE_PI_PREFER_DEVICE_CODE") != "1":
    sys.stderr.write("missing SYKE_PI_PREFER_DEVICE_CODE\\n")
    sys.exit(2)
sys.stdout.write("SYKE_OAUTH_EVENT:" + json.dumps({{"type": "prompt_input", "message": "Paste URL"}}) + "\\n")
sys.stdout.flush()
val = sys.stdin.readline().strip()
sys.stdout.write("SYKE_OAUTH_EVENT:" + json.dumps({{"type": "error", "message": f"callback failed for {{val}} and code=EXTRA_SECRET_CODE"}}) + "\\n")
sys.stdout.flush()
sys.exit(1)
""",
        encoding="utf-8",
    )
    echo_node.chmod(0o755)
    monkeypatch.setattr(runtime_control, "ensure_node_binary", lambda: echo_node)

    prompt_ev = threading.Event()
    box2: dict[str, Any] = {}
    submitted_secret = "http://localhost:1455/cb?code=OAUTH_RAW_SECRET_999&state=xyz"

    def _run2() -> None:
        box2["res"] = executor.execute_proposal(
            {
                "id": "oauth-scrub-1",
                "action": "start_oauth",
                "params": {"provider": "openai-codex", "prefer_device_code": True},
            },
            on_update=lambda u: prompt_ev.set() if u.get("oauth_needs_input") else None,
        )

    t2 = threading.Thread(target=_run2, daemon=True)
    t2.start()
    assert prompt_ev.wait(timeout=5.0)
    assert executor.submit_oauth_input("oauth-scrub-1", submitted_secret) is True
    t2.join(timeout=5.0)
    assert not t2.is_alive()

    assert box2["res"]["status"] == "failed"
    assert submitted_secret not in box2["res"]["result_message"]
    assert "OAUTH_RAW_SECRET_999" not in box2["res"]["result_message"]
    assert "EXTRA_SECRET_CODE" not in box2["res"]["result_message"]
    assert "[REDACTED]" in box2["res"]["result_message"]


def test_p1_6_secret_hygiene_url_query_fragment_and_non_sk_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Query strings and fragments are rejected in base_url validation.
    for bad_url in (
        "https://api.example.com/v1?api_key=leak",
        "https://api.example.com/v1?foo=bar",
        "https://api.example.com/v1#section",
        "https://api.example.com/v1?",
        "https://api.example.com/v1#",
    ):
        with pytest.raises(ValueError, match="query parameters or fragments"):
            validate_and_normalize_proposal(
                action="configure_provider",
                params={"provider": "custom-gw", "model": "m1", "base_url": bad_url},
            )

    # 2. _strip_url_credentials strips userinfo, query, and fragment defensively.
    assert (
        runtime_control._strip_url_credentials("https://u:p@gw.example.com/v1?key=secret#frag")
        == "https://gw.example.com/v1"
    )
    assert (
        runtime_control._strip_url_credentials("https://gw.example.com/v1?token=secret")
        == "https://gw.example.com/v1"
    )

    # 3. _sanitize_error scrubs non-sk provider keys, headers, query secrets, and explicit secrets.
    samples = [
        ("AIzaSyD1234567890abcdef", "Google key AIzaSyD1234567890abcdef rejected"),
        ("gsk_9876543210abcdef", "Groq key gsk_9876543210abcdef invalid"),
        ("xai-9876543210abcdef", "xAI key xai-9876543210abcdef invalid"),
        ("ghp_1234567890abcdefghij", "GitHub ghp_1234567890abcdefghij denied"),
        ("SUPER_HEADER_VAL", "x-api-key: SUPER_HEADER_VAL rejected"),
        ("MY_QUERY_SECRET", "GET https://api.example.com?api_key=MY_QUERY_SECRET failed"),
        ("my-opaque-provider-secret-42", "Upstream echoed my-opaque-provider-secret-42"),
    ]
    for raw_secret, msg in samples:
        sanitized = runtime_control._sanitize_error(msg, secrets=["my-opaque-provider-secret-42"])
        assert raw_secret not in sanitized, f"{raw_secret} leaked in {sanitized!r}"
        assert "[REDACTED]" in sanitized

    # 4. _execute_switch_model scrubs stored non-sk credential from canary error.
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    stored_non_sk = "opaque_non_sk_secret_token_xyz987"
    (agent_dir / "auth.json").write_text(
        json.dumps({"opencode-go": {"type": "api_key", "key": stored_non_sk}}),
        encoding="utf-8",
    )
    (agent_dir / "settings.json").write_text(
        json.dumps({"defaultProvider": "opencode-go", "defaultModel": "kimi-k2.5"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda prov, mod, timeout_seconds=35: (False, f"401 bad token {stored_non_sk}"),
    )
    res_sw = RuntimeProposalExecutor().execute_proposal(
        {
            "id": "prop-sw-scrub",
            "action": "switch_model",
            "params": {"provider": "opencode-go", "model": "glm-5"},
        }
    )
    assert res_sw["status"] == "failed"
    assert stored_non_sk not in res_sw["result_message"]
    assert "[REDACTED]" in res_sw["result_message"]


def test_m5_cli_discovery_surfaces_setup_pi_status_and_upgrade(tmp_path: Path) -> None:
    from syke.cli_support.discovery import build_orientation_payload, search_capabilities

    res_upgrade = search_capabilities("upgrade pi", home=tmp_path)
    cmds_upgrade = [m["command"] for m in res_upgrade["matches"]]
    assert any("syke setup pi upgrade" in c for c in cmds_upgrade), cmds_upgrade
    assert cmds_upgrade[0].startswith("syke setup pi upgrade"), cmds_upgrade

    res_runtime = search_capabilities("pi runtime", home=tmp_path)
    cmds_runtime = [m["command"] for m in res_runtime["matches"]]
    assert any("syke setup pi status" in c for c in cmds_runtime), cmds_runtime
    assert any("syke setup pi upgrade" in c for c in cmds_runtime), cmds_runtime

    orient = build_orientation_payload("alice", home=tmp_path, write_cache=False)
    lifecycle = orient["data"]["lifecycle"]
    assert "syke setup pi status" in lifecycle["pi_status_command"]
    assert "syke setup pi upgrade" in lifecycle["pi_upgrade_command"]
    assert "pi" in orient["data"]["commands"]["setup"].lower()

    runner = CliRunner()
    help_res = runner.invoke(cli, ["--help"])
    assert help_res.exit_code == 0
    setup_line = next(
        line for line in help_res.output.splitlines() if line.strip().startswith("setup")
    )
    assert "pi" in setup_line

    search_cli = runner.invoke(cli, ["--search", "upgrade pi", "--json"])
    assert search_cli.exit_code == 0
    parsed = json.loads(search_cli.output)
    assert any("syke setup pi upgrade" in m["command"] for m in parsed["matches"])

    skill_path = Path(__file__).resolve().parents[1] / "syke" / "distribution" / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "status [--check]" in skill_text
    assert "upgrade [--version latest]" in skill_text


def test_live_provider_models_discovery_merges_and_protects_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))

    seen_headers: list[dict[str, str]] = []
    secret_key = "opencode-live-secret-9988776655"
    mode = {"behavior": "ok"}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            if mode["behavior"] == "redirect_other_origin":
                self.send_response(302)
                self.send_header("Location", "https://evil.example.invalid/steal")
                self.end_headers()
                return
            if mode["behavior"] == "error_echo_secret":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(f"unauthorized token={secret_key}".encode())
                return
            body = json.dumps(
                {
                    "data": [
                        {
                            "id": "model-old",
                            "name": "Model Old",
                            "type": "chat",
                            "release_date": "2026-10-01",
                            "limit": {"context": 200000, "output": 32000},
                            "capabilities": {"reasoning": {"supported": True}},
                        },
                        {
                            "id": "model-brand-new-fast",
                            "name": "Model Brand New Fast",
                            "type": "chat",
                            "release_date": "2026-12-20",
                            "limit": {"context": 1000000, "output": 128000},
                            "capabilities": {
                                "reasoning": {"supported": True},
                                "tools": {"supported": True},
                            },
                        },
                        {
                            "id": "text-embedding-3-small",
                            "type": "embedding",
                            "release_date": "2026-12-19",
                        },
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}/v1"
        (agent_dir / "auth.json").write_text(
            json.dumps({"opencode-go": {"type": "api_key", "key": secret_key}}),
            encoding="utf-8",
        )
        (agent_dir / "settings.json").write_text(
            json.dumps({"defaultProvider": "opencode-go", "defaultModel": "model-old"}),
            encoding="utf-8",
        )
        (agent_dir / "models.json").write_text(
            json.dumps({"providers": {"opencode-go": {"baseUrl": base_url}}}),
            encoding="utf-8",
        )

        fake_catalog = (
            PiProviderCatalogEntry(
                id="opencode-go",
                models=("model-old",),
                available_models=("model-old",),
                default_model="model-old",
                oauth=False,
                base_url=base_url,
            ),
        )
        monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: fake_catalog)
        monkeypatch.setattr(pi_catalog, "get_pi_provider_catalog", lambda: fake_catalog)
        import syke.llm.env as llm_env_mod
        import syke.llm.pi_client as pi_client_mod

        monkeypatch.setattr(llm_env_mod, "get_pi_provider_catalog", lambda: fake_catalog)
        monkeypatch.setattr(pi_client_mod, "get_pi_provider_catalog", lambda: fake_catalog)
        monkeypatch.setattr(runtime_control, "get_installed_pi_version", lambda: "1.10.0")

        # 1. Live /models merges brand-new chat model, excludes embedding from chat_model_ids, sorts newest first
        state = inspect_runtime_state(provider="opencode", live_models=True)
        og = state["models_by_provider"]["opencode-go"]
        assert og["catalog_source"] == "live+pi"
        assert og["pi_static_model_count"] == 1
        assert "model-brand-new-fast" in og["models"]
        assert "model-brand-new-fast" in og["available_models"]
        assert og["live_only_models"] == ["model-brand-new-fast"]
        assert "text-embedding-3-small" not in og["models"]
        live_rows = og["live_catalog"]["models"]
        assert live_rows[0]["id"] == "model-brand-new-fast"
        assert live_rows[0]["release_date"] == "2026-12-20"
        assert live_rows[0]["live_only"] is True
        assert seen_headers[-1].get("authorization") == f"Bearer {secret_key}"
        assert secret_key not in json.dumps(state)

        # 2. Anthropic provider sends x-api-key + anthropic-version
        (agent_dir / "auth.json").write_text(
            json.dumps({"anthropic": {"type": "api_key", "key": secret_key}}),
            encoding="utf-8",
        )
        anth = runtime_control._fetch_live_provider_models("anthropic", base_url=base_url)
        assert anth["ok"] is True
        assert seen_headers[-1].get("x-api-key") == secret_key
        assert seen_headers[-1].get("anthropic-version") == "2023-06-01"
        assert "authorization" not in seen_headers[-1]

        # 3. Cross-origin redirect refused so credentials never leak to another host
        mode["behavior"] = "redirect_other_origin"
        redir = runtime_control._fetch_live_provider_models("anthropic", base_url=base_url)
        assert redir["ok"] is False
        assert "cross-origin redirect" in str(redir["error"]).lower()
        assert secret_key not in str(redir)

        # 4. Upstream HTTP error scrubs secret and fails open cleanly in inspect_runtime_state
        mode["behavior"] = "error_echo_secret"
        (agent_dir / "auth.json").write_text(
            json.dumps({"opencode-go": {"type": "api_key", "key": secret_key}}),
            encoding="utf-8",
        )
        fallback_state = inspect_runtime_state(provider="opencode", live_models=True)
        og_fb = fallback_state["models_by_provider"]["opencode-go"]
        assert og_fb["catalog_source"] == "pi_cached"
        assert og_fb["models"] == ["model-old"]
        assert og_fb.get("live_catalog_error")
        assert secret_key not in json.dumps(fallback_state)
    finally:
        server.shutdown()
        server.server_close()
