"""Tests for local web persistent threads, multiplexed SSE, steer/stop, workers & local pages."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from syke.daemon.web import SykeWebServer, _format_remote_job_status
from syke.llm.backends import AskEvent
from syke.pages.store import upsert_pin
from syke.runtime.threads import ThreadManager, WebEventBus
from syke.runtime.workers import WorkerManager, WorkerRecord
from syke.spaces import add_space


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


def _post_headers(base: str, pair_token: str, *, cookie: str | None = None) -> dict[str, str]:
    hdrs = {
        "Origin": base,
        "Content-Type": "application/json",
        "X-Syke-Local": "1",
        "X-Syke-Pair-Token": pair_token,
        "Sec-Fetch-Site": "same-origin",
    }
    if cookie:
        hdrs["Cookie"] = cookie
    return hdrs


def _delete_headers(base: str, pair_token: str, *, cookie: str | None = None) -> dict[str, str]:
    hdrs = {
        "Origin": base,
        "X-Syke-Local": "1",
        "X-Syke-Pair-Token": pair_token,
        "Sec-Fetch-Site": "same-origin",
    }
    if cookie:
        hdrs["Cookie"] = cookie
    return hdrs


def _read_sse_events(
    resp: http.client.HTTPResponse,
    *,
    count: int | None = None,
    until_event: str | None = None,
    timeout_s: float = 5.0,
) -> list[dict[str, Any]]:
    """Read framed SSE events from an open HTTPResponse."""
    events: list[dict[str, Any]] = []
    cur_id = ""
    cur_type = "message"
    cur_data: list[str] = []
    deadline = time.monotonic() + timeout_s

    while time.monotonic() < deadline:
        raw_line = resp.fp.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if cur_data:
                raw_json = "\n".join(cur_data)
                try:
                    parsed = json.loads(raw_json)
                except json.JSONDecodeError:
                    parsed = raw_json
                ev = {"id": cur_id, "event": cur_type, "data": parsed}
                events.append(ev)
                if until_event and cur_type == until_event:
                    break
                if count is not None and len(events) >= count:
                    break
            cur_id = ""
            cur_type = "message"
            cur_data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("event:"):
            cur_type = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].lstrip())
    return events


@contextmanager
def _start_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local_ask_fn=None,
    peer_ask_fn=None,
    thread_manager: ThreadManager | None = None,
    worker_manager: WorkerManager | None = None,
    pair_requires_session: bool | None = False,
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
        local_ask_fn=local_ask_fn,
        peer_ask_fn=peer_ask_fn,
        thread_manager=thread_manager,
        worker_manager=worker_manager,
        pair_requires_session=pair_requires_session,
    )
    assert srv.start() is True
    try:
        yield srv, f"http://127.0.0.1:{port}", port, home
    finally:
        srv.stop()


class _FakePiRuntime:
    def __init__(self) -> None:
        self.is_alive = True
        self.steers: list[str] = []
        self.follow_ups: list[str] = []
        self.aborted = threading.Event()

    def steer(self, message: str, *, timeout: float = 5.0) -> dict[str, Any]:
        _ = timeout
        self.steers.append(message)
        return {"ok": True}

    def follow_up(self, message: str, *, timeout: float = 5.0) -> dict[str, Any]:
        _ = timeout
        self.follow_ups.append(message)
        return {"ok": True}

    def abort(self) -> None:
        self.aborted.set()


# ─── 1. Persistent Threads CRUD, Spaces, Session Continuity & Restart ────────


def test_persistent_threads_crud_spaces_and_streaming_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_calls: list[dict[str, Any]] = []

    def _fake_ask(
        question: str,
        *,
        on_event=None,
        thinking_level=None,
        cancel_event=None,
        interactive_thread=False,
        context_id=None,
        session_file=None,
        space_id=None,
        on_runtime_ready=None,
        active_workers_summary="",
    ):
        _ = cancel_event, on_runtime_ready
        seen_calls.append(
            {
                "question": question,
                "thinking_level": thinking_level,
                "interactive_thread": interactive_thread,
                "context_id": context_id,
                "session_file": session_file,
                "space_id": space_id,
                "active_workers_summary": active_workers_summary,
            }
        )
        if on_event:
            on_event(AskEvent(type="thinking", content="secret internal thought"))
            on_event(AskEvent(type="tool_call", content="read", metadata={"input": {"path": "a"}}))
            on_event(AskEvent(type="text", content="Hello "))
            on_event(AskEvent(type="text", content="world!"))
        return "Hello world!", {
            "backend": "pi",
            "model": "gpt-5.4",
            "session_file": "/tmp/fake-thread-session.jsonl",
        }

    with _start_web(tmp_path, monkeypatch, local_ask_fn=_fake_ask) as (srv, base, port, home):
        # Configure one local-only space and one default space.
        add_space("work", [str(home / "work")], name="Work", local_only=True, home=home)
        add_space(
            "personal", [str(home / "personal")], name="Personal", local_only=False, home=home
        )

        # GET /api/spaces returns configured spaces.
        st_sp, _, raw_sp = _http_call(f"{base}/api/spaces")
        assert st_sp == 200
        sp_data = json.loads(raw_sp)
        assert sp_data["ok"] is True
        assert {s["id"] for s in sp_data["spaces"]} == {"work", "personal"}

        # GET /sse-worker.js serves same-origin SharedWorker script.
        st_sw, hdrs_sw, raw_sw = _http_call(f"{base}/sse-worker.js")
        assert st_sw == 200
        assert hdrs_sw["content-type"].startswith("application/javascript")
        assert 'EventSource("/api/events")' in raw_sw.decode("utf-8")
        assert "default-src 'self'" in hdrs_sw["content-security-policy"]

        post_hdrs = _post_headers(base, srv.web_pair_token)
        del_hdrs = _delete_headers(base, srv.web_pair_token)

        # Create persistent thread.
        st_c, _, raw_c = _http_call(
            f"{base}/api/threads",
            method="POST",
            body={"space_id": "work", "target_kind": "local"},
            headers=post_hdrs,
        )
        assert st_c == 200, raw_c
        thread = json.loads(raw_c)["thread"]
        tid = thread["id"]
        assert thread["space_id"] == "work"

        # Open SSE client BEFORE sending message to verify real-time token streaming.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request("GET", "/api/events", headers={"Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        assert "no-cache" in (resp.getheader("Cache-Control") or "")
        assert (resp.getheader("X-Accel-Buffering") or "").lower() == "no"

        try:
            st_m, _, raw_m = _http_call(
                f"{base}/api/threads/{tid}/message",
                method="POST",
                body={"text": "First question", "thinking_level": "low"},
                headers=post_hdrs,
            )
            assert st_m == 202, raw_m
            m_data = json.loads(raw_m)
            assert m_data["ok"] is True
            assert m_data["thread_id"] == tid
            assert m_data["user_message"]["role"] == "user"
            assert m_data["assistant_message"]["status"] == "working"

            events = _read_sse_events(resp, until_event="turn_done", timeout_s=5.0)
            ev_types = [e["event"] for e in events]
            assert "turn_delta" in ev_types
            assert "turn_done" in ev_types
            # Internal thinking tokens MUST NEVER be streamed over SSE!
            assert all("secret internal thought" not in json.dumps(e) for e in events)
            deltas = [e["data"]["delta"] for e in events if e["event"] == "turn_delta"]
            assert "".join(deltas) == "Hello world!"
            delta_events = [e["data"] for e in events if e["event"] == "turn_delta"]
            assert all(d["text"] == d["partial_text"] for d in delta_events)
            done_ev = next(e for e in events if e["event"] == "turn_done")
            assert done_ev["data"]["status"] == "completed"
            assert done_ev["data"]["text"] == "Hello world!"
            assert done_ev["data"]["answer"] == "Hello world!"
        finally:
            conn.close()

        # Verify persisted thread state, messages & session_file.
        st_g, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
        assert st_g == 200
        detail = json.loads(raw_g)
        assert detail["thread"]["session_file"] == "/tmp/fake-thread-session.jsonl"
        assert detail["active"] is False
        assert len(detail["messages"]) == 2
        assert detail["messages"][1]["text"] == "Hello world!"
        assert detail["messages"][1]["status"] == "completed"

        # Second turn automatically passes persisted session_file + interactive_thread=True.
        st_m2, _, _ = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Follow up question"},
            headers=post_hdrs,
        )
        assert st_m2 == 202
        deadline = time.monotonic() + 3.0
        while len(seen_calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(seen_calls) == 2
        assert seen_calls[0]["interactive_thread"] is True
        assert seen_calls[0]["context_id"] == tid
        assert seen_calls[0]["space_id"] == "work"
        assert seen_calls[0]["thinking_level"] == "low"
        assert seen_calls[0]["session_file"] is None
        assert seen_calls[1]["session_file"] == "/tmp/fake-thread-session.jsonl"

        # Wait for second turn to finish before listing & deleting.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, _, r_chk = _http_call(f"{base}/api/threads/{tid}")
            if not json.loads(r_chk)["active"]:
                break
            time.sleep(0.02)

        # GET /api/threads lists thread + spaces.
        st_l, _, raw_l = _http_call(f"{base}/api/threads")
        assert st_l == 200
        l_data = json.loads(raw_l)
        assert any(t["id"] == tid for t in l_data["threads"])
        assert {s["id"] for s in l_data["spaces"]} == {"work", "personal"}

        # DELETE security guard: missing pair token rejected with 403.
        st_del_403, _, _ = _http_call(
            f"{base}/api/threads/{tid}",
            method="DELETE",
            headers={"Origin": base, "X-Syke-Local": "1"},
        )
        assert st_del_403 == 403

        # Authorized DELETE removes thread cleanly.
        st_del, _, raw_del = _http_call(
            f"{base}/api/threads/{tid}",
            method="DELETE",
            headers=del_hdrs,
        )
        assert st_del == 200
        assert json.loads(raw_del)["deleted"] is True
        assert _http_call(f"{base}/api/threads/{tid}")[0] == 404


# ─── 2. Multiplexed SSE: Last-Event-ID Replay, 503 Overflow & <200ms Stop ────


def test_sse_last_event_id_replay_503_overflow_and_fast_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = WebEventBus(max_clients=2)
    tm = ThreadManager(tmp_path / "threads.sqlite", event_bus=bus)

    with _start_web(tmp_path, monkeypatch, thread_manager=tm) as (srv, base, port, _home):
        # Publish 3 events before any SSE client connects.
        id1 = bus.publish("turn_delta", {"thread_id": "t1", "delta": "A", "seq": 1})
        id2 = bus.publish("turn_delta", {"thread_id": "t1", "delta": "B", "seq": 2})
        id3 = bus.publish("turn_done", {"thread_id": "t1", "status": "completed"})

        # Connect with Last-Event-ID header -> replays strictly id2 and id3!
        conn1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn1.request(
            "GET",
            "/api/events",
            headers={"Last-Event-ID": str(id1), "Sec-Fetch-Site": "same-origin"},
        )
        resp1 = conn1.getresponse()
        assert resp1.status == 200
        replayed = _read_sse_events(resp1, count=2, timeout_s=3.0)
        assert [int(e["id"]) for e in replayed] == [id2, id3]
        assert replayed[0]["data"]["delta"] == "B"
        assert replayed[1]["event"] == "turn_done"

        # Connect 2nd client with ?last_event_id= query param -> replays id3 only.
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn2.request(
            "GET",
            f"/api/events?last_event_id={id2}",
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        resp2 = conn2.getresponse()
        assert resp2.status == 200
        replayed2 = _read_sse_events(resp2, count=1, timeout_s=3.0)
        assert [int(e["id"]) for e in replayed2] == [id3]

        # Wait briefly to guarantee both SSE handlers are registered.
        assert bus.client_count == 2

        # 3rd client exceeds max_clients=2 -> HTTP 503 Service Unavailable!
        st_503, _, raw_503 = _http_call(f"{base}/api/events")
        assert st_503 == 503
        assert json.loads(raw_503)["ok"] is False

        # Clean instant shutdown (<200ms) even with 2 live idle SSE clients open!
        t0 = time.monotonic()
        srv.stop()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 200.0, f"SykeWebServer.stop() took {elapsed_ms:.1f}ms (expected <200ms)"

        # Active SSE sockets receive clean EOF right away.
        assert resp1.fp.readline() == b""
        assert resp2.fp.readline() == b""
        conn1.close()
        conn2.close()


def test_sse_enforces_linux_session_cookie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _start_web(tmp_path, monkeypatch, pair_requires_session=True) as (srv, base, port, _home):
        # Unauthenticated SSE request -> 401.
        st_401, _, _ = _http_call(f"{base}/api/events")
        assert st_401 == 401

        # Authenticate via POST /api/session to receive HttpOnly syke_session cookie.
        st_s, hdrs_s, _ = _http_call(
            f"{base}/api/session",
            method="POST",
            body={"token": srv.web_session_token},
            headers={
                "Origin": base,
                "Content-Type": "application/json",
                "X-Syke-Local": "1",
            },
        )
        assert st_s == 200
        cookie = hdrs_s["set-cookie"].split(";", 1)[0]

        # Authenticated SSE request with session cookie -> 200 text/event-stream!
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request(
            "GET",
            "/api/events",
            headers={"Cookie": cookie, "Sec-Fetch-Site": "same-origin"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        conn.close()


# ─── 3. Mid-Flight Steer / Follow-Up & Stop (Turn + Workers) ────────────────


def test_mid_flight_steer_and_follow_up_without_spawning_competing_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_rt = _FakePiRuntime()
    turn_started = threading.Event()
    release_turn = threading.Event()
    invocations = 0

    def _blocking_ask(
        question: str,
        *,
        on_event=None,
        on_runtime_ready=None,
        cancel_event=None,
        **_kw,
    ):
        nonlocal invocations
        invocations += 1
        _ = question, cancel_event
        if on_runtime_ready:
            on_runtime_ready(fake_rt)
        if on_event:
            on_event(AskEvent(type="text", content="Working..."))
        turn_started.set()
        release_turn.wait(timeout=5.0)
        return "Steered answer complete", {"backend": "pi"}

    with _start_web(tmp_path, monkeypatch, local_ask_fn=_blocking_ask) as (srv, base, _port, _home):
        hdrs = _post_headers(base, srv.web_pair_token)
        tid = json.loads(
            _http_call(f"{base}/api/threads", method="POST", body={}, headers=hdrs)[2]
        )["thread"]["id"]

        st1, _, _ = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Start deep check"},
            headers=hdrs,
        )
        assert st1 == 202
        assert turn_started.wait(timeout=3.0)

        # Send mid-flight steer -> dispatches rt.steer(), does NOT spawn 2nd turn!
        st_steer, _, raw_steer = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Focus only on billing", "mode": "steer"},
            headers=hdrs,
        )
        assert st_steer == 200, raw_steer
        steer_body = json.loads(raw_steer)
        assert steer_body["ok"] is True
        assert steer_body["steered"] is True
        assert steer_body["thread_id"] == tid
        assert steer_body["message"]["text"] == "Focus only on billing"
        assert fake_rt.steers == ["Focus only on billing"]

        # Send mid-flight follow_up -> dispatches rt.follow_up()!
        st_fu, _, raw_fu = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Then write a short summary", "mode": "follow_up"},
            headers=hdrs,
        )
        assert st_fu == 200, raw_fu
        assert json.loads(raw_fu)["steered"] is True
        assert fake_rt.follow_ups == ["Then write a short summary"]
        assert invocations == 1

        release_turn.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
            detail = json.loads(raw_g)
            if not detail["active"]:
                break
            time.sleep(0.02)

        assert detail["active"] is False
        assert len(detail["messages"]) == 4  # initial user + assistant + steer + follow_up
        assert invocations == 1


def test_stop_endpoint_cancels_active_turn_and_background_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_rt = _FakePiRuntime()
    turn_started = threading.Event()
    saw_cancel = threading.Event()
    tm = ThreadManager(tmp_path / "threads.sqlite")
    wm = WorkerManager(user_id="tester", on_update=tm.upsert_worker)

    def _cancellable_ask(
        question: str,
        *,
        on_event=None,
        on_runtime_ready=None,
        cancel_event=None,
        **_kw,
    ):
        _ = question
        if on_runtime_ready:
            on_runtime_ready(fake_rt)
        if on_event:
            on_event(AskEvent(type="text", content="Partial before stop"))
        turn_started.set()
        if cancel_event is not None and cancel_event.wait(timeout=5.0):
            saw_cancel.set()
            return "Canceled.", {"backend": "pi", "canceled": True}
        return "Should not finish", {"backend": "pi"}

    with _start_web(
        tmp_path,
        monkeypatch,
        local_ask_fn=_cancellable_ask,
        thread_manager=tm,
        worker_manager=wm,
    ) as (srv, base, _port, _home):
        hdrs = _post_headers(base, srv.web_pair_token)
        tid = json.loads(
            _http_call(f"{base}/api/threads", method="POST", body={}, headers=hdrs)[2]
        )["thread"]["id"]

        # Register an active background worker belonging to this thread.
        wrk = WorkerRecord(
            worker_id="wrk_peer_1",
            thread_id=tid,
            kind="peer",
            label="Asking Desktop-B",
            task="check desktop-b",
            target_peer="Desktop-B",
            status="running",
            status_message="Asking Desktop-B…",
        )
        wm._workers[wrk.worker_id] = wrk
        tm.upsert_worker(wrk.to_public_dict())

        st_m, _, _ = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Run long task"},
            headers=hdrs,
        )
        assert st_m == 202
        assert turn_started.wait(timeout=3.0)

        # Stop thread -> aborts runtime, sets cancel_event, cancels workers!
        st_stop, _, raw_stop = _http_call(
            f"{base}/api/threads/{tid}/stop",
            method="POST",
            body={},
            headers=hdrs,
        )
        assert st_stop == 200, raw_stop
        stop_body = json.loads(raw_stop)
        assert stop_body["ok"] is True
        assert stop_body["stopped"] is True
        assert stop_body["canceled_turn"] is True
        assert stop_body["canceled_workers"] == 1
        assert fake_rt.aborted.is_set()
        assert wrk.cancel_event.is_set()
        assert wrk.status == "canceled"
        assert saw_cancel.wait(timeout=3.0)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
            detail = json.loads(raw_g)
            if not detail["active"]:
                break
            time.sleep(0.02)

        assert detail["messages"][1]["status"] == "canceled"
        assert detail["messages"][1]["text"] == "Partial before stop"
        assert detail["workers"][0]["status"] == "canceled"


# ─── 4. _format_remote_job_status & Remote Thread Partial Streaming ─────────


def test_format_remote_job_status_returns_live_partial_text_and_seq() -> None:
    snap = _format_remote_job_status(
        {
            "job_id": "ask_1234",
            "target_name": "Desktop-B",
            "target_pubkey": "ab" * 32,
            "status": "working",
            "status_message": "Writing answer…",
            "partial_text": "Live chunk from Desktop-B",
            "partial_seq": 7,
            "answer": "",
            "error": "",
            "created_at": 100,
            "updated_at": 105,
        }
    )
    assert snap["partial_text"] == "Live chunk from Desktop-B"
    assert snap["partial_seq"] == 7
    assert snap["status"] == "working"


def test_remote_peer_thread_mirrors_live_partial_text_onto_sse_and_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_job_state: dict[str, Any] = {
        "job_id": "ask_remote_1",
        "direction": "outbound",
        "target_name": "Desktop-B",
        "target_pubkey": "cd" * 32,
        "status": "working",
        "status_message": "Desktop-B is thinking…",
        "partial_text": "",
        "partial_seq": 0,
        "answer": "",
        "error": "",
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    state_lock = threading.Lock()

    class _FakeOutbox:
        def get_remote_job(self, job_id: str) -> dict[str, Any] | None:
            with state_lock:
                if job_id == fake_job_state["job_id"]:
                    return dict(fake_job_state)
            return None

    monkeypatch.setattr("syke.net.outbox.NetOutboxDB", lambda: _FakeOutbox())

    captured_reqs: list[dict[str, Any]] = []

    def _fake_peer_ask(req: dict[str, Any]) -> dict[str, Any]:
        captured_reqs.append(dict(req))
        assert req["peer"] == "Desktop-B"
        assert req["peer_needle"] == "Desktop-B"
        assert req["wait_s"] == 0.0
        assert req["question"] == "Status on Desktop-B?"
        assert isinstance(req["context_id"], str) and req["context_id"]
        with state_lock:
            return dict(fake_job_state)

    with _start_web(tmp_path, monkeypatch, peer_ask_fn=_fake_peer_ask) as (srv, base, port, _home):
        hdrs = _post_headers(base, srv.web_pair_token)
        tid = json.loads(
            _http_call(
                f"{base}/api/threads",
                method="POST",
                body={"target_kind": "peer", "target_peer": "Desktop-B"},
                headers=hdrs,
            )[2]
        )["thread"]["id"]

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request("GET", "/api/events", headers={"Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        assert resp.status == 200

        try:
            st_m, _, raw_m = _http_call(
                f"{base}/api/threads/{tid}/message",
                method="POST",
                body={"text": "Status on Desktop-B?"},
                headers=hdrs,
            )
            assert st_m == 202, raw_m

            def _drive_remote() -> None:
                time.sleep(0.1)
                with state_lock:
                    fake_job_state["partial_text"] = "Part 1 "
                    fake_job_state["partial_seq"] = 1
                time.sleep(0.3)
                with state_lock:
                    fake_job_state["partial_text"] = "Part 1 + Part 2"
                    fake_job_state["partial_seq"] = 2
                time.sleep(0.3)
                with state_lock:
                    fake_job_state["status"] = "completed"
                    fake_job_state["answer"] = "Part 1 + Part 2!"

            threading.Thread(target=_drive_remote, daemon=True).start()
            events = _read_sse_events(resp, until_event="turn_done", timeout_s=5.0)
            deltas = [e["data"]["delta"] for e in events if e["event"] == "turn_delta"]
            assert "Part 1 " in deltas
            assert "+ Part 2" in deltas
            delta_payloads = [e["data"] for e in events if e["event"] == "turn_delta"]
            assert all(d["text"] == d["partial_text"] for d in delta_payloads)
            done = next(e for e in events if e["event"] == "turn_done")
            assert done["data"]["status"] == "completed"
            assert done["data"]["text"] == "Part 1 + Part 2!"
            assert done["data"]["answer"] == "Part 1 + Part 2!"
        finally:
            conn.close()

        assert len(captured_reqs) == 1
        assert captured_reqs[0]["context_id"] == tid

        st_g, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
        assert st_g == 200
        assert json.loads(raw_g)["messages"][1]["text"] == "Part 1 + Part 2!"


# ─── 5. Local-Only Pages Rendering via local_html_path ──────────────────────


def test_local_only_page_renders_from_local_html_path_without_blossom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _start_web(tmp_path, monkeypatch) as (_srv, base, _port, home):
        local_pages_dir = home / ".syke" / "network" / "local_pages"
        local_pages_dir.mkdir(parents=True, exist_ok=True)
        local_html = local_pages_dir / "workpage01.html"
        local_html.write_text(
            "<!doctype html><html><body><h1>Confidential Work Report</h1></body></html>",
            encoding="utf-8",
        )
        now = int(time.time())
        upsert_pin(
            {
                "id": "workpage01",
                "page_rev": 1,
                "title": "Work Report",
                "source_path": str(home / "missing_orig.html"),
                "local_html_path": str(local_html),
                "local_only": True,
                "source_machine": "local-box",
                "sha256": "",
                "updated_at": now,
                "expires_at": now + 3600,
            },
            home=home,
        )

        st, _, raw = _http_call(f"{base}/api/pages/workpage01/content")
        assert st == 200, raw
        payload = json.loads(raw)
        assert payload["ok"] is True
        assert payload["local_only"] is True
        assert "Confidential Work Report" in payload["html"]

        # Missing local_html_path on local_only pin must 404 (never attempt Blossom).
        upsert_pin(
            {
                "id": "workpage02",
                "page_rev": 1,
                "title": "Missing Local",
                "source_path": str(home / "missing_2.html"),
                "local_html_path": str(local_pages_dir / "does_not_exist.html"),
                "local_only": True,
                "source_machine": "local-box",
                "sha256": "a" * 64,
                "relay_url": "http://127.0.0.1:9",
                "key_b64url": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                "updated_at": now,
                "expires_at": now + 3600,
            },
            home=home,
        )
        st2, _, _ = _http_call(f"{base}/api/pages/workpage02/content")
        assert st2 == 404


# ─── 6. Local Web UI Static Contract Verification ───────────────────────────


def test_index_html_ask_sse_threads_steer_stop_and_token_discipline() -> None:
    html_path = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "web" / "index.html"
    content = html_path.read_text(encoding="utf-8")

    # Required UI elements and SSE / Steer / Stop wiring
    for needle in (
        'id="ask-thread-bar"',
        'id="ask-thread-select"',
        'id="ask-new-thread-btn"',
        'id="ask-space-wrap"',
        'id="ask-workers-bar"',
        'id="ask-stop-btn"',
        "/sse-worker.js",
        "SharedWorker",
        "BroadcastChannel",
        "EventSource",
        "Steer Syke mid-flight",
        "/api/threads",
    ):
        assert needle in content, f"Missing expected UI contract marker: {needle!r}"

    # Verify zero raw hex colors outside the two :root theme token blocks in <style>.
    style_match = re.search(r"<style>([\s\S]*?)</style>", content)
    assert style_match is not None
    style_text = style_match.group(1)
    # Strip the two :root token blocks (up to the first rule after :root aliases)
    after_tokens = style_text.split("* { box-sizing: border-box; }", 1)[1]
    raw_hex = re.findall(r"#[0-9a-fA-F]{3,8}\b", after_tokens)
    assert raw_hex == [], f"Found raw hex colors outside :root token blocks: {raw_hex}"


def test_persistent_threads_survive_server_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_ask(question: str, **_kw):
        return f"Echo: {question}", {"backend": "pi", "session_file": "/tmp/persisted.jsonl"}

    with _start_web(tmp_path, monkeypatch, local_ask_fn=_fake_ask) as (srv1, base1, _p1, _h1):
        hdrs1 = _post_headers(base1, srv1.web_pair_token)
        tid = json.loads(
            _http_call(f"{base1}/api/threads", method="POST", body={}, headers=hdrs1)[2]
        )["thread"]["id"]
        st_m, _, _ = _http_call(
            f"{base1}/api/threads/{tid}/message",
            method="POST",
            body={"text": "Remember this across restart"},
            headers=hdrs1,
        )
        assert st_m == 202
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            d = json.loads(_http_call(f"{base1}/api/threads/{tid}")[2])
            if not d["active"]:
                break
            time.sleep(0.02)

    # Fresh SykeWebServer with default lazy threads.sqlite initialization.
    with _start_web(tmp_path, monkeypatch, local_ask_fn=_fake_ask) as (_srv2, base2, _p2, _h2):
        threads_resp = json.loads(_http_call(f"{base2}/api/threads")[2])
        assert any(t["id"] == tid for t in threads_resp["threads"])
        detail = json.loads(_http_call(f"{base2}/api/threads/{tid}")[2])
        assert detail["thread"]["session_file"] == "/tmp/persisted.jsonl"
        assert [m["text"] for m in detail["messages"]] == [
            "Remember this across restart",
            "Echo: Remember this across restart",
        ]


def test_index_html_runtime_threads_sse_steer_and_worker_badges_in_node() -> None:
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    html_path = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "web" / "index.html"
    js_probe = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[1], 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

class Node {
  constructor(tag, text = '') {
    this.tagName = tag;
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
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '') this.appendChild(new Node('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'class') this.className = v;
    if (k === 'hidden') this.hidden = true;
    if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = v;
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  focus() {}
  matches(sel) {
    if (this.nodeType !== 1) return false;
    const tagM = sel.match(/^([A-Za-z][\w-]*)/);
    if (tagM && this.tagName !== tagM[1].toUpperCase()) return false;
    const id = sel.match(/#([\w-]+)/);
    if (id && this.attributes.id !== id[1]) return false;
    for (const m of sel.matchAll(/\.([\w-]+)/g)) if (!this.classList.contains(m[1])) return false;
    for (const m of sel.matchAll(/\[data-([\w-]+)="([^"]*)"\]/g)) {
      const k = m[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      if (this.dataset[k] !== m[2]) return false;
    }
    return true;
  }
  querySelectorAll(sel) { return this.childNodes.flatMap(c => [...(c.matches(sel) ? [c] : []), ...c.querySelectorAll(sel)]); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  contains(n) { return this === n || this.childNodes.some(c => c.contains(n)); }
}

const byId = new Map();
const makeEl = (id, tag = 'DIV') => {
  const n = new Node(tag);
  n.setAttribute('id', id);
  byId.set(id, n);
  return n;
};
for (const id of [
  'timeline-canvas', 'timeline-tooltip', 'memex-doc', 'mem-inspect', 'trace-doc', 'trace-panel',
  'log-body', 'memory-reader-body', 'memory-reader', 'memory-reader-back', 'memory-reader-close',
  'theme-toggle', 'btn-memex-only', 'btn-prev-week', 'btn-next-week', 'btn-this-week',
  'log-close', 'log-pause', 'ask-thread-bar', 'ask-thread-select', 'ask-new-thread-btn',
  'ask-delete-thread-btn', 'ask-space-wrap', 'ask-space-select', 'ask-target-bar',
  'ask-peer-pills', 'ask-ping-btn', 'ask-thread', 'ask-workers-bar', 'ask-composer',
  'ask-input', 'ask-clear-btn', 'ask-stop-btn', 'ask-send-btn', 'ask-target-hint',
]) makeEl(id, id.includes('select') ? 'SELECT' : 'DIV');
byId.get('timeline-canvas').getContext = () => ({ setTransform() {}, clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fillText() {}, fillRect() {}, strokeRect() {} });

const calls = [];
const fetchMock = async (url, opts = {}) => {
  calls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
  if (url === '/api/threads' && (opts.method || 'GET') === 'GET') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        this_machine: 'laptop-a',
        spaces: [],
        threads: [
          { id: 'th-local', title: 'Local chat', target_kind: 'local', target_peer: '', space_id: '', status: 'idle', updated_at: 200 },
          { id: 'th-peer', title: 'Desktop-B chat', target_kind: 'peer', target_peer: 'Desktop-B', space_id: '', status: 'idle', updated_at: 100 },
        ],
      }),
    };
  }
  if (url === '/api/threads/th-local') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        active: true,
        thread: { id: 'th-local', title: 'Local chat', target_kind: 'local', target_peer: '', space_id: '', status: 'working' },
        messages: [
          { id: 'm1', role: 'user', text: 'Check logs', status: 'completed', target_machine: 'laptop-a', created_at: 100 },
          { id: 'm2', role: 'assistant', text: '', status: 'working', status_message: 'Thinking…', target_machine: 'laptop-a', created_at: 101 },
        ],
        workers: [],
      }),
    };
  }
  if (url === '/api/threads/th-peer') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        active: false,
        thread: { id: 'th-peer', title: 'Desktop-B chat', target_kind: 'peer', target_peer: 'Desktop-B', space_id: '', status: 'idle' },
        messages: [
          { id: 'mm1', role: 'user', text: 'Hi Desktop-B', status: 'completed', target_machine: 'Desktop-B', created_at: 90 },
        ],
        workers: [],
      }),
    };
  }
  if (url === '/api/threads/th-local/message') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true, steered: true, thread_id: 'th-local',
        message: { id: 'm3', role: 'user', text: 'Only errors', status: 'completed', meta: { steered: true } },
      }),
    };
  }
  if (url === '/api/threads/th-local/stop') {
    return { ok: true, status: 200, json: async () => ({ ok: true, stopped: true }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const document = {
  documentElement: new Node('HTML'),
  body: new Node('BODY'),
  createElement: tag => new Node(tag.toUpperCase()),
  createTextNode: text => new Node('#text', text),
  querySelector: sel => sel.startsWith('#') ? (byId.get(sel.slice(1)) || null) : null,
  querySelectorAll: () => [],
  getElementById: id => byId.get(id) || null,
};
const window = { devicePixelRatio: 1, addEventListener() {}, matchMedia: () => ({ matches: false }) };
const ctx = vm.createContext({
  window, document, fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '#fff' }),
});
vm.runInContext(script, ctx);

(async () => {
  await vm.runInContext('loadThreads()', ctx);
  assert.equal(vm.runInContext('S.activeThreadId', ctx), 'th-local');
  // 0 spaces -> Space selector stays hidden!
  assert.equal(byId.get('ask-space-wrap').hidden, true);
  // Active working turn -> composer NEVER locks, placeholder switches to steer, Stop shown!
  assert.equal(byId.get('ask-send-btn').disabled, false);
  assert.equal(byId.get('ask-send-btn').textContent, 'Steer');
  assert.equal(byId.get('ask-input').placeholder, 'Steer Syke mid-flight…');
  assert.equal(byId.get('ask-stop-btn').hidden, false);

  // Stream token delta containing XSS probe -> rendered safely as text, zero IMG nodes!
  vm.runInContext('handleSsePacket({ type: "turn_delta", id: "1", data: { thread_id: "th-local", msg_id: "m2", delta: "Found <img src=x onerror=evil>", text: "Found <img src=x onerror=evil>", seq: 1 } })', ctx);
  assert.match(byId.get('ask-thread').textContent, /Found <img src=x onerror=evil>/);
  assert.equal(byId.get('ask-thread').querySelectorAll('IMG').length, 0);

  // Defensive SSE schema parity: partial_text-only turn_delta is also rendered!
  vm.runInContext('handleSsePacket({ type: "turn_delta", id: "1b", data: { thread_id: "th-local", msg_id: "m2", partial_text: "Found <img src=x onerror=evil> + partial_text", seq: 2 } })', ctx);
  assert.match(byId.get('ask-thread').textContent, /partial_text/);

  // Worker badges: Working -> Checked Desktop-B ✓
  vm.runInContext('handleSsePacket({ type: "worker_update", id: "2", data: { worker: { worker_id: "w1", thread_id: "th-local", kind: "peer", target_peer: "Desktop-B", label: "Asking Desktop-B", status: "running", status_message: "Asking Desktop-B…" } } })', ctx);
  assert.equal(byId.get('ask-workers-bar').hidden, false);
  assert.match(byId.get('ask-workers-bar').textContent, /Working: Asking Desktop-B…/);

  vm.runInContext('handleSsePacket({ type: "worker_update", id: "3", data: { worker: { worker_id: "w1", thread_id: "th-local", kind: "peer", target_peer: "Desktop-B", label: "Asking Desktop-B", status: "completed", status_message: "Checked Desktop-B" } } })', ctx);
  assert.match(byId.get('ask-workers-bar').textContent, /Checked Desktop-B✓|Checked Desktop-B.*✓/);

  // Sending while working dispatches mode: "steer"
  byId.get('ask-input').value = 'Only errors';
  await vm.runInContext('submitAsk()', ctx);
  const steerCall = calls.find(c => c.url === '/api/threads/th-local/message');
  assert.ok(steerCall);
  assert.equal(steerCall.body.mode, 'steer');

  // Stop calls POST /api/threads/th-local/stop
  await vm.runInContext('stopActiveThread()', ctx);
  assert.ok(calls.some(c => c.url === '/api/threads/th-local/stop'));

  // turn_done unlocks Stop button and restores Send placeholder (defensively reads answer-only too!)
  vm.runInContext('handleSsePacket({ type: "turn_done", id: "4", data: { thread_id: "th-local", msg_id: "m2", status: "completed", answer: "All done via answer" } })', ctx);
  assert.equal(byId.get('ask-stop-btn').hidden, true);
  assert.equal(byId.get('ask-send-btn').textContent, 'Send');
  assert.equal(byId.get('ask-input').placeholder, 'Ask Syke…');
  assert.match(byId.get('ask-thread').textContent, /All done via answer/);

  // Switching machine switches cleanly to Desktop-B's thread instead of mixing sessions
  vm.runInContext('switchAskMachine("Desktop-B")', ctx);
  await new Promise(r => setImmediate(r));
  assert.equal(vm.runInContext('S.activeThreadId', ctx), 'th-peer');
  assert.equal(vm.runInContext('S.askTarget', ctx), 'Desktop-B');

  // Spaces > 0 shows Space selector pill
  vm.runInContext('S.spaces = [{ id: "work", name: "Work", local_only: true }]; renderAskThreadBar()', ctx);
  assert.equal(byId.get('ask-space-wrap').hidden, false);
})().catch(err => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", js_probe, str(html_path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node UI probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
