"""Tests for Runtime Control proposals store, IPC gating, pi_tools.mjs native tool,
prompt context capability line, daemon approval lifecycle, and E2EE mesh protocol.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from nostr_sdk import Event

from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    AMBIENT_SANDBOX_SCOPES,
    REMOTE_READONLY_SCOPES,
    DaemonIpcRemoteError,
    DaemonIpcServer,
    ScopedIpcRegistry,
    _send_scoped_ipc_request,
)
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.outbox import NetOutboxDB
from syke.net.protocol import (
    VALID_V2_TYPES,
    EnvelopeValidationError,
    build_envelope,
    unwrap_gift_wrap,
    validate_envelope_on_dequeue,
    wrap_envelope,
)
from syke.net.sync import (
    build_thread_sync_res_payload,
    get_runtime_control_handlers,
    process_gift_wrap_batch,
    send_remote_control_action,
    set_remote_proposals_handler,
    set_runtime_control_handlers,
    set_thread_manager,
)
from syke.runtime.prompt_context import build_foreground_turn_bundle
from syke.runtime.threads import ThreadManager, WebEventBus
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_sync_globals():
    set_thread_manager(None)
    set_runtime_control_handlers(approve=None, reject=None, oauth_input=None)
    set_remote_proposals_handler(None)
    try:
        yield
    finally:
        set_thread_manager(None)
        set_runtime_control_handlers(approve=None, reject=None, oauth_input=None)
        set_remote_proposals_handler(None)


def _setup_paired_host_and_phone(tmp_path: Path):
    home_host = tmp_path / "host"
    home_phone = tmp_path / "phone"

    ensure_owner_host_initialized(home=home_host)
    owner = load_or_create_owner_identity(home=home_host)
    dev_host = load_or_create_device_identity(home=home_host, device_name="workstation")
    dev_phone = load_or_create_device_identity(home=home_phone, device_name="phone")

    host_state = load_devices_state(home=home_host)
    host_state["this_device"]["name"] = "workstation"
    save_devices_state(host_state, home=home_host)
    cert_host = str(host_state["this_device"]["cert_json"])

    cert_phone = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone.pubkey_hex,
        device_name="phone",
        device_os="Mobile",
    )
    register_paired_peer(
        peer_pubkey=dev_phone.pubkey_hex,
        peer_name="phone",
        peer_os="Mobile",
        cert_json=cert_phone,
        home=home_host,
    )
    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_phone.pubkey_hex,
                "name": "phone",
                "os": "Mobile",
                "cert_json": cert_phone,
            },
            "peers": {
                dev_host.pubkey_hex: {
                    "pubkey": dev_host.pubkey_hex,
                    "name": "workstation",
                    "os": "Linux",
                    "cert_json": cert_host,
                }
            },
            "revoked": {},
        },
        home=home_phone,
    )
    return home_host, home_phone, owner, dev_host, dev_phone, cert_host, cert_phone


def _short_sock_dir() -> tuple[Path, Path]:
    sock_dir = Path("/tmp") / f"syke-rc-{os.getpid()}-{os.urandom(3).hex()}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    return sock_dir, sock_dir / "r-rc.sock"


def _find_node_and_stub_modules(tmp_path: Path) -> tuple[Path, Path]:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime not found")
    stub_bundle = (
        tmp_path
        / "stub_node_modules"
        / "@earendil-works"
        / "pi-coding-agent"
        / "dist"
        / "bundle"
        / "index.js"
    )
    stub_bundle.parent.mkdir(parents=True, exist_ok=True)
    stub_bundle.write_text(
        "const mk = (name) => () => ({ name, execute: async () => ({}) });\n"
        "export const createBashTool = mk('bash');\n"
        "export const createEditTool = mk('edit');\n"
        "export const createReadTool = mk('read');\n"
        "export const createWriteTool = mk('write');\n",
        encoding="utf-8",
    )
    return Path(node_bin), tmp_path / "stub_node_modules"


# ── 1. ThreadManager Proposal CRUD, Secret Stripping & Auto-Expiry ──────────


def test_thread_manager_proposal_crud_secret_stripping_and_expiry(tmp_path: Path) -> None:
    db_path = tmp_path / "threads.sqlite"

    # Simulate legacy threads.sqlite without runtime_proposals table to verify safe migration.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            space_id TEXT NOT NULL DEFAULT '',
            session_file TEXT NOT NULL DEFAULT '',
            target_kind TEXT NOT NULL DEFAULT 'local',
            target_peer TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'idle',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_preview TEXT NOT NULL DEFAULT '',
            archived INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    conn.close()

    tm = ThreadManager(db_path)
    tm.create_thread(thread_id="thr_1", title="Runtime Test")

    # Secret keys MUST be stripped defensively while needs_api_key and safe params remain.
    p1 = tm.create_proposal(
        "thr_1",
        "configure_provider",
        "Add cluster provider",
        {
            "provider": "cluster",
            "model": "llama-3",
            "base_url": "https://cluster.example.com/v1",
            "api": "openai-completions",
            "needs_api_key": True,
            "api_key": "sk-never-store",
            "token": "tok-never-store",
            "secret": "sec-never-store",
            "password": "pw-never-store",
            "nested": {"authorization": "Bearer bad", "keep": "ok"},
        },
        needs_api_key=True,
        origin_machine="workstation",
        ttl_s=600.0,
    )
    assert p1["id"].startswith("prop_")
    assert p1["status"] == "pending"
    assert p1["needs_api_key"] is True
    assert p1["oauth_needs_input"] is False
    assert p1["params"]["provider"] == "cluster"
    assert p1["params"]["needs_api_key"] is True
    assert p1["params"]["nested"] == {"keep": "ok"}
    for forbidden in ("api_key", "token", "secret", "password"):
        assert forbidden not in p1["params"]

    # Inspect raw SQLite column directly to prove secrets never touched disk.
    raw_conn = sqlite3.connect(str(db_path))
    raw_params_json = raw_conn.execute(
        "SELECT params_json FROM runtime_proposals WHERE id = ?",
        (p1["id"],),
    ).fetchone()[0]
    raw_conn.close()
    assert "sk-never-store" not in raw_params_json
    assert "tok-never-store" not in raw_params_json
    assert "sec-never-store" not in raw_params_json
    assert "pw-never-store" not in raw_params_json
    assert "Bearer bad" not in raw_params_json

    # Create an already-expired proposal and verify automatic expiration on get & list.
    p2 = tm.create_proposal(
        "thr_1",
        "switch_model",
        "Expired switch",
        {"provider": "anthropic", "model": "claude-sonnet-4-5"},
        origin_machine="workstation",
        ttl_s=-5.0,
    )
    fetched_p2 = tm.get_proposal(p2["id"])
    assert fetched_p2 is not None
    assert fetched_p2["status"] == "expired"

    # Claim on expired proposal fails with conflict; claim on pending succeeds once only.
    st_exp, _ = tm.claim_proposal_for_apply(p2["id"])
    assert st_exp == "conflict"
    st_claim, claimed = tm.claim_proposal_for_apply(p1["id"])
    assert st_claim == "claimed"
    assert claimed is not None and claimed["status"] == "applying"
    st_again, _ = tm.claim_proposal_for_apply(p1["id"])
    assert st_again == "conflict"

    # Update OAuth metadata & status cleanly.
    updated = tm.update_proposal(
        p1["id"],
        status="awaiting_oauth",
        result_message="Open browser to complete login",
        oauth_url="https://auth.example.com/device",
        oauth_code="ABCD-1234",
        oauth_instructions="Enter the code shown",
        oauth_needs_input=True,
        oauth_input_prompt="Paste callback URL",
    )
    assert updated is not None
    assert updated["status"] == "awaiting_oauth"
    assert updated["oauth_url"] == "https://auth.example.com/device"
    assert updated["oauth_code"] == "ABCD-1234"
    assert updated["oauth_needs_input"] is True
    assert updated["oauth_input_prompt"] == "Paste callback URL"

    # Ordering: oldest-to-newest for a specific thread, newest-first globally.
    p3 = tm.create_proposal(
        "thr_1",
        "upgrade_pi",
        "Upgrade Pi",
        {"target_version": "latest"},
        origin_machine="workstation",
    )
    per_thread = tm.list_proposals(thread_id="thr_1", limit=10)
    assert [p["id"] for p in per_thread] == [p1["id"], p2["id"], p3["id"]]
    global_list = tm.list_proposals(thread_id=None, limit=10)
    assert [p["id"] for p in global_list] == [p3["id"], p2["id"], p1["id"]]

    # Thread deletion cleans up proposals.
    assert tm.delete_thread("thr_1") is True
    assert tm.get_proposal(p1["id"]) is None


# ── 2. DaemonIpcServer Scoping, Worker Depth Block & Secret Stripping ────────


def test_ipc_runtime_inspect_and_propose_gating_and_secret_stripping() -> None:
    inspect_seen: list[dict[str, Any]] = []
    propose_seen: list[dict[str, Any]] = []

    def _inspect_handler(req: dict[str, Any]) -> dict[str, Any]:
        inspect_seen.append(req)
        return {"active": {"provider": "anthropic", "model": "claude-sonnet-4-5"}}

    def _propose_handler(req: dict[str, Any]) -> dict[str, Any]:
        propose_seen.append(req)
        return {
            "id": "prop_ipc_001",
            "action": req.get("action"),
            "title": "Switch model",
            "status": "pending",
            "params": req.get("params") or {},
        }

    registry = ScopedIpcRegistry()
    local_token = registry.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        worker_depth=0,
        remote_readonly=False,
        allow_runtime_propose=True,
        thread_id="thr_local",
        hop_count=0,
    )
    remote_token = registry.register(
        scopes=REMOTE_READONLY_SCOPES,
        worker_depth=0,
        remote_readonly=True,
        allow_runtime_propose=True,
        thread_id="thr_remote",
        hop_count=1,
    )
    worker_token = registry.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        worker_depth=1,
        remote_readonly=False,
    )
    cli_noninteractive_token = registry.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        worker_depth=0,
        remote_readonly=False,
    )
    hop2_token = registry.register(
        scopes=REMOTE_READONLY_SCOPES,
        worker_depth=0,
        remote_readonly=True,
        allow_runtime_propose=True,
        thread_id="thr_hop2",
        hop_count=2,
    )
    no_thread_token = registry.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        worker_depth=0,
        remote_readonly=False,
        allow_runtime_propose=True,
        thread_id=None,
    )

    sock_dir, sock_path = _short_sock_dir()
    server = DaemonIpcServer(
        "user1",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        runtime_inspect_handler=_inspect_handler,
        runtime_propose_handler=_propose_handler,
    )
    assert server.start() is True
    try:
        # 1. Both local & remote_readonly interactive tokens at worker_depth=0 can inspect and propose.
        insp = _send_scoped_ipc_request(
            "user1",
            {"type": "runtime_inspect", "provider": "anthropic", "_remote_readonly": False},
            expected_type="runtime_inspect",
            timeout=5.0,
            socket_path=sock_path,
            ipc_token=remote_token,
        )
        assert insp["data"]["active"]["provider"] == "anthropic"
        assert inspect_seen[-1]["_remote_readonly"] is True

        prop_res = _send_scoped_ipc_request(
            "user1",
            {
                "type": "runtime_propose",
                "action": "configure_provider",
                "thread_id": "thr_spoofed_by_caller",  # MUST be ignored; token thread_id wins!
                "_remote_readonly": False,  # Spoof attempt; token state must win!
                "_token_worker_depth": 0,
                "_token_hop_count": 0,
                "api_key": "sk-top-level-secret",
                "params": {
                    "provider": "cluster",
                    "model": "qwen-72b",
                    "needs_api_key": True,
                    "api_key": "sk-nested-secret",
                    "token": "tok-secret",
                    "secret": "sec-secret",
                    "password": "pw-secret",
                },
            },
            expected_type="runtime_propose",
            timeout=5.0,
            socket_path=sock_path,
            ipc_token=remote_token,
        )
        assert prop_res["data"]["id"] == "prop_ipc_001"
        last_req = propose_seen[-1]
        assert last_req["thread_id"] == "thr_remote"
        assert last_req["_remote_readonly"] is True
        assert last_req["_token_worker_depth"] == 0
        assert last_req["_token_hop_count"] == 1
        assert "ipc_token" not in last_req
        assert "api_key" not in last_req
        assert last_req["params"]["provider"] == "cluster"
        assert last_req["params"]["needs_api_key"] is True
        for forbidden in ("api_key", "token", "secret", "password"):
            assert forbidden not in last_req["params"]

        # Local depth-0 interactive token also succeeds with server-bound thread_id.
        _send_scoped_ipc_request(
            "user1",
            {
                "type": "runtime_propose",
                "action": "switch_model",
                "thread_id": "thr_other_spoof",
                "params": {"provider": "openai", "model": "gpt-5"},
            },
            expected_type="runtime_propose",
            timeout=5.0,
            socket_path=sock_path,
            ipc_token=local_token,
        )
        assert propose_seen[-1]["_remote_readonly"] is False
        assert propose_seen[-1]["thread_id"] == "thr_local"
        assert propose_seen[-1]["_token_hop_count"] == 0

        # 2. Sub-worker (worker_depth=1) is BLOCKED from runtime_propose!
        with pytest.raises(DaemonIpcRemoteError, match="Background workers are forbidden"):
            _send_scoped_ipc_request(
                "user1",
                {
                    "type": "runtime_propose",
                    "action": "switch_model",
                    "thread_id": "thr_worker",
                    "params": {"provider": "openai", "model": "gpt-5"},
                },
                expected_type="runtime_propose",
                timeout=5.0,
                socket_path=sock_path,
                ipc_token=worker_token,
            )

        # 3. Non-interactive token (default allow_runtime_propose=False) is BLOCKED!
        with pytest.raises(DaemonIpcRemoteError, match="interactive chat threads"):
            _send_scoped_ipc_request(
                "user1",
                {
                    "type": "runtime_propose",
                    "action": "switch_model",
                    "thread_id": "thr_cli",
                    "params": {"provider": "openai", "model": "gpt-5"},
                },
                expected_type="runtime_propose",
                timeout=5.0,
                socket_path=sock_path,
                ipc_token=cli_noninteractive_token,
            )

        # 4. Hop-2 token is BLOCKED from runtime_propose!
        with pytest.raises(DaemonIpcRemoteError, match="1 hop"):
            _send_scoped_ipc_request(
                "user1",
                {
                    "type": "runtime_propose",
                    "action": "switch_model",
                    "thread_id": "thr_hop2",
                    "params": {"provider": "openai", "model": "gpt-5"},
                },
                expected_type="runtime_propose",
                timeout=5.0,
                socket_path=sock_path,
                ipc_token=hop2_token,
            )

        # 5. Token without server-bound thread_id is BLOCKED!
        with pytest.raises(DaemonIpcRemoteError, match="interactive chat threads"):
            _send_scoped_ipc_request(
                "user1",
                {
                    "type": "runtime_propose",
                    "action": "switch_model",
                    "thread_id": "thr_injected",
                    "params": {"provider": "openai", "model": "gpt-5"},
                },
                expected_type="runtime_propose",
                timeout=5.0,
                socket_path=sock_path,
                ipc_token=no_thread_token,
            )

        # Sub-worker and CLI tokens can still call read-only runtime_inspect (zero secrets).
        insp_w = _send_scoped_ipc_request(
            "user1",
            {"type": "runtime_inspect"},
            expected_type="runtime_inspect",
            timeout=5.0,
            socket_path=sock_path,
            ipc_token=worker_token,
        )
        assert insp_w["data"]["active"]["provider"] == "anthropic"
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


# ── 3. Real Node pi_tools.mjs `syke_runtime` Registration & Round-Trip ──────


def test_pi_tools_syke_runtime_registration_and_ipc_roundtrip(tmp_path: Path) -> None:
    node_bin, node_modules = _find_node_and_stub_modules(tmp_path)

    inspect_calls: list[dict[str, Any]] = []
    propose_calls: list[dict[str, Any]] = []

    def _inspect_handler(req: dict[str, Any]) -> dict[str, Any]:
        inspect_calls.append(req)
        return {
            "active": {"provider": "openai", "model": "gpt-5", "thinking_level": "medium"},
            "pi_version": "1.9.0",
        }

    def _propose_handler(req: dict[str, Any]) -> dict[str, Any]:
        propose_calls.append(req)
        return {
            "id": "prop_node_001",
            "thread_id": req.get("thread_id", ""),
            "action": req.get("action"),
            "title": "Switch model to anthropic/claude-sonnet-4-5",
            "params": req.get("params") or {},
            "needs_api_key": bool((req.get("params") or {}).get("needs_api_key")),
            "status": "pending",
        }

    registry = ScopedIpcRegistry()
    remote_tok = registry.register(
        scopes=REMOTE_READONLY_SCOPES,
        worker_depth=0,
        hop_count=1,
        allow_runtime_propose=True,
        thread_id="thr_phone_1",
    )
    sock_dir, sock_path = _short_sock_dir()
    server = DaemonIpcServer(
        "user1",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        runtime_inspect_handler=_inspect_handler,
        runtime_propose_handler=_propose_handler,
    )
    assert server.start() is True

    ext_root = tmp_path / "ext"
    ext_root.mkdir()
    (ext_root / "node_modules").symlink_to(node_modules, target_is_directory=True)
    shutil.copy2(REPO_ROOT / "syke" / "runtime" / "pi_tools.mjs", ext_root / "pi_tools.mjs")
    harness = ext_root / "test-runtime-tool.mjs"
    harness.write_text(
        r"""
import { createSykeToolsExtension } from "./pi_tools.mjs";

function collectTools(envOverrides, ctxOverrides = {}) {
  const prev = {};
  for (const [k, v] of Object.entries(envOverrides)) {
    prev[k] = process.env[k];
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  const tools = [];
  const ext = createSykeToolsExtension({
    getTurnContext: () => ({
      ipcToken: process.env.TEST_TOKEN,
      threadId: "thr_phone_1",
      mode: "remote_interactive",
      askHop: 1,
      userId: "user1",
      ...ctxOverrides,
    }),
  });
  ext({ registerTool: (t) => tools.push(t) });
  for (const [k, v] of Object.entries(prev)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  return tools;
}

const localTools = collectTools({
  SYKE_TOOL_READONLY: "1",
  SYKE_SANDBOX_DENY_NET: "0",
  SYKE_SANDBOX_NO_IPC: "0",
  SYKE_WORKER_DEPTH: "0",
});
const remoteTools = collectTools({
  SYKE_TOOL_READONLY: "1",
  SYKE_SANDBOX_DENY_NET: "1",
  SYKE_SANDBOX_NO_IPC: "0",
  SYKE_WORKER_DEPTH: "0",
});
const untrustedTools = collectTools({
  SYKE_TOOL_READONLY: "1",
  SYKE_SANDBOX_DENY_NET: "1",
  SYKE_SANDBOX_NO_IPC: "1",
  SYKE_WORKER_DEPTH: "0",
});
const workerTools = collectTools({
  SYKE_TOOL_READONLY: "1",
  SYKE_SANDBOX_DENY_NET: "0",
  SYKE_SANDBOX_NO_IPC: "0",
  SYKE_WORKER_DEPTH: "1",
});

const rtTool = remoteTools.find((t) => t.name === "syke_runtime");
if (!rtTool) throw new Error("syke_runtime missing in remote readonly chat");

const inspectRes = await rtTool.execute("c1", {
  action: "inspect",
  provider: "openai",
  check_pi_updates: true,
});
const proposeRes = await rtTool.execute("c2", {
  action: "propose_switch_model",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
  thinking_level: "high",
  needs_api_key: true,
});

// Verify client-side P0-1 guards block non-interactive mode, missing threadId, and hop >= 2!
const badModeTool = collectTools(
  { SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_DENY_NET: "0", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" },
  { mode: "synthesis" },
).find((t) => t.name === "syke_runtime");
const badModeRes = await badModeTool.execute("c3", {
  action: "propose_switch_model",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
});

const badHopTool = collectTools(
  { SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_DENY_NET: "1", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" },
  { mode: "remote_interactive", askHop: 2 },
).find((t) => t.name === "syke_runtime");
const badHopRes = await badHopTool.execute("c4", {
  action: "propose_switch_model",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
});

const noThreadTool = collectTools(
  { SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_DENY_NET: "0", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" },
  { mode: "foreground", threadId: "" },
).find((t) => t.name === "syke_runtime");
const noThreadRes = await noThreadTool.execute("c5", {
  action: "propose_switch_model",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
});

process.stdout.write(JSON.stringify({
  localNames: localTools.map((t) => t.name),
  remoteNames: remoteTools.map((t) => t.name),
  untrustedNames: untrustedTools.map((t) => t.name),
  workerNames: workerTools.map((t) => t.name),
  inspectText: inspectRes.content?.[0]?.text || "",
  proposeText: proposeRes.content?.[0]?.text || "",
  proposeDetails: proposeRes.details,
  badModeIsError: Boolean(badModeRes.isError),
  badHopIsError: Boolean(badHopRes.isError),
  noThreadIsError: Boolean(noThreadRes.isError),
}));
""",
        encoding="utf-8",
    )

    try:
        res = subprocess.run(
            [str(node_bin), str(harness)],
            cwd=tmp_path,
            env={
                **os.environ,
                "SYKE_USER": "user1",
                "SYKE_DAEMON_RO_SOCKET": str(sock_path),
                "TEST_TOKEN": remote_tok,
                "SYKE_SANDBOX_BACKEND": "restricted_js",
            },
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)

    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert "syke_runtime" in out["localNames"]
    assert "syke_runtime" in out["remoteNames"]
    assert "syke_runtime" not in out["untrustedNames"]
    assert "syke_runtime" not in out["workerNames"]
    assert "gpt-5" in out["inspectText"]
    assert "prop_node_001" in out["proposeText"]
    assert "Approve" in out["proposeText"]
    assert out["proposeDetails"]["id"] == "prop_node_001"
    assert out["badModeIsError"] is True
    assert out["badHopIsError"] is True
    assert out["noThreadIsError"] is True

    assert len(inspect_calls) == 1
    assert inspect_calls[0]["provider"] == "openai"
    assert inspect_calls[0]["check_pi_updates"] is True
    assert len(propose_calls) == 1
    assert propose_calls[0]["action"] == "switch_model"
    assert propose_calls[0]["thread_id"] == "thr_phone_1"
    assert propose_calls[0]["params"]["provider"] == "anthropic"
    assert propose_calls[0]["params"]["model"] == "claude-sonnet-4-5"
    assert propose_calls[0]["params"]["needs_api_key"] is True


# ── 4. SykeDaemon Proposal Lifecycle (Approve / Reject / OAuth Input / SSE) ──


def test_daemon_proposal_approve_reject_and_oauth_lifecycle(tmp_path: Path) -> None:
    bus = WebEventBus()
    q, _ = bus.subscribe() or (None, [])
    assert q is not None
    tm = ThreadManager(tmp_path / "threads.sqlite", event_bus=bus)
    tm.create_thread(thread_id="thr_demo", title="Demo")

    daemon = SykeDaemon("user1")
    daemon._thread_manager = tm

    # Fake executor to exercise async on_update, oauth input, cancel, and secret scrubbing.
    done_ev = threading.Event()
    oauth_inputs: list[tuple[str, str]] = []
    canceled_ids: list[str] = []

    class _FakeExecutor:
        def execute_proposal(self, proposal, *, api_key=None, on_update=None):
            if proposal["action"] == "start_oauth":
                if on_update:
                    on_update(
                        {
                            "status": "awaiting_oauth",
                            "oauth_url": "https://auth.example.com/login",
                            "oauth_code": "WXYZ-9999",
                            "oauth_needs_input": True,
                            "oauth_input_prompt": "Paste redirect URL",
                        }
                    )
                done_ev.wait(timeout=3.0)
                return {"status": "applied", "result_message": "OAuth login complete"}
            if proposal["action"] == "configure_provider":
                raise RuntimeError(f"upstream rejected {api_key}")
            return {"status": "applied", "result_message": "Switched cleanly"}

        def submit_oauth_input(self, proposal_id: str, value: str) -> bool:
            oauth_inputs.append((proposal_id, value))
            done_ev.set()
            return True

        def cancel_oauth(self, proposal_id: str) -> bool:
            canceled_ids.append(proposal_id)
            done_ev.set()
            return True

    daemon._runtime_executor = _FakeExecutor()

    # 1. Switch model proposal: approve -> 202 -> async applied + callback notified.
    p_switch = tm.create_proposal(
        "thr_demo",
        "switch_model",
        "Switch to gpt-5",
        {"provider": "openai", "model": "gpt-5"},
        origin_machine="workstation",
    )
    cb_statuses: list[str] = []
    applied_ev = threading.Event()

    def _on_cb(prop: dict[str, Any]) -> None:
        cb_statuses.append(str(prop["status"]))
        if prop["status"] == "applied":
            applied_ev.set()

    code, body = daemon.approve_runtime_proposal(p_switch["id"], on_result_cb=_on_cb)
    assert code == 202
    assert body["ok"] is True
    assert applied_ev.wait(timeout=3.0)
    assert "applying" in cb_statuses
    assert "applied" in cb_statuses

    # Double-approve rejected with 409.
    code_dup, _ = daemon.approve_runtime_proposal(p_switch["id"])
    assert code_dup == 409

    # 2. Failed proposal with secret in exception message scrubs api_key cleanly.
    p_fail = tm.create_proposal(
        "thr_demo",
        "configure_provider",
        "Configure custom endpoint",
        {"provider": "custom", "model": "m1", "base_url": "https://api.example.com/v1"},
        needs_api_key=True,
    )
    fail_ev = threading.Event()
    code_f, _ = daemon.approve_runtime_proposal(
        p_fail["id"],
        api_key="sk-secret-value-999",
        on_result_cb=lambda p: fail_ev.set() if p["status"] == "failed" else None,
    )
    assert code_f == 202
    assert fail_ev.wait(timeout=3.0)
    failed_row = tm.get_proposal(p_fail["id"])
    assert failed_row is not None
    assert failed_row["status"] == "failed"
    assert "sk-secret-value-999" not in failed_row["result_message"]
    assert "[REDACTED]" in failed_row["result_message"]

    # 3. OAuth proposal: awaiting_oauth -> submit_runtime_oauth_input -> applied.
    p_oauth = tm.create_proposal(
        "thr_demo",
        "start_oauth",
        "Sign in with OAuth",
        {"provider": "openai-codex", "method": "auto"},
    )
    awaiting_ev = threading.Event()
    oauth_done_ev = threading.Event()
    oauth_cb_statuses: list[str] = []

    def _oauth_cb(prop: dict[str, Any]) -> None:
        oauth_cb_statuses.append(str(prop["status"]))
        if prop["status"] == "awaiting_oauth":
            awaiting_ev.set()
        elif prop["status"] == "applied":
            oauth_done_ev.set()

    code_o, _ = daemon.approve_runtime_proposal(p_oauth["id"], on_result_cb=_oauth_cb)
    assert code_o == 202
    assert awaiting_ev.wait(timeout=3.0)

    sub_code, sub_body = daemon.submit_runtime_oauth_input(
        p_oauth["id"], "http://localhost:1455/callback?code=abc"
    )
    assert sub_code == 200
    assert sub_body["ok"] is True
    assert sub_body["proposal"]["status"] == "applying"
    assert sub_body["proposal"]["oauth_needs_input"] is False
    assert sub_body["proposal"]["result_message"] == "Completing sign-in & verifying…"
    assert oauth_inputs == [(p_oauth["id"], "http://localhost:1455/callback?code=abc")]
    assert oauth_done_ev.wait(timeout=3.0)
    assert oauth_cb_statuses.count("applying") >= 2

    # 4. Reject pending proposal -> 200 rejected.
    p_rej = tm.create_proposal("thr_demo", "upgrade_pi", "Upgrade Pi", {"target_version": "latest"})
    rej_code, rej_body = daemon.reject_runtime_proposal(p_rej["id"])
    assert rej_code == 200
    assert rej_body["proposal"]["status"] == "rejected"
    assert rej_body["proposal"]["result_message"] == "Canceled by user"

    # Verify SSE bus received proposal_update events.
    events: list[dict[str, Any]] = []
    while not q.empty():
        ev = q.get_nowait()
        if ev is not None:
            events.append(ev)
    assert any(ev["type"] == "proposal_update" for ev in events)
    bus.unsubscribe(q)


# ── 5. Protocol & E2EE Sync: control/action, hop guard, local_only & pong ───


def test_protocol_and_sync_control_action_hop_guard_and_capabilities(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert "control/action" in VALID_V2_TYPES
    assert "control/result" in VALID_V2_TYPES

    home_host, home_phone, owner, dev_host, dev_phone, _cert_host, cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )

    # 1. Protocol validation: hop_count=1 accepted; hop_count=0, hop_count=2, foreign visited rejected.
    valid_env = build_envelope(
        msg_type="control/action",
        payload={"proposal_id": "prop_1", "decision": "approve"},
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
    )
    validated = validate_envelope_on_dequeue(
        sender_pubkey_hex=dev_phone.pubkey_hex,
        raw_envelope=valid_env,
        expected_owner_hex=owner.pubkey_hex,
        revoked_pubkeys=set(),
        seen_ids=set(),
    )
    assert validated.msg_type == "control/action"
    assert validated.hop_count == 1

    # hop_count=0 rejected by protocol gate.
    zero_hop_env = {**valid_env, "id": "env-hop-0", "hop_count": 0}
    with pytest.raises(EnvelopeValidationError, match="hop_count"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_phone.pubkey_hex,
            raw_envelope=zero_hop_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )

    # Multi-hop (hop_count=2) rejected!
    multi_hop_env = build_envelope(
        msg_type="control/action",
        payload={"proposal_id": "prop_1", "decision": "approve"},
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=2,
    )
    with pytest.raises(EnvelopeValidationError, match="multi-hop control/action"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_phone.pubkey_hex,
            raw_envelope=multi_hop_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )

    # Foreign visited_pubkeys rejected!
    forwarded_env = build_envelope(
        msg_type="control/action",
        payload={"proposal_id": "prop_1", "decision": "approve"},
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
        visited_pubkeys=["f" * 64],
    )
    with pytest.raises(EnvelopeValidationError, match="forwarded control/action"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_phone.pubkey_hex,
            raw_envelope=forwarded_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )

    # Revoked sender rejected!
    with pytest.raises(EnvelopeValidationError, match="revoked"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_phone.pubkey_hex,
            raw_envelope=valid_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys={dev_phone.pubkey_hex},
            seen_ids=set(),
        )

    # control/result validates cleanly.
    res_env = build_envelope(
        msg_type="control/result",
        payload={"proposal_id": "prop_1", "thread_id": "thr_1", "proposal": {"id": "prop_1"}},
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
    )
    val_res = validate_envelope_on_dequeue(
        sender_pubkey_hex=dev_phone.pubkey_hex,
        raw_envelope=res_env,
        expected_owner_hex=owner.pubkey_hex,
        revoked_pubkeys=set(),
        seen_ids=set(),
    )
    assert val_res.msg_type == "control/result"

    # 2. peer/pong advertises capabilities.runtime_control == True.
    ping_env = build_envelope(
        msg_type="peer/ping",
        payload={"ping_id": "ping-rc-1"},
        device_cert=cert_phone,
        ttl_s=120,
        hop_count=1,
    )
    gw_ping = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, ping_env)
    rep_ping = process_gift_wrap_batch([gw_ping], home=home_host)
    assert rep_ping.pings_answered == 1

    host_outbox = NetOutboxDB(home=home_host)
    pong_rows = host_outbox.pending_outbox()
    assert len(pong_rows) == 1
    _spk, pong_env = unwrap_gift_wrap(dev_phone.keys, Event.from_json(pong_rows[0]["event_json"]))
    assert pong_env["type"] == "peer/pong"
    assert pong_env["payload"]["capabilities"]["runtime_control"] is True
    host_outbox.mark_sent(pong_rows[0]["id"])

    # 3. thread/sync_res includes proposals on normal threads and EXCLUDES local_only threads!
    local_root = home_host / "private_vault"
    local_root.mkdir(parents=True, exist_ok=True)
    add_space(
        space_id="vault",
        name="Private Vault",
        roots=[local_root],
        local_only=True,
        home=home_host,
    )
    tm = ThreadManager(home_host / ".syke" / "control" / "threads.sqlite")
    set_thread_manager(tm)
    tm.create_thread(thread_id="thr_shared", title="Shared Chat")
    tm.create_thread(thread_id="thr_vault", title="Private Chat", space_id="vault")

    p_shared = tm.create_proposal(
        "thr_shared",
        "switch_model",
        "Switch model to openai/gpt-5",
        {"provider": "openai", "model": "gpt-5"},
        origin_machine="workstation",
    )
    p_vault = tm.create_proposal(
        "thr_vault",
        "switch_model",
        "Secret vault switch",
        {"provider": "openai", "model": "gpt-5"},
        origin_machine="workstation",
    )

    sync_all = build_thread_sync_res_payload(
        thread_manager=tm,
        machine_name="workstation",
        thread_id="thr_shared",
        include_threads_list=True,
        home=home_host,
    )
    assert sync_all["ok"] is True
    assert [t["id"] for t in sync_all["threads"]] == ["thr_shared"]
    assert [p["id"] for p in sync_all["threads"][0]["proposals"]] == [p_shared["id"]]
    assert [p["id"] for p in sync_all["proposals"]] == [p_shared["id"]]

    sync_vault = build_thread_sync_res_payload(
        thread_manager=tm,
        machine_name="workstation",
        thread_id="thr_vault",
        include_threads_list=True,
        home=home_host,
    )
    assert sync_vault["ok"] is False
    assert sync_vault["proposals"] == []
    assert all(t["id"] != "thr_vault" for t in sync_vault["threads"])

    # 4. E2EE control/action on local_only thread MUST be blocked (handler never invoked!).
    approve_calls: list[dict[str, Any]] = []
    reject_calls: list[str] = []
    oauth_calls: list[tuple[str, str]] = []

    def _approve(pid: str, *, api_key=None, oauth_code=None, on_result_cb=None):
        approve_calls.append({"proposal_id": pid, "api_key": api_key, "oauth_code": oauth_code})
        updated = tm.update_proposal(pid, status="applying")
        if on_result_cb and updated:
            on_result_cb(updated)
        done = tm.update_proposal(pid, status="applied", result_message="Done")
        if on_result_cb and done:
            on_result_cb(done)
        return 202, {"ok": True, "proposal": updated}

    def _reject(pid: str):
        reject_calls.append(pid)
        updated = tm.update_proposal(pid, status="rejected", result_message="Canceled by user")
        return 200, {"ok": True, "proposal": updated}

    def _oauth_input(pid: str, val: str):
        oauth_calls.append((pid, val))
        updated = tm.update_proposal(pid, oauth_needs_input=False, result_message="Received")
        return 200, {"ok": True, "proposal": updated}

    set_runtime_control_handlers(approve=_approve, reject=_reject, oauth_input=_oauth_input)
    assert set(get_runtime_control_handlers().keys()) == {"approve", "reject", "oauth_input"}

    vault_action = build_envelope(
        msg_type="control/action",
        payload={"proposal_id": p_vault["id"], "decision": "approve", "api_key": "sk-vault-key"},
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
    )
    gw_vault = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, vault_action)
    with caplog.at_level(logging.DEBUG, logger="syke.net.sync"):
        rep_vault = process_gift_wrap_batch([gw_vault], home=home_host, thread_manager=tm)
    assert rep_vault.control_actions_handled == 0
    assert approve_calls == []
    assert "sk-vault-key" not in caplog.text

    # Verify refusal control/result was sent and does NOT leak api_key or proposal details.
    pending = host_outbox.pending_outbox()
    assert len(pending) == 1
    _spk, vault_res_env = unwrap_gift_wrap(
        dev_phone.keys, Event.from_json(pending[0]["event_json"])
    )
    assert vault_res_env["type"] == "control/result"
    assert vault_res_env["payload"]["ok"] is False
    assert vault_res_env["payload"]["status"] == 403
    assert "sk-vault-key" not in json.dumps(vault_res_env)
    host_outbox.mark_sent(pending[0]["id"])

    # 5. CLI sync (handle_remote_asks=False) defers control/action without swallowing it!
    shared_action = build_envelope(
        msg_type="control/action",
        payload={
            "proposal_id": p_shared["id"],
            "decision": "approve",
            "api_key": "sk-live-secret-42",
        },
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
    )
    gw_shared = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, shared_action)
    rep_deferred = process_gift_wrap_batch(
        [gw_shared], home=home_host, handle_remote_asks=False, thread_manager=tm
    )
    assert rep_deferred.asks_deferred == 1
    assert approve_calls == []

    # 6. Daemon sync (handle_remote_asks=True) executes approve, never logs/echoes api_key!
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="syke.net.sync"):
        rep_ok = process_gift_wrap_batch(
            [gw_shared], home=home_host, handle_remote_asks=True, thread_manager=tm
        )
    assert rep_ok.control_actions_handled == 1
    assert len(approve_calls) == 1
    assert approve_calls[0]["proposal_id"] == p_shared["id"]
    assert approve_calls[0]["api_key"] == "sk-live-secret-42"
    assert "sk-live-secret-42" not in caplog.text

    sent_results = []
    for row in host_outbox.pending_outbox():
        _spk, env_out = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        assert env_out["type"] == "control/result"
        assert "sk-live-secret-42" not in json.dumps(env_out)
        sent_results.append(env_out["payload"])
        host_outbox.mark_sent(row["id"])
    assert any(r["proposal"]["status"] == "applied" for r in sent_results)

    # 7. E2EE control/action for oauth_input (using oauth_code field from viewer/peer_client.js).
    p_oauth = tm.create_proposal(
        "thr_shared", "start_oauth", "OAuth Login", {"provider": "openai-codex"}
    )
    oauth_action = build_envelope(
        msg_type="control/action",
        payload={
            "proposal_id": p_oauth["id"],
            "decision": "oauth_input",
            "oauth_code": "code-xyz-789",
        },
        device_cert=cert_phone,
        ttl_s=300,
        hop_count=1,
    )
    gw_oauth = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, oauth_action)
    rep_oauth = process_gift_wrap_batch([gw_oauth], home=home_host, thread_manager=tm)
    assert rep_oauth.control_actions_handled == 1
    assert oauth_calls == [(p_oauth["id"], "code-xyz-789")]


# ── 6. prompt_context.py Band 1 `## Live Chat` Factual Bullet ───────────────


def test_prompt_context_includes_syke_runtime_capability_bullet(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    net_dir = tmp_path / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    (net_dir / "devices.json").write_text(
        json.dumps({"this_device": {"name": "laptop-a"}}),
        encoding="utf-8",
    )
    expected_bullet = (
        "- `syke_runtime`: inspect active provider/model/Pi version and available catalog models "
        "on THIS machine (`laptop-a`) (read-only, no secrets), or propose a human-approved card in "
        "chat to switch models, add a custom provider/cluster, start OAuth login, or upgrade Pi "
        "here. To inspect or change another paired machine, ask the user to switch their chat "
        "target directly to that machine rather than delegating `syke_runtime` through "
        "`spawn_worker`."
    )

    for remote_ro in (False, True):
        bundle = build_foreground_turn_bundle(
            ws,
            question="Switch my model to gpt-5",
            now="2026-12-20 18:00 UTC (UTC+0)",
            home=tmp_path,
            remote_readonly=remote_ro,
        )
        section = str(bundle["sections"]["syke_memory"])
        assert "## Live Chat" in section
        assert expected_bullet in section
        # Positioned right after spawn_worker bullet in Band 1.
        assert section.index("`spawn_worker`") < section.index("`syke_runtime`")


# ── 7. Daemon _handle_ipc_runtime_propose End-to-End With Local-Only Wall ───


def test_daemon_ipc_runtime_propose_creates_card_and_blocks_remote_local_only(
    tmp_path: Path,
) -> None:
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    vault_root = home_dir / "vault"
    vault_root.mkdir(parents=True, exist_ok=True)

    tm = ThreadManager(tmp_path / "threads.sqlite")
    tm.create_thread(thread_id="thr_ok", title="Normal")
    tm.create_thread(thread_id="thr_priv", title="Private", space_id="vault")

    daemon = SykeDaemon("user1")
    daemon._thread_manager = tm

    add_space(space_id="vault", name="Vault", roots=[vault_root], local_only=True, home=home_dir)
    from syke.spaces import load_spaces

    spaces_reg = load_spaces(home=home_dir)

    with patch("syke.spaces.load_spaces", return_value=spaces_reg):
        created = daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "thr_ok",
                "params": {"provider": "openai", "model": "gpt-5"},
                "_remote_readonly": False,
                "_token_worker_depth": 0,
            }
        )
        assert created["id"].startswith("prop_")
        assert created["status"] == "pending"
        assert created["thread_id"] == "thr_ok"
        assert created["params"]["provider"] == "openai"
        assert created["params"]["model"] == "gpt-5"

        with pytest.raises(PermissionError, match="local_only"):
            daemon._handle_ipc_runtime_propose(
                {
                    "action": "switch_model",
                    "thread_id": "thr_priv",
                    "params": {"provider": "openai", "model": "gpt-5"},
                    "_remote_readonly": True,
                    "_token_worker_depth": 0,
                }
            )


# ── 8. P0-1, P1-5, CR1/P1-7 Security, Race & Remote Proxy Tests ──────────────


def test_p0_1_pi_ask_mints_allow_runtime_propose_only_for_direct_interactive_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from syke.daemon import ipc as ipc_mod
    from syke.llm.backends.pi_ask import pi_ask
    from syke.runtime import pool as pool_mod
    from syke.runtime import workspace as ws_mod

    ws = tmp_path / "workspace"
    sessions = tmp_path / "control" / "sessions"
    ws.mkdir(parents=True)
    sessions.mkdir(parents=True)
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", sessions)

    registry = ScopedIpcRegistry()
    minted_entries: list[Any] = []
    orig_issue = registry.issue

    def _spy_issue(*args, **kwargs):
        entry = orig_issue(*args, **kwargs)
        minted_entries.append(entry)
        return entry

    monkeypatch.setattr(registry, "issue", _spy_issue)
    monkeypatch.setattr(
        ipc_mod, "get_active_scoped_registry", lambda _uid=None: (registry, tmp_path / "r.sock")
    )
    monkeypatch.setattr("syke.llm.backends.pi_ask.get_selected_sources", lambda _uid: ())

    class _FakeRt:
        is_alive = True
        _bundled_host_active = False

        def prompt(self, _prompt, **_kw):
            return SimpleNamespace(
                ok=True,
                output="done",
                error=None,
                status="completed",
                duration_ms=5,
                num_turns=1,
                tool_calls=[],
                cost_usd=0.0,
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=0,
                cache_write_tokens=0,
                provider="anthropic",
                response_model="claude-sonnet-4-5",
                session_id="s1",
                session_file=None,
                session_name="n1",
            )

    class _FakeLease:
        def __init__(self) -> None:
            self.runtime = _FakeRt()

        def set_affinity(self, _path: str) -> None:
            pass

        def release(self, *, discard: bool = False) -> None:
            del discard

    class _FakePool:
        def acquire(self, **_kw):
            return _FakeLease()

    fake_pools = SimpleNamespace(foreground=_FakePool(), remote_ro=_FakePool())
    monkeypatch.setattr(pool_mod, "get_runtime_pools", lambda: fake_pools)

    # 1. Local interactive thread (hop 0) -> allow_runtime_propose=True, thread_id bound
    pi_ask(
        None,  # type: ignore[arg-type]
        "user1",
        "switch model",
        interactive_thread=True,
        context_id="thr_local_1",
        use_pool=True,
        hop_count=0,
        home=tmp_path,
    )
    assert minted_entries[-1].allow_runtime_propose is True
    assert minted_entries[-1].thread_id == "thr_local_1"
    assert minted_entries[-1].hop_count == 0

    # 2. Remote interactive thread (hop 1) -> allow_runtime_propose=True, thread_id bound
    pi_ask(
        None,  # type: ignore[arg-type]
        "user1",
        "switch model",
        interactive_thread=True,
        remote_readonly=True,
        context_id="thr_remote_1",
        use_pool=True,
        hop_count=1,
        home=tmp_path,
    )
    assert minted_entries[-1].allow_runtime_propose is True
    assert minted_entries[-1].thread_id == "thr_remote_1"
    assert minted_entries[-1].hop_count == 1

    # 3. Non-interactive CLI ask -> allow_runtime_propose=False, thread_id=None
    pi_ask(
        None,  # type: ignore[arg-type]
        "user1",
        "cli ask",
        interactive_thread=False,
        context_id="thr_cli_ignored",
        use_pool=True,
        hop_count=0,
        home=tmp_path,
    )
    assert minted_entries[-1].allow_runtime_propose is False
    assert minted_entries[-1].thread_id is None

    # 4. Hop-2 remote ask -> allow_runtime_propose=False!
    pi_ask(
        None,  # type: ignore[arg-type]
        "user1",
        "2-hop ask",
        interactive_thread=True,
        remote_readonly=True,
        context_id="thr_hop2",
        use_pool=True,
        hop_count=2,
        home=tmp_path,
    )
    assert minted_entries[-1].allow_runtime_propose is False
    assert minted_entries[-1].hop_count == 2


def test_p0_1_daemon_pending_proposal_cap_and_empty_thread_rejection(tmp_path: Path) -> None:
    tm = ThreadManager(tmp_path / "threads.sqlite")
    for idx in range(5):
        tm.create_thread(thread_id=f"thr_{idx}", title=f"Thread {idx}")

    daemon = SykeDaemon("user1")
    daemon._thread_manager = tm

    # Empty thread_id rejected
    with pytest.raises(PermissionError, match="thread_id"):
        daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "",
                "params": {"provider": "openai", "model": "gpt-5"},
                "_token_worker_depth": 0,
            }
        )

    # Hop >= 2 rejected
    with pytest.raises(PermissionError, match="1 hop"):
        daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "thr_0",
                "params": {"provider": "openai", "model": "gpt-5"},
                "_token_worker_depth": 0,
                "_token_hop_count": 2,
            }
        )

    # Max 3 pending proposals per thread
    for i in range(3):
        p = daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "thr_0",
                "params": {"provider": "openai", "model": f"gpt-5-{i}"},
                "_token_worker_depth": 0,
            }
        )
        assert p["status"] == "pending"

    with pytest.raises(ValueError, match="Too many pending runtime proposals"):
        daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "thr_0",
                "params": {"provider": "openai", "model": "gpt-5-extra"},
                "_token_worker_depth": 0,
            }
        )

    # Fill up to 10 pending globally across thr_1 (3), thr_2 (3), thr_3 (1) -> total 10
    for tid, count in (("thr_1", 3), ("thr_2", 3), ("thr_3", 1)):
        for i in range(count):
            daemon._handle_ipc_runtime_propose(
                {
                    "action": "switch_model",
                    "thread_id": tid,
                    "params": {"provider": "openai", "model": f"m-{tid}-{i}"},
                    "_token_worker_depth": 0,
                }
            )

    # 11th pending globally on fresh thread thr_4 is blocked!
    with pytest.raises(ValueError, match="Too many pending runtime proposals"):
        daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": "thr_4",
                "params": {"provider": "openai", "model": "gpt-5-over-global"},
                "_token_worker_depth": 0,
            }
        )

    # Rejecting one pending frees a global slot (and expired proposals never count).
    existing = tm.list_proposals(thread_id="thr_3", limit=10)
    code_r, _ = daemon.reject_runtime_proposal(existing[0]["id"])
    assert code_r == 200
    created_after_cancel = daemon._handle_ipc_runtime_propose(
        {
            "action": "switch_model",
            "thread_id": "thr_4",
            "params": {"provider": "openai", "model": "gpt-5-ok"},
            "_token_worker_depth": 0,
        }
    )
    assert created_after_cancel["status"] == "pending"


def test_p1_5_daemon_reject_applying_409_and_rejected_never_overwritten(tmp_path: Path) -> None:
    tm = ThreadManager(tmp_path / "threads.sqlite")
    tm.create_thread(thread_id="thr_race", title="Race")

    daemon = SykeDaemon("user1")
    daemon._thread_manager = tm

    # 1. Rejecting a mid-flight non-OAuth "applying" proposal returns 409!
    p_apply = tm.create_proposal(
        "thr_race",
        "switch_model",
        "Switch model",
        {"provider": "openai", "model": "gpt-5"},
    )
    st, _ = tm.claim_proposal_for_apply(p_apply["id"])
    assert st == "claimed"
    code_409, body_409 = daemon.reject_runtime_proposal(p_apply["id"])
    assert code_409 == 409
    assert body_409["ok"] is False
    assert "already applying" in body_409["error"]
    assert tm.get_proposal(p_apply["id"])["status"] == "applying"

    # 2. Rejecting an "awaiting_oauth" proposal keeps status="rejected" even if executor thread
    #    subsequently emits a late "failed" / "exit -15" update or final return!
    awaiting_ev = threading.Event()
    release_exec = threading.Event()
    exec_done = threading.Event()
    canceled_ids: list[str] = []

    class _LateFailExecutor:
        def execute_proposal(self, proposal, *, api_key=None, on_update=None):
            del proposal, api_key
            if on_update:
                on_update(
                    {
                        "status": "awaiting_oauth",
                        "oauth_url": "https://auth.example.com/start",
                        "oauth_needs_input": True,
                    }
                )
            release_exec.wait(timeout=3.0)
            # Simulate a late bogus failure callback + return after user already canceled!
            if on_update:
                on_update({"status": "failed", "result_message": "exit -15"})
            exec_done.set()
            return {"status": "failed", "result_message": "exit -15"}

        def cancel_oauth(self, proposal_id: str) -> bool:
            canceled_ids.append(proposal_id)
            release_exec.set()
            return True

    daemon._runtime_executor = _LateFailExecutor()
    p_oauth = tm.create_proposal(
        "thr_race",
        "start_oauth",
        "OAuth login",
        {"provider": "openai-codex", "method": "auto"},
    )
    code_a, _ = daemon.approve_runtime_proposal(
        p_oauth["id"],
        on_result_cb=lambda p: awaiting_ev.set() if p["status"] == "awaiting_oauth" else None,
    )
    assert code_a == 202
    assert awaiting_ev.wait(timeout=3.0)

    code_rej, body_rej = daemon.reject_runtime_proposal(p_oauth["id"])
    assert code_rej == 200
    assert body_rej["proposal"]["status"] == "rejected"
    assert canceled_ids == [p_oauth["id"]]
    assert exec_done.wait(timeout=3.0)
    # Give daemon thread a brief moment to finish its post-execute check.
    import time as _time

    _time.sleep(0.05)
    final_row = tm.get_proposal(p_oauth["id"])
    assert final_row is not None
    assert final_row["status"] == "rejected"
    assert final_row["result_message"] == "Canceled by user"


def test_cr1_remote_host_to_peer_control_proxy_and_zero_two_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home_mac, home_peer, owner, dev_mac, dev_peer, cert_mac, cert_peer = (
        _setup_paired_host_and_phone(tmp_path)
    )
    # Add a third paired device ("iphone") to test 2-hop proxy rejection!
    home_phone = tmp_path / "iphone"
    dev_phone = load_or_create_device_identity(home=home_phone, device_name="iphone")
    cert_phone = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone.pubkey_hex,
        device_name="iphone",
        device_os="Mobile",
    )
    register_paired_peer(
        peer_pubkey=dev_phone.pubkey_hex,
        peer_name="iphone",
        peer_os="Mobile",
        cert_json=cert_phone,
        home=home_mac,
    )

    bus_mac = WebEventBus()
    q_mac, _ = bus_mac.subscribe() or (None, [])
    assert q_mac is not None
    tm_mac = ThreadManager(home_mac / ".syke" / "control" / "threads.sqlite", event_bus=bus_mac)
    mac_daemon = SykeDaemon("user1")
    mac_daemon._thread_manager = tm_mac
    set_thread_manager(tm_mac)
    set_remote_proposals_handler(mac_daemon._on_remote_proposals)
    set_runtime_control_handlers(
        approve=lambda pid, *, api_key=None, oauth_code=None, on_result_cb=None: (
            mac_daemon.approve_runtime_proposal(
                pid,
                api_key=api_key,
                oauth_code=oauth_code,
                on_result_cb=on_result_cb,
                allow_remote_proxy=False,
            )
        ),
        reject=lambda pid: mac_daemon.reject_runtime_proposal(pid, allow_remote_proxy=False),
        oauth_input=lambda pid, val: mac_daemon.submit_runtime_oauth_input(
            pid, val, allow_remote_proxy=False
        ),
    )

    # 1. Peer-B sends a thread/sync_res containing a pending proposal for Peer-B.
    peer_prop = {
        "id": "prop_peer_001",
        "thread_id": "thr_peer_chat",
        "action": "configure_provider",
        "title": "Configure custom (qwen-72b) at https://cluster.local/v1",
        "params": {
            "provider": "custom",
            "model": "qwen-72b",
            "base_url": "https://cluster.local/v1",
        },
        "needs_api_key": True,
        "status": "pending",
        "origin_machine": "desktop-b",
        "created_at": 1700000000.0,
        "updated_at": 1700000000.0,
        "expires_at": 9999999999.0,
    }
    sync_res_env = build_envelope(
        msg_type="thread/sync_res",
        payload={
            "ok": True,
            "sync_id": "sync-1",
            "machine": "desktop-b",
            "thread_id": "thr_peer_chat",
            "proposals": [peer_prop],
            "messages": [],
            "workers": [],
        },
        device_cert=cert_peer,
        ttl_s=300,
        hop_count=1,
    )
    gw_sync = wrap_envelope(dev_peer.keys, dev_mac.pubkey_hex, sync_res_env)
    process_gift_wrap_batch([gw_sync], home=home_mac, thread_manager=tm_mac)

    # Host cached it in _remote_proposals, list_remote_proposals returns it with peer_pubkey,
    # and SSE published proposal_update tagged with peer_pubkey!
    cached_list = mac_daemon.list_remote_proposals(thread_id="thr_peer_chat")
    assert len(cached_list) == 1
    assert cached_list[0]["id"] == "prop_peer_001"
    assert cached_list[0]["peer_pubkey"] == dev_peer.pubkey_hex

    sse_events = []
    while not q_mac.empty():
        ev = q_mac.get_nowait()
        if ev is not None:
            sse_events.append(ev)
    assert any(
        ev["type"] == "proposal_update"
        and ev["data"].get("proposal_id") == "prop_peer_001"
        and ev["data"].get("peer_pubkey") == dev_peer.pubkey_hex
        for ev in sse_events
    )

    # 2. Local Web UI approves Peer-B's proposal -> proxied 1-hop E2EE control/action to Peer-B!
    #    Patch send_remote_control_action home default to home_mac so outbox writes to home_mac.
    orig_send = send_remote_control_action

    def _send_on_mac(peer_pk: str, **kw: Any) -> dict[str, Any]:
        kw.setdefault("home", home_mac)
        return orig_send(peer_pk, **kw)

    monkeypatch.setattr("syke.net.sync.send_remote_control_action", _send_on_mac)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="syke"):
        code, body = mac_daemon.approve_runtime_proposal(
            "prop_peer_001",
            api_key="sk-proxied-secret-777",
        )
    assert code == 202
    assert body["ok"] is True
    assert body["proxied_to_peer"] == dev_peer.pubkey_hex
    assert body["proposal"]["status"] == "applying"
    assert "sk-proxied-secret-777" not in caplog.text

    mac_outbox = NetOutboxDB(home=home_mac)
    pending_rows = mac_outbox.pending_outbox()
    assert len(pending_rows) == 1
    spk, ctrl_env = unwrap_gift_wrap(dev_peer.keys, Event.from_json(pending_rows[0]["event_json"]))
    assert spk == dev_mac.pubkey_hex
    assert ctrl_env["type"] == "control/action"
    assert ctrl_env["hop_count"] == 1
    assert ctrl_env["ttl_s"] == 120
    assert ctrl_env["payload"]["proposal_id"] == "prop_peer_001"
    assert ctrl_env["payload"]["decision"] == "approve"
    assert ctrl_env["payload"]["api_key"] == "sk-proxied-secret-777"
    mac_outbox.mark_sent(pending_rows[0]["id"])

    # 3. Peer-B sends control/result (awaiting_oauth) -> Host updates cache & SSE with peer_pubkey!
    res_env = build_envelope(
        msg_type="control/result",
        payload={
            "proposal_id": "prop_peer_001",
            "thread_id": "thr_peer_chat",
            "ok": True,
            "status": 202,
            "machine": "desktop-b",
            "proposal": {
                **peer_prop,
                "status": "awaiting_oauth",
                "oauth_needs_input": True,
                "updated_at": 1700000010.0,
            },
        },
        device_cert=cert_peer,
        ttl_s=300,
        hop_count=1,
    )
    gw_res = wrap_envelope(dev_peer.keys, dev_mac.pubkey_hex, res_env)
    process_gift_wrap_batch([gw_res], home=home_mac, thread_manager=tm_mac)
    updated_cached = mac_daemon.list_remote_proposals(thread_id="thr_peer_chat")[0]
    assert updated_cached["status"] == "awaiting_oauth"

    # 4. Local Web UI submits OAuth code -> proxied 1-hop to Peer-B!
    sub_code, sub_body = mac_daemon.submit_runtime_oauth_input("prop_peer_001", "oauth-code-42")
    assert sub_code == 202
    assert sub_body["proxied_to_peer"] == dev_peer.pubkey_hex
    assert sub_body["proposal"]["status"] == "applying"
    sub_rows = mac_outbox.pending_outbox()
    assert len(sub_rows) == 1
    _, sub_env = unwrap_gift_wrap(dev_peer.keys, Event.from_json(sub_rows[0]["event_json"]))
    assert sub_env["payload"]["decision"] == "oauth_input"
    assert sub_env["payload"]["oauth_code"] == "oauth-code-42"
    mac_outbox.mark_sent(sub_rows[0]["id"])

    # 5. ZERO 2-HOP PROXYING: Phone sends inbound control/action to Host for Peer-B's proposal!
    #    Direct call with allow_remote_proxy=False returns 404 AND E2EE control/action returns 404
    #    without forwarding ANY control/action to Peer-B!
    code_no_proxy, _ = mac_daemon.approve_runtime_proposal(
        "prop_peer_001", allow_remote_proxy=False
    )
    assert code_no_proxy == 404

    two_hop_action = build_envelope(
        msg_type="control/action",
        payload={"proposal_id": "prop_peer_001", "decision": "reject"},
        device_cert=cert_phone,
        ttl_s=120,
        hop_count=1,
    )
    gw_two_hop = wrap_envelope(dev_phone.keys, dev_mac.pubkey_hex, two_hop_action)
    rep_2hop = process_gift_wrap_batch([gw_two_hop], home=home_mac, thread_manager=tm_mac)
    assert rep_2hop.control_actions_handled == 0

    # Outbox on Host must ONLY have a 404 control/result back to Phone — ZERO control/action to Peer-B!
    after_rows = mac_outbox.pending_outbox()
    assert len(after_rows) == 1
    assert after_rows[0]["target_pubkey"] == dev_phone.pubkey_hex
    _, err_env = unwrap_gift_wrap(dev_phone.keys, Event.from_json(after_rows[0]["event_json"]))
    assert err_env["type"] == "control/result"
    assert err_env["payload"]["status"] == 404
    bus_mac.unsubscribe(q_mac)
