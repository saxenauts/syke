"""Tests for surgical Claude Code / Claude Desktop sandbox rules, catalog discovery, and hop guard."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from syke.observe.bootstrap import ensure_adapters
from syke.observe.catalog import active_sources, get_source, iter_discovered_files
from syke.observe.seeds import get_seed_adapter_md_path
from syke.runtime import sandbox as sandbox_mod

_NODE_PI_STUB = """\
export function createBashTool(cwd, opts) { return { name: "bash", cwd, ...opts }; }
export function createReadTool(cwd, opts) { return { name: "read", cwd, ...opts }; }
export function createEditTool(cwd, opts) { return { name: "edit", cwd, ...opts }; }
export function createWriteTool(cwd, opts) { return { name: "write", cwd, ...opts }; }
"""


def _find_node() -> str:
    syke_node = Path.home() / ".syke" / "bin" / "node"
    if syke_node.is_file() and os.access(syke_node, os.X_OK):
        return str(syke_node)
    found = shutil.which("node")
    if found:
        return found
    pytest.skip("Node.js binary is unavailable")


def _stage_pi_tools(tmp_path: Path) -> Path:
    stage = tmp_path / "pi_stage"
    pkg_dir = stage / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "type": "module", "main": "index.js"}
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.js").write_text(_NODE_PI_STUB, encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    shutil.copy2(src, stage / "pi_tools.mjs")
    return stage


def _populate_claude_fixtures(home: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    """Create readable Claude evidence files and denied Claude credential files under *home*."""
    readable: dict[str, Path] = {
        "cc_project": home / ".claude" / "projects" / "test" / "s.jsonl",
        "cc_memory": home / ".claude" / "projects" / "test" / "memory" / "MEMORY.md",
        "cc_transcript": home / ".claude" / "transcripts" / "t.jsonl",
        "cc_history": home / ".claude" / "history.jsonl",
        "cc_claude_md": home / ".claude" / "CLAUDE.md",
        "cc_settings": home / ".claude" / "settings.json",
        "cc_settings_local": home / ".claude" / "settings.local.json",
        "cd_mac_agent": (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "local-agent-mode-sessions"
            / "org"
            / "session.jsonl"
        ),
        "cd_mac_code": (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude-code-sessions"
            / "org"
            / "meta.json"
        ),
        "cd_mac_idb_ldb": (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "IndexedDB"
            / "https_claude.ai_0.indexeddb.leveldb"
            / "000001.ldb"
        ),
        "cd_mac_idb_log": (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "IndexedDB"
            / "https_claude.ai_0.indexeddb.leveldb"
            / "000002.log"
        ),
        "cd_linux_agent": (
            home / ".config" / "Claude" / "local-agent-mode-sessions" / "a" / "s.json"
        ),
        "cd_win_idb": (
            home
            / "AppData"
            / "Roaming"
            / "Claude"
            / "IndexedDB"
            / "https_claude.ai_0.indexeddb.leveldb"
            / "000003.ldb"
        ),
    }
    for key, path in readable.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"readable:{key}\n", encoding="utf-8")

    mac_desktop = home / "Library" / "Application Support" / "Claude"
    linux_desktop = home / ".config" / "Claude"
    win_desktop = home / "AppData" / "Roaming" / "Claude"

    denied: dict[str, Path] = {
        "cc_dot_creds": home / ".claude" / ".credentials.json",
        "cc_dot_creds_sealed": home / ".claude" / ".credentials.json.sealed",
        "cc_creds": home / ".claude" / "credentials.json",
        "cc_auth": home / ".claude" / "auth.json",
        "cc_settings_custom": home / ".claude" / "settings-custom.json",
        "cc_root_json": home / ".claude.json",
        "cd_mac_cookies": mac_desktop / "Cookies",
        "cd_mac_cookies_journal": mac_desktop / "Cookies-journal",
        "cd_mac_config": mac_desktop / "config.json",
        "cd_mac_buddy": mac_desktop / "buddy-tokens.json",
        "cd_mac_cli_key": mac_desktop / "cli-session-handles.key",
        "cd_mac_local_storage": mac_desktop / "Local Storage" / "leveldb" / "000001.ldb",
        "cd_mac_session_storage": mac_desktop / "Session Storage" / "x",
        "cd_mac_net_state": mac_desktop / "Network Persistent State",
        "cd_mac_partitions": mac_desktop / "Partitions" / "p1" / "Cookies",
        "cd_linux_config": linux_desktop / "config.json",
        "cd_linux_cookies": linux_desktop / "Cookies",
        "cd_win_config": win_desktop / "config.json",
        "cd_win_local_storage": win_desktop / "Local Storage" / "leveldb" / "000001.ldb",
    }
    for key, path in denied.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"secret:{key}\n", encoding="utf-8")

    return readable, denied


def test_claude_desktop_catalog_discovery_and_seed_adapter(tmp_path: Path) -> None:
    spec = get_source("claude-desktop")
    assert spec is not None
    assert spec.format_cluster == "mixed"
    assert any(s.source == "claude-desktop" for s in active_sources())

    seed_path = get_seed_adapter_md_path("claude-desktop")
    assert seed_path is not None and seed_path.is_file()
    content = seed_path.read_text(encoding="utf-8")
    for required in (
        "# claude-desktop",
        "local-agent-mode-sessions",
        "claude-code-sessions",
        "IndexedDB/https_claude.ai_0.indexeddb.leveldb",
        "Snappy",
        'entrypoint: "claude-desktop"',
        "Cookies",
        "config.json",
        "Local Storage",
        "## Project instructions",
        "## Harness memory",
        "## Distribution",
    ):
        assert required in content

    assert (
        content.index("## Project instructions")
        < content.index("## Harness memory")
        < content.index("## Distribution")
    )

    # Seed adapter must stay portable (no hardcoded absolute user home paths).
    assert "/Users/" not in content
    assert "/home/" not in content
    assert "C:\\Users\\" not in content

    # Bootstrap installs adapters/claude-desktop.md cleanly.
    ws = tmp_path / "ws"
    results = ensure_adapters(ws, selected_sources=("claude-desktop",))
    assert [(r.source, r.status) for r in results] == [("claude-desktop", "installed")]
    assert (ws / "adapters" / "claude-desktop.md").read_text(encoding="utf-8") == content

    # Discovery includes non-secret local stores across macOS/Linux/Windows and skips credentials.
    fake_home = tmp_path / "home"
    readable, denied = _populate_claude_fixtures(fake_home)
    discovered = set(iter_discovered_files(spec, home=fake_home))

    expected_discovered = {
        readable["cd_mac_agent"].resolve(),
        readable["cd_mac_code"].resolve(),
        readable["cd_mac_idb_ldb"].resolve(),
        readable["cd_mac_idb_log"].resolve(),
        readable["cd_linux_agent"].resolve(),
        readable["cd_win_idb"].resolve(),
    }
    assert expected_discovered <= discovered
    for secret_path in denied.values():
        assert secret_path.resolve() not in discovered


def test_credential_deny_paths_are_surgical_for_claude_code_and_desktop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings-glm.json").write_text('{"env":{}}\n', encoding="utf-8")
    (home / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    appdata = tmp_path / "custom_appdata"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("APPDATA", str(appdata))

    denied = set(sandbox_mod._credential_deny_paths())
    assert str((home / ".claude").resolve()) not in denied
    assert str((home / ".claude" / "settings.json").resolve()) not in denied
    assert str((home / ".claude" / "projects").resolve()) not in denied

    for expected in (
        home / ".claude" / ".credentials.json",
        home / ".claude" / ".credentials.json.sealed",
        home / ".claude" / "credentials.json",
        home / ".claude" / "auth.json",
        home / ".claude" / "settings-glm.json",
        home / ".claude.json",
        home / "Library" / "Application Support" / "Claude" / "Cookies",
        home / "Library" / "Application Support" / "Claude" / "Cookies-journal",
        home / "Library" / "Application Support" / "Claude" / "config.json",
        home / "Library" / "Application Support" / "Claude" / "buddy-tokens.json",
        home / "Library" / "Application Support" / "Claude" / "cli-session-handles.key",
        home / "Library" / "Application Support" / "Claude" / "Local Storage",
        home / "Library" / "Application Support" / "Claude" / "Session Storage",
        home / "Library" / "Application Support" / "Claude" / "Network Persistent State",
        home / "Library" / "Application Support" / "Claude" / "Partitions",
        home / ".config" / "Claude" / "config.json",
        home / "AppData" / "Roaming" / "Claude" / "config.json",
        appdata / "Claude" / "config.json",
    ):
        assert str(expected.resolve()) in denied

    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)
    profile = sandbox_mod.generate_seatbelt_profile(ws, control_root=ctrl, runtime_root=rt)
    assert f'(deny file-read* (subpath "{(home / ".claude").resolve()}"))' not in profile
    assert r"/\.claude/settings-[^/]+\.json$" in profile


@pytest.mark.platform
def test_seatbelt_live_claude_code_and_desktop_allow_deny_split(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if sys.platform != "darwin" or not sandbox_mod.sandbox_available():
        pytest.skip("macOS sandbox-exec is unavailable")

    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)
    readable, denied = _populate_claude_fixtures(home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    profile_path = sandbox_mod.write_sandbox_profile(ws, control_root=ctrl, runtime_root=rt)
    assert profile_path is not None

    # Create an additional settings-*.json AFTER profile generation to prove dynamic regex deny!
    late_settings = home / ".claude" / "settings-created-later.json"
    late_settings.write_text("secret:late\n", encoding="utf-8")
    denied["cc_settings_late"] = late_settings

    try:
        for label, ok_path in readable.items():
            res = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(profile_path), "/bin/cat", str(ok_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, (
                f"Seatbelt unexpectedly blocked {label} ({ok_path}): {res.stderr}"
            )
            assert res.stdout == f"readable:{label}\n"

        for label, secret_path in denied.items():
            res = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(profile_path), "/bin/cat", str(secret_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode != 0, (
                f"Seatbelt unexpectedly allowed reading {label} ({secret_path})"
            )
            assert res.stdout == ""
    finally:
        profile_path.unlink(missing_ok=True)


def test_pi_tools_node_mirrors_claude_allow_deny_bwrap_and_hop_guard(tmp_path: Path) -> None:
    node = _find_node()
    stage = _stage_pi_tools(tmp_path)
    fake_home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    readable, denied = _populate_claude_fixtures(fake_home)

    # Also test a symlink inside workspace pointing to a dynamically-matched settings-*.json.
    late_settings = fake_home / ".claude" / "settings-dynamic-new.json"
    symlink_to_late = ws / "sneaky_settings.json"
    symlink_to_late.symlink_to(late_settings)

    harness = stage / "run_checks.mjs"
    harness.write_text(
        r"""
import { writeFileSync } from "node:fs";
import registerSykeTools, {
  assertPathAllowed,
  buildBwrapArgs,
  createSykeToolsExtension,
} from "./pi_tools.mjs";

const cfg = JSON.parse(process.env.TEST_CFG);
const tools = [];
registerSykeTools({ registerTool: (t) => tools.push(t) });
const readTool = tools.find((t) => t.name === "read");

// Create settings-dynamic-new.json AFTER module load to confirm dynamic matching.
writeFileSync(cfg.lateSettings, "secret:late\n", "utf8");

const readResults = {};
for (const [label, filePath] of Object.entries(cfg.readable)) {
  try {
    const buf = await readTool.operations.readFile(filePath);
    readResults[label] = { ok: true, text: buf.toString("utf8") };
  } catch (err) {
    readResults[label] = { ok: false, error: String(err.message || err) };
  }
}

const denyResults = {};
for (const [label, filePath] of Object.entries(cfg.denied)) {
  try {
    await readTool.operations.readFile(filePath);
    denyResults[label] = { ok: true };
  } catch (err) {
    denyResults[label] = { ok: false, error: String(err.message || err) };
  }
}

// Also verify cross-platform Windows path check for Claude Desktop + settings-*.json.
const winChecks = {};
const winEnv = {
  USERPROFILE: "C:\\Users\\demo",
  APPDATA: "C:\\Users\\demo\\AppData\\Roaming",
};
for (const [label, p] of [
  ["win_cc_project", "C:\\Users\\demo\\.claude\\projects\\demo\\s.jsonl"],
  ["win_cc_creds", "C:\\Users\\demo\\.claude\\.credentials.json"],
  ["win_cc_settings_custom", "C:\\Users\\demo\\.claude\\settings-custom.json"],
  ["win_cd_idb", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\IndexedDB\\https_claude.ai_0.indexeddb.leveldb\\000001.ldb"],
  ["win_cd_cookies", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\Cookies"],
  ["win_cd_config", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\config.json"],
  ["win_cd_local_storage", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\Local Storage\\leveldb\\000001.ldb"],
]) {
  try {
    assertPathAllowed(p, winEnv, { platform: "win32" });
    winChecks[label] = true;
  } catch {
    winChecks[label] = false;
  }
}

// Verify buildBwrapArgs masks credential files/dirs without masking ~/.claude itself.
const bwrapArgs = buildBwrapArgs({ readOnly: true, env: process.env });

// Verify spawn_worker belt-and-suspenders hop guard (>= 2 with on_peer returns calm error without IPC).
const hopTools = [];
const hopExt = createSykeToolsExtension({
  getTurnContext: () => ({ askHop: 2, threadId: "th_hop" }),
});
hopExt({ registerTool: (t) => hopTools.push(t) });
const spawnWorker = hopTools.find((t) => t.name === "spawn_worker");
const hopPeerResult = await spawnWorker.execute("tc_hop_peer", {
  task: "Ask another peer",
  on_peer: "peer-b",
});

// Local worker (no on_peer) at askHop=2 should NOT be stopped by the peer hop guard
// (it proceeds to IPC and fails because no daemon socket is configured).
let localAtHop2Err = null;
try {
  await spawnWorker.execute("tc_hop_local", { task: "Local investigation" });
} catch (err) {
  localAtHop2Err = String(err.message || err);
}

process.stdout.write(JSON.stringify({
  readResults,
  denyResults,
  winChecks,
  bwrapArgs,
  hopPeerResult,
  localAtHop2Err,
}));
""",
        encoding="utf-8",
    )

    cfg = {
        "readable": {k: str(v) for k, v in readable.items()},
        "denied": {
            **{k: str(v) for k, v in denied.items()},
            "cc_settings_late": str(late_settings),
            "cc_settings_symlink": str(symlink_to_late),
        },
        "lateSettings": str(late_settings),
    }
    proc = subprocess.run(
        [node, str(harness)],
        cwd=ws,
        env={
            "HOME": str(fake_home),
            "PATH": os.environ.get("PATH", ""),
            "SYKE_SANDBOX_BACKEND": "restricted_js",
            "TEST_CFG": json.dumps(cfg),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    for label in readable:
        assert data["readResults"][label] == {"ok": True, "text": f"readable:{label}\n"}, (
            f"pi_tools unexpectedly blocked readable path {label}: {data['readResults'][label]}"
        )
    for label in cfg["denied"]:
        assert data["denyResults"][label]["ok"] is False, (
            f"pi_tools unexpectedly allowed credential path {label}"
        )

    assert data["winChecks"]["win_cc_project"] is True
    assert data["winChecks"]["win_cd_idb"] is True
    for win_blocked in (
        "win_cc_creds",
        "win_cc_settings_custom",
        "win_cd_cookies",
        "win_cd_config",
        "win_cd_local_storage",
    ):
        assert data["winChecks"][win_blocked] is False

    # Check bwrap masking pairs.
    bwrap_args = data["bwrapArgs"]
    claude_dir_resolved = str((fake_home / ".claude").resolve())
    assert not any(
        bwrap_args[i] == "--tmpfs" and bwrap_args[i + 1] == claude_dir_resolved
        for i in range(len(bwrap_args) - 1)
    )
    assert str((fake_home / ".claude" / ".credentials.json").resolve()) in bwrap_args
    assert str((fake_home / ".claude" / "settings-custom.json").resolve()) in bwrap_args
    assert str((fake_home / ".claude.json").resolve()) in bwrap_args
    assert (
        str((fake_home / "Library" / "Application Support" / "Claude" / "Cookies").resolve())
        in bwrap_args
    )
    assert (
        str((fake_home / "Library" / "Application Support" / "Claude" / "Local Storage").resolve())
        in bwrap_args
    )

    # Check hop guard.
    hop_res = data["hopPeerResult"]
    hop_text = hop_res["content"][0]["text"]
    assert hop_res.get("isError") is True
    assert "hop limit" in hop_text.lower()
    assert "~/.syke/mesh/peers/" in hop_text
    assert data["localAtHop2Err"] is not None
    assert "socket is unavailable" in data["localAtHop2Err"].lower()
