"""Focused invariant checks for provider failure alerts, retry backoff, and sw.js push lookup."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from syke.llm import pi_client
from syke.runtime.budget import clear_provider_outage_alerts, maybe_emit_provider_outage_alert
from syke.runtime.threads import ThreadManager

REPO_ROOT = Path(__file__).resolve().parent.parent
VIEWER_DIR = REPO_ROOT / "viewer"
ASSETS_DIR = REPO_ROOT / "syke" / "viewer_assets"


class _FakeStream:
    def __init__(self, errors: list[str | None]) -> None:
        self._errors = list(errors)
        self._idx = 0
        self.error: str | None = None
        self.events: list[dict] = []
        self.closed = False

    def set_callback(self, _cb) -> None:
        pass

    def reset(self) -> None:
        self._idx = 0

    def rearm(self) -> None:
        self._idx += 1

    def get_assistant_error(self) -> str | None:
        return self._errors[min(self._idx, len(self._errors) - 1)]

    def get_output(self) -> str:
        return "" if self.get_assistant_error() else "ok"

    def get_thinking_chunks(self) -> list[str]:
        return []

    def get_tool_invocations(self) -> list[dict]:
        return []

    def get_usage(self) -> dict[str, float | int]:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.0,
        }

    def get_message_metadata(self) -> dict[str, None]:
        return {"provider": None, "model": None, "response_id": None, "stop_reason": None}


def _make_runtime(errors: list[str | None]):
    rt = pi_client.PiRuntime.__new__(pi_client.PiRuntime)
    rt._process = None
    rt._stream = _FakeStream(errors)
    rt._current_session_file = None
    sent: list[dict] = []
    rt._send = sent.append  # type: ignore[method-assign]
    rt._wait_stream = lambda *_a, **_kw: True  # type: ignore[method-assign]
    rt.get_session_stats = lambda **_kw: {}  # type: ignore[method-assign]
    rt._stop_locked = lambda: None  # type: ignore[method-assign]
    return rt, sent


def test_fatal_billing_error_stops_without_retry_and_alerts_once(tmp_path: Path) -> None:
    err = '402 Payment Required: {"message": "Your prepayment credits are depleted."}'
    rt, sent = _make_runtime([err, None])
    rt._run_prompt_locked(
        "hello",
        timeout=60.0,
        on_event=None,
        cancel_event=None,
        session_state={},
        is_canceled=lambda: False,
    )
    assert len(sent) == 1

    tm = ThreadManager(tmp_path / "threads.sqlite")
    pushes: list[tuple[str, bool]] = []

    def push_fn(tid: str, include_threads_list: bool = True, notify: bool = False) -> int:
        _ = include_threads_list
        pushes.append((tid, notify))
        return 1

    assert (
        maybe_emit_provider_outage_alert(
            error=err,
            control_dir=tmp_path / "control",
            machine_name="garuda",
            provider="google",
            model="gemini-helium",
            thread_manager=tm,
            push_thread_fn=push_fn,
        )
        == "billing"
    )
    # Second identical failure stays deduped; clean wake clears dedupe.
    assert (
        maybe_emit_provider_outage_alert(
            error=err,
            control_dir=tmp_path / "control",
            machine_name="garuda",
            provider="google",
            model="gemini-helium",
            thread_manager=tm,
            push_thread_fn=push_fn,
        )
        is None
    )
    assert pushes == [("thr-wake-updates", True)]
    assert clear_provider_outage_alerts(tmp_path / "control") is True


def test_rate_limit_waits_retry_after_and_respects_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(pi_client.time, "sleep", waited.append)
    rt, sent = _make_runtime(["429 RESOURCE_EXHAUSTED: Please retry in 12.5s", None])
    rt._run_prompt_locked(
        "hello",
        timeout=60.0,
        on_event=None,
        cancel_event=None,
        session_state={},
        is_canceled=lambda: False,
    )
    assert len(sent) == 2
    assert waited == [12.5]

    cancel = threading.Event()
    cancel.set()
    rt2, sent2 = _make_runtime(["429 RESOURCE_EXHAUSTED: Please retry in 30s", None])
    rt2._run_prompt_locked(
        "hello",
        timeout=60.0,
        on_event=None,
        cancel_event=cancel,
        session_state={},
        is_canceled=cancel.is_set,
    )
    assert len(sent2) == 1


def test_sw_push_finds_fuzzed_nip59_event_and_viewer_mirrors_match() -> None:
    for name in ("app.js", "sw.js", "peer_client.js", "index.html"):
        assert (VIEWER_DIR / name).read_bytes() == (ASSETS_DIR / name).read_bytes()

    if not shutil.which("node"):
        pytest.skip("node unavailable")
    sw_path = str(VIEWER_DIR / "sw.js")
    res = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            (
                f"import {{ buildPushReqFilter, selectNewestPushNotification }} from {json.dumps(sw_path)};"
                "const now = 1750000000, pk = 'aa'.repeat(32);"
                "const f = buildPushReqFilter(pk, now);"
                "const bg = Array.from({length: 25}, (_, i) => ({id: 'b'+i, kind: 1059, created_at: now - i, tags: [['p', pk]]}));"
                "const push = {id: 'p1', kind: 1059, created_at: now - 47*3600, tags: [['p', pk], ['push', '1']]};"
                "const env = {pubkey: 'bb'.repeat(32), content: JSON.stringify({id:'e1', type:'thread/sync_res', sent_at: now-5, payload:{machine:'garuda', thread:{id:'thr-wake-updates', title:'Syke updates'}, messages:[{role:'assistant', text:'Wake alert'}]}} )};"
                "const best = selectNewestPushNotification([...bg, push], new Uint8Array(32), {}, new Set(), () => env);"
                "console.log(JSON.stringify({f, best}));"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(res.stdout)
    assert data["f"]["limit"] >= 100
    assert data["best"]["threadId"] == "thr-wake-updates"
    assert "thread=thr-wake-updates" in data["best"]["url"]
