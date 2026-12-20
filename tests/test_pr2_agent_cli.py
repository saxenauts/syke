"""PR 2 tests: 8-verb lazy CLI, <50ms discovery, --schema/--search, zero-SSH ask --on, page save, hooks."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from nostr_sdk import LocalRelay, uniffi_set_event_loop

from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED, EXIT_PEER_UNAVAILABLE, EXIT_PENDING
from syke.distribution.context_files import _get_skill_content
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import PRIMARY_COMMANDS, cli
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import (
    NetworkConfig,
    install_coadmin_owner_key,
    load_or_create_owner_identity,
    save_network_config,
)
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import ValidatedEnvelope, build_a2a_task_result, extract_task_question
from syke.net.sync import queue_envelope_to_peers, sync_once


def _seed_paired_mesh(
    home: Path,
    *,
    this_name: str = "laptop-a",
    peer_name: str = "workstation-b",
    peer_pk: str | None = None,
    last_seen_at: int | None = None,
    relay_url: str = "https://relay.mysyke.com",
) -> str:
    owner = load_or_create_owner_identity(home=home)
    state = ensure_owner_host_initialized(home=home)
    state["this_device"]["name"] = this_name
    save_devices_state(state, home=home)
    pk = (peer_pk or ("a" * 64)).lower()
    cert = sign_device_cert(owner, device_pubkey_hex=pk, device_name=peer_name, device_os="Darwin")
    register_paired_peer(
        peer_pubkey=pk,
        peer_name=peer_name,
        peer_os="Darwin",
        cert_json=cert,
        is_admin=True,
        home=home,
    )
    save_network_config(NetworkConfig(relay_url=relay_url), home=home)
    PeerStateDB(home=home).upsert_peer_card(
        peer_pubkey=pk,
        peer_name=peer_name,
        os_name="Darwin",
        origin_seq=1,
        capabilities={"remote_ask": True, "protocol": "syke.protocol.v2"},
        last_seen_at=last_seen_at if last_seen_at is not None else int(time.time()),
    )
    return pk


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

        def do_DELETE(self) -> None:  # noqa: N802
            sha = self.path.lstrip("/")
            store.pop(sha, None)
            self.send_response(200)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, store, f"http://127.0.0.1:{port}"


def test_lazy_help_shows_only_8_primary_verbs_and_hidden_aliases_still_work() -> None:
    assert PRIMARY_COMMANDS == (
        "memex",
        "ask",
        "record",
        "page",
        "peers",
        "share",
        "trust",
        "setup",
    )
    runner = CliRunner()
    res = runner.invoke(cli, ["--help"])
    assert res.exit_code == 0, res.output
    for cmd in PRIMARY_COMMANDS:
        assert f"\n  {cmd}" in res.output
    # Legacy top-level commands must stay hidden from main help
    for hidden in ("self-update", "install-current", "macos-filesystem-probe", "observe"):
        assert f"\n  {hidden}" not in res.output

    # Hidden backward-compatible pre-Track-1 aliases still resolve cleanly
    for alias in (
        "daemon",
        "status",
        "doctor",
        "auth",
        "config",
        "web",
        "cost",
        "sync",
    ):
        alias_res = runner.invoke(cli, [alias, "--help"])
        assert alias_res.exit_code == 0, f"alias {alias!r} failed: {alias_res.output}"

    # Deleted Track-1 draft commands (`pair`, `net`, `page pin`, `page unpin`) stay gone
    for deleted_argv in (["pair"], ["net"], ["page", "pin"], ["page", "unpin"], ["page", "view"]):
        del_res = runner.invoke(cli, deleted_argv)
        assert del_res.exit_code != 0, f"deleted command {deleted_argv} still exists!"

    # Lazy cli.commands lookup contract preserved
    share_cmd = cli.commands["share"]
    all_opts = {opt for p in share_cmd.params for opt in getattr(p, "opts", ())}
    assert "--yes" not in all_opts
    assert "-y" not in all_opts
    assert "--force" not in all_opts


def test_bare_syke_and_orientation_json_card_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_paired_mesh(tmp_path)

    runner = CliRunner()
    res_human = runner.invoke(cli, [])
    assert res_human.exit_code == 0, res_human.output
    assert "Syke v" in res_human.output
    assert "workstation-b" in res_human.output
    assert "Quick commands:" in res_human.output

    res_json = runner.invoke(cli, ["--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["schema"] == "syke.orientation.v1"
    assert payload["ok"] is True
    data = payload["data"]
    assert data["protocol"] == "syke.protocol.v2"
    assert len(data["peers"]) == 1
    assert data["peers"][0]["name"] == "workstation-b"
    assert data["peers"][0]["liveness"] == "awake"
    assert "syke ask --on workstation-b" in data["peers"][0]["invoke"]["ask"]
    assert "SSH" in data["safety_policy"]["zero_ssh_rule"]
    assert data["lifecycle"]["repair_command"] == "syke trust doctor --fix --json"
    # Atomic orientation.json written
    cache = tmp_path / ".syke" / "state" / "orientation.json"
    assert cache.is_file()
    cached = json.loads(cache.read_text(encoding="utf-8"))
    assert cached["schema"] == "syke.orientation.v1"


def test_runtime_schema_and_offline_capability_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed_paired_mesh(tmp_path, peer_name="desktop-b")

    runner = CliRunner()

    root_schema = runner.invoke(cli, ["--schema"])
    assert root_schema.exit_code == 0, root_schema.output
    root_data = json.loads(root_schema.output)
    assert root_data["schema"] == "syke.schema.v1"
    assert set(root_data["subcommands"].keys()) == set(PRIMARY_COMMANDS)
    assert "desktop-b" in root_data["live_peers"]

    ask_schema = runner.invoke(cli, ["ask", "--schema"])
    assert ask_schema.exit_code == 0, ask_schema.output
    ask_data = json.loads(ask_schema.output)
    assert ask_data["command"] == "syke ask"
    on_param = next(p for p in ask_data["parameters"] if p["name"] == "on_peer")
    assert "desktop-b" in on_param["live_choices"]

    nested_schema = runner.invoke(cli, ["page", "save", "--schema"])
    assert nested_schema.exit_code == 0, nested_schema.output
    nested_data = json.loads(nested_schema.output)
    assert nested_data["command"] == "syke page save"

    search_res = runner.invoke(cli, ["--search", "ssh to peer", "--json"])
    assert search_res.exit_code == 0, search_res.output
    search_data = json.loads(search_res.output)
    assert search_data["ok"] is True
    assert any(
        "syke ask --on desktop-b" in (m.get("example") or m["command"])
        for m in search_data["matches"]
    )

    trust_search = runner.invoke(cli, ["trust", "search", "health doctor", "--json"])
    assert trust_search.exit_code == 0, trust_search.output
    ts_data = json.loads(trust_search.output)
    assert any("doctor" in m["command"] for m in ts_data["matches"])


def test_zero_ssh_remote_ask_awake_asleep_and_self_healing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_a = tmp_path / "laptop_a"
    home_b = tmp_path / "workstation_b"
    home_a.mkdir()
    home_b.mkdir()

    relay = LocalRelay()

    async def _start_relay() -> str:
        uniffi_set_event_loop(asyncio.get_running_loop())
        await relay.run()
        return str(await relay.url())

    ws_url = asyncio.run(_start_relay())
    http_url = ws_url.replace("ws://", "http://")

    try:
        owner = load_or_create_owner_identity(home=home_a)
        install_coadmin_owner_key(
            owner.keys.secret_key().to_hex(),
            expected_owner_pubkey_hex=owner.pubkey_hex,
            home=home_b,
        )
        state_a = ensure_owner_host_initialized(home=home_a)
        state_a["this_device"]["name"] = "laptop-a"
        save_devices_state(state_a, home=home_a)

        state_b = ensure_owner_host_initialized(home=home_b)
        state_b["this_device"]["name"] = "workstation-b"
        save_devices_state(state_b, home=home_b)

        dev_a = load_or_create_device_identity(home=home_a)
        dev_b = load_or_create_device_identity(home=home_b)
        cert_a = sign_device_cert(
            owner, device_pubkey_hex=dev_a.pubkey_hex, device_name="laptop-a", device_os="Darwin"
        )
        cert_b = sign_device_cert(
            owner,
            device_pubkey_hex=dev_b.pubkey_hex,
            device_name="workstation-b",
            device_os="Darwin",
        )

        register_paired_peer(
            peer_pubkey=dev_b.pubkey_hex,
            peer_name="workstation-b",
            peer_os="Darwin",
            cert_json=cert_b,
            is_admin=True,
            home=home_a,
        )
        save_network_config(NetworkConfig(relay_url=http_url), home=home_a)

        register_paired_peer(
            peer_pubkey=dev_a.pubkey_hex,
            peer_name="laptop-a",
            peer_os="Darwin",
            cert_json=cert_a,
            is_admin=True,
            home=home_b,
        )
        save_network_config(NetworkConfig(relay_url=http_url), home=home_b)

        PeerStateDB(home=home_a).upsert_peer_card(
            peer_pubkey=dev_b.pubkey_hex,
            peer_name="workstation-b",
            os_name="Darwin",
            origin_seq=1,
            capabilities={"remote_ask": True, "protocol": "syke.protocol.v2"},
            last_seen_at=int(time.time()),
        )

        monkeypatch.setenv("HOME", str(home_a))
        monkeypatch.setenv("SYKE_RELAY_URL", http_url)
        runner = CliRunner()

        # 1. Unknown peer -> self-healing JSON error with allowed_values + do_not_do anti-SSH
        bad_peer = runner.invoke(cli, ["ask", "--on", "ghost", "hello?", "--json"])
        assert bad_peer.exit_code == 2
        bad_payload = json.loads(bad_peer.output)
        assert bad_payload["error"]["code"] == "PEER_NOT_FOUND"
        assert "workstation-b" in bad_payload["error"]["allowed_values"]
        assert "workstation-b" in bad_payload["error"]["corrected_command"]
        assert "SSH" in str(bad_payload["error"]["do_not_do"])

        # 2. Hop limit guard
        monkeypatch.setenv("SYKE_ASK_HOP", "2")
        hop_res = runner.invoke(cli, ["ask", "--on", "workstation", "loop?", "--json"])
        assert hop_res.exit_code == 2
        assert json.loads(hop_res.output)["error"]["code"] == "HOP_LIMIT_EXCEEDED"
        monkeypatch.delenv("SYKE_ASK_HOP")

        # 3. Asleep peer with --no-queue -> exit 21 PEER_ASLEEP
        asleep_nq = runner.invoke(
            cli,
            [
                "ask",
                "--on",
                "workstation",
                "are you awake?",
                "--ack-timeout",
                "1",
                "--no-queue",
                "--json",
            ],
        )
        assert asleep_nq.exit_code == EXIT_PEER_UNAVAILABLE
        assert json.loads(asleep_nq.output)["error"]["code"] == "PEER_ASLEEP"

        # 4. Asleep peer default queue -> exit 20 EXIT_PENDING + job_id resumable via --jobs / --job
        asleep_q = runner.invoke(
            cli,
            [
                "ask",
                "--on",
                "workstation",
                "what happened overnight?",
                "--ack-timeout",
                "1",
                "--json",
            ],
        )
        assert asleep_q.exit_code == EXIT_PENDING
        q_payload = json.loads(asleep_q.output)
        assert q_payload["status"] in {"queued", "queued_for_peer_wake"}
        job_id = q_payload["job_id"]

        jobs_res = runner.invoke(cli, ["ask", "--jobs", "--json"])
        assert jobs_res.exit_code == 0
        assert any(j["job_id"] == job_id for j in json.loads(jobs_res.output)["jobs"])

        def _mock_peer_executor(v: ValidatedEnvelope) -> None:
            req_id, q_text = extract_task_question(v.payload)
            task_id = req_id or v.envelope_id
            queue_envelope_to_peers(
                msg_type="task/result",
                payload=build_a2a_task_result(
                    task_id=task_id,
                    ok=True,
                    answer=f"Workstation answered: {q_text}",
                    machine="workstation-b",
                ),
                target_pubkeys=[v.sender_pubkey],
                ttl_s=3600,
                hop_count=v.hop_count + 1,
                priority=20,
                home=home_b,
            )

        # 5. Workstation wakes up later, processes the dead-drop request, and publishes task/result
        async def _peer_wake_once() -> None:
            uniffi_set_event_loop(asyncio.get_running_loop())
            await sync_once(
                home=home_b,
                ask_executor=_mock_peer_executor,
                relay_urls_override=[ws_url],
            )

        asyncio.run(_peer_wake_once())

        # Laptop-A resumes the job cleanly via `syke ask --job <id> --json`
        check = runner.invoke(cli, ["ask", "--job", job_id, "--json"])
        assert check.exit_code == 0, check.output
        chk_data = json.loads(check.output)
        assert chk_data["status"] == "completed"
        assert "Workstation answered: what happened overnight?" in chk_data["answer"]

        # 6. Second job: send with --ack-timeout 1 -> workstation processes -> resume with --job --wait 2
        res2 = runner.invoke(
            cli, ["ask", "--on", "workstation", "status of relay?", "--ack-timeout", "1", "--json"]
        )
        assert res2.exit_code == EXIT_PENDING
        job2 = json.loads(res2.output)["job_id"]
        asyncio.run(_peer_wake_once())
        res2_done = runner.invoke(cli, ["ask", "--job", job2, "--json"])
        assert res2_done.exit_code == 0, res2_done.output
        live_data = json.loads(res2_done.output)
        assert live_data["status"] == "completed"
        assert live_data["target_peer"] == "workstation-b"
        assert "Workstation answered: status of relay?" in live_data["answer"]
    finally:
        relay.shutdown()


def test_record_json_output_and_share_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(tmp_path / ".syke" / "workspace"))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / ".syke" / "control"))
    _seed_paired_mesh(tmp_path)

    runner = CliRunner()
    res = runner.invoke(cli, ["record", "Shipped PR 2 agent CLI", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["record_id"]
    assert data["shared"] is False

    res_share = runner.invoke(cli, ["record", "Important cross-Mac decision", "--share", "--json"])
    assert res_share.exit_code == 0, res_share.output
    share_data = json.loads(res_share.output)
    assert share_data["ok"] is True
    assert share_data["shared"] is True
    assert share_data["peers_notified"] >= 1
    assert len(NetOutboxDB(home=tmp_path).pending_outbox(include_backoff=True)) >= 1


def test_page_save_key_free_direct_key_gate_and_unified_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, store, relay_url = _start_mock_blossom()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SYKE_RELAY_URL", relay_url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")

        html_file = tmp_path / "arch.html"
        html_file.write_text(
            "<html><head><title>Arch Review</title></head><body>Hello</body></html>"
        )

        runner = CliRunner()
        res = runner.invoke(cli, ["page", "save", str(html_file), "--no-fonts", "--json"])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
        assert payload["ok"] is True
        assert "#page=" in payload["page_url"]
        assert "#k=" not in res.output
        assert "key_b64url" not in res.output
        page_id = payload["id"]

        # Seed a second peer-synced page into outbox.sqlite synced_cards
        NetOutboxDB(home=tmp_path).upsert_card(
            {
                "card_id": "peer-page-99",
                "title": "From Workstation",
                "sha256": "b" * 64,
                "key_b64url": "dummykey",
                "relay_url": relay_url,
                "source_machine": "workstation-b",
                "cached": True,
                "expires_at": int(time.time()) + 3600,
            }
        )

        # Unified `page list --json` returns BOTH local and peer-synced pages
        res_list = runner.invoke(cli, ["page", "list", "--json"])
        assert res_list.exit_code == 0, res_list.output
        listed = json.loads(res_list.output)
        assert len(listed) == 2
        origins = {item["origin"] for item in listed}
        assert origins == {"local", "synced"}
        assert "dummykey" not in res_list.output

        # `--direct-key` blocked in agent env with EXIT_HUMAN_REQUIRED (5)
        monkeypatch.setenv("CLAUDECODE", "1")
        blocked = runner.invoke(
            cli, ["page", "save", str(html_file), "--direct-key", "--no-fonts", "--json"]
        )
        assert blocked.exit_code == EXIT_HUMAN_REQUIRED
        assert json.loads(blocked.output)["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"

        # Remove local page
        rem = runner.invoke(cli, ["page", "remove", page_id, "--json"])
        assert rem.exit_code == 0, rem.output
        assert json.loads(rem.output)["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_peers_share_audit_unified_config_and_panic_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    pk = _seed_paired_mesh(tmp_path)
    PeerStateDB(home=tmp_path).store_peer_note(
        note_id="note-pr1-done",
        peer_pubkey=pk,
        peer_name="workstation-b",
        topic="milestone",
        summary="Finished PR 1 deployment.",
        created_at=int(time.time()),
    )
    shares_log = tmp_path / ".syke" / "network" / "shares.jsonl"
    shares_log.write_text(
        json.dumps(
            {
                "mode": "private_friend_link",
                "title": "Demo",
                "sha256": "c" * 64,
                "key_b64url": "SHOULD_NEVER_APPEAR",
                "created_at": int(time.time()),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    runner = CliRunner()

    peers_res = runner.invoke(cli, ["peers", "--json"])
    assert peers_res.exit_code == 0, peers_res.output
    assert json.loads(peers_res.output)["peers"][0]["name"] == "workstation-b"

    notes_res = runner.invoke(cli, ["peers", "notes", "--json"])
    assert notes_res.exit_code == 0, notes_res.output
    assert "Finished PR 1 deployment." in notes_res.output

    audit_res = runner.invoke(cli, ["share", "audit", "--json"])
    assert audit_res.exit_code == 0, audit_res.output
    assert "SHOULD_NEVER_APPEAR" not in audit_res.output
    assert json.loads(audit_res.output)["count"] == 1

    set_net = runner.invoke(
        cli, ["setup", "config", "set-network", "--relay", "https://custom.relay.test", "--json"]
    )
    assert set_net.exit_code == 0, set_net.output
    assert json.loads(set_net.output)["relay_url"] == "https://custom.relay.test"

    cfg_show = runner.invoke(cli, ["setup", "config", "show", "--json"])
    assert cfg_show.exit_code == 0, cfg_show.output
    assert json.loads(cfg_show.output)["network"]["relay_url"] == "https://custom.relay.test"

    monkeypatch.setenv("CLAUDECODE", "1")
    panic_res = runner.invoke(cli, ["trust", "panic", "--json"])
    assert panic_res.exit_code == EXIT_HUMAN_REQUIRED
    assert json.loads(panic_res.output)["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"


def test_hooks_emit_syke_mesh_and_block_direct_key_and_panic(tmp_path: Path) -> None:
    fake_home = tmp_path / "u"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".claude" / "skills").mkdir(parents=True)
    (fake_home / ".codex" / "skills").mkdir(parents=True)
    (fake_home / ".syke" / "workspace").mkdir(parents=True)
    (fake_home / ".syke" / "workspace" / "MEMEX.md").write_text(
        "# MEMEX\nWorking on PR 2.\n", encoding="utf-8"
    )
    install_harness_integrations(_get_skill_content(), home=fake_home)

    agy_ss = fake_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"
    agy_guard = fake_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "guard_share.py"

    # Unpaired -> NO <syke_mesh tag emitted
    p_unpaired = subprocess.run(
        [sys.executable, str(agy_ss)],
        input="{}",
        env={"HOME": str(fake_home), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    msg_unpaired = json.loads(p_unpaired.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "<syke_memex" in msg_unpaired
    assert "<syke_mesh" not in msg_unpaired

    # Paired -> compact <syke_mesh tag emitted
    _seed_paired_mesh(fake_home, this_name="laptop-a", peer_name="workstation-b")
    p_paired = subprocess.run(
        [sys.executable, str(agy_ss)],
        input="{}",
        env={"HOME": str(fake_home), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    msg_paired = json.loads(p_paired.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert '<syke_mesh this="laptop-a"' in msg_paired
    assert "workstation-b(awake)" in msg_paired

    # Guards block `--direct-key` and `trust panic`
    for blocked_cmd in ("syke page save foo.html --direct-key", "syke trust panic"):
        g = subprocess.run(
            [sys.executable, str(agy_guard)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": blocked_cmd}}}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(g.stdout)["decision"] == "deny"
