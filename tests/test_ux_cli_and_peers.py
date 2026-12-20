"""Tests for peer safety, liveness parity, compact setup/search, and CLI & prompt polish."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from syke.cli_commands.page import _clean_device_name, _normalize_source_machine
from syke.cli_support.discovery import (
    _classify_liveness,
    build_orientation_payload,
    render_human_orientation,
    search_capabilities,
)
from syke.cli_support.setup_support import build_setup_inspect_payload
from syke.db import SykeDB
from syke.distribution.context_files import _get_skill_content
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import cli
from syke.llm.backends import AskEvent
from syke.llm.pi_client import PiProviderCatalogEntry
from syke.net.ask_remote import RemotePeerError, resolve_peer_target
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    register_paired_peer,
    revoke_device,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.peer_state import PeerStateDB, read_paired_peers_readonly
from syke.runtime.prompt_context import build_foreground_turn_bundle, build_prompt
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW_STR = "2026-12-19 12:00 UTC (UTC+0)"


def _seed_owner(home: Path, machine_name: str = "alpha-host"):
    owner = load_or_create_owner_identity(home=home)
    state = ensure_owner_host_initialized(home=home)
    state["this_device"]["name"] = machine_name
    save_devices_state(state, home=home)
    return owner


# ---------------------------------------------------------------------------
# 1. C5: Duplicate peer name dedup, ambiguous revoke/resolve refusal, discovery & hooks
# ---------------------------------------------------------------------------


def test_register_paired_peer_deduplicates_colliding_names_and_preserves_repair(
    tmp_path: Path,
) -> None:
    owner = _seed_owner(tmp_path)
    pk1 = "1" * 64
    pk2 = "2" * 64
    pk3 = "3" * 64

    for pk in (pk1, pk2, pk3):
        cert = sign_device_cert(owner, device_pubkey_hex=pk, device_name="Browser", device_os="iOS")
        register_paired_peer(
            peer_pubkey=pk,
            peer_name="Browser",
            peer_os="iOS",
            cert_json=cert,
            home=tmp_path,
        )

    state = load_devices_state(home=tmp_path)
    assert state["peers"][pk1]["name"] == "Browser"
    assert state["peers"][pk2]["name"] == "Browser 2"
    assert state["peers"][pk3]["name"] == "Browser 3"

    # Re-pairing the same pubkey preserves its existing name rather than bumping suffix.
    cert1 = sign_device_cert(owner, device_pubkey_hex=pk1, device_name="Browser", device_os="iOS")
    register_paired_peer(
        peer_pubkey=pk1,
        peer_name="Browser",
        peer_os="iOS",
        cert_json=cert1,
        home=tmp_path,
    )
    assert load_devices_state(home=tmp_path)["peers"][pk1]["name"] == "Browser"

    # Revoking pk1 frees "Browser" for a new device.
    revoked_pk, _ = revoke_device(pk1[:12], home=tmp_path)
    assert revoked_pk == pk1
    pk4 = "4" * 64
    cert4 = sign_device_cert(owner, device_pubkey_hex=pk4, device_name="Browser", device_os="iOS")
    register_paired_peer(
        peer_pubkey=pk4,
        peer_name="Browser",
        peer_os="iOS",
        cert_json=cert4,
        home=tmp_path,
    )
    assert load_devices_state(home=tmp_path)["peers"][pk4]["name"] == "Browser"


def test_revoke_device_and_resolve_peer_refuse_ambiguous_matches(tmp_path: Path) -> None:
    owner = _seed_owner(tmp_path)
    pk1 = "aa1111111111" + ("1" * 52)
    pk2 = "bb2222222222" + ("2" * 52)
    cert1 = sign_device_cert(
        owner, device_pubkey_hex=pk1, device_name="workstation", device_os="Linux"
    )
    cert2 = sign_device_cert(
        owner, device_pubkey_hex=pk2, device_name="workstation", device_os="Linux"
    )

    # Simulate legacy devices.json with two colliding peer names before dedup existed.
    state = load_devices_state(home=tmp_path)
    state["peers"] = {
        pk1: {
            "pubkey": pk1,
            "name": "workstation",
            "os": "Linux",
            "role": "own_device",
            "is_admin": False,
            "cert_json": cert1,
            "paired_at": int(time.time()),
        },
        pk2: {
            "pubkey": pk2,
            "name": "workstation",
            "os": "Linux",
            "role": "own_device",
            "is_admin": False,
            "cert_json": cert2,
            "paired_at": int(time.time()),
        },
    }
    save_devices_state(state, home=tmp_path)

    # 1. revoke_device must refuse ambiguous name and list both "name (pubkey[:12])"
    with pytest.raises(ValueError) as rev_exc:
        revoke_device("workstation", home=tmp_path)
    err_msg = str(rev_exc.value)
    assert f"workstation ({pk1[:12]})" in err_msg
    assert f"workstation ({pk2[:12]})" in err_msg
    # Neither peer was silently revoked
    assert set(load_devices_state(home=tmp_path)["peers"].keys()) == {pk1, pk2}

    # Empty needle also refused
    with pytest.raises(ValueError):
        revoke_device("   ", home=tmp_path)

    # 2. resolve_peer_target must refuse ambiguous name and list both "name (pubkey[:12])"
    with pytest.raises(RemotePeerError) as ask_exc:
        resolve_peer_target("workstation", home=tmp_path, require_ask_capability=True)
    assert ask_exc.value.code == "PEER_AMBIGUOUS"
    assert f"workstation ({pk1[:12]})" in str(ask_exc.value)
    assert f"workstation ({pk2[:12]})" in str(ask_exc.value)
    assert ask_exc.value.allowed_values == [pk1[:12], pk2[:12]]

    # 3. Unambiguous pubkey prefix resolves and revokes cleanly
    resolved = resolve_peer_target(pk2[:12], home=tmp_path, require_ask_capability=True)
    assert resolved.pubkey == pk2

    revoked_pk, updated = revoke_device(pk1[:12], home=tmp_path)
    assert revoked_pk == pk1
    assert set(updated["peers"].keys()) == {pk2}


def test_discovery_colliding_invoke_targets_ask_schema_live_peers_and_mesh_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = _seed_owner(tmp_path, machine_name="studio-host")
    now = int(time.time())

    desk_pk = "cc3333333333" + ("3" * 52)
    b1_pk = "dd4444444444" + ("4" * 52)
    b2_pk = "ee5555555555" + ("5" * 52)
    phone_pk = "ff6666666666" + ("6" * 52)

    # Write colliding legacy "Browser" entries plus one askable desktop and one iPhone.
    state = load_devices_state(home=tmp_path)
    state["peers"] = {
        desk_pk: {
            "pubkey": desk_pk,
            "name": "render-box",
            "os": "Linux",
            "role": "own_device",
            "is_admin": True,
            "cert_json": sign_device_cert(
                owner, device_pubkey_hex=desk_pk, device_name="render-box", device_os="Linux"
            ),
            "paired_at": now,
        },
        b1_pk: {
            "pubkey": b1_pk,
            "name": "Browser",
            "os": "Browser",
            "role": "own_device",
            "is_admin": False,
            "cert_json": sign_device_cert(
                owner, device_pubkey_hex=b1_pk, device_name="Browser", device_os="Browser"
            ),
            "paired_at": now,
        },
        b2_pk: {
            "pubkey": b2_pk,
            "name": "Browser",
            "os": "Browser",
            "role": "own_device",
            "is_admin": False,
            "cert_json": sign_device_cert(
                owner, device_pubkey_hex=b2_pk, device_name="Browser", device_os="Browser"
            ),
            "paired_at": now,
        },
        phone_pk: {
            "pubkey": phone_pk,
            "name": "iPhone",
            "os": "iOS",
            "role": "own_device",
            "is_admin": False,
            "cert_json": sign_device_cert(
                owner, device_pubkey_hex=phone_pk, device_name="iPhone", device_os="iOS"
            ),
            "paired_at": now,
        },
    }
    save_devices_state(state, home=tmp_path)

    ps = PeerStateDB(home=tmp_path)
    for pk, name, os_name, can_ask in (
        (desk_pk, "render-box", "Linux", True),
        (b1_pk, "Browser", "Browser", False),
        (b2_pk, "Browser", "Browser", False),
        (phone_pk, "iPhone", "iOS", False),
    ):
        ps.upsert_peer_card(
            peer_pubkey=pk,
            peer_name=name,
            os_name=os_name,
            capabilities={"remote_ask": can_ask},
            last_seen_at=now - 1200,  # recent (20 min ago)
        )

    # 1. Orientation card uses pubkey_prefix for colliding "Browser" peers, name for unique peer.
    orient = build_orientation_payload("alice", home=tmp_path, write_cache=False)
    peers_by_pk = {p["pubkey_prefix"]: p for p in orient["data"]["peers"]}
    assert peers_by_pk[b1_pk[:12]]["invoke"]["inspect"] == f"syke peers inspect {b1_pk[:12]} --json"
    assert peers_by_pk[b2_pk[:12]]["invoke"]["inspect"] == f"syke peers inspect {b2_pk[:12]} --json"
    assert peers_by_pk[desk_pk[:12]]["invoke"]["inspect"] == "syke peers inspect render-box --json"
    assert "ask" not in peers_by_pk[b1_pk[:12]]["invoke"]
    assert "ask" not in peers_by_pk[phone_pk[:12]]["invoke"]

    # 2. `syke ask --schema` excludes non-askable Browser & iPhone from live_peers!
    runner = CliRunner()
    ask_schema = json.loads(runner.invoke(cli, ["ask", "--schema"]).output)
    assert ask_schema["live_peers"] == ["render-box"]
    on_param = next(p for p in ask_schema["parameters"] if p["name"] == "on_peer")
    assert "render-box" in on_param["live_choices"]
    assert "Browser" not in on_param["live_choices"]
    assert "iPhone" not in on_param["live_choices"]

    # 3. `<syke_mesh>` hook disambiguates colliding "Browser" names with (<prefix[:6]>)
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".syke" / "workspace").mkdir(parents=True)
    (tmp_path / ".syke" / "workspace" / "MEMEX.md").write_text(
        "# MEMEX\nReady.\n", encoding="utf-8"
    )
    install_harness_integrations(_get_skill_content(), home=tmp_path)
    agy_ss = tmp_path / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"
    proc = subprocess.run(
        [sys.executable, str(agy_ss)],
        input="{}",
        env={"HOME": str(tmp_path), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    msg = json.loads(proc.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert f"Browser({b1_pk[:6]})(recent)" in msg
    assert f"Browser({b2_pk[:6]})(recent)" in msg
    assert "render-box(recent)" in msg


# ---------------------------------------------------------------------------
# 2. Cross-device liveness parity (peer_state.py == discovery.py)
# ---------------------------------------------------------------------------


def test_peer_state_liveness_matches_discovery_awake_recent_asleep_and_sorts(
    tmp_path: Path,
) -> None:
    owner = _seed_owner(tmp_path)
    now = 1_800_000_000
    peers_spec = [
        ("1" * 64, "zeta-asleep", now - 7200, "asleep"),
        ("2" * 64, "beta-recent", now - 1800, "recent"),
        ("3" * 64, "alpha-awake", now - 300, "awake"),
    ]
    ps = PeerStateDB(home=tmp_path)
    for pk, name, seen_ts, expected in peers_spec:
        cert = sign_device_cert(owner, device_pubkey_hex=pk, device_name=name, device_os="Linux")
        register_paired_peer(
            peer_pubkey=pk,
            peer_name=name,
            peer_os="Linux",
            cert_json=cert,
            home=tmp_path,
        )
        ps.upsert_peer_card(
            peer_pubkey=pk,
            peer_name=name,
            os_name="Linux",
            capabilities={"remote_ask": True},
            last_seen_at=seen_ts,
        )
        assert _classify_liveness(seen_ts, now) == expected

    readonly = read_paired_peers_readonly(home=tmp_path, askable_only=False, now=now)
    assert [(p["name"], p["liveness"]) for p in readonly] == [
        ("alpha-awake", "awake"),
        ("beta-recent", "recent"),
        ("zeta-asleep", "asleep"),
    ]


# ---------------------------------------------------------------------------
# 3. C7: Compact setup --json, capability search, spaces in orientation, bare syke, no stale hints
# ---------------------------------------------------------------------------


def test_setup_inspect_json_is_compact_and_supports_all_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    # Simulate a huge 40-provider catalog with 100+ models each (like Bedrock/OpenRouter)
    big_catalog = tuple(
        PiProviderCatalogEntry(
            id=f"provider-{idx}",
            models=tuple(f"model-{idx}-{m}" for m in range(120)),
            available_models=tuple(f"model-{idx}-{m}" for m in range(120)),
            default_model=f"model-{idx}-0",
            oauth=(idx == 0),
        )
        for idx in range(40)
    )
    monkeypatch.setattr("syke.llm.pi_client.get_pi_provider_catalog", lambda: big_catalog)
    monkeypatch.setattr("syke.llm.env.get_pi_provider_catalog", lambda: big_catalog)
    monkeypatch.setattr("syke.cli_support.setup_support.setup_source_inventory", lambda: [])
    monkeypatch.setattr(
        "syke.cli_support.setup_support.setup_runtime_payload",
        lambda: {"launcher": "/bin/pi", "installed": True, "ready": True, "version": "1.0"},
    )
    monkeypatch.setattr(
        "syke.cli_support.setup_support.setup_daemon_viability_payload",
        lambda: {"platform": "Linux", "running": True, "registered": True, "installable": True},
    )
    monkeypatch.setattr("syke.daemon.ipc.daemon_runtime_status", lambda _u: {"alive": True})
    monkeypatch.setattr(
        "syke.runtime.macos_filesystem_access.macos_filesystem_access_status",
        lambda: {"applicable": False, "ok": True},
    )

    compact_payload = build_setup_inspect_payload(user_id="alice", cli_provider=None)
    compact_text = json.dumps(compact_payload, indent=2)
    assert len(compact_text) < 15_000, f"Compact setup --json too large: {len(compact_text)} bytes"
    for required_key in (
        "ok",
        "schema_version",
        "mode",
        "user",
        "provider",
        "provider_choices",
        "sources",
        "selected_sources",
        "filesystem_access",
        "setup_targets",
        "runtime",
        "daemon",
        "daemon_runtime",
    ):
        assert required_key in compact_payload
    unconfigured = compact_payload["provider_choices"][1]
    assert unconfigured["model_count"] == 120
    assert "models" not in unconfigured

    full_payload = build_setup_inspect_payload(user_id="alice", cli_provider=None, all_models=True)
    assert len(full_payload["provider_choices"][1]["models"]) == 120

    # CLI wiring: `syke setup --json` vs `syke setup --json --all-models`
    runner = CliRunner()
    res_compact = runner.invoke(cli, ["setup", "--json"])
    assert res_compact.exit_code == 0, res_compact.output
    assert len(res_compact.output) < 15_000

    res_all = runner.invoke(cli, ["setup", "--json", "--all-models"])
    assert res_all.exit_code == 0, res_all.output
    assert len(json.loads(res_all.output)["provider_choices"][1]["models"]) == 120


def test_capability_search_tight_matching_and_web_entry(tmp_path: Path) -> None:
    # `syke --search "web"` finds `syke setup web --open` immediately (#1)
    web_res = search_capabilities("web", home=tmp_path)
    web_cmds = [m["command"] for m in web_res["matches"]]
    assert web_cmds and web_cmds[0] == "syke setup web --open", web_cmds

    # `syke --search "thread"` must NOT falsely match `syke memex` via "read" inside "thread"
    thread_res = search_capabilities("thread", home=tmp_path)
    thread_cmds = [m["command"] for m in thread_res["matches"]]
    assert "syke memex" not in thread_cmds, thread_cmds

    # `syke --search "spaces"` and `syke --search "pair"` match expected primary commands
    spaces_cmds = [m["command"] for m in search_capabilities("spaces", home=tmp_path)["matches"]]
    assert any("syke setup spaces" in c for c in spaces_cmds), spaces_cmds
    pair_cmds = [m["command"] for m in search_capabilities("pair", home=tmp_path)["matches"]]
    assert pair_cmds and "syke peers pair" in pair_cmds[0], pair_cmds


def test_orientation_includes_spaces_and_bare_syke_shows_web_url_and_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SYKE_WEB_ENABLED", raising=False)
    monkeypatch.delenv("SYKE_WEB_PORT", raising=False)
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)

    # Empty spaces -> []
    p_empty = build_orientation_payload("alice", home=tmp_path, write_cache=False)
    assert p_empty["data"]["spaces"] == []

    # Add a local-only space -> reflected cleanly in data["spaces"]
    work_dir = tmp_path / "client-work"
    work_dir.mkdir()
    add_space("client", [str(work_dir)], name="Client", local_only=True, home=tmp_path)

    p_with_space = build_orientation_payload("alice", home=tmp_path, write_cache=False)
    assert p_with_space["data"]["spaces"] == [
        {"id": "client", "name": "Client", "local_only": True, "roots_count": 1}
    ]

    # Bare `syke` human summary includes local Web UI URL + calm warning line with doctor hint
    human = render_human_orientation(p_with_space)
    assert "http://127.0.0.1:8765" in human
    assert "syke trust doctor" in human

    # Entrypoint help and SKILL.md mention spaces and web under setup
    runner = CliRunner()
    help_out = runner.invoke(cli, ["--help"]).output
    setup_line = next(line for line in help_out.splitlines() if line.strip().startswith("setup"))
    assert "web" in setup_line
    assert "spaces" in setup_line

    skill_text = (REPO_ROOT / "syke" / "distribution" / "SKILL.md").read_text(encoding="utf-8")
    skill_setup_line = next(
        line for line in skill_text.splitlines() if line.strip().startswith("| `syke setup`")
    )
    assert "`web`" in skill_setup_line
    assert "`spaces`" in skill_setup_line


def test_zero_stale_syke_auth_hints_in_owned_files() -> None:
    owned_auth_files = (
        REPO_ROOT / "syke" / "cli_support" / "setup_support.py",
        REPO_ROOT / "syke" / "llm" / "env.py",
        REPO_ROOT / "syke" / "cli_support" / "auth_flow.py",
        REPO_ROOT / "syke" / "cli_commands" / "auth.py",
        REPO_ROOT / "syke" / "cli_commands" / "setup.py",
    )
    stale_re = re.compile(r"\bsyke auth\b")
    for path in owned_auth_files:
        text = path.read_text(encoding="utf-8")
        assert stale_re.search(text) is None, f"Stale 'syke auth' hint found in {path}"


# ---------------------------------------------------------------------------
# 4. Human CLI polish: page device name & ask terminal status lines
# ---------------------------------------------------------------------------


def test_page_clean_device_name_uses_devices_json_and_strips_local_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fallback strips `.local` Bonjour suffix
    monkeypatch.setattr("syke.cli_commands.page.socket.gethostname", lambda: "studio-book.local")
    assert _clean_device_name(home=tmp_path) == "studio-book"
    assert _normalize_source_machine("studio-book.local", home=tmp_path) == "studio-book"

    # Explicit devices.json this_device.name takes precedence
    _seed_owner(tmp_path, machine_name="desk-station")
    assert _clean_device_name(home=tmp_path) == "desk-station"


def test_ask_terminal_shows_calm_status_by_default_and_raw_trace_when_verbose(
    cli_runner: CliRunner,
) -> None:
    fake_db = MagicMock()

    def _fake_run_ask(*, db, user_id, question, on_event):
        del db, user_id, question
        on_event(AskEvent(type="thinking", content="SECRET_COT_CHAIN_OF_THOUGHT"))
        on_event(
            AskEvent(
                type="tool_call",
                content="bash",
                metadata={"input": {"command": "sqlite3 ~/.syke/workspace/syke.db 'SELECT 1'"}},
            )
        )
        on_event(AskEvent(type="text", content="Here is your grounded answer."))
        return "Here is your grounded answer.", {
            "provider": "openai",
            "duration_ms": 120,
            "cost_usd": 0.001,
            "input_tokens": 10,
            "output_tokens": 12,
            "tool_calls": 1,
        }

    with (
        patch("syke.cli_commands.ask.get_db", return_value=fake_db),
        patch("syke.llm.env.resolve_provider", return_value=SimpleNamespace(id="openai")),
        patch("syke.llm.pi_runtime.run_ask", side_effect=_fake_run_ask),
    ):
        normal = cli_runner.invoke(cli, ["--user", "test", "ask", "what is new?"])
        verbose_root = cli_runner.invoke(cli, ["--user", "test", "-v", "ask", "what is new?"])
        verbose_sub = cli_runner.invoke(cli, ["--user", "test", "ask", "-v", "what is new?"])

    assert normal.exit_code == 0, normal.output
    assert "Here is your grounded answer." in normal.output
    assert "SECRET_COT_CHAIN_OF_THOUGHT" not in normal.output
    assert "↳ bash(" not in normal.output
    assert "Thinking…" in normal.output
    assert "Searching memory…" in normal.output

    for verbose in (verbose_root, verbose_sub):
        assert verbose.exit_code == 0, verbose.output
        assert "SECRET_COT_CHAIN_OF_THOUGHT" in verbose.output
        assert "↳ bash(" in verbose.output


# ---------------------------------------------------------------------------
# 5. Touchpoint 5: Conversational prompt polish (foreground vs CLI prompt)
# ---------------------------------------------------------------------------


def test_foreground_turn_bundle_mobile_brevity_and_spawn_worker_peer_delegation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    sessions = tmp_path / "control" / "sessions"
    workspace.mkdir(parents=True)
    sessions.mkdir(parents=True)
    db = SykeDB(workspace / "syke.db", user_id="alice")
    try:
        home = tmp_path / "home"
        owner = _seed_owner(home, machine_name="studio-host")
        peer_pk = "7" * 64
        register_paired_peer(
            peer_pubkey=peer_pk,
            peer_name="worker-node",
            peer_os="Linux",
            cert_json=sign_device_cert(
                owner, device_pubkey_hex=peer_pk, device_name="worker-node", device_os="Linux"
            ),
            home=home,
        )
        PeerStateDB(home=home).upsert_peer_card(
            peer_pubkey=peer_pk,
            peer_name="worker-node",
            os_name="Linux",
            capabilities={"remote_ask": True},
            last_seen_at=int(time.time()) - 60,
        )

        bundle = build_foreground_turn_bundle(
            workspace,
            db=db,
            user_id="alice",
            question="what happened on worker-node?",
            now=NOW_STR,
            home=home,
            session_dir=sessions,
            sender_name="Phone",
        )
        syke_memory = str(bundle["sections"]["syke_memory"])  # type: ignore[index]
        user_msg = str(bundle["user_message"])
        assert 'device="Phone"' in user_msg
        assert "When device is a phone" not in syke_memory
        assert 'spawn_worker(on_peer="<peer>")' in syke_memory
        assert "syke ask --on" not in syke_memory

        # Non-chat CLI build_prompt keeps `syke ask --on <peer>`
        cli_prompt = build_prompt(
            workspace,
            db=db,
            user_id="alice",
            now=NOW_STR,
            home=home,
            context="ask",
            session_dir=sessions,
            answer_obligation="check worker-node",
        )
        assert "syke ask --on <peer>" in cli_prompt
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. OSS neutrality: no personal paths, emails, hosts or public IPs
# ---------------------------------------------------------------------------

_PERSONAL_PATTERNS = (
    re.compile(r"/(?:users|home)/[a-z][a-z0-9._-]*/"),
    re.compile(r"[a-z0-9._%+-]+@gmail\.com"),
    re.compile(r"[a-z0-9-]+\.vps\.[a-z0-9.-]+"),
)
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\d)")


def _is_public_ipv4(candidate: str) -> bool:
    try:
        return ipaddress.ip_address(candidate).is_global
    except ValueError:
        return False


def _personal_identifier_hits(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").lower()
    hits = [m.group(0) for pattern in _PERSONAL_PATTERNS for m in pattern.finditer(text)]
    hits += [m.group(0) for m in _IPV4.finditer(text) if _is_public_ipv4(m.group(0))]
    terms = [t.strip().lower() for t in os.environ.get("SYKE_FORBIDDEN_TERMS", "").split(",")]
    hits += [
        term
        for term in terms
        if term and re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text)
    ]
    return hits


def test_peer_and_cli_files_have_no_personal_identifiers() -> None:
    checked = (
        REPO_ROOT / "syke" / "net" / "devices.py",
        REPO_ROOT / "syke" / "net" / "ask_remote.py",
        REPO_ROOT / "syke" / "net" / "peer_state.py",
        REPO_ROOT / "syke" / "distribution" / "hooks.py",
        REPO_ROOT / "syke" / "cli_support" / "discovery.py",
        REPO_ROOT / "syke" / "cli_support" / "setup_support.py",
        REPO_ROOT / "syke" / "cli_support" / "auth_flow.py",
        REPO_ROOT / "syke" / "cli_commands" / "setup.py",
        REPO_ROOT / "syke" / "cli_commands" / "auth.py",
        REPO_ROOT / "syke" / "cli_commands" / "page.py",
        REPO_ROOT / "syke" / "cli_commands" / "ask.py",
        REPO_ROOT / "syke" / "llm" / "env.py",
        REPO_ROOT / "syke" / "entrypoint.py",
        REPO_ROOT / "syke" / "runtime" / "prompt_context.py",
        Path(__file__).resolve(),
    )
    for path in checked:
        assert _personal_identifier_hits(path) == [], path
