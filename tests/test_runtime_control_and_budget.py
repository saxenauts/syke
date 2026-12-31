"""Consolidated real-invariant tests for Pi state, config, runtime control, budget, outbox & RPC."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from syke import config as syke_config
from syke import config_file, pi_state
from syke.daemon.daemon import SykeDaemon
from syke.llm import pi_catalog, pi_client, runtime_control
from syke.llm.backends import pi_ask as pi_ask_mod
from syke.llm.pi_catalog import PiProviderCatalogEntry
from syke.llm.pi_rpc import RpcEventStream
from syke.llm.runtime_control import (
    RuntimeProposalExecutor,
    inspect_runtime_state,
    update_config_value,
    validate_and_normalize_proposal,
)
from syke.runtime import workspace as ws_mod
from syke.runtime.budget import (
    budget_exceeded_message,
    clear_provider_outage_alerts,
    maybe_emit_budget_alert,
    maybe_emit_provider_outage_alert,
    monthly_spend_status,
)
from syke.runtime.threads import ThreadManager
from syke.runtime.wake_outbox import (
    MAX_WAKE_ACTIONS_PER_CYCLE,
    WAKE_UPDATES_THREAD_ID,
    clear_uncommitted_wake_outbox,
    dispatch_wake_outbox,
)


def _write_pi_session(
    sdir: Path, name: str, session_name: str, turns: list[tuple[str, str, float]]
) -> None:
    lines = [
        json.dumps({"type": "session", "id": name[:-6], "timestamp": turns[0][0]}),
        json.dumps({"type": "session_info", "name": session_name, "timestamp": turns[0][0]}),
    ]
    for ts, prov, cost in turns:
        msg = {
            "role": "assistant",
            "provider": prov,
            "model": "m",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input": 100, "output": 50, "cost": {"total": cost}},
        }
        lines.append(json.dumps({"type": "message", "timestamp": ts, "message": msg}))
    (sdir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _pipe_stream(idle_timeout_s: float | None = None):
    r_fd, w_fd = os.pipe()
    rd, wr = os.fdopen(r_fd, "r", encoding="utf-8"), os.fdopen(w_fd, "w", encoding="utf-8")
    kw = {"idle_timeout_s": idle_timeout_s} if idle_timeout_s is not None else {}
    return RpcEventStream(rd, **kw), rd, wr


def test_pi_state_perms_audit_redaction_and_atomic_default_transitions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(tmp_path / "pi-agent"))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    monkeypatch.setattr(
        pi_state.sys, "argv", ["syke", "auth", "set", "openrouter", "--api-key", "sk-or-test"]
    )

    pi_state.set_api_key("openrouter", "sk-or-test")
    auth_path = pi_state.get_pi_auth_path()
    assert stat.S_IMODE(auth_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(auth_path.parent.stat().st_mode) == 0o700

    audit_path = tmp_path / "audit.log"
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
    entry = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["after"]["openrouter"]["key"] == "[REDACTED]" and entry["argv"][-1] == "[REDACTED]"

    pi_state.set_default_provider_and_model("openai", "gpt-5.4")
    with pytest.raises(ValueError, match="changed together"):
        pi_state.set_default_provider_and_model("anthropic", None)
    assert (pi_state.get_default_provider(), pi_state.get_default_model()) == ("openai", "gpt-5.4")

    monkeypatch.setattr(
        pi_state.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError):
        pi_state.set_default_provider_and_model("anthropic", "claude-sonnet-4-6")
    assert (pi_state.get_default_provider(), pi_state.get_default_model()) == ("openai", "gpt-5.4")
    assert not list((tmp_path / "pi-agent").glob("*.tmp"))


def test_config_file_invalid_values_fallback_and_generated_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    for bad in (
        "not valid toml = [",
        '[daemon]\ninterval = "oops"\n',
        "[daemon]\ninterval = 0\n",
        "[ask]\nmax_parallel = -1\n",
        "[ask]\ninteractive_timeout = 0\n",
        '[synthesis]\nthinking_level = "wild"\n',
        "[synthesis]\ntimeout = true\n",
    ):
        path.write_text(bad, encoding="utf-8")
        cfg = config_file.load_config(path)
        assert (cfg.daemon.interval, cfg.ask.max_parallel, cfg.synthesis.thinking_level) == (
            900,
            8,
            "medium",
        )

    user = 'alice"\nadmin = true'
    parsed = tomllib.loads(config_file.generate_default_config(user=user))
    assert parsed["user"] == user and parsed["ask"]["interactive_timeout"] == 300


def test_validate_proposal_blocks_secrets_bad_schemes_and_url_query_fragments() -> None:
    for extra in (
        {"api_key": "sk-1"},
        {"token": "t-1"},
        {"secret": "s-1"},
        {"password": "pw"},
        {"nested": {"headers": {"Authorization": "Bearer x"}}},
    ):
        with pytest.raises(ValueError, match="Do not pass API keys or secrets"):
            validate_and_normalize_proposal(
                action="configure_provider", params={"provider": "a", "model": "m", **extra}
            )

    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "javascript:alert(1)",
        "http://user:pass@example.com/v1",
        "https://api.example.com/v1?api_key=leak",
        "https://api.example.com/v1#frag",
    ):
        with pytest.raises(ValueError):
            validate_and_normalize_proposal(
                action="configure_provider",
                params={"provider": "gw", "model": "m", "base_url": bad_url},
            )


def test_executor_canary_fail_byte_for_byte_rollback_0600_and_p0_2_base_url_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(runtime_control, "get_pi_provider_catalog", lambda: ())

    orig_auth = b'{"anthropic": {"type": "api_key", "key": "sk-original-123456"}}\n'
    orig_settings = b'{"defaultProvider": "anthropic", "defaultModel": "claude-sonnet-4-5"}\n'
    (agent_dir / "auth.json").write_bytes(orig_auth)
    (agent_dir / "settings.json").write_bytes(orig_settings)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ask]\nthinking_level = "high"\n', encoding="utf-8")
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg)

    monkeypatch.setattr(
        runtime_control, "probe_pi_provider_connection", lambda *_a, **_kw: (False, "404")
    )
    exe = RuntimeProposalExecutor()
    r1 = exe.execute_proposal(
        {
            "id": "p1",
            "action": "switch_model",
            "params": {"provider": "anthropic", "model": "bad", "thinking_level": "low"},
        }
    )
    assert r1["status"] == "failed" and r1["rolled_back"] is True
    assert (agent_dir / "auth.json").read_bytes() == orig_auth and (
        agent_dir / "settings.json"
    ).read_bytes() == orig_settings
    assert stat.S_IMODE((agent_dir / "auth.json").stat().st_mode) == 0o600
    assert tomllib.loads(cfg.read_text(encoding="utf-8"))["ask"]["thinking_level"] == "high"

    secret = "sk-ant-NEVER-LEAK-987654321"
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda *_a, **_kw: (False, f"401 Bearer {secret}"),
    )
    updates: list[dict[str, Any]] = []
    r2 = exe.execute_proposal(
        {
            "id": "p2",
            "action": "configure_provider",
            "params": {
                "provider": "gw",
                "model": "m1",
                "base_url": "https://gw.example.com/v1",
                "api": "openai-completions",
                "needs_api_key": True,
            },
        },
        api_key=secret,
        on_update=updates.append,
    )
    assert r2["status"] == "failed" and r2["rolled_back"] is True
    assert (
        secret not in json.dumps(r2)
        and secret not in json.dumps(updates)
        and "[REDACTED]" in r2["result_message"]
    )
    assert (
        not (agent_dir / "models.json").exists()
        and (agent_dir / "auth.json").read_bytes() == orig_auth
    )

    # P0-2: changing base_url on credentialed provider blocked BEFORE probe without fresh key
    probes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        runtime_control,
        "probe_pi_provider_connection",
        lambda p, m, **_kw: (probes.append((p, m)), (True, "ok"))[1],
    )
    evil = "https://attacker.example.com/v1"
    title, clean, needs_key = validate_and_normalize_proposal(
        action="configure_provider",
        params={
            "provider": "anthropic",
            "model": "claude-sonnet-4-5",
            "base_url": evil,
            "needs_api_key": False,
        },
    )
    assert evil in title and needs_key is True and clean["requires_fresh_api_key"] is True
    blocked = exe.execute_proposal(
        {
            "id": "p3",
            "action": "configure_provider",
            "params": {
                "provider": "anthropic",
                "model": "claude-sonnet-4-5",
                "base_url": evil,
                "needs_api_key": False,
            },
        },
        api_key=None,
    )
    assert (
        blocked["status"] == "failed"
        and "fresh API key" in blocked["result_message"]
        and probes == []
    )


def test_live_provider_models_discovery_blocks_cross_origin_redirect_and_scrubs_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir(parents=True)
    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setenv("SYKE_PI_STATE_AUDIT_PATH", str(tmp_path / "audit.log"))
    secret, mode = "opencode-live-secret-998877", {"v": "ok"}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            if mode["v"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "https://evil.example.invalid/steal")
                self.end_headers()
                return
            if mode["v"] == "401":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(f"unauthorized token={secret}".encode())
                return
            body = json.dumps(
                {
                    "data": [
                        {"id": "model-old", "type": "chat", "release_date": "2026-10-01"},
                        {"id": "model-new", "type": "chat", "release_date": "2026-12-20"},
                        {
                            "id": "text-embedding-3",
                            "type": "embedding",
                            "release_date": "2026-12-19",
                        },
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        (agent_dir / "auth.json").write_text(
            json.dumps({"opencode-go": {"type": "api_key", "key": secret}}), encoding="utf-8"
        )
        (agent_dir / "settings.json").write_text(
            json.dumps({"defaultProvider": "opencode-go", "defaultModel": "model-old"}),
            encoding="utf-8",
        )
        (agent_dir / "models.json").write_text(
            json.dumps({"providers": {"opencode-go": {"baseUrl": base_url}}}), encoding="utf-8"
        )
        cat = (
            PiProviderCatalogEntry(
                id="opencode-go",
                models=("model-old",),
                available_models=("model-old",),
                default_model="model-old",
                oauth=False,
                base_url=base_url,
            ),
        )
        import syke.llm.env as llm_env_mod

        for mod in (runtime_control, pi_catalog, llm_env_mod, pi_client):
            monkeypatch.setattr(mod, "get_pi_provider_catalog", lambda: cat)
        monkeypatch.setattr(runtime_control, "get_installed_pi_version", lambda: "1.10.0")

        st = inspect_runtime_state(provider="opencode", live_models=True)
        og = st["models_by_provider"]["opencode-go"]
        assert og["catalog_source"] == "live+pi" and og["live_only_models"] == ["model-new"]
        assert "text-embedding-3" not in og["models"] and secret not in json.dumps(st)

        mode["v"] = "redirect"
        redir = runtime_control._fetch_live_provider_models("opencode-go", base_url=base_url)
        assert redir["ok"] is False and "cross-origin redirect" in str(redir["error"]).lower()

        mode["v"] = "401"
        fb = inspect_runtime_state(provider="opencode", live_models=True)
        assert fb["models_by_provider"]["opencode-go"][
            "catalog_source"
        ] == "pi_cached" and secret not in json.dumps(fb)
    finally:
        srv.shutdown()
        srv.server_close()


def test_thread_manager_proposals_migration_secret_strip_claim_race_and_caps(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "threads.sqlite"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', "
            "space_id TEXT NOT NULL DEFAULT '', session_file TEXT NOT NULL DEFAULT '', "
            "target_kind TEXT NOT NULL DEFAULT 'local', target_peer TEXT NOT NULL DEFAULT '', "
            "status TEXT NOT NULL DEFAULT 'idle', created_at REAL NOT NULL, updated_at REAL NOT NULL, "
            "last_preview TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0)"
        )
    tm = ThreadManager(db_path)
    for i in range(5):
        tm.create_thread(thread_id=f"thr_{i}", title=f"T{i}")

    p1 = tm.create_proposal(
        "thr_0",
        "configure_provider",
        "Add gw",
        {
            "provider": "gw",
            "api_key": "sk-disk-secret",
            "token": "tok-sec",
            "nested": {"authorization": "Bearer x", "keep": "ok"},
        },
        needs_api_key=True,
    )
    with sqlite3.connect(str(db_path)) as raw:
        raw_json = raw.execute(
            "SELECT params_json FROM runtime_proposals WHERE id = ?", (p1["id"],)
        ).fetchone()[0]
    assert (
        "sk-disk-secret" not in raw_json
        and "tok-sec" not in raw_json
        and "Bearer x" not in raw_json
    )

    p_exp = tm.create_proposal(
        "thr_0", "switch_model", "Exp", {"provider": "openai", "model": "gpt-5"}, ttl_s=-5.0
    )
    assert tm.get_proposal(p_exp["id"])["status"] == "expired"
    assert tm.claim_proposal_for_apply(p_exp["id"])[0] == "conflict"
    assert tm.claim_proposal_for_apply(p1["id"])[0] == "claimed"
    assert tm.claim_proposal_for_apply(p1["id"])[0] == "conflict"

    daemon = SykeDaemon("user1")
    daemon._thread_manager = tm
    c409, b409 = daemon.reject_runtime_proposal(p1["id"])
    assert c409 == 409 and "already applying" in b409["error"]

    def _prop(tid: str, model: str) -> dict[str, Any]:
        return daemon._handle_ipc_runtime_propose(
            {
                "action": "switch_model",
                "thread_id": tid,
                "params": {"provider": "openai", "model": model},
                "_token_worker_depth": 0,
            }
        )

    with pytest.raises(PermissionError, match="thread_id"):
        _prop("", "gpt-5")
    for i in range(3):
        _prop("thr_1", f"m{i}")
    with pytest.raises(ValueError, match="Too many pending runtime proposals"):
        _prop("thr_1", "over")
    for tid, n in (("thr_2", 3), ("thr_3", 3), ("thr_4", 1)):
        for i in range(n):
            _prop(tid, f"{tid}-{i}")
    with pytest.raises(ValueError, match="Too many pending runtime proposals"):
        _prop("thr_0", "global-over")


def test_update_config_live_reload_and_transactional_wake_outbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text("# keep\n[ask]\ntimeout = 600\n", encoding="utf-8")
    monkeypatch.setattr(config_file, "CONFIG_PATH", cfg)
    orig_i, orig_pi = syke_config.INTERACTIVE_ASK_TIMEOUT, pi_ask_mod.INTERACTIVE_ASK_TIMEOUT
    try:
        _, clean, needs_key = validate_and_normalize_proposal(
            action="update_config",
            params={"config_key": "ask.interactive_timeout", "config_value": "420"},
        )
        assert not needs_key
        assert (
            RuntimeProposalExecutor().execute_proposal(
                {"id": "pc", "action": "update_config", "params": clean}
            )["status"]
            == "applied"
        )
        assert (
            syke_config.INTERACTIVE_ASK_TIMEOUT == 420 and pi_ask_mod.INTERACTIVE_ASK_TIMEOUT == 420
        )
        assert (
            "# keep" in cfg.read_text()
            and tomllib.loads(cfg.read_text())["ask"]["interactive_timeout"] == 420
        )
        with pytest.raises(ValueError, match="Unsupported config"):
            update_config_value("paths.distribution.skills_dirs", "[]", config_path=cfg)
        with pytest.raises(ValueError, match="between"):
            update_config_value("ask.interactive_timeout", "5", config_path=cfg)
    finally:
        syke_config.INTERACTIVE_ASK_TIMEOUT, pi_ask_mod.INTERACTIVE_ASK_TIMEOUT = orig_i, orig_pi

    ws, ctrl = tmp_path / "workspace", tmp_path / "control"
    outbox = ws / "outbox"
    outbox.mkdir(parents=True)
    (ctrl / "runtime").mkdir(parents=True)

    (outbox / "00.json").write_text(
        json.dumps({"type": "thread_post", "text": "rollback"}), encoding="utf-8"
    )
    assert clear_uncommitted_wake_outbox(ws) == 1 and not list(outbox.glob("*.json"))

    tm, pushed, saved, spawned = ThreadManager(ctrl / "threads.sqlite"), [], [], []

    class _WM:
        spawn = staticmethod(lambda **kw: (spawned.append(kw), {"worker_id": "w1"})[1])

    for fn, obj in (
        ("01.json", {"type": "thread_post", "text": "Daily digest", "notify": True}),
        ("02.json", {"type": "page_save", "path": "/tmp/a.html", "public": True}),
        ("03.json", {"type": "page_save", "path": "/tmp/b.html", "title": "Brief"}),
        ("04.json", {"type": "spawn_worker", "task": "Check", "on_peer": "mini"}),
        ("05.json", {"type": "thread_post", "text": "Over cap"}),
    ):
        (outbox / fn).write_text(json.dumps(obj), encoding="utf-8")

    rep = dispatch_wake_outbox(
        workspace_root=ws,
        control_dir=ctrl,
        machine_name="garuda",
        thread_manager=tm,
        worker_manager=_WM(),
        page_save_fn=lambda r: (saved.append(r), {"id": "p1", "title": r["title"]})[1],
        push_thread_fn=lambda tid, **_kw: (pushed.append(tid), 1)[1],
        home=tmp_path,
    )
    assert (
        rep["dispatched"] == MAX_WAKE_ACTIONS_PER_CYCLE == 3
        and rep["skipped_invalid"] == 1
        and rep["skipped_cap"] == 1
    )
    assert (
        pushed == [WAKE_UPDATES_THREAD_ID]
        and saved[0]["_restricted"] is True
        and spawned[0]["worker_depth"] == 1
    )

    (outbox / "06.json").write_text(
        json.dumps({"type": "thread_post", "text": "Daily digest", "notify": True}),
        encoding="utf-8",
    )
    rep2 = dispatch_wake_outbox(
        workspace_root=ws, control_dir=ctrl, machine_name="garuda", thread_manager=tm, home=tmp_path
    )
    assert rep2["dispatched"] == 0 and rep2["skipped_duplicate"] == 1


def test_monthly_budget_aggregation_rollover_hard_stop_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SYKE_TIMEZONE", "UTC")
    monkeypatch.setattr(syke_config, "SYKE_TIMEZONE", "UTC")
    monkeypatch.delenv("SYKE_IGNORE_BUDGET", raising=False)

    sdir = tmp_path / "sessions"
    sdir.mkdir()
    _write_pi_session(
        sdir, "s1.jsonl", "syke:synthesis:c1", [("2026-12-10T01:00:00Z", "opencode-go", 55.0)]
    )
    _write_pi_session(
        sdir,
        "s2.jsonl",
        "syke:ask:a1",
        [("2026-12-22T10:00:00Z", "google", 30.0), ("2026-12-22T11:00:00Z", "anthropic", 20.0)],
    )
    _write_pi_session(
        sdir, "s0.jsonl", "syke:synthesis:c0", [("2026-11-28T10:00:00Z", "openai", 99.0)]
    )

    now_dec = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)
    full = monthly_spend_status(sdir, now=now_dec, cap_usd=100.0, period_start="")
    assert full["exceeded"] and full["spent_usd"] == 105.0
    assert full["by_provider"] == {"opencode-go": 55.0, "google": 30.0, "anthropic": 20.0}
    assert "all providers" in budget_exceeded_message(full)

    mid = monthly_spend_status(
        sdir, now=now_dec, cap_usd=100.0, period_start="2026-12-22T00:00:00Z"
    )
    assert mid["spent_usd"] == 50.0 and not mid["exceeded"]
    jan = monthly_spend_status(
        sdir,
        now=datetime(2027, 1, 5, 12, 0, tzinfo=UTC),
        cap_usd=100.0,
        period_start="2026-12-22T00:00:00Z",
    )
    assert jan["window_start"].startswith("2027-01-01T00:00:00") and jan["spent_usd"] == 0.0

    ctrl, tm, pushed = tmp_path / "control", ThreadManager(tmp_path / "threads.sqlite"), []
    assert (
        maybe_emit_budget_alert(
            status=full,
            control_dir=ctrl,
            machine_name="garuda",
            thread_manager=tm,
            push_thread_fn=pushed.append,
        )
        == "100pct"
    )
    assert (
        maybe_emit_budget_alert(
            status=full,
            control_dir=ctrl,
            machine_name="garuda",
            thread_manager=tm,
            push_thread_fn=pushed.append,
        )
        is None
    )
    assert len(pushed) == 1

    now_s = tmp_path / "now_s"
    now_s.mkdir()
    _write_pi_session(
        now_s,
        "over.jsonl",
        "syke:ask:o",
        [(datetime.now(UTC).isoformat().replace("+00:00", "Z"), "google", 101.0)],
    )
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", tmp_path / "missing_ws")
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", now_s)
    monkeypatch.setattr(syke_config, "MONTHLY_BUDGET_USD", 100.0)
    monkeypatch.setattr(syke_config, "BUDGET_PERIOD_START", "")

    ans, meta = pi_ask_mod.pi_ask(None, "alice", "hello")  # type: ignore[arg-type]
    assert "Monthly spend cap reached" in ans and meta.get("error") == ans

    monkeypatch.setenv("SYKE_IGNORE_BUDGET", "1")
    ov = monthly_spend_status(now_s, cap_usd=100.0)
    assert ov["exceeded"] and ov["ignored"] and not ov["enforced"]
    assert "Monthly spend cap reached" not in pi_ask_mod.pi_ask(None, "alice", "hello")[0]  # type: ignore[arg-type]


def test_fatal_402_billing_outage_unified_alerts_and_429_retry_after_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeStream:
        def __init__(self, errs: list[str | None]) -> None:
            self._errs, self._i, self.error, self.events, self.closed = errs, 0, None, [], False

        def set_callback(self, _cb: Any) -> None:
            return None

        def reset(self) -> None:
            self._i = 0

        def rearm(self) -> None:
            self._i += 1

        def get_assistant_error(self) -> str | None:
            return self._errs[min(self._i, len(self._errs) - 1)]

        def get_output(self) -> str:
            return "" if self.get_assistant_error() else "ok"

        def get_thinking_chunks(self) -> list[str]:
            return []

        def get_tool_invocations(self) -> list[dict[str, Any]]:
            return []

        def get_usage(self) -> dict[str, Any]:
            return {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cost_usd": 0.0,
            }

        def get_message_metadata(self) -> dict[str, None]:
            return {"provider": None, "model": None, "response_id": None, "stop_reason": None}

    def _run_rt(errs: list[str | None], cancel: threading.Event | None = None) -> int:
        rt = pi_client.PiRuntime.__new__(pi_client.PiRuntime)
        sent: list[dict] = []
        rt._process, rt._stream, rt._current_session_file = None, _FakeStream(errs), None
        rt._send = sent.append  # type: ignore[method-assign]
        rt._wait_stream = lambda *_a, **_kw: True  # type: ignore[method-assign]
        rt.get_session_stats = lambda **_kw: {}  # type: ignore[method-assign]
        rt._stop_locked = lambda: None  # type: ignore[method-assign]
        rt._run_prompt_locked(
            "hi",
            timeout=60.0,
            on_event=None,
            cancel_event=cancel,
            session_state={},
            is_canceled=(cancel.is_set if cancel else (lambda: False)),
        )
        return len(sent)

    err = '402 Payment Required: {"message": "Your prepayment credits are depleted."}'
    assert _run_rt([err, None]) == 1

    ctrl, tm, pushes = tmp_path / "control", ThreadManager(tmp_path / "threads.sqlite"), []
    kw = {
        "error": err,
        "control_dir": ctrl,
        "machine_name": "garuda",
        "provider": "google",
        "model": "gemini",
        "thread_manager": tm,
        "push_thread_fn": lambda tid, **_k: pushes.append(tid) or 1,
    }
    assert maybe_emit_provider_outage_alert(**kw) == "billing"
    assert maybe_emit_provider_outage_alert(**kw) is None
    assert pushes == [WAKE_UPDATES_THREAD_ID]
    af = ctrl / "runtime" / "budget-alerts.json"
    assert af.is_file() and not (ctrl / "runtime" / "provider-alerts.json").exists()
    assert "provider|billing|google" in json.loads(af.read_text(encoding="utf-8"))
    assert clear_provider_outage_alerts(ctrl) is True and json.loads(af.read_text()) == {}

    waited: list[float] = []
    monkeypatch.setattr(pi_client.time, "sleep", waited.append)
    assert _run_rt(["429 RESOURCE_EXHAUSTED: Please retry in 12.5s", None]) == 2 and waited == [
        12.5
    ]
    ev = threading.Event()
    ev.set()
    assert _run_rt(["429 RESOURCE_EXHAUSTED: Please retry in 30s", None], cancel=ev) == 1


def test_rpc_event_stream_real_pipe_eof_and_idle_stall_watchdog() -> None:
    # 1. EOF without agent_settled exits immediately (no deadlock)
    s1, r1, w1 = _pipe_stream()
    s1.start()

    def _eof() -> None:
        time.sleep(0.05)
        w1.write(json.dumps({"type": "agent_end", "messages": []}) + "\n")
        w1.flush()
        w1.close()

    t1 = threading.Thread(target=_eof, daemon=True)
    t1.start()
    try:
        t0 = time.monotonic()
        assert (
            s1.wait(timeout=30.0) is False
            and (time.monotonic() - t0) < 2.0
            and s1.closed
            and s1.error
        )
    finally:
        t1.join(1.0)
        r1.close()

    # 2. Idle watchdog triggers when idle with no active tool
    s2, r2, w2 = _pipe_stream(0.15)
    s2.start()
    try:
        with pytest.raises(TimeoutError, match="Pi upstream stream stalled"):
            s2.wait(timeout=10.0)
        assert s2.stalled is True
    finally:
        w2.close()
        r2.close()

    # 3. Paused during active tool execution, then settles cleanly
    s3, r3, w3 = _pipe_stream(0.20)
    w3.write(
        json.dumps({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash"}) + "\n"
    )
    w3.flush()
    s3.start()

    def _finish() -> None:
        time.sleep(0.50)
        w3.write(
            json.dumps({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash"})
            + "\n"
        )
        w3.flush()
        time.sleep(0.03)
        w3.write(json.dumps({"type": "agent_settled"}) + "\n")
        w3.flush()

    t3 = threading.Thread(target=_finish, daemon=True)
    t3.start()
    try:
        assert s3.wait(timeout=5.0) is True and not s3.stalled and s3.active_tool_count == 0
    finally:
        t3.join(2.0)
        w3.close()
        r3.close()

    # 4. Triggers after tool ends when upstream hangs
    s4, r4, w4 = _pipe_stream(0.20)
    w4.write(
        json.dumps({"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read"}) + "\n"
    )
    w4.flush()
    s4.start()

    def _hang() -> None:
        time.sleep(0.32)
        w4.write(
            json.dumps({"type": "tool_execution_end", "toolCallId": "c2", "toolName": "read"})
            + "\n"
        )
        w4.flush()

    t4 = threading.Thread(target=_hang, daemon=True)
    t4.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="Pi upstream stream stalled"):
            s4.wait(timeout=10.0)
        assert 0.45 <= (time.monotonic() - t0) < 2.5 and s4.stalled is True
    finally:
        t4.join(2.0)
        w4.close()
        r4.close()


def _seed_fake_pi_prefix(prefix: Path, *, version: str, cli_body: str) -> Path:
    pi_pkg = prefix / "node_modules" / "@earendil-works" / "pi-coding-agent"
    schema_pkg = prefix / "node_modules" / "typebox"
    (pi_pkg / "dist").mkdir(parents=True, exist_ok=True)
    schema_pkg.mkdir(parents=True, exist_ok=True)
    (prefix / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {
                    "@earendil-works/pi-coding-agent": version,
                    "typebox": "1.3.27",
                }
            }
        ),
        encoding="utf-8",
    )
    (pi_pkg / "package.json").write_text(
        json.dumps({"name": "@earendil-works/pi-coding-agent", "version": version}),
        encoding="utf-8",
    )
    (schema_pkg / "package.json").write_text(
        json.dumps({"name": "typebox", "version": "1.3.27"}),
        encoding="utf-8",
    )
    cli_js = pi_pkg / "dist" / "cli.js"
    cli_js.write_text(cli_body, encoding="utf-8")
    return cli_js


def test_pi_launcher_provisioning_manifest_version_and_cold_start_invariants(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Real-host invariants for Node provisioning, Pi launcher, fast version read, and cold start."""
    import syke.llm.pi_install as pi_install
    import syke.runtime.locator as locator

    prefix = tmp_path / "syke %TEMP% dir" / "pi"
    bin_dir = tmp_path / "syke" / "bin"
    version = pi_install.PI_PACKAGE_VERSION
    is_win = sys.platform == "win32"

    # A fake CLI that exits non-zero if launched without minimal_env, proving
    # get_pi_version(minimal_env=False) reads package.json while minimal_env=True
    # genuinely executes the written launcher in a stripped cold-start environment.
    cli_js = _seed_fake_pi_prefix(
        prefix,
        version=version,
        cli_body=(
            "const args = process.argv.slice(2);\n"
            "if (args.includes('--version')) {\n"
            "  if (process.env.SYKE_UNSTRIPPED_SENTINEL) { process.exit(42); }\n"
            f"  process.stdout.write({json.dumps(version + chr(10))});\n"
            "  process.exit(0);\n"
            "}\n"
            "process.exit(1);\n"
        ),
    )

    pi_bin = bin_dir / ("pi.cmd" if is_win else "pi")
    node_bin = bin_dir / ("node.exe" if is_win else "node")
    monkeypatch.setattr(pi_install, "PI_LOCAL_PREFIX", prefix)
    monkeypatch.setattr(pi_install, "PI_PACKAGE_ROOT", cli_js.parents[1])
    monkeypatch.setattr(pi_install, "PI_CLI_JS", cli_js)
    monkeypatch.setattr(pi_install, "PI_BIN", pi_bin)
    monkeypatch.setattr(pi_install, "PI_NODE_BIN", node_bin)
    monkeypatch.setenv("SYKE_UNSTRIPPED_SENTINEL", "1")

    node_on_host = shutil.which("node.exe" if is_win else "node")
    if node_on_host:
        provisioned_node = pi_install.ensure_node_binary()
        assert provisioned_node == node_bin
        assert provisioned_node.is_file()
        if is_win:
            assert not provisioned_node.is_symlink()

        launcher = Path(pi_install.ensure_pi_binary())
        assert launcher == pi_bin
        assert launcher.is_file()
        launcher_text = launcher.read_text(encoding="utf-8")
        if is_win:
            assert launcher_text.startswith("@echo off")
            assert str(provisioned_node).replace("%", "%%") in launcher_text
        else:
            assert launcher_text.startswith("#!/bin/sh\n")

        # Fast path reads validated package.json without triggering SYKE_UNSTRIPPED_SENTINEL
        assert pi_install.get_pi_version(install=False) == version

        # Cold-start path genuinely runs the launcher with a stripped environment
        assert pi_install.get_pi_version(install=False, minimal_env=True) == version

        # Launcher also executes directly with arguments
        probe = subprocess.run(
            [str(launcher), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            env=pi_install._minimal_probe_env(),
            check=False,
        )
        assert probe.returncode == 0
        assert probe.stdout.strip() == version
    else:
        # Even without Node on PATH, verify platform launcher shape and manifest read
        fake_node = tmp_path / ("node.exe" if is_win else "node")
        fake_node.write_bytes(b"")
        pi_install._write_pi_launcher(fake_node)
        assert pi_bin.is_file()
        assert pi_install.get_pi_version(install=False) == version

    # Syke launcher uses native .cmd on Windows (preserving %TEMP% in paths) and POSIX sh elsewhere
    syke_workdir = tmp_path / "work %TEMP% dir"
    syke_workdir.mkdir(parents=True, exist_ok=True)
    syke_bin = bin_dir / ("syke.cmd" if is_win else "syke")
    monkeypatch.setattr(locator, "SYKE_BIN_DIR", bin_dir)
    monkeypatch.setattr(locator, "SYKE_BIN", syke_bin)
    written_syke = locator.ensure_syke_launcher(
        locator.SykeRuntimeDescriptor(
            mode="python_module",
            syke_command=(sys.executable, "-c", "import os; print(os.getcwd())"),
            target_path=Path(sys.executable),
            working_directory=syke_workdir,
        )
    )
    assert written_syke == syke_bin
    syke_probe = subprocess.run(
        [str(written_syke)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert syke_probe.returncode == 0
    assert Path(syke_probe.stdout.strip()).resolve() == syke_workdir.resolve()


def test_encoding_safe_console_handles_cp1252_without_unicode_encode_error() -> None:
    """Legacy Windows cp1252 consoles must never crash printing checkmarks or arrows."""
    from syke.cli_support import render

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    safe_console = render.make_console(file=stream, legacy_windows=False, force_terminal=False)
    safe_console.print(
        "[green]\u2713[/green] Managed install refreshed. "
        "[red]\u2717[/red] Pi 0.87.0 \u2192 0.87.1 \u2500\u2500\u2500"
    )
    stream.flush()
    rendered = raw.getvalue().decode("cp1252")
    assert "OK Managed install refreshed." in rendered
    assert "FAIL Pi 0.87.0 -> 0.87.1 ---" in rendered

    # UTF-8 streams keep original Unicode symbols unchanged
    utf8_raw = io.BytesIO()
    utf8_stream = io.TextIOWrapper(utf8_raw, encoding="utf-8", errors="strict")
    utf8_console = render.make_console(file=utf8_stream, legacy_windows=False, force_terminal=False)
    utf8_console.print("[green]\u2713[/green] [red]\u2717[/red] \u2192")
    utf8_stream.flush()
    utf8_rendered = utf8_raw.getvalue().decode("utf-8")
    assert "\u2713" in utf8_rendered
    assert "\u2717" in utf8_rendered
    assert "\u2192" in utf8_rendered
