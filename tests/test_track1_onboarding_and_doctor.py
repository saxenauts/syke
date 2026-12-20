"""Zero-context onboarding, doctor honesty, pairing, page open boundary and hooks tests."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from nostr_sdk import LocalRelay, uniffi_set_event_loop

from syke.cli_support.doctor import build_doctor_payload, render_doctor_payload
from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED
from syke.config import user_control_dir
from syke.control import admit_record, write_receipt
from syke.daemon.metrics import run_health_check
from syke.distribution.context_files import (
    _get_skill_content,
    capability_target_paths,
    install_skill,
)
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import cli
from syke.health import _assess_staleness, memex_health, signals
from syke.memory.memex import update_memex
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import (
    NetworkConfig,
    load_network_config,
    load_or_create_owner_identity,
    save_network_config,
)
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import (
    PairingInvite,
    create_pairing_invite,
    host_wait_and_approve,
    joiner_request_and_finish,
)
from syke.net.peer_state import PeerStateDB
from syke.pages.store import upsert_pin
from syke.runtime import macos_filesystem_access as access


def _seed_mixed_mesh(home: Path) -> tuple[str, str]:
    """Seed one askable desktop peer ('workstation') and one non-askable mobile peer ('Phone')."""
    owner = load_or_create_owner_identity(home=home)
    state = ensure_owner_host_initialized(home=home)
    state["this_device"]["name"] = "laptop-a"
    save_devices_state(state, home=home)

    desktop_pk = "a1b2c3d4e5f6" + ("1" * 52)
    phone_pk = "abcdef123456" + ("2" * 52)

    for pk, name, os_name, can_ask in (
        (desktop_pk, "workstation", "Linux", True),
        (phone_pk, "Phone", "iOS", False),
    ):
        cert = sign_device_cert(owner, device_pubkey_hex=pk, device_name=name, device_os=os_name)
        register_paired_peer(
            peer_pubkey=pk,
            peer_name=name,
            peer_os=os_name,
            cert_json=cert,
            is_admin=can_ask,
            home=home,
        )
        PeerStateDB(home=home).upsert_peer_card(
            peer_pubkey=pk,
            peer_name=name,
            os_name=os_name,
            origin_seq=1,
            capabilities={"remote_ask": can_ask, "protocol": "syke.protocol.v2"},
            last_seen_at=int(time.time()),
        )
    return desktop_pk, phone_pk


def _start_mock_blossom() -> tuple[http.server.ThreadingHTTPServer, dict[str, bytes], str]:
    store: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.path == "/upload":
                sha = hashlib.sha256(body).hexdigest()
                store[sha] = body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"sha256": sha, "size": len(body)}).encode())
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, store, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# 1. --schema symmetry + live_choices filtering + --search + fresh-machine orientation
# ---------------------------------------------------------------------------


def test_schema_flag_order_equivalence_and_live_choices_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_mixed_mesh(tmp_path)

    runner = CliRunner()
    for path in (["ask"], ["peers"], ["page"], ["page", "save"], ["memex"]):
        prefix = runner.invoke(cli, ["--schema", *path])
        suffix = runner.invoke(cli, [*path, "--schema"])
        assert prefix.exit_code == 0, prefix.output
        assert suffix.exit_code == 0, suffix.output
        assert json.loads(prefix.output) == json.loads(suffix.output)

    ask_schema = json.loads(runner.invoke(cli, ["--schema", "ask"]).output)
    assert ask_schema["command"] == "syke ask"
    on_param = next(p for p in ask_schema["parameters"] if p["name"] == "on_peer")
    assert "workstation" in on_param["live_choices"]
    assert "Phone" not in on_param["live_choices"]

    memex_schema = json.loads(runner.invoke(cli, ["memex", "--schema"]).output)
    peer_param = next(p for p in memex_schema["parameters"] if p["name"] == "peer_name")
    assert "workstation" in peer_param["live_choices"]
    assert "Phone" in peer_param["live_choices"]

    notes_schema = json.loads(runner.invoke(cli, ["peers", "notes", "--schema"]).output)
    from_param = next(p for p in notes_schema["parameters"] if p["name"] == "from_peer")
    assert "workstation" in from_param["live_choices"]

    inspect_schema = json.loads(runner.invoke(cli, ["peers", "inspect", "--schema"]).output)
    target_param = next(p for p in inspect_schema["parameters"] if p["name"] == "name_or_pubkey")
    assert "workstation" in target_param["live_choices"]


def test_capability_search_stop_words_and_fresh_machine_next_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SYKE_PI_AGENT_DIR", raising=False)
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)
    runner = CliRunner()

    # Stop-word resilience for zero-context onboarding queries
    res_pair = runner.invoke(cli, ["--search", "set up syke with existing syke", "--json"])
    assert res_pair.exit_code == 0, res_pair.output
    cmds = [m["command"] for m in json.loads(res_pair.output)["matches"]]
    assert any("peers join" in c for c in cmds), cmds
    assert any("peers pair" in c for c in cmds), cmds

    res_think = runner.invoke(cli, ["--search", "thinking", "--json"])
    assert res_think.exit_code == 0, res_think.output
    think_cmds = [m["command"] for m in json.loads(res_think.output)["matches"]]
    assert any(c.startswith("syke ask") for c in think_cmds[:2]), think_cmds

    # Fresh machine: suggest `syke setup --agent` + `syke --search`, NOT premature `daemon start`
    fresh = json.loads(runner.invoke(cli, ["--json"]).output)
    fresh_cmds = [a["command"] for a in fresh["next_actions"]]
    assert "syke setup --agent" in fresh_cmds
    assert any("--search" in c for c in fresh_cmds)
    assert "syke setup daemon start" not in fresh_cmds

    # Once set up and running (unpaired): emit BOTH `peers join <invite>` AND `peers pair`
    (tmp_path / ".syke" / "pi-agent").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".syke" / "pi-agent" / "settings.json").write_text(
        json.dumps({"defaultProvider": "openai", "defaultModel": "gpt-5.4"}),
        encoding="utf-8",
    )
    (tmp_path / ".syke" / "workspace").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".syke" / "workspace" / "syke.db").write_bytes(b"sqlite")
    (tmp_path / ".config" / "syke").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".config" / "syke" / "daemon.pid").write_text(str(os.getpid()), encoding="utf-8")

    ready = json.loads(runner.invoke(cli, ["--json"]).output)
    ready_cmds = [a["command"] for a in ready["next_actions"]]
    assert "syke peers join <invite>" in ready_cmds
    assert "syke peers pair" in ready_cmds

    # Blocked macOS filesystem-access.json is surfaced in `syke --json` health.warnings
    if sys.platform == "darwin":
        (tmp_path / ".syke" / "control").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".syke" / "control" / "filesystem-access.json").write_text(
            json.dumps({"status": "blocked", "detail": "blocked: Documents"}),
            encoding="utf-8",
        )
        blocked_card = json.loads(runner.invoke(cli, ["--json"]).output)
        assert any(
            "Protected folders blocked" in w for w in blocked_card["data"]["health"]["warnings"]
        )


# ---------------------------------------------------------------------------
# 2. macOS _macos-filesystem-probe registration, fast-fail, and doctor advisory
# ---------------------------------------------------------------------------


def test_macos_filesystem_probe_cli_and_launchd_fast_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    for cmd_name in ("_macos-filesystem-probe", "macos-filesystem-probe"):
        res = runner.invoke(cli, [cmd_name, "--help"])
        assert res.exit_code == 0, res.output
        assert "No such command" not in res.output
        assert "--result" in res.output

    # Fast-fail when launchctl print returns non-zero OR "state = not running" OR log error
    for case, rc, stdout, log_text in (
        ("nonzero", 113, "", ""),
        ("not_running", 0, "state = not running\n", ""),
        ("log_error", 0, "state = running\n", "Error: No such command '_macos-filesystem-probe'."),
    ):
        run_dir = tmp_path / f"probe-{case}"
        run_dir.mkdir()
        if log_text:
            (run_dir / "probe.log").write_text(log_text, encoding="utf-8")

        def _fake_run(cmd, _rc=rc, _stdout=stdout, **_kwargs):
            if cmd[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(cmd, _rc, stdout=_stdout, stderr="service gone")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        times = iter([100.0, 100.1, 100.6, 100.7, 101.2])
        monkeypatch.setattr(access.subprocess, "run", _fake_run)
        monkeypatch.setattr(access.time, "time", lambda _t=times: next(_t, 101.5))
        monkeypatch.setattr(access.time, "sleep", lambda _d: None)

        with pytest.raises(RuntimeError, match="exited without a result"):
            access._run_launchd_probe(
                launcher=tmp_path / "syke",
                user_id="test",
                run_dir=run_dir,
                timeout=300.0,
            )


def test_doctor_protected_folders_advisory_vs_blocked_and_agent_gate(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Doctor must never trigger GUI probe in agent env or SSH even if isatty() were True
    captured_verify: list[bool] = []

    def _fake_build(ctx, *, verify_filesystem: bool = False):
        captured_verify.append(verify_filesystem)
        return {"ok": True, "user": ctx.obj["user"], "checks": {}, "memories": None}

    monkeypatch.setattr("syke.cli_commands.status.build_doctor_payload", _fake_build)
    monkeypatch.setattr("syke.cli_commands.status.render_doctor_payload", lambda _p: None)
    monkeypatch.setattr("syke.cli_commands.status.sys.stdin.isatty", lambda: True)

    monkeypatch.setenv("CLAUDECODE", "1")
    cli_runner.invoke(cli, ["trust", "doctor"])
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 22 5.6.7.8 54321")
    cli_runner.invoke(cli, ["trust", "doctor"])
    assert captured_verify == [False, False]


# ---------------------------------------------------------------------------
# 3. Quiet MEMEX (never "dead") & weekend-closed completed synthesis honesty
# ---------------------------------------------------------------------------


def test_quiet_memex_never_dead_and_doctor_fix_rendering(
    db, user_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _assess_staleness(999.0) == "stale"
    assert _assess_staleness(999.0) != "dead"

    # Seed memex moved 72 hours ago + completed synthesis receipt (laptop closed over weekend)
    update_memex(db, user_id, "# MEMEX\nLine 1\nLine 2\n")
    old_iso = (datetime.now(UTC) - timedelta(hours=72)).isoformat()
    db.conn.execute(
        "UPDATE current_memex SET updated_at = ? WHERE user_id = ?",
        (old_iso, user_id),
    )
    db.conn.commit()

    write_receipt(
        user_control_dir(user_id),
        {
            "id": "cycle-weekend",
            "started_at": old_iso,
            "completed_at": old_iso,
            "status": "completed",
            "session_id": None,
            "acknowledged_record_ids": [],
            "memex_updated": False,
        },
    )

    mx = memex_health(db, user_id)
    assert mx["assessment"] == "quiet"
    assert mx["assessment"] != "dead"

    monkeypatch.setattr(
        "syke.metrics.runtime_metrics_status",
        lambda _u: {
            "file_logging": {"ok": True, "detail": "ok"},
            "session_history": {"ok": True, "detail": "ok"},
        },
    )
    monkeypatch.setattr("syke.daemon.daemon.is_running", lambda: (False, None))
    monkeypatch.setattr(
        "syke.daemon.ipc.daemon_ipc_status", lambda _u: {"ok": True, "detail": "ok"}
    )
    assert all(s["type"] != "stale_memex" for s in signals(db, user_id))

    # Stale unprocessed record (>24h old) turns quiet memex back into "stale" + emits signal
    admit_record(
        user_control_dir(user_id),
        "unprocessed record",
        received_at_override=(datetime.now(UTC) - timedelta(hours=30)).isoformat(),
    )
    assert memex_health(db, user_id)["assessment"] == "stale"
    assert any(s["type"] == "stale_memex" for s in signals(db, user_id))

    # daemon/metrics aligns with HEALTHY_SYNTHESIS_ASSESSMENTS (treats "idle" as ok=True)
    monkeypatch.setattr("syke.daemon.metrics.user_data_dir", lambda _u: user_control_dir(user_id))
    monkeypatch.setattr("syke.cli_support.context.get_db", lambda _u: db)
    monkeypatch.setattr("syke.health.synthesis_health", lambda _db, _u: {"assessment": "idle"})
    monkeypatch.setattr("syke.health.signals", lambda _db, _u: [])
    monkeypatch.setattr(
        "syke.daemon.ipc.daemon_runtime_status",
        lambda _u, timeout=0.5: {"alive": True, "detail": "ok"},
    )
    # Prevent db.close() in run_health_check from closing fixture db
    monkeypatch.setattr(db, "close", lambda: None)
    hc = run_health_check(user_id)
    assert hc["checks"]["synthesis"]["ok"] is True

    # Doctor treats quiet memex + stale protected_folders as ok=True, blocked as ok=False,
    # and render_doctor_payload prints Fix: for failing memory checks.
    from types import SimpleNamespace

    fake_ctx = SimpleNamespace(obj={"user": user_id, "provider": None})
    with (
        patch("syke.cli_support.doctor.resolve_provider", side_effect=RuntimeError("no provider")),
        patch("syke.cli_support.doctor.get_db", return_value=db),
        patch(
            "syke.cli_support.doctor._syn_h",
            return_value={
                "assessment": "stale",
                "last_run_ago": "3d ago",
                "last_status": "completed",
            },
        ),
        patch(
            "syke.cli_support.doctor._memex_h",
            return_value={
                "exists": True,
                "lines": 42,
                "updated_ago": "3d ago",
                "assessment": "quiet",
            },
        ),
        patch(
            "syke.cli_support.doctor._mem_h",
            return_value={
                "memories": 5,
                "links": 2,
                "unlinked_pct": 0.0,
                "assessment": "available",
            },
        ),
        patch("syke.cli_support.doctor._evo_trends", return_value={}),
        patch(
            "syke.runtime.macos_filesystem_access.macos_filesystem_access_status",
            return_value={
                "applicable": True,
                "ok": False,
                "status": "stale",
                "detail": "stale",
                "folders": {},
            },
        ),
    ):
        # Ensure syke_db exists for the doctor payload builder
        from syke.config import user_syke_db_path

        user_syke_db_path(user_id).parent.mkdir(parents=True, exist_ok=True)
        user_syke_db_path(user_id).touch()
        doc = build_doctor_payload(fake_ctx, verify_filesystem=False)

    assert doc["checks"]["protected_folders"]["ok"] is True
    assert "re-verify in a local macOS terminal" in str(
        doc["checks"]["protected_folders"]["detail"]
    )
    assert doc["checks"]["synthesis"]["ok"] is True
    assert doc["checks"]["memex"]["ok"] is True
    assert "last moved 3d ago (quiet)" in str(doc["checks"]["memex"]["detail"])

    # Verify render_doctor_payload prints Fix: for failing memory checks
    printed: list[str] = []
    monkeypatch.setattr(
        "syke.cli_support.doctor.console.print",
        lambda *a, **k: printed.append(" ".join(str(x) for x in a)),
    )
    monkeypatch.setattr(
        "syke.cli_support.doctor.print_check",
        lambda lbl, ok, det: printed.append(f"{lbl}:{ok}:{det}"),
    )
    render_doctor_payload(
        {
            "user": user_id,
            "memories": 1,
            "checks": {
                "memex": {
                    "label": "Memex",
                    "ok": False,
                    "detail": "0 lines (missing)",
                    "fix_command": "syke memex refresh",
                }
            },
        }
    )
    assert any("Fix: syke memex refresh" in line for line in printed)


# ---------------------------------------------------------------------------
# 4. `syke page save` local_url + `syke page open` security wall & daemon URL
# ---------------------------------------------------------------------------


def test_page_save_local_url_and_page_open_agent_wall_and_daemon_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, _store, relay_url = _start_mock_blossom()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SYKE_RELAY_URL", relay_url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")

        html_file = tmp_path / "brief.html"
        html_file.write_text("<html><head><title>Brief</title></head><body>Ok</body></html>")

        runner = CliRunner()
        save_res = runner.invoke(cli, ["page", "save", str(html_file), "--no-fonts", "--json"])
        assert save_res.exit_code == 0, save_res.output
        saved = json.loads(save_res.output)
        pid = saved["id"]
        assert saved["page_url"] == f"https://view.mysyke.com/#page={pid}"
        assert saved["local_url"] == f"http://127.0.0.1:8765/#page={pid}"

        # Seed a known secret key on a pin to prove `page open` NEVER leaks it in agent env
        upsert_pin(
            {
                "id": "secretpg1234",
                "title": "Secret Test",
                "source_path": str(html_file),
                "sha256": "e" * 64,
                "relay_url": relay_url,
                "key_b64url": "LEAKED_KEY_SHOULD_NEVER_APPEAR",
                "expires_at": int(time.time()) + 3600,
            },
            home=tmp_path,
        )

        # 1. Agent env with daemon unreachable -> EXIT_HUMAN_REQUIRED (5), zero k= leak, safe URLs
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setattr(
            "syke.daemon.web.web_server_status",
            lambda _port: {"ok": False, "reachable": False, "url": "http://127.0.0.1:8765/"},
        )
        blocked = runner.invoke(cli, ["page", "open", "secretpg1234", "--json"])
        assert blocked.exit_code == EXIT_HUMAN_REQUIRED, blocked.output
        assert "LEAKED_KEY_SHOULD_NEVER_APPEAR" not in blocked.output
        assert "k=" not in blocked.output
        bdata = json.loads(blocked.output)
        assert bdata["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"
        assert bdata["data"]["local_url"] == "http://127.0.0.1:8765/#page=secretpg1234"
        assert bdata["data"]["page_url"] == "https://view.mysyke.com/#page=secretpg1234"

        # 2. Agent env with --standalone even when daemon IS reachable -> still blocked (exit 5)
        monkeypatch.setattr(
            "syke.daemon.web.web_server_status",
            lambda _port: {"ok": True, "reachable": True, "url": "http://127.0.0.1:8765/"},
        )
        blocked_standalone = runner.invoke(
            cli, ["page", "open", "secretpg1234", "--standalone", "--json"]
        )
        assert blocked_standalone.exit_code == EXIT_HUMAN_REQUIRED
        assert "k=" not in blocked_standalone.output

        # 3. Daemon web reachable (default mode) -> instant non-blocking key-free local URL
        ok_open = runner.invoke(cli, ["page", "open", "secretpg1234", "--json"])
        assert ok_open.exit_code == 0, ok_open.output
        odata = json.loads(ok_open.output)
        assert odata["ok"] is True
        assert odata["mode"] == "daemon"
        assert odata["local_url"] == "http://127.0.0.1:8765/#page=secretpg1234"
        assert odata["page_url"] == "https://view.mysyke.com/#page=secretpg1234"
        assert "LEAKED_KEY_SHOULD_NEVER_APPEAR" not in ok_open.output
        assert "k=" not in ok_open.output
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 5. Pairing join persists relay_url/relay_ws, revoke gate, --thinking remote, non-admin error
# ---------------------------------------------------------------------------


def test_joiner_persists_host_relay_url_and_ws(tmp_path: Path) -> None:
    home_a = tmp_path / "host_a"
    home_b = tmp_path / "joiner_b"

    async def _run() -> None:
        uniffi_set_event_loop(asyncio.get_running_loop())
        relay = LocalRelay()
        await relay.run()
        relay_ws = str(await relay.url())
        try:
            save_network_config(
                NetworkConfig(relay_url="https://custom.relay.example"),
                home=home_a,
            )
            invite = create_pairing_invite(home=home_a, relay_ws_override=relay_ws, ttl_seconds=60)
            decoded = PairingInvite.decode(invite.encode())

            async def _join():
                await asyncio.sleep(0.3)
                return await joiner_request_and_finish(
                    decoded,
                    confirm_callback=lambda _host, _sas: True,
                    home=home_b,
                    device_name="machine-b",
                    poll_interval_s=0.15,
                )

            _host_res, join_res = await asyncio.gather(
                host_wait_and_approve(
                    invite,
                    confirm_callback=lambda _n, _o, _s: True,
                    home=home_a,
                    poll_interval_s=0.15,
                ),
                _join(),
            )
            assert join_res["relay_url"] == "https://custom.relay.example"
            assert join_res["relay_ws"] == relay_ws

            persisted = load_network_config(home=home_b)
            assert persisted.relay_url == "https://custom.relay.example"
            assert relay_ws.rstrip("/") in persisted.ws_relays
        finally:
            relay.shutdown()

    asyncio.run(_run())


def test_peers_revoke_agent_gate_help_copy_and_remote_thinking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    desktop_pk, _phone_pk = _seed_mixed_mesh(tmp_path)

    runner = CliRunner()

    # 1. `syke peers revoke` refuses unconfirmed agent execution (EXIT_HUMAN_REQUIRED = 5)
    monkeypatch.setenv("CLAUDECODE", "1")
    rev = runner.invoke(cli, ["peers", "revoke", "workstation", "--json"])
    assert rev.exit_code == EXIT_HUMAN_REQUIRED, rev.output
    assert json.loads(rev.output)["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"
    assert desktop_pk in load_devices_state(home=tmp_path)["peers"]

    # 2. Machine A / Machine B clarity in help docstrings
    pair_help = runner.invoke(cli, ["peers", "pair", "--help"]).output
    join_help = runner.invoke(cli, ["peers", "join", "--help"]).output
    assert "Machine A" in pair_help
    assert "Machine B" in join_help

    # 3. `syke ask --help` says "default: high" (not "heavy") and forwards --thinking to remote ask
    ask_help = " ".join(runner.invoke(cli, ["ask", "--help"]).output.split())
    assert "default: high" in ask_help
    assert "default: heavy" not in ask_help

    captured_remote: dict[str, object] = {}

    def _fake_remote(**kwargs):
        captured_remote.update(kwargs)
        return {
            "status": "completed",
            "job_id": "ask_123",
            "target_name": "workstation",
            "question": kwargs["question"],
            "answer": "remote ok",
        }

    with patch("syke.net.ask_remote.send_remote_peer_ask", side_effect=_fake_remote):
        res_ask = runner.invoke(
            cli,
            ["ask", "--on", "workstation", "--thinking", "medium", "hello?", "--json"],
        )
    assert res_ask.exit_code == 0, res_ask.output
    assert captured_remote["thinking_level"] == "medium"

    # 4. Non-admin device error uses neutral `syke peers pair` wording (not `syke pair` / `Mac`)
    non_admin_home = tmp_path / "non_admin"
    save_devices_state(
        {
            "owner_pubkey": "f" * 64,
            "is_owner_host": False,
            "this_device": {"pubkey": "e" * 64, "name": "box", "os": "Linux"},
            "peers": {},
            "revoked": {},
        },
        home=non_admin_home,
    )
    with pytest.raises(PermissionError) as exc_info:
        ensure_owner_host_initialized(home=non_admin_home)
    err_txt = str(exc_info.value)
    assert "syke peers pair" in err_txt
    assert "Mac" not in err_txt


# ---------------------------------------------------------------------------
# 6. SKILL parity, duplicate AGY skill suppression, unpaired footer gate, trust brackets/counts
# ---------------------------------------------------------------------------


def test_skill_parity_agy_dedup_and_unpaired_hook_footer(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    root_skill = (repo_root / "SKILL.md").read_text(encoding="utf-8")
    pkg_skill = (repo_root / "syke" / "distribution" / "SKILL.md").read_text(encoding="utf-8")
    assert root_skill == pkg_skill
    assert "Connect a New Machine" in root_skill
    assert "syke peers join" in root_skill
    assert "--thinking" in root_skill

    # Duplicate AGY skill skipped when ~/.gemini/config/plugins/syke/ exists
    fake_home = tmp_path / "agy_home"
    plugin_skills = fake_home / ".gemini" / "config" / "plugins" / "syke" / "skills"
    legacy_skills = fake_home / ".gemini" / "antigravity-cli" / "skills"
    plugin_skills.mkdir(parents=True)
    legacy_skills.parent.mkdir(parents=True)
    with (
        patch("syke.distribution.context_files.SKILLS_DIRS", [plugin_skills, legacy_skills]),
        patch(
            "syke.distribution.context_files.CURSOR_COMMANDS_DIR",
            fake_home / ".cursor" / "commands",
        ),
        patch(
            "syke.distribution.context_files.COPILOT_AGENTS_DIR", fake_home / ".copilot" / "agents"
        ),
        patch(
            "syke.distribution.context_files.ANTIGRAVITY_WORKFLOWS_DIR",
            fake_home / ".gemini" / "antigravity" / "global_workflows",
        ),
    ):
        targets = capability_target_paths()
        assert plugin_skills / "syke" / "SKILL.md" in targets
        assert legacy_skills / "syke" / "SKILL.md" not in targets
        install_skill()
        assert (plugin_skills / "syke" / "SKILL.md").is_file()
        assert not (legacy_skills / "syke" / "SKILL.md").exists()

    # SessionStart hooks: unpaired Claude & Codex omit `--on <peer>` and `[--share]`;
    # AGY omits duplicate footer entirely.
    hook_home = tmp_path / "hooks_home"
    (hook_home / ".gemini" / "config").mkdir(parents=True)
    (hook_home / ".claude" / "skills").mkdir(parents=True)
    (hook_home / ".codex" / "skills").mkdir(parents=True)
    (hook_home / ".syke" / "workspace").mkdir(parents=True)
    (hook_home / ".syke" / "workspace" / "MEMEX.md").write_text(
        "# MEMEX\nSolo.\n", encoding="utf-8"
    )
    install_harness_integrations(_get_skill_content(), home=hook_home)

    claude_ss = hook_home / ".syke" / "hooks" / "claude_session_start.py"
    codex_ss = hook_home / ".syke" / "hooks" / "codex_session_start.py"
    agy_ss = hook_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"

    c_out = json.loads(
        subprocess.run(
            [sys.executable, str(claude_ss)],
            input="{}",
            env={"HOME": str(hook_home), "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["hookSpecificOutput"]["additionalContext"]
    assert "--on <peer>" not in c_out
    assert "[--share]" not in c_out

    x_out = subprocess.run(
        [sys.executable, str(codex_ss)],
        input="{}",
        env={"HOME": str(hook_home), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "--on <peer>" not in x_out
    assert "[--share]" not in x_out

    a_out = json.loads(
        subprocess.run(
            [sys.executable, str(agy_ss)],
            input="{}",
            env={"HOME": str(hook_home), "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Syke sidekick: discover via" not in a_out

    # Once paired, Claude & Codex footers include `--on <peer>` and `[--share]`
    _seed_mixed_mesh(hook_home)
    c_paired = json.loads(
        subprocess.run(
            [sys.executable, str(claude_ss)],
            input="{}",
            env={"HOME": str(hook_home), "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["hookSpecificOutput"]["additionalContext"]
    assert "--on <peer>" in c_paired
    assert "[--share]" in c_paired


def test_trust_preserves_pubkey_brackets_and_reports_local_and_synced_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_mixed_mesh(tmp_path)
    now = int(time.time())

    # 2 local pins + 3 synced-only cards (plus 1 overlapping sha to check dedup)
    for idx in range(2):
        upsert_pin(
            {
                "id": f"local-{idx}",
                "title": f"Local {idx}",
                "source_path": f"/tmp/l{idx}.html",
                "sha256": f"{idx}" * 64,
                "relay_url": "https://relay.mysyke.com",
                "key_b64url": f"k{idx}",
                "expires_at": now + 3600,
            },
            home=tmp_path,
        )
    outbox = NetOutboxDB(home=tmp_path)
    for idx, sha_ch in enumerate(("a", "b", "c")):
        outbox.upsert_card(
            {
                "card_id": f"synced-{idx}",
                "title": f"Synced {idx}",
                "sha256": sha_ch * 64,
                "key_b64url": f"sk{idx}",
                "relay_url": "https://relay.mysyke.com",
                "source_machine": "workstation",
                "cached": True,
                "expires_at": now + 3600,
            }
        )
    # Duplicate of local-0 should NOT double-count
    outbox.upsert_card(
        {
            "card_id": "local-0",
            "title": "Local 0 dup",
            "sha256": "0" * 64,
            "key_b64url": "k0",
            "relay_url": "https://relay.mysyke.com",
            "source_machine": "laptop-a",
            "cached": True,
            "expires_at": now + 3600,
        }
    )

    runner = CliRunner()
    res_human = runner.invoke(cli, ["trust"])
    assert res_human.exit_code == 0, res_human.output
    assert "[a1b2c3d4e5f6…]" in res_human.output
    assert "[abcdef123456…]" in res_human.output
    assert "5 (2 local, 3 synced)" in res_human.output
    assert "Sleeping machine:" in res_human.output
    assert "Sleeping laptop:" not in res_human.output

    res_json = runner.invoke(cli, ["trust", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["local_pages_count"] == 2
    assert data["synced_pages_count"] == 3
    assert data["total_pages_count"] == 5


# ---------------------------------------------------------------------------
# 7. Final Polish Regressions: setup web, hook audit bypass & --approve, local_url
# ---------------------------------------------------------------------------


def test_setup_web_registered_and_local_url_present_in_orient_and_page_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SYKE_WEB_ENABLED", raising=False)
    monkeypatch.delenv("SYKE_WEB_PORT", raising=False)

    runner = CliRunner()
    res_web = runner.invoke(cli, ["setup", "web", "--help"])
    assert res_web.exit_code == 0, res_web.output
    assert "--open" in res_web.output

    # `syke --json` includes data.pages.local_url when web is enabled, None when disabled
    orient = json.loads(runner.invoke(cli, ["--json"]).output)
    assert orient["data"]["pages"]["local_url"] == "http://127.0.0.1:8765"

    monkeypatch.setenv("SYKE_WEB_ENABLED", "0")
    orient_off = json.loads(runner.invoke(cli, ["--json"]).output)
    assert orient_off["data"]["pages"]["local_url"] is None
    monkeypatch.delenv("SYKE_WEB_ENABLED", raising=False)

    # Seed both a local pin and a synced card -> `syke page list --json` includes local_url on both
    now = int(time.time())
    upsert_pin(
        {
            "id": "localpage99",
            "title": "Local Page",
            "source_path": str(tmp_path / "p.html"),
            "sha256": "1" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "secret_local_key",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    NetOutboxDB(home=tmp_path).upsert_card(
        {
            "card_id": "syncedpage9",
            "title": "Synced Page",
            "sha256": "2" * 64,
            "key_b64url": "secret_synced_key",
            "relay_url": "https://relay.mysyke.com",
            "source_machine": "workstation",
            "cached": True,
            "expires_at": now + 3600,
        }
    )

    res_list = runner.invoke(cli, ["page", "list", "--json"])
    assert res_list.exit_code == 0, res_list.output
    listed = {item["id"]: item for item in json.loads(res_list.output)}
    assert listed["localpage99"]["local_url"] == "http://127.0.0.1:8765/#page=localpage99"
    assert listed["syncedpage9"]["local_url"] == "http://127.0.0.1:8765/#page=syncedpage9"
    assert "secret_local_key" not in res_list.output
    assert "secret_synced_key" not in res_list.output


def test_pretooluse_hook_blocks_share_title_audit_bypass_and_approve(tmp_path: Path) -> None:
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".claude").mkdir(parents=True)
    (tmp_path / ".codex").mkdir(parents=True)
    install_harness_integrations("# skill\n", home=tmp_path)

    agy_guard = tmp_path / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "guard_share.py"
    claude_guard = tmp_path / ".syke" / "hooks" / "claude_share_guard.py"
    codex_guard = tmp_path / ".syke" / "hooks" / "codex_share_guard.py"

    def _run_agy(cmd: str) -> dict[str, object]:
        proc = subprocess.run(
            [sys.executable, str(agy_guard)],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    def _run_claude(cmd: str) -> dict[str, object]:
        proc = subprocess.run(
            [sys.executable, str(claude_guard)],
            input=json.dumps({"tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    def _run_codex(cmd: str) -> dict[str, object]:
        proc = subprocess.run(
            [sys.executable, str(codex_guard)],
            input=json.dumps({"tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    # `audit` as a flag value MUST NOT bypass gating/denial
    assert _run_agy("syke share --title audit secret.html").get("decision") == "force_ask"
    assert (
        _run_claude("syke share --title audit secret.html")
        .get("hookSpecificOutput", {})
        .get("permissionDecision")
        == "ask"
    )
    assert _run_codex("syke share --title audit secret.html").get("decision") == "deny"

    assert _run_agy("syke share --slug audit --public --yes secret.html").get("decision") == "deny"
    assert (
        _run_claude("syke share --slug audit --public --yes secret.html")
        .get("hookSpecificOutput", {})
        .get("permissionDecision")
        == "deny"
    )
    assert (
        _run_codex("syke share --slug audit --public --yes secret.html").get("decision") == "deny"
    )

    # `--approve` is always DENIED across all harnesses
    for approve_cmd in (
        "syke share --approve tok123",
        "syke share --approve=tok123",
        "syke share audit --approve tok123",
    ):
        assert _run_agy(approve_cmd).get("decision") == "deny", approve_cmd
        assert (
            _run_claude(approve_cmd).get("hookSpecificOutput", {}).get("permissionDecision")
            == "deny"
        ), approve_cmd
        assert _run_codex(approve_cmd).get("decision") == "deny", approve_cmd

    # True read-only `syke share audit` remains allowed
    for safe_audit in ("syke share audit", "syke share audit --json"):
        assert _run_agy(safe_audit) == {}, safe_audit
        assert _run_claude(safe_audit) == {}, safe_audit
        assert _run_codex(safe_audit) == {}, safe_audit
