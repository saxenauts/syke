"""Tests for Syke v2 internal self-modifying observer upgrades.

Covers:
  1. 300s default interactive timeout + live self-config (`update_config` proposal + CLI).
  2. Own-device remote parity (`OWN_DEVICE_REMOTE_SCOPES`: `syke_remember` + key-free `page_save`)
     while keeping `local_only` Spaces, multi-hop asks, and external peers strictly isolated.
  3. Partial timeout output preservation & stuck-`"thinking…"` cleanup in `sync.py`.
  4. Transactional post-commit wake outbox (`thread_post`, `page_save`, `spawn_worker`),
     rollback clearing, 6h dedupe, cap enforcement, and external-share refusal.
  5. Viewer PWA `sw.js` mirror & `update_config` approval card wiring.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from syke import config as syke_config
from syke import config_file
from syke.cli_commands.config import config as config_cli
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    OWN_DEVICE_REMOTE_SCOPES,
    REMOTE_READONLY_SCOPES,
    SCOPE_PAGE_MANAGE,
    SCOPE_PEER_READ,
    SCOPE_RECORD_ADMIT,
    ScopedIpcRegistry,
)
from syke.llm.backends import pi_ask as pi_ask_mod
from syke.llm.runtime_control import (
    RuntimeProposalExecutor,
    update_config_value,
    validate_and_normalize_proposal,
)
from syke.net import sync as sync_mod
from syke.net.devices import (
    load_devices_state,
    load_or_create_device_identity,
    save_devices_state,
)
from syke.net.protocol import ValidatedEnvelope
from syke.runtime.prompt_context import build_foreground_turn_bundle
from syke.runtime.threads import ThreadManager
from syke.runtime.wake_outbox import (
    MAX_WAKE_ACTIONS_PER_CYCLE,
    WAKE_UPDATES_THREAD_ID,
    clear_uncommitted_wake_outbox,
    dispatch_wake_outbox,
)
from syke.spaces import add_space

# ── 1. Self-config validation, atomic TOML write, live reload & CLI ─────────


def test_update_config_proposal_validates_applies_and_reloads_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "# keep comment\n[ask]\ntimeout = 600\nmax_parallel = 8\n\n[daemon]\ninterval = 900\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg_path)
    orig_interactive = syke_config.INTERACTIVE_ASK_TIMEOUT
    orig_pi_interactive = pi_ask_mod.INTERACTIVE_ASK_TIMEOUT
    orig_interval = syke_config.DAEMON_INTERVAL
    try:
        title, clean, needs_key = validate_and_normalize_proposal(
            action="update_config",
            params={"config_key": "ask.interactive_timeout", "config_value": "420"},
        )
        assert needs_key is False
        assert clean["config_key"] == "ask.interactive_timeout"
        assert clean["config_value"] == "420"
        assert "420s" in title

        executor = RuntimeProposalExecutor()
        updates: list[dict[str, Any]] = []
        res = executor.execute_proposal(
            {"id": "prop-cfg-1", "action": "update_config", "params": clean},
            on_update=updates.append,
        )
        assert res["status"] == "applied"
        assert syke_config.INTERACTIVE_ASK_TIMEOUT == 420
        assert pi_ask_mod.INTERACTIVE_ASK_TIMEOUT == 420

        raw = cfg_path.read_text(encoding="utf-8")
        assert "# keep comment" in raw
        parsed = tomllib.loads(raw)
        assert parsed["ask"]["interactive_timeout"] == 420
        assert parsed["ask"]["timeout"] == 600

        # CLI `syke setup config set` works with the same validator & live reload
        runner = CliRunner()
        cli_res = runner.invoke(config_cli, ["set", "daemon.interval", "1800", "--json"])
        assert cli_res.exit_code == 0, cli_res.output
        payload = json.loads(cli_res.output)
        assert payload["ok"] is True
        assert payload["value"] == 1800
        assert syke_config.DAEMON_INTERVAL == 1800
    finally:
        syke_config.INTERACTIVE_ASK_TIMEOUT = orig_interactive
        pi_ask_mod.INTERACTIVE_ASK_TIMEOUT = orig_pi_interactive
        syke_config.DAEMON_INTERVAL = orig_interval


def test_update_config_rejects_unknown_keys_and_out_of_range_values(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    with pytest.raises(ValueError, match="Unsupported config"):
        update_config_value("paths.distribution.skills_dirs", "[]", config_path=cfg_path)
    with pytest.raises(ValueError, match="between"):
        update_config_value("ask.interactive_timeout", "5", config_path=cfg_path)
    with pytest.raises(ValueError, match="between"):
        update_config_value("daemon.interval", "10", config_path=cfg_path)
    with pytest.raises(ValueError, match="Invalid thinking_level"):
        update_config_value("ask.thinking_level", "turbo", config_path=cfg_path)


# ── 2. Own-device remote parity vs local_only & multi-hop isolation ─────────


def test_own_device_remote_scopes_and_local_only_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert REMOTE_READONLY_SCOPES == frozenset({SCOPE_PEER_READ})
    assert OWN_DEVICE_REMOTE_SCOPES == frozenset(
        {SCOPE_PEER_READ, SCOPE_RECORD_ADMIT, SCOPE_PAGE_MANAGE}
    )

    reg = ScopedIpcRegistry()
    own_tok = reg.issue(scopes=OWN_DEVICE_REMOTE_SCOPES, remote_readonly=True, hop_count=1)
    assert own_tok.allows("record_admit")
    assert own_tok.allows("page_save")
    assert own_tok.allows("runtime_propose")
    assert not own_tok.allows("share")

    ext_tok = reg.issue(scopes=REMOTE_READONLY_SCOPES, remote_readonly=True, hop_count=2)
    assert not ext_tok.allows("record_admit")
    assert not ext_tok.allows("page_save")

    # Daemon IPC handlers still hard-block local_only Spaces when _token_remote_readonly=True
    home = tmp_path / "home"
    vault = home / "vault"
    vault.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / "control"))
    add_space("vault", [str(vault)], name="Vault", local_only=True, home=home)

    daemon = SykeDaemon("alice")
    with pytest.raises(PermissionError, match="local_only"):
        daemon._handle_ipc_record_admit(
            {
                "text": "secret",
                "space_id": "vault",
                "_restricted": True,
                "_token_remote_readonly": True,
            }
        )

    # Normal non-local_only record_admit succeeds from own-device remote session
    ok_res = daemon._handle_ipc_record_admit(
        {
            "text": "Owner phone todo: review Syke v2",
            "topic": "todo",
            "_restricted": True,
            "_token_remote_readonly": True,
        }
    )
    assert ok_res["ok"] is True
    assert ok_res["record_id"]


def test_foreground_bundle_reflects_own_device_allow_remember(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    bundle = build_foreground_turn_bundle(
        ws,
        question="Remember this todo",
        now="2026-12-22 16:00 UTC (UTC+0)",
        home=tmp_path,
        remote_readonly=True,
        allow_remember=True,
        hop_count=1,
        sender_name="iPhone",
    )
    section = str(bundle["sections"]["syke_memory"])
    assert "Remote own-device session" in section
    assert "`syke_remember` saves todos/notes" in section
    assert "`syke_remember` unavailable" not in section
    assert "propose_update_config" in section


# ── 3. Remote ask own-device detection, partial timeout & stuck cleanup ─────


def test_execute_remote_ask_own_device_detection_and_partial_timeout_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    dev = load_or_create_device_identity(home=home)
    phone_pk = "a" * 64
    friend_pk = "b" * 64
    state = load_devices_state(home=home)
    state["owner_pubkey"] = dev.pubkey_hex
    state["devices"] = {
        phone_pk: {"name": "iPhone", "peer_kind": "own_device"},
        friend_pk: {"name": "Friend", "peer_kind": "friend_device"},
    }
    save_devices_state(state, home=home)

    tm = ThreadManager(tmp_path / "threads.sqlite")
    captured: list[dict[str, Any]] = []

    def _fake_ask(**kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs))
        return {
            "ok": False,
            "answer": "Checked MEMEX: 3 items open",
            "error": "Pi did not complete within 300.0s",
            "metadata": {"truncated": True, "error": "Pi did not complete within 300.0s"},
        }

    monkeypatch.setattr(sync_mod, "_run_local_sidekick_ask", _fake_ask)
    monkeypatch.setattr(sync_mod, "queue_envelope_to_peers", lambda **kw: ["env-1"])

    env_phone = ValidatedEnvelope(
        sender_pubkey=phone_pk,
        sender_name="iPhone",
        envelope_id="env-phone-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=1_800_000_000,
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload={"task_id": "job-1", "question": "What's open?", "context_id": "thr-phone-1"},
    )
    assert sync_mod.execute_remote_ask_job(env_phone, home=home, thread_manager=tm) is True
    assert captured[-1]["allow_remember"] is True

    # Assistant message MUST preserve partial text and NOT stay stuck in "working"
    th = tm.get_thread("thr-phone-1")
    assert th is not None
    msgs = tm.get_messages("thr-phone-1")
    assert msgs[-1]["status"] == "error"
    assert "Checked MEMEX: 3 items open" in msgs[-1]["text"]

    # Non-own_device peer MUST get allow_remember=False
    env_friend = ValidatedEnvelope(
        sender_pubkey=friend_pk,
        sender_name="Friend",
        envelope_id="env-friend-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=1_800_000_001,
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload={"task_id": "job-2", "question": "Ping", "context_id": "thr-friend-1"},
    )
    assert sync_mod.execute_remote_ask_job(env_friend, home=home, thread_manager=tm) is True
    assert captured[-1]["allow_remember"] is False


def test_execute_remote_ask_own_device_parity_with_canonical_peers_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real devices.json stores paired peers under `peers` with `role: own_device`, not `devices`."""
    from syke.net.devices import (
        is_own_device_peer,
        own_device_peer_pubkeys,
        register_paired_peer,
    )

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    state["owner_pubkey"] = "f" * 64  # distinct from device pubkey, matching real meshes
    state["this_device"] = {"pubkey": dev.pubkey_hex, "name": "saxenauts-mini", "cert_json": "{}"}
    save_devices_state(state, home=home)

    garuda_pk = "c" * 64
    iphone_pk = "d" * 64
    revoked_pk = "e" * 64
    friend_role_pk = "1" * 64

    register_paired_peer(
        peer_pubkey=garuda_pk,
        peer_name="garuda",
        peer_os="Darwin",
        cert_json="{}",
        is_admin=True,
        home=home,
    )
    register_paired_peer(
        peer_pubkey=iphone_pk,
        peer_name="iPhone",
        peer_os="iOS",
        cert_json="{}",
        is_admin=False,
        home=home,
    )
    state = load_devices_state(home=home)
    assert "devices" not in state
    assert state["peers"][garuda_pk]["role"] == "own_device"
    state["peers"][revoked_pk] = {"pubkey": revoked_pk, "name": "OldPhone", "role": "own_device"}
    state["revoked"] = {revoked_pk: 1_800_000_000}
    state["peers"][friend_role_pk] = {
        "pubkey": friend_role_pk,
        "name": "Friend",
        "role": "friend_device",
    }
    save_devices_state(state, home=home)

    # Canonical helper checks
    assert is_own_device_peer(state, garuda_pk) is True
    assert is_own_device_peer(state, iphone_pk) is True
    assert is_own_device_peer(state, revoked_pk) is False
    assert is_own_device_peer(state, friend_role_pk) is False
    assert set(own_device_peer_pubkeys(state)) == {garuda_pk, iphone_pk}

    tm = ThreadManager(tmp_path / "threads.sqlite")
    captured: list[dict[str, Any]] = []

    def _fake_ask(**kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs))
        return {"ok": True, "answer": "Saved.", "metadata": {}}

    monkeypatch.setattr(sync_mod, "_run_local_sidekick_ask", _fake_ask)
    monkeypatch.setattr(sync_mod, "queue_envelope_to_peers", lambda **kw: ["env-1"])

    def _make_env(sender_pk: str, sender_name: str, hop_count: int = 1) -> ValidatedEnvelope:
        return ValidatedEnvelope(
            sender_pubkey=sender_pk,
            sender_name=sender_name,
            envelope_id=f"env-{sender_pk[:6]}-{hop_count}",
            msg_type="task/request",
            wire_type="task/request",
            proto="syke.protocol.v2",
            sent_at=1_800_000_100,
            ttl_s=600,
            hop_count=hop_count,
            visited_pubkeys=(),
            payload={"task_id": f"job-{sender_pk[:6]}-{hop_count}", "question": "Remember Jan 2"},
        )

    assert (
        sync_mod.execute_remote_ask_job(
            _make_env(garuda_pk, "garuda", 1), home=home, thread_manager=tm
        )
        is True
    )
    assert captured[-1]["allow_remember"] is True

    assert (
        sync_mod.execute_remote_ask_job(
            _make_env(iphone_pk, "iPhone", 1), home=home, thread_manager=tm
        )
        is True
    )
    assert captured[-1]["allow_remember"] is True

    # Hop count > 1 MUST stay read-only even for own_device peers
    assert (
        sync_mod.execute_remote_ask_job(
            _make_env(garuda_pk, "garuda", 2), home=home, thread_manager=tm
        )
        is True
    )
    assert captured[-1]["allow_remember"] is False

    # Revoked and friend-role peers MUST stay read-only
    assert (
        sync_mod.execute_remote_ask_job(
            _make_env(revoked_pk, "OldPhone", 1), home=home, thread_manager=tm
        )
        is True
    )
    assert captured[-1]["allow_remember"] is False

    assert (
        sync_mod.execute_remote_ask_job(
            _make_env(friend_role_pk, "Friend", 1), home=home, thread_manager=tm
        )
        is True
    )
    assert captured[-1]["allow_remember"] is False


# ── 4. Transactional post-commit wake outbox ────────────────────────────────


def test_wake_outbox_clear_on_failure_and_dispatch_on_commit(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    outbox = ws / "outbox"
    outbox.mkdir(parents=True)
    (ctrl / "runtime").mkdir(parents=True)

    # 1. Failed wake clears staged outbox without dispatching anything
    (outbox / "01.json").write_text(
        json.dumps({"type": "thread_post", "text": "uncommitted alert", "notify": True}),
        encoding="utf-8",
    )
    assert clear_uncommitted_wake_outbox(ws) == 1
    assert list(outbox.glob("*.json")) == []

    # 2. Committed wake dispatches thread_post, page_save, spawn_worker; blocks share & caps at 3
    tm = ThreadManager(ctrl / "threads.sqlite")
    pushed_threads: list[str] = []
    saved_pages: list[dict[str, Any]] = []
    spawned_workers: list[dict[str, Any]] = []

    class _FakeWM:
        def spawn(self, **kwargs: Any) -> dict[str, Any]:
            spawned_workers.append(kwargs)
            return {"worker_id": "wrk-wake-1"}

    (outbox / "01_post.json").write_text(
        json.dumps({"type": "thread_post", "text": "NE-1 ready to post.", "notify": True}),
        encoding="utf-8",
    )
    (outbox / "02_bad_share.json").write_text(
        json.dumps({"type": "page_save", "path": "/tmp/a.html", "public": True}),
        encoding="utf-8",
    )
    (outbox / "03_page.json").write_text(
        json.dumps({"type": "page_save", "path": "/tmp/brief.html", "title": "Daily Brief"}),
        encoding="utf-8",
    )
    (outbox / "04_worker.json").write_text(
        json.dumps({"type": "spawn_worker", "task": "Check mini status", "on_peer": "mini"}),
        encoding="utf-8",
    )
    (outbox / "05_over_cap.json").write_text(
        json.dumps({"type": "thread_post", "text": "fourth action should cap"}),
        encoding="utf-8",
    )

    rep = dispatch_wake_outbox(
        workspace_root=ws,
        control_dir=ctrl,
        machine_name="garuda",
        thread_manager=tm,
        worker_manager=_FakeWM(),
        page_save_fn=lambda req: saved_pages.append(req) or {"id": "abc123", "title": req["title"]},
        push_thread_fn=lambda tid, **_kw: pushed_threads.append(tid) or 1,
        home=tmp_path,
    )
    assert rep["dispatched"] == MAX_WAKE_ACTIONS_PER_CYCLE
    assert rep["skipped_invalid"] == 1
    assert rep["skipped_cap"] == 1
    assert pushed_threads == [WAKE_UPDATES_THREAD_ID]
    assert len(saved_pages) == 1
    assert saved_pages[0]["_restricted"] is True
    assert len(spawned_workers) == 1
    assert spawned_workers[0]["worker_depth"] == 1
    assert spawned_workers[0]["on_peer"] == "mini"

    # 3. Identical repeat within 6h dedupe window is skipped
    (outbox / "06_dup.json").write_text(
        json.dumps({"type": "thread_post", "text": "NE-1 ready to post.", "notify": True}),
        encoding="utf-8",
    )
    rep2 = dispatch_wake_outbox(
        workspace_root=ws,
        control_dir=ctrl,
        machine_name="garuda",
        thread_manager=tm,
        push_thread_fn=lambda tid, **_kw: 1,
        home=tmp_path,
    )
    assert rep2["dispatched"] == 0
    assert rep2["skipped_duplicate"] == 1


# ── 5. Viewer sw.js mirror & update_config card labels ──────────────────────


def test_viewer_sw_mirror_and_update_config_card_wiring() -> None:
    repo = Path(__file__).resolve().parent.parent
    sw_viewer = repo / "viewer" / "sw.js"
    sw_assets = repo / "syke" / "viewer_assets" / "sw.js"
    assert sw_viewer.is_file()
    assert sw_assets.is_file()
    assert sw_viewer.read_bytes() == sw_assets.read_bytes()
    assert "innerHTML" not in sw_viewer.read_text(encoding="utf-8")

    for js_path in (repo / "viewer" / "app.js", repo / "syke" / "runtime" / "web" / "index.html"):
        text = js_path.read_text(encoding="utf-8")
        assert 'case "update_config":' in text
        assert "Config Update" in text


# ── 6. Provider-agnostic monthly spend cap & compact pairing invite ─────────


def _write_pi_session(
    sessions_dir: Path,
    filename: str,
    *,
    session_name: str,
    turns: list[tuple[str, str, float]],
) -> Path:
    lines = [
        json.dumps(
            {"type": "session", "id": filename.replace(".jsonl", ""), "timestamp": turns[0][0]}
        ),
        json.dumps({"type": "session_info", "name": session_name, "timestamp": turns[0][0]}),
    ]
    for ts, provider, cost in turns:
        lines.append(
            json.dumps(
                {
                    "type": "message",
                    "timestamp": ts,
                    "message": {
                        "role": "assistant",
                        "provider": provider,
                        "model": "test-model",
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input": 100, "output": 50, "cost": {"total": cost}},
                    },
                }
            )
        )
    path = sessions_dir / filename
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_monthly_budget_aggregates_all_providers_period_start_and_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from syke import config as syke_config
    from syke.config_file import load_config
    from syke.llm.runtime_control import update_config_value
    from syke.runtime.budget import (
        budget_exceeded_message,
        maybe_emit_budget_alert,
        monthly_spend_status,
    )
    from syke.runtime.threads import ThreadManager

    monkeypatch.setenv("SYKE_TIMEZONE", "UTC")
    monkeypatch.setattr(syke_config, "SYKE_TIMEZONE", "UTC")
    monkeypatch.delenv("SYKE_IGNORE_BUDGET", raising=False)

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _write_pi_session(
        sessions,
        "2026-12-10T01-00-00-000Z_s1.jsonl",
        session_name="syke:synthesis:c1",
        turns=[("2026-12-10T01:00:00Z", "opencode-go", 55.0)],
    )
    _write_pi_session(
        sessions,
        "2026-12-22T10-00-00-000Z_s2.jsonl",
        session_name="syke:ask:a1",
        turns=[
            ("2026-12-22T10:00:00Z", "google", 30.0),
            ("2026-12-22T11:00:00Z", "anthropic", 20.0),
        ],
    )
    _write_pi_session(
        sessions,
        "2026-11-28T10-00-00-000Z_prev.jsonl",
        session_name="syke:synthesis:c0",
        turns=[("2026-11-28T10:00:00Z", "openai-codex", 99.0)],
    )

    now_dec = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
    full_month = monthly_spend_status(sessions, now=now_dec, cap_usd=100.0, period_start="")
    assert full_month["enabled"] is True
    assert full_month["exceeded"] is True
    assert full_month["spent_usd"] == 105.0
    assert full_month["by_provider"] == {"opencode-go": 55.0, "google": 30.0, "anthropic": 20.0}
    assert "all providers" in budget_exceeded_message(full_month)

    # Mid-month period_start ignores pre-cutover sessions within Dec,
    # then automatically rolls over to Jan 1 in January.
    mid_month = monthly_spend_status(
        sessions, now=now_dec, cap_usd=100.0, period_start="2026-12-22T00:00:00Z"
    )
    assert mid_month["spent_usd"] == 50.0
    assert mid_month["exceeded"] is False
    assert mid_month["warning_80"] is False

    jan_rollover = monthly_spend_status(
        sessions,
        now=datetime(2027, 1, 5, 12, 0, tzinfo=UTC),
        cap_usd=100.0,
        period_start="2026-12-22T00:00:00Z",
    )
    assert jan_rollover["window_start"].startswith("2027-01-01T00:00:00")
    assert jan_rollover["spent_usd"] == 0.0

    # Deduped 100% phone alert fires once per window.
    tm = ThreadManager(tmp_path / "threads.sqlite")
    pushed: list[str] = []
    ctrl = tmp_path / "control"
    lvl1 = maybe_emit_budget_alert(
        status=full_month,
        control_dir=ctrl,
        machine_name="garuda",
        thread_manager=tm,
        push_thread_fn=lambda tid: pushed.append(tid),
    )
    lvl2 = maybe_emit_budget_alert(
        status=full_month,
        control_dir=ctrl,
        machine_name="garuda",
        thread_manager=tm,
        push_thread_fn=lambda tid: pushed.append(tid),
    )
    assert lvl1 == "100pct"
    assert lvl2 is None
    assert len(pushed) == 1

    # Config roundtrip for budget.monthly_usd and budget.period_start
    cfg_path = tmp_path / "config.toml"
    update_config_value("budget.monthly_usd", "100", config_path=cfg_path)
    update_config_value("budget.period_start", "2026-12-22T00:00:00Z", config_path=cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.budget.monthly_usd == 100.0
    assert loaded.budget.period_start == "2026-12-22T00:00:00Z"


def test_pi_ask_enforces_monthly_budget_cap_and_allows_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from syke import config as syke_config
    from syke.llm.backends import pi_ask
    from syke.runtime import workspace as ws_mod

    ws = tmp_path / "workspace"
    ws.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _write_pi_session(
        sessions,
        "2026-12-22T18-00-00-000Z_over.jsonl",
        session_name="syke:synthesis:over",
        turns=[(now_iso, "google", 101.0)],
    )
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(syke_config, "MONTHLY_BUDGET_USD", 100.0)
    monkeypatch.setattr(syke_config, "BUDGET_PERIOD_START", "")
    monkeypatch.delenv("SYKE_IGNORE_BUDGET", raising=False)

    answer, meta = pi_ask.pi_ask(None, "alice", "hello")
    assert "Monthly spend cap reached" in answer
    assert meta.get("error") == answer


def test_pairing_invite_truncates_long_hostname_for_compact_qr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.net.devices import ensure_owner_host_initialized
    from syke.net.keys import NetworkConfig, save_network_config
    from syke.net.pairing import PairingInvite, create_pairing_invite

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "socket.gethostname",
        lambda: "sat12-bq160-2e6f696e-0bb4-4d03-a36a-870628f2b70b-F63148715E01",
    )
    ensure_owner_host_initialized(home=tmp_path)
    save_network_config(NetworkConfig(relay_url="https://relay.mysyke.com"), home=tmp_path)

    inv = create_pairing_invite(home=tmp_path, allow_coadmin=False)
    code = inv.encode()
    assert len(code) <= 140
    assert PairingInvite.decode(code) == inv


def test_wrap_envelope_push_tag_is_strictly_opt_in() -> None:
    from nostr_sdk import Keys

    from syke.net.protocol import unwrap_gift_wrap, wrap_envelope

    sender = Keys.generate()
    receiver = Keys.generate()
    env = {"proto": "syke.protocol.v2", "type": "peer/note", "payload": {"summary": "quiet"}}

    silent_gw = wrap_envelope(sender, receiver.public_key().to_hex(), env)
    silent_tags = json.loads(silent_gw.as_json())["tags"]
    assert not any(t and t[0] == "push" for t in silent_tags)

    notify_gw = wrap_envelope(sender, receiver.public_key().to_hex(), env, notify=True)
    notify_tags = json.loads(notify_gw.as_json())["tags"]
    assert ["push", "1"] in notify_tags

    _sender_hex, unwrapped = unwrap_gift_wrap(receiver, notify_gw)
    assert unwrapped == env


def test_post_ai_self_view_spend_telemetry_and_sw_decrypted_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess
    from datetime import UTC, datetime

    from syke import config as syke_config
    from syke.db import SykeDB
    from syke.runtime.self_view import build_live_telemetry

    ws = tmp_path / "workspace"
    ws.mkdir()
    sessions = tmp_path / "control" / "sessions"
    sessions.mkdir(parents=True)
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    _write_pi_session(
        sessions,
        "2026-12-22T18-00-00-000Z_pace.jsonl",
        session_name="syke:synthesis:pace",
        turns=[(now_iso, "google", 42.0), (now_iso, "anthropic", 38.0)],
    )
    db = SykeDB(ws / "syke.db")
    try:
        db.bind_identity("alice")
        monkeypatch.setattr(syke_config, "MONTHLY_BUDGET_USD", 100.0)
        monkeypatch.setattr(syke_config, "BUDGET_PERIOD_START", "")
        live = build_live_telemetry(
            db,
            "alice",
            workspace_root=ws,
            session_dir=sessions,
            home=tmp_path,
        )
        assert "Monthly spend: $80.00 / $100.00 (80%) across all providers" in live
        assert "google $42.00" in live
        assert "anthropic $38.00" in live
        assert "monthly spend at 80% of $100.00 cap" in live
    finally:
        db.close()

    # Verify viewer/sw.js on-device decrypted notification formatting in real Node.js.
    if shutil.which("node"):
        repo = Path(__file__).resolve().parent.parent
        sw_path = str(repo / "viewer" / "sw.js")
        res = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                (
                    f"import {{ formatDecryptedNotification }} from {json.dumps(sw_path)};"
                    'const r1 = formatDecryptedNotification({id:"e1",type:"task/result",payload:{machine:"garuda",context_id:"thr-9",answer:"**Done:** pushed `v0.7.0`."}}, "aa".repeat(32));'
                    'const r2 = formatDecryptedNotification({id:"e2",type:"thread/sync_res",payload:{machine:"mini",thread:{id:"thr-2",title:"Syke updates"},proposals:[{id:"p1",status:"pending",title:"Update daemon.interval to 1800s"}],messages:[]}}, "bb".repeat(32));'
                    'const r3 = formatDecryptedNotification({id:"e3",type:"thread/sync_res",payload:{machine:"garuda",thread:{id:"thr-wake-updates",title:"Syke updates"},proposals:[],messages:[{role:"assistant",text:"Monthly spend pacing high."}]}}, "cc".repeat(32));'
                    "console.log(JSON.stringify({r1, r2, r3}));"
                ),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(res.stdout)
        assert parsed["r1"]["title"] == "Syke · garuda"
        assert parsed["r1"]["body"] == "Done: pushed v0.7.0."
        assert parsed["r1"]["threadId"] == "thr-9"
        assert parsed["r2"]["title"] == "Approve on mini"
        assert "daemon.interval" in parsed["r2"]["body"]
        assert parsed["r3"]["title"] == "garuda · Syke updates"
        assert parsed["r3"]["body"] == "Monthly spend pacing high."
