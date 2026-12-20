"""Tests for runtime proposal web APIs, Mac/local web UI approval cards, and viewer PWA controls."""

from __future__ import annotations

import json
import logging
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from syke.daemon.web import SykeWebServer
from syke.runtime.threads import ThreadManager, WebEventBus

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = REPO_ROOT / "viewer"
LOCAL_WEB_HTML = REPO_ROOT / "syke" / "runtime" / "web" / "index.html"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_call(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data: bytes | None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
    else:
        data = body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, hdrs, err.read()


def _post_headers(base: str, pair_token: str) -> dict[str, str]:
    return {
        "Origin": base,
        "Content-Type": "application/json",
        "X-Syke-Local": "1",
        "X-Syke-Pair-Token": pair_token,
        "Sec-Fetch-Site": "same-origin",
    }


def _sample_proposal(
    pid: str = "prop_demo_1",
    *,
    thread_id: str = "thr_1",
    action: str = "switch_model",
    status: str = "pending",
    needs_api_key: bool = False,
    oauth_url: str = "",
    oauth_code: str = "",
    oauth_needs_input: bool = False,
) -> dict[str, Any]:
    return {
        "id": pid,
        "thread_id": thread_id,
        "action": action,
        "title": "Switch workstation to openai / gpt-5",
        "params": {
            "provider": "openai",
            "model": "gpt-5",
            "thinking_level": "high",
            "base_url": "",
            "api": "",
            "target_version": "",
        },
        "needs_api_key": needs_api_key,
        "status": status,
        "result_message": "",
        "oauth_url": oauth_url,
        "oauth_code": oauth_code,
        "oauth_instructions": "",
        "oauth_needs_input": oauth_needs_input,
        "oauth_input_prompt": "",
        "origin_machine": "workstation",
        "created_at": 1797780000.0,
        "updated_at": 1797780000.0,
        "expires_at": 1797780900.0,
    }


class _ThreadStoreWithProposals(ThreadManager):
    """ThreadManager subclass implementing list_proposals for API contract tests."""

    def __init__(self, db_path: Path, proposals: list[dict[str, Any]]) -> None:
        super().__init__(db_path)
        self._proposals = list(proposals)

    def list_proposals(
        self, *, thread_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows = self._proposals
        if thread_id is not None:
            rows = [p for p in rows if p.get("thread_id") == thread_id]
        return rows[:limit]


class _PartialMockStore:
    """Minimal thread manager mock WITHOUT list_proposals to verify defensive fallback."""

    def __init__(self) -> None:
        self.event_bus = WebEventBus()

    def get_thread(self, tid: str) -> dict[str, Any] | None:
        if tid == "thr_partial":
            return {"id": "thr_partial", "title": "Partial", "status": "idle", "space_id": ""}
        return None

    def get_messages(self, tid: str) -> list[dict[str, Any]]:
        _ = tid
        return []

    def list_threads(self, *, limit: int = 40, space_id: str | None = None) -> list[dict[str, Any]]:
        _ = limit, space_id
        return []

    def list_workers(self, thread_id: str) -> list[dict[str, Any]]:
        _ = thread_id
        return []

    def is_thread_active(self, thread_id: str) -> bool:
        _ = thread_id
        return False


@contextmanager
def _start_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    thread_manager: Any = None,
):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    html_path = tmp_path / "index.html"
    html_path.write_text(
        "<!doctype html><html><head></head><body>ok</body></html>", encoding="utf-8"
    )
    port = _free_port()
    srv = SykeWebServer(
        "tester",
        port,
        html_path,
        thread_manager=thread_manager,
        pair_requires_session=False,
    )
    assert srv.start() is True
    try:
        yield srv, f"http://127.0.0.1:{port}", port
    finally:
        srv.stop()


def _run_node(args: list[str], script: str) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [node, *args, "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "Expected JSON output from Node script"
    return json.loads(lines[-1])


# ── 1. Web API: GET proposals + partial store fallback + SSE worker ─────────


def test_web_get_proposals_and_partial_store_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p1 = _sample_proposal("prop_a", thread_id="thr_1")
    p2 = _sample_proposal("prop_b", thread_id="thr_2", action="upgrade_pi")
    store = _ThreadStoreWithProposals(tmp_path / "threads.sqlite", [p1, p2])
    store.create_thread(thread_id="thr_1", title="Thread 1")
    store.create_thread(thread_id="thr_2", title="Thread 2")

    with _start_web(tmp_path, monkeypatch, thread_manager=store) as (_srv, base, _port):
        # GET /api/threads/<id> includes thread-scoped proposals
        st_th, _, raw_th = _http_call(f"{base}/api/threads/thr_1")
        assert st_th == 200
        th_data = json.loads(raw_th)
        assert th_data["ok"] is True
        assert [p["id"] for p in th_data["proposals"]] == ["prop_a"]

        # GET /api/runtime/proposals returns all proposals or filters by ?thread_id=
        st_all, _, raw_all = _http_call(f"{base}/api/runtime/proposals")
        assert st_all == 200
        all_data = json.loads(raw_all)
        assert all_data["ok"] is True
        assert [p["id"] for p in all_data["proposals"]] == ["prop_a", "prop_b"]

        st_flt, _, raw_flt = _http_call(f"{base}/api/runtime/proposals?thread_id=thr_2")
        assert st_flt == 200
        flt_data = json.loads(raw_flt)
        assert flt_data["ok"] is True
        assert [p["id"] for p in flt_data["proposals"]] == ["prop_b"]

        # Invalid thread_id query parameter rejected cleanly
        st_bad, _, _ = _http_call(f"{base}/api/runtime/proposals?thread_id=bad$id")
        assert st_bad == 400

        # /sse-worker.js forwards proposal_update events
        st_sw, _, raw_sw = _http_call(f"{base}/sse-worker.js")
        assert st_sw == 200
        assert '"proposal_update"' in raw_sw.decode("utf-8")

    # Partial store mock without list_proposals must never break GET endpoints
    partial_store = _PartialMockStore()
    with _start_web(tmp_path / "partial", monkeypatch, thread_manager=partial_store) as (
        _srv2,
        base2,
        _port2,
    ):
        st_t, _, raw_t = _http_call(f"{base2}/api/threads/thr_partial")
        assert st_t == 200
        assert json.loads(raw_t)["proposals"] == []

        st_p, _, raw_p = _http_call(f"{base2}/api/runtime/proposals")
        assert st_p == 200
        assert json.loads(raw_p) == {"ok": True, "proposals": []}


def test_web_list_remote_proposals_merge_and_dedupe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR1/P1-7: web.py merges local + list_remote proposals deduplicated by id (newest updated_at)."""
    local_old = {
        **_sample_proposal("prop_shared", thread_id="thr_1", status="pending"),
        "created_at": 100.0,
        "updated_at": 105.0,
    }
    local_newer = {
        **_sample_proposal("prop_local_wins", thread_id="thr_1", status="applied"),
        "created_at": 110.0,
        "updated_at": 200.0,
        "result_message": "Local newer state",
    }
    store = _ThreadStoreWithProposals(tmp_path / "threads.sqlite", [local_old, local_newer])
    store.create_thread(thread_id="thr_1", title="Remote merge test")

    remote_calls: list[dict[str, Any]] = []

    # Deliberately accept ONLY thread_id (no limit arg) to verify flexible signature handling
    def _list_remote(*, thread_id: str | None = None) -> list[dict[str, Any]]:
        remote_calls.append({"thread_id": thread_id})
        rows = [
            {
                **_sample_proposal("prop_shared", thread_id="thr_1", status="applied"),
                "origin_machine": "remote-workstation",
                "created_at": 100.0,
                "updated_at": 150.0,
                "result_message": "Remote newer state",
            },
            {
                **_sample_proposal("prop_local_wins", thread_id="thr_1", status="pending"),
                "origin_machine": "remote-workstation",
                "created_at": 110.0,
                "updated_at": 120.0,
            },
            {
                **_sample_proposal("prop_remote_only", thread_id="thr_1", status="awaiting_oauth"),
                "origin_machine": "remote-workstation",
                "created_at": 120.0,
                "updated_at": 130.0,
            },
            {
                **_sample_proposal("prop_other_thread", thread_id="thr_2", status="pending"),
                "origin_machine": "remote-workstation",
                "created_at": 130.0,
                "updated_at": 140.0,
            },
        ]
        # Intentionally return unfiltered list to verify web.py enforces thread_id scoping
        return rows

    with _start_web(tmp_path, monkeypatch, thread_manager=store) as (srv, base, _port):
        srv.set_runtime_control_handlers(list_remote=_list_remote)

        # 1. GET /api/threads/thr_1 merges local + remote, dedupes by id keeping newest updated_at,
        #    and excludes prop_other_thread (thr_2).
        st_th, _, raw_th = _http_call(f"{base}/api/threads/thr_1")
        assert st_th == 200
        th_props = json.loads(raw_th)["proposals"]
        assert [p["id"] for p in th_props] == [
            "prop_shared",
            "prop_local_wins",
            "prop_remote_only",
        ]
        by_id = {p["id"]: p for p in th_props}
        assert by_id["prop_shared"]["status"] == "applied"
        assert by_id["prop_shared"]["result_message"] == "Remote newer state"
        assert by_id["prop_local_wins"]["status"] == "applied"
        assert by_id["prop_local_wins"]["result_message"] == "Local newer state"
        assert by_id["prop_remote_only"]["origin_machine"] == "remote-workstation"

        # 2. GET /api/runtime/proposals (all) includes both threads, newest-first
        st_all, _, raw_all = _http_call(f"{base}/api/runtime/proposals")
        assert st_all == 200
        all_props = json.loads(raw_all)["proposals"]
        assert [p["id"] for p in all_props] == [
            "prop_other_thread",
            "prop_remote_only",
            "prop_local_wins",
            "prop_shared",
        ]

        # 3. GET /api/runtime/proposals?thread_id=thr_2 returns only thr_2 remote proposal
        st_t2, _, raw_t2 = _http_call(f"{base}/api/runtime/proposals?thread_id=thr_2")
        assert st_t2 == 200
        t2_props = json.loads(raw_t2)["proposals"]
        assert [p["id"] for p in t2_props] == ["prop_other_thread"]

    assert {"thread_id": "thr_1"} in remote_calls
    assert {"thread_id": None} in remote_calls
    assert {"thread_id": "thr_2"} in remote_calls

    # 4. Partial store without list_proposals still returns list_remote proposals
    partial_store = _PartialMockStore()
    with _start_web(tmp_path / "partial_remote", monkeypatch, thread_manager=partial_store) as (
        srv2,
        base2,
        _port2,
    ):
        srv2.set_runtime_control_handlers(
            list_remote=lambda *, thread_id=None, limit=20: [
                _sample_proposal("prop_from_remote", thread_id="thr_partial")
            ][:limit]
        )
        st_pr, _, raw_pr = _http_call(f"{base2}/api/threads/thr_partial")
        assert st_pr == 200
        assert [p["id"] for p in json.loads(raw_pr)["proposals"]] == ["prop_from_remote"]


# ── 2. Web API: POST approve/reject/oauth-input + zero secret logging ───────


def test_web_runtime_control_post_routes_and_zero_secret_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = _ThreadStoreWithProposals(tmp_path / "threads.sqlite", [])
    calls: list[dict[str, Any]] = []
    secret_key = "sk-live-secret-never-log-998877"
    oauth_secret_cb = "https://localhost:1455/cb?code=secret-oauth-4433"

    with _start_web(tmp_path, monkeypatch, thread_manager=store) as (srv, base, _port):
        hdrs = _post_headers(base, srv.web_pair_token)

        # Unconfigured handlers return 503
        for suffix, body in (
            ("approve", {"api_key": "ignored"}),
            ("reject", {}),
            ("oauth-input", {"value": "abc"}),
        ):
            st_503, _, raw_503 = _http_call(
                f"{base}/api/runtime/proposals/prop_1/{suffix}",
                method="POST",
                body=body,
                headers=hdrs,
            )
            assert st_503 == 503
            assert json.loads(raw_503)["ok"] is False

        def _approve(proposal_id: str, *, api_key: str = "", oauth_code: str = "") -> Any:
            calls.append(
                {
                    "fn": "approve",
                    "proposal_id": proposal_id,
                    "api_key": api_key,
                    "oauth_code": oauth_code,
                }
            )
            if proposal_id == "prop_boom":
                raise RuntimeError(f"upstream failed with {api_key}")
            if proposal_id == "prop_valerr":
                raise ValueError(f"bad key {api_key}")
            return 200, {
                "ok": True,
                "proposal": _sample_proposal(proposal_id, status="applying"),
            }

        def _reject(proposal_id: str) -> Any:
            calls.append({"fn": "reject", "proposal_id": proposal_id})
            return {
                "ok": True,
                "proposal": _sample_proposal(proposal_id, status="rejected"),
            }

        def _oauth_input(proposal_id: str, value: str) -> Any:
            calls.append({"fn": "oauth_input", "proposal_id": proposal_id, "value": value})
            return {
                "ok": True,
                "proposal": _sample_proposal(proposal_id, status="applying"),
            }

        # Attach handlers AFTER server has already started
        srv.set_runtime_control_handlers(
            approve=_approve,
            reject=_reject,
            oauth_input=_oauth_input,
        )

        # 1. Approve passes api_key and oauth_code cleanly
        st_app, _, raw_app = _http_call(
            f"{base}/api/runtime/proposals/prop_1/approve",
            method="POST",
            body={"api_key": secret_key, "oauth_code": "code-123"},
            headers=hdrs,
        )
        assert st_app == 200
        assert json.loads(raw_app)["proposal"]["status"] == "applying"

        # 2. Reject works cleanly
        st_rej, _, raw_rej = _http_call(
            f"{base}/api/runtime/proposals/prop_2/reject",
            method="POST",
            body={},
            headers=hdrs,
        )
        assert st_rej == 200
        assert json.loads(raw_rej)["proposal"]["status"] == "rejected"

        # 3. OAuth input works and rejects empty value
        st_empty, _, _ = _http_call(
            f"{base}/api/runtime/proposals/prop_3/oauth-input",
            method="POST",
            body={"value": "   "},
            headers=hdrs,
        )
        assert st_empty == 400

        st_oa, _, raw_oa = _http_call(
            f"{base}/api/runtime/proposals/prop_3/oauth-input",
            method="POST",
            body={"value": oauth_secret_cb},
            headers=hdrs,
        )
        assert st_oa == 200
        assert json.loads(raw_oa)["proposal"]["status"] == "applying"

        # 4. Callback exceptions never leak secrets into response or logs
        st_err500, _, raw_err500 = _http_call(
            f"{base}/api/runtime/proposals/prop_boom/approve",
            method="POST",
            body={"api_key": secret_key},
            headers=hdrs,
        )
        assert st_err500 == 500
        assert secret_key not in raw_err500.decode("utf-8")

        st_err400, _, raw_err400 = _http_call(
            f"{base}/api/runtime/proposals/prop_valerr/approve",
            method="POST",
            body={"api_key": secret_key},
            headers=hdrs,
        )
        assert st_err400 == 400
        assert secret_key not in raw_err400.decode("utf-8")
        assert "[REDACTED]" in raw_err400.decode("utf-8")

        # 5. Invalid proposal ID rejected cleanly
        st_bad_id, _, _ = _http_call(
            f"{base}/api/runtime/proposals/bad$id/approve",
            method="POST",
            body={},
            headers=hdrs,
        )
        assert st_bad_id == 400

    assert calls[0] == {
        "fn": "approve",
        "proposal_id": "prop_1",
        "api_key": secret_key,
        "oauth_code": "code-123",
    }
    assert calls[1] == {"fn": "reject", "proposal_id": "prop_2"}
    assert calls[2] == {
        "fn": "oauth_input",
        "proposal_id": "prop_3",
        "value": oauth_secret_cb,
    }
    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_key not in all_logs
    assert oauth_secret_cb not in all_logs


# ── 3. Web API: Origin & CSRF guards on POST routes ─────────────────────────


def test_web_runtime_control_origin_and_csrf_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoked: list[str] = []

    with _start_web(tmp_path, monkeypatch) as (srv, base, _port):
        srv.set_runtime_control_handlers(
            approve=lambda pid, **_kw: invoked.append(f"approve:{pid}") or {"ok": True},
            reject=lambda pid: invoked.append(f"reject:{pid}") or {"ok": True},
            oauth_input=lambda pid, val: invoked.append(f"oauth:{pid}:{val}") or {"ok": True},
        )
        valid_hdrs = _post_headers(base, srv.web_pair_token)

        for endpoint, body in (
            ("/api/runtime/proposals/prop_1/approve", {}),
            ("/api/runtime/proposals/prop_1/reject", {}),
            ("/api/runtime/proposals/prop_1/oauth-input", {"value": "xyz"}),
        ):
            # Untrusted cross-origin Origin header
            bad_origin = {**valid_hdrs, "Origin": "https://evil.example"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=body, headers=bad_origin)
            assert st == 403

            # Missing Origin header
            no_origin = {k: v for k, v in valid_hdrs.items() if k != "Origin"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=body, headers=no_origin)
            assert st == 403

            # Cross-site Sec-Fetch-Site
            bad_fetch = {**valid_hdrs, "Sec-Fetch-Site": "cross-site"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=body, headers=bad_fetch)
            assert st == 403

            # Missing X-Syke-Local
            no_local = {k: v for k, v in valid_hdrs.items() if k != "X-Syke-Local"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=body, headers=no_local)
            assert st == 403

            # Wrong X-Syke-Pair-Token
            bad_tok = {**valid_hdrs, "X-Syke-Pair-Token": "wrong-token"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=body, headers=bad_tok)
            assert st == 403

            # Non-JSON Content-Type rejected with 415
            bad_ct = {**valid_hdrs, "Content-Type": "text/plain"}
            st, _, _ = _http_call(f"{base}{endpoint}", method="POST", body=b"{}", headers=bad_ct)
            assert st == 415

    assert invoked == []


# ── 4. Viewer peer_client.js: parseThreadSyncRes, sendControlAction, caps ───


def test_viewer_peer_client_proposals_and_control_action_in_node() -> None:
    peer_js = str(VIEWER_DIR / "peer_client.js")
    nostr_bundle = str(VIEWER_DIR / "vendor" / "nostr-tools.bundle.mjs")
    out = _run_node(
        ["--input-type=module"],
        f"""
        import {{ bytesToHex, generateSecretKey, getPublicKey }} from {json.dumps(nostr_bundle)};
        import {{
          VALID_V2_TYPES,
          isAcceptedMessageType,
          mergeControlResult,
          mergeRemoteThreadSync,
          normalizeAskThreadsState,
          parsePeerCapabilities,
          parseThreadSyncRes,
          sendControlAction,
          unwrapGiftWrapEvent,
        }} from {json.dumps(peer_js)};

        // 1. parseThreadSyncRes preserves sanitized proposals and strips secret keys + unsafe oauth_url
        const rawSync = {{
          ok: true,
          machine: "workstation",
          thread_id: "thr_sync_1",
          threads: [
            {{
              id: "thr_sync_1",
              title: "Setup model",
              status: "idle",
              updated_at: 1797780010,
              proposals: [
                {{
                  id: "prop_sync_1",
                  thread_id: "thr_sync_1",
                  action: "configure_provider",
                  title: "Configure provider",
                  params: {{
                    provider: "openai",
                    model: "gpt-5",
                    thinking_level: "high",
                    base_url: "https://api.example.com/v1",
                    api: "openai-responses",
                    target_version: "",
                    api_key: "sk-leaked-in-params",
                    secret_token: "nope",
                  }},
                  api_key: "sk-leaked-top-level",
                  password: "nope",
                  needs_api_key: true,
                  status: "pending",
                  result_message: "",
                  oauth_url: "javascript:alert(1)",
                  oauth_code: "",
                  oauth_instructions: "",
                  oauth_needs_input: false,
                  oauth_input_prompt: "",
                  origin_machine: "workstation",
                  peer_pubkey: "AB".repeat(32),
                  created_at: 1797780000,
                  updated_at: 1797780005,
                  expires_at: 1797780900,
                }},
              ],
            }},
          ],
          messages: [],
          proposals: [
            {{
              id: "prop_sync_2",
              thread_id: "thr_sync_1",
              action: "start_oauth",
              title: "Sign in to provider",
              params: {{ provider: "anthropic" }},
              needs_api_key: false,
              status: "awaiting_oauth",
              oauth_url: "https://auth.example.com/device",
              oauth_code: "ABCD-1234",
              oauth_instructions: "Enter code in browser",
              oauth_needs_input: true,
              oauth_input_prompt: "Paste callback URL",
              origin_machine: "workstation",
              peer_pubkey: "not-valid-hex<script>",
              created_at: 1797780002,
              updated_at: 1797780006,
              expires_at: 1797780902,
            }},
          ],
        }};
        const parsed = parseThreadSyncRes(rawSync, "fallback");

        // 2. mergeRemoteThreadSync + mergeControlResult + normalizeAskThreadsState
        const state = {{ version: 2, activeKey: "auto", threads: {{}} }};
        const peerPk = "a".repeat(64);
        mergeRemoteThreadSync(state, peerPk, "workstation", {{ ...rawSync, latest_thread_id: "thr_sync_1" }}, {{ singlePeerMode: true }});
        const mergedCtrl = mergeControlResult(
          state,
          peerPk,
          {{
            ok: true,
            proposal: {{
              id: "prop_sync_1",
              thread_id: "thr_sync_1",
              status: "applied",
              result_message: "Switched and verified.",
              updated_at: 1797780020,
              api_key: "sk-must-be-stripped",
            }},
          }},
          {{ singlePeerMode: true }}
        );
        // Stale non-terminal update must not regress terminal applied status
        mergeControlResult(
          state,
          peerPk,
          {{ id: "prop_sync_1", thread_id: "thr_sync_1", status: "pending", updated_at: 1797780010 }},
          {{ singlePeerMode: true }}
        );
        // Error-only control/result (proposal: null, status: 403) must surface error without overwriting status
        const errCtrl = mergeControlResult(
          state,
          peerPk,
          {{ proposal_id: "prop_sync_1", thread_id: "thr_sync_1", ok: false, status: 403, proposal: null, error: "Refused" }},
          {{ singlePeerMode: true }}
        );
        const normalized = normalizeAskThreadsState(state);

        // 3. sendControlAction builds real NIP-59 E2EE control/action envelopes
        const senderSk = generateSecretKey();
        const senderPk = getPublicKey(senderSk);
        const receiverSk = generateSecretKey();
        const receiverPk = getPublicKey(receiverSk);
        const sent = [];
        const mockSock = {{ sendEvent(evt) {{ sent.push(evt); }} }};
        const senderPaired = {{ skHex: bytesToHex(senderSk), devicePubkey: senderPk, deviceCertJson: "{{\\"stub\\":true}}" }};
        const receiverPaired = {{ skHex: bytesToHex(receiverSk), devicePubkey: receiverPk }};

        sendControlAction(mockSock, senderPaired, receiverPk, {{
          proposalId: "prop_sync_1",
          decision: "approve",
          apiKey: "sk-direct-secret",
        }});
        sendControlAction(mockSock, senderPaired, receiverPk, {{
          proposalId: "prop_sync_2",
          decision: "oauth_input",
          oauthCode: "cb-code-99",
        }});
        sendControlAction(mockSock, senderPaired, receiverPk, {{
          proposalId: "prop_sync_3",
          decision: "reject",
        }});

        const envApprove = unwrapGiftWrapEvent(receiverPaired, sent[0]).envelope;
        const envOauth = unwrapGiftWrapEvent(receiverPaired, sent[1]).envelope;
        const envReject = unwrapGiftWrapEvent(receiverPaired, sent[2]).envelope;

        // 4. Capabilities parsing preserves runtime_control
        const capsTrue = parsePeerCapabilities({{ remote_ask: true, steer: true, runtime_control: true }});
        const capsFalse = parsePeerCapabilities({{ remote_ask: true, runtime_control: 0 }});

        console.log(JSON.stringify({{
          hasControlResult: VALID_V2_TYPES.has("control/result") && isAcceptedMessageType("control/result"),
          hasControlAction: VALID_V2_TYPES.has("control/action") && isAcceptedMessageType("control/action"),
          parsedProposals: parsed.proposals,
          parsedThreadProposals: parsed.threads[0].proposals,
          mergedChanged: mergedCtrl.changed,
          errCtrl,
          finalPeerProposals: normalized.threads["peer:" + peerPk].proposals,
          envApprove: {{ type: envApprove.type, ttl_s: envApprove.ttl_s, payload: envApprove.payload }},
          envOauth: {{ type: envOauth.type, ttl_s: envOauth.ttl_s, payload: envOauth.payload }},
          envReject: {{ type: envReject.type, ttl_s: envReject.ttl_s, payload: envReject.payload }},
          capsTrue,
          capsFalse,
        }}));
        """,
    )

    assert out["hasControlResult"] is True
    assert out["hasControlAction"] is True

    # Sanitized proposals keep contract fields and strip all secret keys + javascript: URLs
    p1 = next(p for p in out["parsedProposals"] if p["id"] == "prop_sync_1")
    p2 = next(p for p in out["parsedProposals"] if p["id"] == "prop_sync_2")
    assert "api_key" not in p1
    assert "password" not in p1
    assert "api_key" not in p1["params"]
    assert "secret_token" not in p1["params"]
    assert p1["params"]["provider"] == "openai"
    assert p1["params"]["model"] == "gpt-5"
    assert p1["oauth_url"] == ""  # javascript:alert(1) stripped!
    assert p1["peer_pubkey"] == "ab" * 32
    assert p2["oauth_url"] == "https://auth.example.com/device"
    assert "peer_pubkey" not in p2  # invalid non-hex peer_pubkey stripped!
    assert p2["oauth_code"] == "ABCD-1234"
    assert p2["oauth_needs_input"] is True

    # Live control/result merged monotonically without leaking secrets or regressing terminal state
    assert out["mergedChanged"] is True
    assert out["errCtrl"]["changed"] is False
    assert out["errCtrl"]["proposalId"] == "prop_sync_1"
    assert out["errCtrl"]["error"] == "Refused"
    final_p1 = next(p for p in out["finalPeerProposals"] if p["id"] == "prop_sync_1")
    assert final_p1["status"] == "applied"
    assert final_p1["result_message"] == "Switched and verified."
    assert final_p1["peer_pubkey"] == "ab" * 32
    assert "api_key" not in final_p1

    # E2EE control/action payloads match shared contract
    assert out["envApprove"] == {
        "type": "control/action",
        "ttl_s": 120,
        "payload": {
            "proposal_id": "prop_sync_1",
            "decision": "approve",
            "api_key": "sk-direct-secret",
        },
    }
    assert out["envOauth"] == {
        "type": "control/action",
        "ttl_s": 120,
        "payload": {
            "proposal_id": "prop_sync_2",
            "decision": "oauth_input",
            "oauth_code": "cb-code-99",
        },
    }
    assert out["envReject"] == {
        "type": "control/action",
        "ttl_s": 120,
        "payload": {
            "proposal_id": "prop_sync_3",
            "decision": "reject",
        },
    }

    assert out["capsTrue"]["runtime_control"] is True
    assert out["capsFalse"]["runtime_control"] is False


# ── 5. Local Web UI: proposal card rendering, API key clearing & SSE updates ─


def test_local_web_ui_proposal_cards_sse_and_safe_oauth_in_node() -> None:
    out = _run_node(
        [],
        r"""
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.placeholder = '';
    this.type = '';
    this.href = '';
    this.target = '';
    this.rel = '';
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.listeners = {};
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  replaceChild(nextNode, oldNode) {
    const idx = this.childNodes.indexOf(oldNode);
    if (idx < 0) return oldNode;
    this.childNodes[idx] = nextNode;
    nextNode.parentNode = this;
    oldNode.parentNode = null;
    return oldNode;
  }
  removeChild(node) {
    const idx = this.childNodes.indexOf(node);
    if (idx >= 0) this.childNodes.splice(idx, 1);
    node.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  async click() { for (const fn of (this.listeners.click || [])) await fn({}); }
  contains(target) {
    if (target === this) return true;
    return this.childNodes.some(c => c.contains && c.contains(target));
  }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.childNodes) { if (c.findAll) c.findAll(pred, out); }
    return out;
  }
  querySelectorAll() { return []; }
  querySelector(sel) {
    const m = sel.match(/^\.runtime-proposal-card\[data-proposal-id="([^"]+)"\]$/);
    if (m) {
      return this.findAll(n => n.className.includes('runtime-proposal-card') && n.dataset.proposalId === m[1])[0] || null;
    }
    if (sel === '.ask-empty') {
      return this.findAll(n => n.className === 'ask-empty')[0] || null;
    }
    return null;
  }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const fetchCalls = [];
const fetchMock = async (url, opts = {}) => {
  fetchCalls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
  if (url === '/api/threads/thr-1') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        thread: { id: 'thr-1', title: 'Control test', status: 'idle', target_kind: 'local', target_peer: '' },
        messages: [],
        workers: [],
        proposals: [{
          id: 'prop_key_1',
          thread_id: 'thr-1',
          action: 'configure_provider',
          title: '<img src=x onerror=alert(1)> Switch provider',
          params: { provider: 'openai', model: 'gpt-5', thinking_level: 'high' },
          needs_api_key: true,
          status: 'pending',
          origin_machine: 'workstation',
          created_at: 100,
          updated_at: 100,
        }],
      }),
    };
  }
  if (url === '/api/runtime/proposals/prop_key_1/approve') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        proposal: {
          id: 'prop_key_1',
          thread_id: 'thr-1',
          action: 'configure_provider',
          title: '<img src=x onerror=alert(1)> Switch provider',
          params: { provider: 'openai', model: 'gpt-5', thinking_level: 'high' },
          needs_api_key: true,
          status: 'applying',
          result_message: 'Testing connection…',
          updated_at: 105,
        },
      }),
    };
  }
  if (url === '/api/runtime/proposals/prop_oauth_1/oauth-input') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        proposal: {
          id: 'prop_oauth_1',
          thread_id: 'thr-1',
          action: 'start_oauth',
          title: 'Sign in',
          status: 'applied',
          result_message: 'Signed in cleanly.',
          updated_at: 120,
        },
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};

const ctx = vm.createContext({
  URL,
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    activeElement: null,
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  await vm.runInContext('openThread("thr-1")', ctx);
  const threadEl = getById('ask-thread');
  const card1 = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_key_1"]');
  const keyInput = card1.findAll(n => n.tagName === 'INPUT')[0];
  const approveBtn = card1.findAll(n => n.tagName === 'BUTTON' && n.className.includes('proposal-btn-approve'))[0];
  keyInput.value = 'sk-ephemeral-key-42';
  await approveBtn.click();
  const keyClearedAfterSubmit = keyInput.value === '';
  const card1AfterApprove = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_key_1"]');

  // SSE proposal_update with malicious javascript: oauth_url MUST NOT render an <a> link
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-xss",
    data: { proposal: {
      id: "prop_bad_url", thread_id: "thr-1", action: "start_oauth",
      title: "Bad URL test", status: "awaiting_oauth",
      oauth_url: "javascript:alert(1)", created_at: 110, updated_at: 110
    }}
  })`, ctx);
  const badCard = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_bad_url"]');
  const badLinks = badCard.findAll(n => n.tagName === 'A');

  // SSE proposal_update with safe https:// oauth_url + code + oauth_needs_input
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-oauth",
    data: { proposal: {
      id: "prop_oauth_1", thread_id: "thr-1", action: "start_oauth",
      title: "Sign in", status: "awaiting_oauth",
      oauth_url: "https://auth.example.com/login",
      oauth_code: "WXYZ-9999",
      oauth_instructions: "Open link and paste callback.",
      oauth_needs_input: true,
      oauth_input_prompt: "Paste callback URL",
      created_at: 115, updated_at: 115
    }}
  })`, ctx);
  const oauthCard = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_oauth_1"]');
  const safeLinks = oauthCard.findAll(n => n.tagName === 'A');
  const oauthInput = oauthCard.findAll(n => n.tagName === 'INPUT')[0];
  const submitBtn = oauthCard.findAll(n => n.tagName === 'BUTTON' && n.className.includes('proposal-btn-submit'))[0];
  oauthInput.value = 'https://localhost/cb?code=ok';
  await submitBtn.click();
  const oauthInputCleared = oauthInput.value === '';
  const oauthCardFinal = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_oauth_1"]');

  console.log(JSON.stringify({
    keyClearedAfterSubmit,
    approveFetch: fetchCalls.find(c => c.url.endsWith('/approve')),
    card1StatusAfterApprove: card1AfterApprove.dataset.proposalStatus,
    badLinkCount: badLinks.length,
    safeLinkHref: safeLinks[0] ? safeLinks[0].href : null,
    safeLinkRel: safeLinks[0] ? safeLinks[0].rel : null,
    oauthInputCleared,
    oauthFetch: fetchCalls.find(c => c.url.endsWith('/oauth-input')),
    oauthFinalStatus: oauthCardFinal.dataset.proposalStatus,
    totalCardsInThread: threadEl.findAll(n => n.className.includes('runtime-proposal-card')).length,
    noSecretsInState: !JSON.stringify(vm.runInContext('S.activeThreadProposals', ctx)).includes('sk-ephemeral-key-42'),
  }));
})().catch(e => { console.error(e); process.exit(1); });
""",
    )

    assert out["keyClearedAfterSubmit"] is True
    assert out["approveFetch"] == {
        "url": "/api/runtime/proposals/prop_key_1/approve",
        "method": "POST",
        "body": {"api_key": "sk-ephemeral-key-42"},
    }
    assert out["card1StatusAfterApprove"] == "applying"
    assert out["badLinkCount"] == 0
    assert out["safeLinkHref"] == "https://auth.example.com/login"
    assert out["safeLinkRel"] == "noopener noreferrer"
    assert out["oauthInputCleared"] is True
    assert out["oauthFetch"] == {
        "url": "/api/runtime/proposals/prop_oauth_1/oauth-input",
        "method": "POST",
        "body": {"value": "https://localhost/cb?code=ok"},
    }
    assert out["oauthFinalStatus"] == "applied"
    assert out["totalCardsInThread"] == 3
    assert out["noSecretsInState"] is True


def test_local_web_ui_m2_oauth_ux_and_client_expiry_in_node() -> None:
    """Verify Mac Web UI M2 (+ New chat isolation), CR2 OAuth UX, and client-side expiry."""
    out = _run_node(
        [],
        r"""
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.placeholder = '';
    this.type = '';
    this.href = '';
    this.target = '';
    this.rel = '';
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.listeners = {};
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  replaceChild(nextNode, oldNode) {
    const idx = this.childNodes.indexOf(oldNode);
    if (idx < 0) return oldNode;
    this.childNodes[idx] = nextNode;
    nextNode.parentNode = this;
    oldNode.parentNode = null;
    return oldNode;
  }
  removeChild(node) {
    const idx = this.childNodes.indexOf(node);
    if (idx >= 0) this.childNodes.splice(idx, 1);
    node.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  async click() { for (const fn of (this.listeners.click || [])) await fn({}); }
  contains(target) {
    if (target === this) return true;
    return this.childNodes.some(c => c.contains && c.contains(target));
  }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.childNodes) { if (c.findAll) c.findAll(pred, out); }
    return out;
  }
  querySelectorAll() { return []; }
  querySelector(sel) {
    const m = sel.match(/^\.runtime-proposal-card\[data-proposal-id="([^"]+)"\]$/);
    if (m) {
      return this.findAll(n => n.className.includes('runtime-proposal-card') && n.dataset.proposalId === m[1])[0] || null;
    }
    if (sel === '.ask-empty') {
      return this.findAll(n => n.className === 'ask-empty')[0] || null;
    }
    return null;
  }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const copiedTexts = [];
const nowSec = Math.floor(Date.now() / 1000);

const fetchMock = async (url) => {
  if (url === '/api/threads/thr-1') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        thread: { id: 'thr-1', title: 'UX test', status: 'idle', target_kind: 'local', target_peer: '' },
        messages: [],
        workers: [],
        proposals: [
          {
            id: 'prop_expired_1',
            thread_id: 'thr-1',
            action: 'switch_model',
            title: 'Stale pending switch',
            status: 'pending',
            created_at: nowSec - 1200,
            updated_at: nowSec - 1200,
            expires_at: nowSec - 60,
          },
          {
            id: 'prop_leaked_other',
            thread_id: 'thr-other',
            action: 'switch_model',
            title: 'Wrong thread proposal',
            status: 'pending',
            created_at: nowSec - 10,
            updated_at: nowSec - 10,
            expires_at: nowSec + 900,
          },
        ],
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};

const ctx = vm.createContext({
  URL,
  navigator: {
    clipboard: {
      writeText: async (text) => { copiedTexts.push(text); },
    },
  },
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    activeElement: null,
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  const threadEl = getById('ask-thread');

  // 1. M2: Blank + New chat screen (S.activeThreadId === null) must reject all SSE proposals
  vm.runInContext('startNewThread()', ctx);
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-blank-1",
    data: { proposal: { id: "prop_blank_leak", thread_id: "thr-1", action: "switch_model", title: "Leak", status: "pending", created_at: 100, updated_at: 100 } }
  })`, ctx);
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-blank-2",
    data: { proposal: { id: "prop_empty_tid", thread_id: "", action: "switch_model", title: "Empty tid", status: "pending", created_at: 101, updated_at: 101 } }
  })`, ctx);
  const blankCardsAfterSse = threadEl.findAll(n => n.className.includes('runtime-proposal-card')).length;
  const blankStateCount = vm.runInContext('S.activeThreadProposals.length', ctx);

  // Even if stale proposals existed in S.activeThreadProposals, renderAskThread with activeThreadId===null renders 0
  vm.runInContext('S.activeThreadProposals = [{ id: "prop_stale", thread_id: "thr-1", status: "pending" }]; renderAskThread();', ctx);
  const blankCardsAfterForcedRender = threadEl.findAll(n => n.className.includes('runtime-proposal-card')).length;

  // 2. Open thr-1: filters out thr-other, renders client-side expired card with no Approve button
  await vm.runInContext('openThread("thr-1")', ctx);
  const leakedOtherNode = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_leaked_other"]');
  const expiredCard = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_expired_1"]');
  const expiredApproveBtns = expiredCard.findAll(n => n.tagName === 'BUTTON' && n.className.includes('proposal-btn-approve')).length;

  // Mismatched & empty thread_id SSE ignored while on thr-1
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-wrong-tid",
    data: { proposal: { id: "prop_wrong_thr", thread_id: "thr-2", action: "switch_model", title: "Wrong", status: "pending", created_at: 200, updated_at: 200 } }
  })`, ctx);
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-empty-tid-active",
    data: { proposal: { id: "prop_no_tid_active", thread_id: "", action: "switch_model", title: "No tid", status: "pending", created_at: 201, updated_at: 201 } }
  })`, ctx);
  const wrongTidNode = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_wrong_thr"]');
  const emptyTidNode = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_no_tid_active"]');

  // 3. CR2: awaiting_oauth with localhost redirect_uri, Copy link, and result_message
  const localhostOauthUrl = 'https://auth.example.com/authorize?client_id=abc&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback';
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-oauth-localhost",
    data: { proposal: {
      id: "prop_oauth_lh", thread_id: "thr-1", action: "start_oauth",
      title: "Sign in to provider", status: "awaiting_oauth",
      oauth_url: ${JSON.stringify(localhostOauthUrl)},
      oauth_needs_input: true,
      result_message: "Waiting for callback URL",
      created_at: 300, updated_at: 300
    }}
  })`, ctx);
  const lhCard = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_oauth_lh"]');
  const copyLinkBtn = lhCard.findAll(n => n.tagName === 'BUTTON' && n.className.includes('runtime-proposal-copy-link'))[0];
  await copyLinkBtn.click();
  await Promise.resolve();
  const copyLinkBtnLabelAfterClick = copyLinkBtn.textContent;
  const lhHintNode = lhCard.findAll(n => n.className.includes('runtime-proposal-localhost-hint'))[0];
  const progressBeforeSubmit = lhCard.findAll(n => n.className.includes('runtime-proposal-progress'))[0];
  const progressPulseBeforeSubmit = progressBeforeSubmit ? progressBeforeSubmit.findAll(n => n.className.includes('pulse-dot')).length : 0;

  // Post-submit awaiting_oauth update: oauth_needs_input=false + non-empty result_message => pulsing progress!
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-oauth-progress",
    data: { proposal: {
      id: "prop_oauth_lh", thread_id: "thr-1", action: "start_oauth",
      title: "Sign in to provider", status: "awaiting_oauth",
      oauth_url: ${JSON.stringify(localhostOauthUrl)},
      oauth_needs_input: false,
      result_message: "Exchanging OAuth code…",
      created_at: 300, updated_at: 305
    }}
  })`, ctx);
  const lhCardPost = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_oauth_lh"]');
  const progressAfterSubmit = lhCardPost.findAll(n => n.className.includes('runtime-proposal-progress'))[0];
  const progressPulseAfterSubmit = progressAfterSubmit ? progressAfterSubmit.findAll(n => n.className.includes('pulse-dot')).length : 0;

  // Non-localhost / spoofed hostname redirect_uri MUST NOT show localhost hint
  vm.runInContext(`handleSsePacket({
    type: "proposal_update", id: "ev-oauth-non-lh",
    data: { proposal: {
      id: "prop_oauth_ext", thread_id: "thr-1", action: "start_oauth",
      title: "External callback", status: "awaiting_oauth",
      oauth_url: "https://auth.example.com/authorize?redirect_uri=https%3A%2F%2Flocalhost.evil.com%2Fcb",
      oauth_needs_input: true,
      created_at: 310, updated_at: 310
    }}
  })`, ctx);
  const extCard = threadEl.querySelector('.runtime-proposal-card[data-proposal-id="prop_oauth_ext"]');
  const extHintCount = extCard.findAll(n => n.className.includes('runtime-proposal-localhost-hint')).length;

  console.log(JSON.stringify({
    blankCardsAfterSse,
    blankStateCount,
    blankCardsAfterForcedRender,
    leakedOtherPresent: Boolean(leakedOtherNode),
    wrongTidPresent: Boolean(wrongTidNode),
    emptyTidPresent: Boolean(emptyTidNode),
    expiredStatus: expiredCard.dataset.proposalStatus,
    expiredText: expiredCard.textContent,
    expiredApproveBtns,
    copiedTexts,
    copyLinkBtnLabelAfterClick,
    lhHintText: lhHintNode ? lhHintNode.textContent : '',
    progressBeforeText: progressBeforeSubmit ? progressBeforeSubmit.textContent : '',
    progressPulseBeforeSubmit,
    progressAfterText: progressAfterSubmit ? progressAfterSubmit.textContent : '',
    progressPulseAfterSubmit,
    extHintCount,
  }));
})().catch(e => { console.error(e); process.exit(1); });
""",
    )

    assert out["blankCardsAfterSse"] == 0
    assert out["blankStateCount"] == 0
    assert out["blankCardsAfterForcedRender"] == 0
    assert out["leakedOtherPresent"] is False
    assert out["wrongTidPresent"] is False
    assert out["emptyTidPresent"] is False
    assert out["expiredStatus"] == "expired"
    assert "Expired — ask Syke to propose again" in out["expiredText"]
    assert out["expiredApproveBtns"] == 0
    assert out["copiedTexts"] == [
        "https://auth.example.com/authorize?client_id=abc&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback"
    ]
    assert out["copyLinkBtnLabelAfterClick"] == "Copied ✓"
    assert (
        out["lhHintText"]
        == "If your browser says it can't connect to localhost after signing in, copy the full URL from the address bar and paste it below."
    )
    assert out["progressBeforeText"] == "Waiting for callback URL"
    assert out["progressPulseBeforeSubmit"] == 0
    assert out["progressAfterText"] == "Exchanging OAuth code…"
    assert out["progressPulseAfterSubmit"] == 1
    assert out["extHintCount"] == 0


def test_viewer_app_m1_m3_m4_cr2_and_expiry_in_node() -> None:
    """Execute real viewer/app.js in Node to verify M1, M3, M4, CR2, P2 flicker & client expiry."""
    peer_js = str(VIEWER_DIR / "peer_client.js")
    app_js = str(VIEWER_DIR / "app.js")
    out = _run_node(
        ["--input-type=module"],
        f"""
import fs from "node:fs";
import vm from "node:vm";
import * as peerClient from {json.dumps(peer_js)};

const rawApp = fs.readFileSync({json.dumps(app_js)}, "utf8");
const strippedApp = rawApp
  .replace(/^import\\s+jsQR\\s+from\\s+["'][^"']+["'];\\s*/m, "")
  .replace(/^import\\s+\\{{[\\s\\S]*?\\}}\\s+from\\s+["']\\.\\/peer_client\\.js["'];\\s*/m, "")
  .replace(/\\bboot\\(\\);\\s*$/, "");

class MiniNode {{
  constructor(tag, text = "") {{
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === "#text" ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {{}};
    this.dataset = {{}};
    this.style = {{ setProperty() {{}}, removeProperty() {{}} }};
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.placeholder = "";
    this.type = "";
    this.href = "";
    this.target = "";
    this.rel = "";
    this.scrollTop = 0;
    this.clientHeight = 400;
    this.scrollHeight = 400;
    this.listeners = {{}};
    this.classList = {{
      contains: (n) => this.className.split(/\\s+/).includes(n),
      add: (n) => {{ this.className = [...new Set([...this.className.split(/\\s+/).filter(Boolean), n])].join(" "); }},
      remove: (n) => {{ this.className = this.className.split(/\\s+/).filter((v) => v !== n).join(" "); }},
      toggle: (n, f) => {{ const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? "add" : "remove"](n); return on; }},
    }};
  }}
  get textContent() {{ return this.nodeType === 3 ? this.nodeValue : this.childNodes.map((c) => c.textContent).join(""); }}
  set textContent(v) {{ this.childNodes = []; if (v !== "" && v != null) this.appendChild(new MiniNode("#text", String(v))); }}
  appendChild(c) {{ c.parentNode = this; this.childNodes.push(c); return c; }}
  remove() {{
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
  }}
  replaceWith(nextNode) {{
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx < 0) return;
    this.parentNode.childNodes[idx] = nextNode;
    nextNode.parentNode = this.parentNode;
    this.parentNode = null;
  }}
  setAttribute(k, v) {{ this.attributes[k] = String(v); if (k === "id") this.id = String(v); if (k === "class") this.className = String(v); }}
  getAttribute(k) {{ return this.attributes[k] ?? null; }}
  removeAttribute(k) {{ delete this.attributes[k]; }}
  addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }}
  async dispatch(ev, evtObj = {{}}) {{
    const e = {{ target: this, preventDefault() {{}}, stopPropagation() {{}}, ...evtObj }};
    for (const fn of (this.listeners[ev] || [])) await fn(e);
  }}
  async click() {{ await this.dispatch("click"); }}
  focus() {{ doc.activeElement = this; }}
  scrollIntoView() {{}}
  matches(sel) {{
    return sel.split(",").map((s) => s.trim()).some((part) => {{
      if (part.startsWith(".")) return this.classList.contains(part.slice(1));
      return this.tagName === part.toUpperCase();
    }});
  }}
  closest(sel) {{
    let cur = this;
    while (cur) {{
      if (typeof cur.matches === "function" && cur.matches(sel)) return cur;
      cur = cur.parentNode;
    }}
    return null;
  }}
  contains(target) {{
    if (target === this) return true;
    return this.childNodes.some((c) => c.contains && c.contains(target));
  }}
  findAll(pred, out = []) {{
    if (pred(this)) out.push(this);
    for (const c of this.childNodes) {{ if (c.findAll) c.findAll(pred, out); }}
    return out;
  }}
  querySelector(sel) {{
    const m = sel.match(/^\\.proposal-card\\[data-proposal-id="([^"]+)"\\]$/);
    if (m) return this.findAll((n) => n.classList.contains("proposal-card") && n.dataset.proposalId === m[1])[0] || null;
    if (sel === ".ask-empty") return this.findAll((n) => n.className === "ask-empty")[0] || null;
    return null;
  }}
  querySelectorAll() {{ return []; }}
}}

const byId = new Map();
const getById = (id) => {{
  if (!byId.has(id)) {{
    const tag = id === "askInput" ? "textarea" : "div";
    const n = new MiniNode(tag);
    n.id = id;
    byId.set(id, n);
  }}
  return byId.get(id);
}};

const docListeners = {{}};
const doc = {{
  activeElement: null,
  visibilityState: "visible",
  documentElement: new MiniNode("html"),
  body: new MiniNode("body"),
  createElement: (tag) => new MiniNode(tag),
  createTextNode: (txt) => new MiniNode("#text", txt),
  getElementById: getById,
  querySelector: (s) => (s.startsWith("#") ? getById(s.slice(1)) : null),
  querySelectorAll: () => [],
  addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
}};

const timers = [];
let nextTimerId = 1;
const fakeSetTimeout = (fn, ms) => {{
  const id = nextTimerId++;
  timers.push({{ id, fn, ms, cleared: false }});
  return id;
}};
const fakeClearTimeout = (id) => {{
  for (const t of timers) if (t.id === id) t.cleared = true;
}};
const flushShortTimers = () => {{
  const pending = timers.splice(0, timers.length);
  for (const t of pending) {{
    if (!t.cleared && t.ms <= 500) t.fn();
  }}
}};

let mobileViewport = true;
const copiedTexts = [];
const mockWindow = {{
  location: {{ hash: "", href: "https://viewer.example/", origin: "https://viewer.example" }},
  innerHeight: 844,
  visualViewport: {{ height: 500, addEventListener() {{}} }},
  matchMedia: (q) => ({{ matches: q.includes("max-width: 720px") ? mobileViewport : false }}),
  addEventListener() {{}},
  history: {{ replaceState() {{}} }},
  prompt() {{}},
  confirm: () => true,
}};

let activeMockSocket = null;
class MockRelaySocket {{
  constructor() {{
    this._onMessage = null;
    activeMockSocket = this;
  }}
  onStatus() {{}}
  onMessage(fn) {{ this._onMessage = fn; }}
  subscribe() {{}}
  async ensureConnected() {{}}
  async reconnectNow() {{}}
  sendEvent() {{}}
  close() {{}}
}}

const peerAPk = "1".repeat(64);
const peerBPk = "2".repeat(64);
const selfPk = "9".repeat(64);
const ownerPk = "8".repeat(64);
const nowSec = Math.floor(Date.now() / 1000);

let mockEnvelopes = new Map();
const initialAskThreads = {{
  version: 2,
  activeKey: "auto",
  threads: {{
    auto: {{
      threadId: "thr_live_1",
      stickyPeerPubkey: peerAPk,
      messages: [{{ id: "m1", role: "user", threadId: "thr_live_1", text: "Switch model", ts: nowSec - 20 }}],
      proposals: [
        {{
          id: "prop_focus_1",
          thread_id: "thr_live_1",
          action: "configure_provider",
          title: "Add provider key",
          params: {{ provider: "openai", model: "gpt-5" }},
          needs_api_key: true,
          status: "pending",
          origin_machine: "Desktop-B",
          created_at: nowSec - 10,
          updated_at: nowSec - 10,
          expires_at: nowSec + 900,
        }},
        {{
          id: "prop_other_2",
          thread_id: "thr_live_1",
          action: "upgrade_pi",
          title: "Upgrade runtime",
          params: {{}},
          needs_api_key: false,
          status: "pending",
          origin_machine: "Laptop",
          created_at: nowSec - 5,
          updated_at: nowSec - 5,
          expires_at: nowSec + 900,
        }},
      ],
      remoteThreads: [],
      remoteWorkers: [],
      updatedAt: nowSec - 5,
    }},
  }},
}};

const initialRoster = {{
  rosterSeq: 1,
  devices: {{
    [peerAPk]: {{
      pubkey: peerAPk,
      name: "Laptop",
      os: "macos",
      capabilities: {{ remote_ask: true, runtime_control: true }},
      last_seen_at: nowSec,
    }},
    [peerBPk]: {{
      pubkey: peerBPk,
      name: "Desktop-B",
      os: "macos",
      capabilities: {{ remote_ask: true, runtime_control: true }},
      last_seen_at: nowSec,
    }},
  }},
}};

const ctx = vm.createContext({{
  ...peerClient,
  jsQR: () => null,
  BrowserRelaySocket: MockRelaySocket,
  requestPersistentStorage: async () => true,
  loadSeenIds: async () => new Set(),
  saveSeenIds: async () => {{}},
  loadRevokedPubkeys: async () => new Set(),
  saveRevokedPubkeys: async () => {{}},
  loadPeerRoster: async () => initialRoster,
  savePeerRoster: async () => {{}},
  loadCachedCards: async () => [],
  saveCachedCards: async () => {{}},
  loadLastPageId: async () => null,
  saveLastPageId: async () => {{}},
  loadAskThreads: async () => initialAskThreads,
  saveAskThreads: async () => {{}},
  unwrapGiftWrapEvent: (_dev, evt) => mockEnvelopes.get(evt.id),
  verifyEnvelopeCert: () => true,
  URL,
  TextEncoder,
  TextDecoder,
  CSS: {{ escape: (s) => s }},
  console,
  window: mockWindow,
  document: doc,
  navigator: {{
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)",
    platform: "iPhone",
    maxTouchPoints: 5,
    clipboard: {{ writeText: async (text) => {{ copiedTexts.push(text); }} }},
  }},
  localStorage: {{ getItem: () => null, setItem() {{}}, removeItem() {{}} }},
  getComputedStyle: () => ({{ getPropertyValue: () => "" }}),
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: () => 1,
  clearInterval() {{}},
  fetch: async () => ({{ ok: false, status: 404 }}),
}});

vm.runInContext(strippedApp, ctx);

(async () => {{
  const device = {{
    skHex: "3".repeat(64),
    devicePubkey: selfPk,
    ownerPubkey: ownerPk,
    hostPubkey: peerAPk,
    hostName: "Laptop",
    deviceName: "iPhone",
    relayWs: "wss://relay.example",
    relayHttp: "https://relay.example",
  }};
  await vm.runInContext(`activatePairedViewer(${{JSON.stringify(device)}})`, ctx);
  const askThread = getById("askThread");
  const askInput = getById("askInput");

  // ── M3: resolveProposalTargetPeer prioritizes origin_machine over stickyPeerPubkey ──
  const resolvedOrigin = vm.runInContext(`
    resolveProposalTargetPeer(
      {{ id: "p_m3", origin_machine: "desktop-b" }},
      "auto",
      askThreadsState.threads.auto
    )
  `, ctx);
  const resolvedPeerPk = vm.runInContext(`
    resolveProposalTargetPeer(
      {{ id: "p_m3_pk", peer_pubkey: ${{JSON.stringify(peerBPk)}}, origin_machine: "Laptop" }},
      "auto",
      askThreadsState.threads.auto
    )
  `, ctx);
  const resolvedFallback = vm.runInContext(`
    resolveProposalTargetPeer(
      {{ id: "p_m3_fb", origin_machine: "UnknownBox" }},
      "auto",
      askThreadsState.threads.auto
    )
  `, ctx);

  // ── M1: Focused .proposal-card input preserved across incoming thread/sync_res ──
  const cardBefore = askThread.querySelector('.proposal-card[data-proposal-id="prop_focus_1"]');
  const keyInputBefore = cardBefore.findAll((n) => n.tagName === "INPUT")[0];
  keyInputBefore.focus();
  keyInputBefore.value = "sk-half-typed-secret";

  mockEnvelopes.set("ev_sync_1", {{
    sender: peerAPk,
    envelope: {{
      id: "env_sync_1",
      type: "thread/sync_res",
      ts: nowSec,
      payload: {{
        ok: true,
        machine: "Laptop",
        thread_id: "thr_live_1",
        latest_thread_id: "thr_live_1",
        messages: [
          {{ id: "m1", role: "user", text: "Switch model", created_at: nowSec - 20 }},
          {{ id: "m2", role: "assistant", text: "Sync arrived while typing.", created_at: nowSec }},
        ],
        proposals: [
          {{
            id: "prop_focus_1",
            thread_id: "thr_live_1",
            action: "configure_provider",
            title: "Add provider key",
            params: {{ provider: "openai", model: "gpt-5" }},
            needs_api_key: true,
            status: "pending",
            origin_machine: "Desktop-B",
            created_at: nowSec - 10,
            updated_at: nowSec - 2,
            expires_at: nowSec + 900,
          }},
          {{
            id: "prop_other_2",
            thread_id: "thr_live_1",
            action: "upgrade_pi",
            title: "Upgrade runtime",
            params: {{}},
            status: "applied",
            result_message: "Upgraded cleanly.",
            origin_machine: "Laptop",
            created_at: nowSec - 5,
            updated_at: nowSec,
            expires_at: nowSec + 900,
          }},
        ],
      }},
    }},
  }});
  activeMockSocket._onMessage(["EVENT", "syke-inbox", {{ kind: 1059, id: "ev_sync_1" }}]);
  // Wait for serialized msgChain promise to complete
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  const cardAfterSync = askThread.querySelector('.proposal-card[data-proposal-id="prop_focus_1"]');
  const keyInputAfterSync = cardAfterSync.findAll((n) => n.tagName === "INPUT")[0];
  const otherCardAfterSync = askThread.querySelector('.proposal-card[data-proposal-id="prop_other_2"]');
  const sameInputNodePreserved = keyInputAfterSync === keyInputBefore;
  const typedValuePreserved = keyInputAfterSync.value === "sk-half-typed-secret";
  const otherCardUpdatedWhileFocused = otherCardAfterSync.dataset.proposalStatus === "applied";
  const deferredBeforeBlur = vm.runInContext("deferredAskThreadRender", ctx);

  // ── M4: body.keyboard-open preserved when moving focus from askInput to .proposal-input ──
  askInput.focus();
  await askInput.dispatch("focus");
  const kbAfterAskFocus = doc.body.classList.contains("keyboard-open");
  keyInputAfterSync.focus();
  await askInput.dispatch("blur");
  flushShortTimers();
  const kbPreservedOnProposalInput = doc.body.classList.contains("keyboard-open");

  // Direct focusin on .proposal-input sets keyboard-open; focusout to body clears it & flushes deferred render!
  doc.body.classList.remove("keyboard-open");
  keyInputAfterSync.focus();
  await askThread.dispatch("focusin", {{ target: keyInputAfterSync }});
  const kbAfterDirectProposalFocus = doc.body.classList.contains("keyboard-open");

  doc.activeElement = doc.body;
  mockWindow.visualViewport.height = 844; // keyboard dismissed
  await askThread.dispatch("focusout", {{ target: keyInputAfterSync }});
  flushShortTimers();
  const kbAfterBlurToBody = doc.body.classList.contains("keyboard-open");
  const deferredAfterBlur = vm.runInContext("deferredAskThreadRender", ctx);
  const syncedMsgRenderedAfterBlur = askThread.textContent.includes("Sync arrived while typing.");

  // ── P2 flicker: intermediate awaiting_oauth sync must NOT clear pending oauth_input ──
  vm.runInContext(`setPendingProposalAction("prop_oauth_p2", "Submitting…", "oauth_input")`, ctx);
  mockEnvelopes.set("ev_sync_p2_mid", {{
    sender: peerAPk,
    envelope: {{
      id: "env_sync_p2_mid",
      type: "thread/sync_res",
      ts: nowSec + 1,
      payload: {{
        ok: true,
        machine: "Laptop",
        thread_id: "thr_live_1",
        latest_thread_id: "thr_live_1",
        messages: [],
        proposals: [{{
          id: "prop_oauth_p2",
          thread_id: "thr_live_1",
          action: "start_oauth",
          title: "OAuth sign in",
          status: "awaiting_oauth",
          oauth_url: "https://auth.example.com/oauth?redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fcallback",
          oauth_needs_input: true,
          result_message: "Waiting for callback",
          created_at: nowSec,
          updated_at: nowSec + 1,
          expires_at: nowSec + 900,
        }}],
      }},
    }},
  }});
  activeMockSocket._onMessage(["EVENT", "syke-inbox", {{ kind: 1059, id: "ev_sync_p2_mid" }}]);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  const pendingKeptDuringOauthSync = vm.runInContext(`pendingProposalActions.has("prop_oauth_p2")`, ctx);
  const oauthCardMid = askThread.querySelector('.proposal-card[data-proposal-id="prop_oauth_p2"]');
  const progressMidNode = oauthCardMid.findAll((n) => n.classList.contains("proposal-progress"))[0];
  const progressMidText = progressMidNode ? progressMidNode.textContent : "";
  const progressMidPulseCount = progressMidNode
    ? progressMidNode.findAll((n) => n.classList.contains("pulse-dot")).length
    : -1;

  // Now sync arrives with oauth_needs_input=false + result_message => clears pending & renders pulsing progress!
  mockEnvelopes.set("ev_sync_p2_done", {{
    sender: peerAPk,
    envelope: {{
      id: "env_sync_p2_done",
      type: "thread/sync_res",
      ts: nowSec + 2,
      payload: {{
        ok: true,
        machine: "Laptop",
        thread_id: "thr_live_1",
        latest_thread_id: "thr_live_1",
        messages: [],
        proposals: [{{
          id: "prop_oauth_p2",
          thread_id: "thr_live_1",
          action: "start_oauth",
          title: "OAuth sign in",
          status: "awaiting_oauth",
          oauth_url: "https://auth.example.com/oauth?redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fcallback",
          oauth_needs_input: false,
          result_message: "Completing sign-in on host…",
          created_at: nowSec,
          updated_at: nowSec + 2,
          expires_at: nowSec + 900,
        }}],
      }},
    }},
  }});
  activeMockSocket._onMessage(["EVENT", "syke-inbox", {{ kind: 1059, id: "ev_sync_p2_done" }}]);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  const pendingClearedWhenInputDone = !vm.runInContext(`pendingProposalActions.has("prop_oauth_p2")`, ctx);

  // ── CR2: Copy link + localhost redirect hint + awaiting_oauth result_message ──
  const oauthCard = askThread.querySelector('.proposal-card[data-proposal-id="prop_oauth_p2"]');
  const copyLinkBtn = oauthCard.findAll((n) => n.tagName === "BUTTON" && n.classList.contains("proposal-btn-copy-link"))[0];
  await copyLinkBtn.click();
  const copyLinkTextAfter = copyLinkBtn.textContent;
  const lhHint = oauthCard.findAll((n) => n.classList.contains("proposal-oauth-localhost-hint"))[0];
  const progressNode = oauthCard.findAll((n) => n.classList.contains("proposal-progress"))[0];
  const progressPulseCount = progressNode ? progressNode.findAll((n) => n.classList.contains("pulse-dot")).length : 0;

  // Spoofed localhost lookalike redirect_uri MUST NOT render localhost hint on Phone PWA
  const nonLhCard = vm.runInContext(`
    buildProposalCardEl({{
      id: "prop_non_lh_pwa",
      thread_id: "thr_live_1",
      action: "start_oauth",
      title: "External callback",
      status: "awaiting_oauth",
      oauth_url: "https://auth.example.com/oauth?redirect_uri=https%3A%2F%2Flocalhost.evil.com%2Fcb",
      oauth_needs_input: true,
      created_at: ${{nowSec}},
      updated_at: ${{nowSec}},
    }}, "auto", askThreadsState.threads.auto)
  `, ctx);
  const nonLhHintCount = nonLhCard.findAll((n) => n.classList.contains("proposal-oauth-localhost-hint")).length;

  // M1 on task/result: focused proposal input also preserved across incoming task/result
  const focusCard2 = askThread.querySelector('.proposal-card[data-proposal-id="prop_focus_1"]');
  const focusInput2 = focusCard2.findAll((n) => n.tagName === "INPUT")[0];
  focusInput2.focus();
  focusInput2.value = "sk-during-task-result";
  mockEnvelopes.set("ev_task_res_1", {{
    sender: peerAPk,
    envelope: {{
      id: "env_task_res_1",
      type: "task/result",
      ts: nowSec + 3,
      payload: {{
        request_id: "req_bg_1",
        context_id: "thr_live_1",
        ok: true,
        machine: "Laptop",
        answer: "Background answer arrived.",
      }},
    }},
  }});
  activeMockSocket._onMessage(["EVENT", "syke-inbox", {{ kind: 1059, id: "ev_task_res_1" }}]);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  const focusInput2AfterTaskRes = askThread
    .querySelector('.proposal-card[data-proposal-id="prop_focus_1"]')
    .findAll((n) => n.tagName === "INPUT")[0];
  const taskResPreservedInput =
    focusInput2AfterTaskRes === focusInput2 && focusInput2AfterTaskRes.value === "sk-during-task-result";

  // ── Client-side expired pending proposal ──
  const expiredCard = vm.runInContext(`
    buildProposalCardEl({{
      id: "prop_exp_pwa",
      thread_id: "thr_live_1",
      action: "switch_model",
      title: "Expired action",
      params: {{ provider: "openai", model: "gpt-5" }},
      status: "pending",
      created_at: ${{nowSec - 1200}},
      updated_at: ${{nowSec - 1200}},
      expires_at: ${{nowSec - 30}},
    }}, "auto", askThreadsState.threads.auto)
  `, ctx);
  const expiredBtnCount = expiredCard.findAll((n) => n.tagName === "BUTTON").length;

  console.log(JSON.stringify({{
    resolvedOriginPubkey: resolvedOrigin && resolvedOrigin.pubkey,
    resolvedPeerPkPubkey: resolvedPeerPk && resolvedPeerPk.pubkey,
    resolvedFallbackPubkey: resolvedFallback && resolvedFallback.pubkey,
    sameInputNodePreserved,
    typedValuePreserved,
    otherCardUpdatedWhileFocused,
    deferredBeforeBlur,
    kbAfterAskFocus,
    kbPreservedOnProposalInput,
    kbAfterDirectProposalFocus,
    kbAfterBlurToBody,
    deferredAfterBlur,
    syncedMsgRenderedAfterBlur,
    pendingKeptDuringOauthSync,
    progressMidText,
    progressMidPulseCount,
    pendingClearedWhenInputDone,
    copiedTexts,
    copyLinkTextAfter,
    lhHintText: lhHint ? lhHint.textContent : "",
    progressText: progressNode ? progressNode.textContent : "",
    progressPulseCount,
    nonLhHintCount,
    taskResPreservedInput,
    expiredStatus: expiredCard.dataset.proposalStatus,
    expiredText: expiredCard.textContent,
    expiredBtnCount,
  }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
""",
    )

    assert out["resolvedOriginPubkey"] == "2" * 64
    assert out["resolvedPeerPkPubkey"] == "2" * 64
    assert out["resolvedFallbackPubkey"] == "1" * 64
    assert out["sameInputNodePreserved"] is True
    assert out["typedValuePreserved"] is True
    assert out["otherCardUpdatedWhileFocused"] is True
    assert out["deferredBeforeBlur"] is True
    assert out["kbAfterAskFocus"] is True
    assert out["kbPreservedOnProposalInput"] is True
    assert out["kbAfterDirectProposalFocus"] is True
    assert out["kbAfterBlurToBody"] is False
    assert out["deferredAfterBlur"] is False
    assert out["syncedMsgRenderedAfterBlur"] is True
    assert out["pendingKeptDuringOauthSync"] is True
    assert out["progressMidText"] == "Waiting for callback"
    assert out["progressMidPulseCount"] == 0
    assert out["pendingClearedWhenInputDone"] is True
    assert out["copiedTexts"] == [
        "https://auth.example.com/oauth?redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fcallback"
    ]
    assert out["copyLinkTextAfter"] == "Copied ✓"
    assert (
        out["lhHintText"]
        == "If your browser says it can't connect to localhost after signing in, copy the full URL from the address bar and paste it below."
    )
    assert out["progressText"] == "Completing sign-in on host…"
    assert out["progressPulseCount"] == 1
    assert out["nonLhHintCount"] == 0
    assert out["taskResPreservedInput"] is True
    assert out["expiredStatus"] == "expired"
    assert "Expired — ask Syke to propose again" in out["expiredText"]
    assert out["expiredBtnCount"] == 0


# ── 6. Static XSS, URL validation, syntax, OSS neutrality & CSS checks ──────


def test_static_security_zero_innerhtml_safe_oauth_and_syntax(tmp_path: Path) -> None:
    viewer_app = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    viewer_peer = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")
    viewer_html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    local_html = LOCAL_WEB_HTML.read_text(encoding="utf-8")

    # 1. Zero .innerHTML / .outerHTML / insertAdjacentHTML / document.write in viewer JS
    for fname, src in (("viewer/app.js", viewer_app), ("viewer/peer_client.js", viewer_peer)):
        assert ".innerHTML" not in src, f"Found .innerHTML in {fname}"
        assert ".outerHTML" not in src, f"Found .outerHTML in {fname}"
        assert "insertAdjacentHTML" not in src, f"Found insertAdjacentHTML in {fname}"
        assert "document.write(" not in src, f"Found document.write( in {fname}"

    # 2. Zero .innerHTML inside Ask/Proposal section of local web UI
    local_script = re.search(r"<script>([\s\S]*?)</script>", local_html)
    assert local_script is not None
    script_text = local_script.group(1)
    prop_start = script_text.index("// ─── Runtime Proposal Approval Cards")
    prop_end = script_text.index("// ─── Graph / Timeline API")
    prop_section = script_text[prop_start:prop_end]
    assert ".innerHTML" not in prop_section
    assert ".outerHTML" not in prop_section
    assert "insertAdjacentHTML" not in prop_section

    # 3. Strict https?:// validation before rendering oauth_url links in both UIs
    assert "parseSafeHttpHref(proposal.oauth_url)" in viewer_app
    assert "isSafeExternalUrl(proposal.oauth_url)" in prop_section
    assert "isSafeExternalUrl(rawOauthUrl)" in prop_section

    # 4. Thumb-friendly tap targets (>= 44px) and 16px mobile input font in viewer/index.html
    assert ".proposal-btn {" in viewer_html
    assert "min-height: 44px;" in viewer_html
    assert ".proposal-input" in viewer_html

    # 5. Zero hardcoded hex colors outside theme blocks in viewer/index.html
    v_style = re.search(r"<style>([\s\S]*?)</style>", viewer_html)
    assert v_style is not None
    v_css = re.sub(r':root,\s*\[data-theme="dark"\]\s*\{[^}]*\}', "", v_style.group(1))
    v_css = re.sub(r'\[data-theme="light"\]\s*\{[^}]*\}', "", v_css)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", v_css)

    # 6. node --check passes on viewer/peer_client.js, viewer/app.js, and local web UI script
    node = shutil.which("node")
    if node:
        for target in (VIEWER_DIR / "peer_client.js", VIEWER_DIR / "app.js"):
            chk = subprocess.run([node, "--check", str(target)], capture_output=True, text=True)
            assert chk.returncode == 0, f"node --check failed for {target}: {chk.stderr}"
        tmp_js = tmp_path / "local_web.js"
        tmp_js.write_text(script_text, encoding="utf-8")
        chk_local = subprocess.run([node, "--check", str(tmp_js)], capture_output=True, text=True)
        assert chk_local.returncode == 0, (
            f"node --check failed for local web UI: {chk_local.stderr}"
        )
