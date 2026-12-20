"""Tests for Step 1 Universal Viewer UX & Syke Design polish."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = REPO_ROOT / "viewer"
ASSETS_DIR = REPO_ROOT / "syke" / "viewer_assets"
OWNED_FILES = ("index.html", "app.js", "peer_client.js", "manifest.json", "sandbox/frame.html")


def _run_node_module(script: str, stdin_payload: dict | None = None) -> dict:
    if not shutil.which("node"):
        pytest.skip("node binary not available")
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(stdin_payload) if stdin_payload is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node script failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout.strip())


def test_step1_viewer_assets_mirror_syntax_and_zero_innerhtml() -> None:
    """viewer/ and syke/viewer_assets/ must stay byte-for-byte identical, valid JS, zero innerHTML."""
    assert (VIEWER_DIR / "CNAME").read_text(encoding="utf-8").strip() == "view.mysyke.com"

    for name in OWNED_FILES:
        src_path = VIEWER_DIR / name
        mirror_path = ASSETS_DIR / name
        assert src_path.is_file(), f"Missing {src_path}"
        assert mirror_path.is_file(), f"Missing {mirror_path}"
        assert src_path.read_bytes() == mirror_path.read_bytes(), f"Mirror drift in {name}"

    for js_name in ("app.js", "peer_client.js"):
        src = (VIEWER_DIR / js_name).read_text(encoding="utf-8")
        assert ".innerHTML" not in src
        assert ".outerHTML" not in src
        assert "insertAdjacentHTML" not in src
        assert "document.write(" not in src

        if shutil.which("node"):
            for base in (VIEWER_DIR, ASSETS_DIR):
                res = subprocess.run(
                    ["node", "--check", str(base / js_name)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert res.returncode == 0, (
                    f"node --check failed for {base / js_name}: {res.stderr}"
                )


def test_step1_design_tokens_no_raw_hex_and_universal_copy() -> None:
    """Verify Syke design tokens, zero raw hex outside :root, and universal non-Apple-locked copy."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    peer_js = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")

    # 1. Syke Midnight Void + Acid Green + Playfair/JetBrains tokens (pure one-accent unification)
    assert "--bg-primary: #050A14;" in html
    assert "--bg-secondary: #0B1221;" in html
    assert "--accent-acid: #CCFF00;" in html
    assert "--acid-text-glow:" in html
    assert "--status-live: var(--accent-acid);" in html
    assert "--status-live-tint: var(--accent-acid-tint);" in html
    assert "--status-warn: #94A3B8;" in html
    assert "--status-warn: #4A5A78;" in html
    for competing_hex in ("#4ADE80", "#15803D", "#FBBF24", "#B45309"):
        assert competing_hex.lower() not in html.lower(), (
            f"Competing non-Syke status accent {competing_hex} found in viewer/index.html"
        )
    assert "Playfair Display" in html
    assert "JetBrains Mono" in html
    assert "font-size: 16px;" in html
    assert "prefers-reduced-motion: reduce" in html
    assert '<meta name="mobile-web-app-capable" content="yes" />' in html

    # 2. Zero hardcoded hex colors outside :root/[data-theme] token blocks
    style_match = re.search(r"<style>(.*?)</style>", html, re.S)
    assert style_match is not None
    style_body = style_match.group(1)
    without_tokens = re.sub(
        r':root,\s*\[data-theme="dark"\]\s*\{[^}]*\}', "", style_body, flags=re.S
    )
    without_tokens = re.sub(r'\[data-theme="light"\]\s*\{[^}]*\}', "", without_tokens, flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", without_tokens), (
        "Hardcoded hex color leaked outside CSS :root token definitions"
    )

    # 3. Safe-area insets always specify a 0px fallback for non-iOS browsers
    for env_call in re.findall(r"env\([^)]+\)", style_body):
        assert ", 0px)" in env_call, f"env() missing 0px fallback: {env_call}"

    # 4. Structural OSS-neutrality checks across viewer assets
    structural_leak_patterns = (
        r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)",
        r"[A-Za-z0-9._%+-]+@gmail\.com\b",
        r"\.vps\.[a-z0-9.-]+",
        (
            r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|10\.\d+\.\d+\.\d+\b|"
            r"192\.168\.\d+\.\d+\b|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+\b|"
            r"169\.254\.\d+\.\d+\b)"
            r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
        r"\bssh\s+[A-Za-z0-9._-]+@[A-Za-z0-9._-]+",
        r"""--on\s+(?!<peer>\b|auto\b|peer\b|\[|\{|["'$%])[A-Za-z0-9._-]+""",
    )
    for fname, content in (("index.html", html), ("app.js", app_js), ("peer_client.js", peer_js)):
        for pat in structural_leak_patterns:
            assert not re.search(pat, content, flags=re.IGNORECASE), (
                f"OSS-neutrality leak {pat!r} found in {fname}"
            )

    # 5. Zero Apple/Mac-only lock-in copy (iOS Safari hint stays strictly scoped to iosGuideBox)
    banned_apple_lockin = (
        "your Mac",
        "your Macs",
        "linked Mac",
        "Macs linked",
        "Approve on Mac",
        "Syke for iPhone & iPad",
        "Safari/iOS settings",
        "Scan QR on your Mac",
        "Pinging your Macs",
        "Point at the QR code on your Mac",
    )
    for fname, content in (("index.html", html), ("app.js", app_js), ("peer_client.js", peer_js)):
        for phrase in banned_apple_lockin:
            assert phrase not in content, f"Apple-only copy {phrase!r} found in {fname}"

    # 6. Universal Android + Desktop PWA support present
    assert 'id="installPwaBtn"' in html
    assert "beforeinstallprompt" in app_js
    assert "Android" in peer_js


def test_step1_per_machine_threads_migration_and_context_id() -> None:
    """Per-machine threads migrate cleanly from ask_thread, stay isolated, and pass A2A contextId."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{
          createEmptyThread,
          migrateLegacyAskThread,
          normalizeAskThreadsState,
          threadKeyForPeer,
        }} from {json.dumps(peer_js_path)};

        const legacy = [
          {{ id: "r1-u", role: "user", text: "First question", ts: 100 }},
          {{ id: "r1", role: "syke", machine: "workstation", targetPubkey: "AABB", status: "done", text: "First answer", ts: 101 }},
        ];
        let seq = 0;
        const idGen = () => `thr-test-${{++seq}}`;
        const migrated = migrateLegacyAskThread(legacy, idGen);

        // Add a second peer thread and verify strict isolation
        migrated.threads[threadKeyForPeer("CCDD")] = createEmptyThread("CCDD", idGen);
        migrated.threads["peer:ccdd"].messages.push({{
          id: "r2-u",
          role: "user",
          threadId: migrated.threads["peer:ccdd"].threadId,
          text: "Peer B question",
          ts: 200,
        }});
        const normalized = normalizeAskThreadsState(migrated, idGen);

        console.log(JSON.stringify({{
          autoKey: threadKeyForPeer("auto"),
          peerKeyUpper: threadKeyForPeer("AABB"),
          peerKeyPrefixed: threadKeyForPeer("peer:AABB"),
          version: normalized.version,
          autoThreadId: normalized.threads.auto.threadId,
          autoSticky: normalized.threads.auto.stickyPeerPubkey,
          autoCount: normalized.threads.auto.messages.length,
          autoMsgThreadId: normalized.threads.auto.messages[0].threadId,
          peerThreadId: normalized.threads["peer:ccdd"].threadId,
          peerSticky: normalized.threads["peer:ccdd"].stickyPeerPubkey,
          peerCount: normalized.threads["peer:ccdd"].messages.length,
        }}));
        """
    )

    assert out["autoKey"] == "auto"
    assert out["peerKeyUpper"] == "peer:aabb"
    assert out["peerKeyPrefixed"] == "peer:aabb"
    assert out["version"] == 2
    assert out["autoThreadId"] == "thr-test-1"
    assert out["autoSticky"] == "aabb"
    assert out["autoCount"] == 2
    assert out["autoMsgThreadId"] == "thr-test-1"
    assert out["peerThreadId"] == "thr-test-2"
    assert out["peerSticky"] == "ccdd"
    assert out["peerCount"] == 1
    assert out["autoThreadId"] != out["peerThreadId"]

    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert 'id="newThreadBtn"' in html
    assert "+ New" in html
    assert "async function startNewThread()" in app_js
    assert "contextId: thread.threadId" in app_js
    assert "context_id: thread.threadId" in app_js
    assert "const showSwitcher = peers.length > 1;" in app_js
    assert "peerPills.hidden = !showSwitcher;" in app_js
    assert "thread.stickyPeerPubkey" in app_js
    assert "m.threadId === thread.threadId" in app_js


def test_step1_queue_followup_stop_cancel_live_progress_and_heartbeat_timeout() -> None:
    """Verify real NIP-59 E2EE task/cancel roundtrip plus queued follow-up, live progress & heartbeat."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    nostr_bundle_path = str(VIEWER_DIR / "vendor" / "nostr-tools.bundle.mjs")
    out = _run_node_module(
        f"""
        import {{ bytesToHex, generateSecretKey, getPublicKey }} from {json.dumps(nostr_bundle_path)};
        import {{ sendTaskCancel, unwrapGiftWrapEvent }} from {json.dumps(peer_js_path)};

        const senderSk = generateSecretKey();
        const senderPk = getPublicKey(senderSk);
        const receiverSk = generateSecretKey();
        const receiverPk = getPublicKey(receiverSk);

        const sent = [];
        const mockSock = {{ sendEvent(evt) {{ sent.push(evt); }} }};
        const senderPaired = {{
          skHex: bytesToHex(senderSk),
          devicePubkey: senderPk,
          deviceCertJson: "{{\\"stub\\":true}}",
        }};
        const receiverPaired = {{
          skHex: bytesToHex(receiverSk),
          devicePubkey: receiverPk,
        }};

        const envId = sendTaskCancel(mockSock, senderPaired, receiverPk, "req-stop-42", "user_cancelled");
        const unwrapped = unwrapGiftWrapEvent(receiverPaired, sent[0]);
        console.log(JSON.stringify({{
          sentCount: sent.length,
          envId,
          senderMatches: unwrapped.senderPubkey === senderPk,
          proto: unwrapped.envelope.proto,
          type: unwrapped.envelope.type,
          payload: unwrapped.envelope.payload,
        }}));
        """
    )

    assert out["sentCount"] == 1
    assert out["senderMatches"] is True
    assert out["proto"] == "syke.protocol.v2"
    assert out["type"] == "task/cancel"
    assert out["payload"]["req_id"] == "req-stop-42"
    assert out["payload"]["request_id"] == "req-stop-42"
    assert out["payload"]["method"] == "tasks/cancel"
    assert out["payload"]["params"]["id"] == "req-stop-42"

    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert "hasWorkingTurnInThread(thread)" in app_js
    assert "Queued — sends next" in app_js
    assert "async function dispatchNextQueuedFollowup(" in app_js
    assert "async function cancelRemoteAsk(" in app_js
    assert "sendTaskCancel(activeSocket, pairedDevice, targetPk, reqId" in app_js
    assert 'stopBtn.textContent = "Stop"' in app_js
    assert "partial_text" in app_js
    assert "entry.partialText" in app_js
    assert "data-elapsed-started-ms" in app_js or "elapsedStartedMs" in app_js
    assert "formatElapsedSeconds(" in app_js
    assert "entry.lastHeartbeatMs = Date.now();" in app_js
    assert "scheduleWorkingDeadline(reqId," in app_js


def test_step1_clickable_saved_page_cards() -> None:
    """Verify #page=<id> extractor behavior and safe DOM tappable page-card wiring in chat replies."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{ extractPageRefsFromText }} from {json.dumps(peer_js_path)};

        const sample = [
          "Saved your brief at #page=a1b2c3d4e5f6 and full link https://view.mysyke.com/#page=0123456789ab.",
          "Local self-hosted http://127.0.0.1:8798/#page=112233445566 and custom https://viewer.example.com/#page=665544332211.",
          "Subpath self-hosted https://viewer.example.com/syke/#page=abcdef012345.",
          "Duplicate `#page=A1B2C3D4E5F6` and markdown [View](https://view.mysyke.com/#page=fedcba987654).",
          "Ignore invalid #page=short, #page=zzzzzzzzzzzz, and external https://evil.example/x#page=111122223333.",
        ].join("\\n");

        console.log(JSON.stringify({{
          ids: extractPageRefsFromText(sample),
          empty: extractPageRefsFromText("No page references here."),
        }}));
        """
    )

    assert out["ids"] == [
        "a1b2c3d4e5f6",
        "0123456789ab",
        "112233445566",
        "665544332211",
        "abcdef012345",
        "fedcba987654",
    ]
    assert out["empty"] == []

    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert ".msg-page-card" in html
    assert "function buildSavedPageCardsEl(" in app_js
    assert "extractPageRefsFromText(" in app_js
    assert "MAX_PAGE_CARDS_PER_MSG = 6" in app_js
    assert "Open saved page · ${shortId}" in app_js
    assert "openPageByIdFromChat(" in app_js


def test_step1_security_design_and_pwa_guards() -> None:
    """Verify security, design, and PWA guards: manifest PWA, loopback guard, cancel/sender/bounds, design tokens."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")

    # 1. manifest.json parity, start_url, and crisp icon purpose for Chromium PWA installability
    manifest_src = (VIEWER_DIR / "manifest.json").read_bytes()
    manifest_mirror = (ASSETS_DIR / "manifest.json").read_bytes()
    assert manifest_src == manifest_mirror
    manifest = json.loads(manifest_src.decode("utf-8"))
    assert manifest["start_url"] == "./"
    svg_icons = [ic for ic in manifest["icons"] if ic.get("src") == "./icon.svg"]
    assert len(svg_icons) == 1
    assert svg_icons[0]["purpose"] == "any"

    # 2. normalizeRelayUrl production loopback guard (executed in Node against real app.js function)
    fn_match = re.search(r"function normalizeRelayUrl\(rParam\)\s*\{.*?\n\}", app_js, re.S)
    assert fn_match is not None, "normalizeRelayUrl not found in viewer/app.js"
    fn_src = fn_match.group(0)
    relay_out = _run_node_module(
        f"""
        {fn_src}

        function probe(pageHostname, raw) {{
          globalThis.window = {{ location: {{ hostname: pageHostname }} }};
          try {{
            return {{ ok: true, value: normalizeRelayUrl(raw) }};
          }} catch (err) {{
            return {{ ok: false, error: String(err && err.message || err) }};
          }}
        }}

        console.log(JSON.stringify({{
          prodLoopbackHttp: probe("view.mysyke.com", "http://127.0.0.1:8765"),
          prodLocalhostHttp: probe("view.mysyke.com", "http://localhost:8765"),
          prodLoopbackHttps: probe("view.mysyke.com", "https://127.0.0.1:8765"),
          prodLoopbackBare: probe("view.mysyke.com", "127.0.0.1:8765"),
          prodHttpRemote: probe("view.mysyke.com", "http://evil.example"),
          prodHttpsOk: probe("view.mysyke.com", "https://relay.mysyke.com/"),
          prodBareOk: probe("view.mysyke.com", "relay.example.com/"),
          localLoopbackHttpOk: probe("127.0.0.1", "http://127.0.0.1:8765/"),
          localLocalhostHttpOk: probe("localhost", "http://localhost:8765/"),
          localHttpRemoteBlocked: probe("127.0.0.1", "http://evil.example"),
        }}));
        """
    )
    assert relay_out["prodLoopbackHttp"]["ok"] is False
    assert relay_out["prodLocalhostHttp"]["ok"] is False
    assert relay_out["prodLoopbackHttps"]["ok"] is False
    assert relay_out["prodLoopbackBare"]["ok"] is False
    assert relay_out["prodHttpRemote"]["ok"] is False
    assert relay_out["prodHttpsOk"] == {"ok": True, "value": "https://relay.mysyke.com"}
    assert relay_out["prodBareOk"] == {"ok": True, "value": "https://relay.example.com"}
    assert relay_out["localLoopbackHttpOk"] == {"ok": True, "value": "http://127.0.0.1:8765"}
    assert relay_out["localLocalhostHttpOk"] == {"ok": True, "value": "http://localhost:8765"}
    assert relay_out["localHttpRemoteBlocked"]["ok"] is False

    # 3. Canceled task/result handling, context_id routing, sender binding & bounds
    task_update_block = re.search(
        r'if \(type === "task/update" && payload\)\s*\{.*?\n      \}', app_js, re.S
    )
    task_result_block = re.search(
        r'if \(type === "task/result" && payload\)\s*\{.*?\n      \}', app_js, re.S
    )
    assert task_update_block is not None
    assert task_result_block is not None
    tu = task_update_block.group(0)
    tr = task_result_block.group(0)

    # Sender-binding guard present in BOTH task/update and task/result
    assert "entry.targetPubkey" in tu and "senderLc !== expectedPk" in tu
    assert "found.entry.targetPubkey" in tr and "senderLc !== expectedPk" in tr
    assert tr.index("senderLc !== expectedPk") < tr.index("activeAskTimers.delete(reqId)")

    # Canceled task/result checked BEFORE marking error, renders neutral cancelled / "Stopped."
    assert "payload.canceled" in tr
    assert '["canceled", "cancelled"].includes(' in tr
    assert "payload.task.status.state" in tr
    assert 'isCanceled ? "cancelled"' in tr
    assert 'isCanceled\n          ? "Stopped."' in tr or '? "Stopped."' in tr

    # Unmatched task/result checks top-level payload.context_id & payload.metadata.context_id
    assert "payload.context_id" in tr
    assert "payload.metadata.context_id" in tr
    assert "findThreadKeyByContextId(" in tr

    # Bounds on streaming partialText (16000 chars) and page cards per message (6)
    assert "const MAX_PARTIAL_TEXT_CHARS = 16000;" in app_js
    assert ".slice(0, MAX_PARTIAL_TEXT_CHARS)" in tu
    assert ".slice(\n              0,\n              MAX_PARTIAL_TEXT_CHARS" in tu
    assert "const MAX_PAGE_CARDS_PER_MSG = 6;" in app_js

    # 4. Syke design fidelity: .btn-stop never uses --accent-acid; .msg-page-card hover lifts
    btn_stop_match = re.search(r"\.btn-stop\s*\{([^}]*)\}", html, re.S)
    btn_stop_hover_match = re.search(r"\.btn-stop:hover\s*\{([^}]*)\}", html, re.S)
    assert btn_stop_match is not None and btn_stop_hover_match is not None
    assert "--accent-acid" not in btn_stop_match.group(1)
    assert "--accent-acid" not in btn_stop_hover_match.group(1)
    assert "var(--border-strong)" in btn_stop_match.group(1)
    assert "var(--text-secondary)" in btn_stop_match.group(1)
    assert "var(--status-err)" in btn_stop_hover_match.group(1)
    assert "var(--status-err-tint)" in btn_stop_hover_match.group(1)

    page_card_match = re.search(r"\n  \.msg-page-card\s*\{([^}]*)\}", html, re.S)
    page_card_hover_match = re.search(
        r"\.msg-page-card:hover,\s*\.msg-page-card:focus-visible\s*\{([^}]*)\}", html, re.S
    )
    assert page_card_match is not None and page_card_hover_match is not None
    assert "background: var(--bg-secondary);" in page_card_match.group(1)
    assert "background: var(--bg-elevated);" in page_card_hover_match.group(1)

    # Mobile touch targets & Friend Link .trust-pill truncation inside @media (max-width: 720px)
    mobile_block = re.search(r"@media \(max-width: 720px\)\s*\{(.*)\n  \}\n\n  @media", html, re.S)
    assert mobile_block is not None
    mob_css = mobile_block.group(1)
    assert ".btn-stop" in mob_css and ".msg-queued-action" in mob_css
    assert "min-height: 32px;" in mob_css
    assert "padding: 5px 10px;" in mob_css
    trust_pill_mob = re.search(r"\.trust-pill\s*\{([^}]*)\}", mob_css, re.S)
    assert trust_pill_mob is not None
    assert "max-width: 140px;" in trust_pill_mob.group(1)
    assert "overflow: hidden;" in trust_pill_mob.group(1)
    assert "text-overflow: ellipsis;" in trust_pill_mob.group(1)
    assert "white-space: nowrap;" in trust_pill_mob.group(1)

    # Dynamic theme-color reads CSS token instead of hardcoded hex; clearAskBtn confirms + cancels
    assert 'getPropertyValue("--bg-primary")' in app_js
    assert 'themeColorMeta.setAttribute("content", clean === "light"' not in app_js
    assert 'if (thread.messages.length && !window.confirm("Clear this thread?")) return;' in app_js
    clear_block = re.search(r'clearAskBtn\.addEventListener\("click".*?\n\}\);', app_js, re.S)
    assert clear_block is not None
    assert "sendTaskCancel(" in clear_block.group(0)

    # 5. Copy polish: 5-minute QR, browser-neutral iOS guidance, singular/plural paired machine
    assert "5-minute QR" in app_js
    assert "3-minute QR" not in app_js
    assert "Tap Safari's" not in html
    assert "temporarily in Safari" not in html
    assert "temporarily in Safari" not in app_js
    assert "in Safari temporarily" not in app_js
    assert "Install on iOS Safari" not in app_js
    assert "Checking paired machine…" in app_js and "Checking paired machines…" in app_js


def test_track1_sandbox_frame_security_and_csp_tightening() -> None:
    """Verify P0 sandbox/frame.html fail-closed guards (static + Node vm execution) and P1 CSP."""
    frame_src = VIEWER_DIR / "sandbox" / "frame.html"
    frame_mirror = ASSETS_DIR / "sandbox" / "frame.html"
    assert frame_src.read_bytes() == frame_mirror.read_bytes(), "Mirror drift in sandbox/frame.html"
    frame_html = frame_src.read_text(encoding="utf-8")

    # 1. Static fail-closed security invariants & zero raw hex outside :root
    assert 'window.origin === "null"' in frame_html
    assert "window !== window.top" in frame_html
    assert "event.source !== window.parent" in frame_html
    assert "expectedNonce.length >= 16" in frame_html
    assert "/^[A-Za-z0-9_-]{16,128}$/" in frame_html
    assert "window.localStorage" in frame_html
    assert '"SecurityError"' in frame_html
    assert "data.nonce !== expectedNonce" in frame_html
    assert "This frame only renders inside a Syke sandbox." in frame_html

    frame_style = re.search(r"<style>(.*?)</style>", frame_html, re.S)
    assert frame_style is not None
    frame_without_tokens = re.sub(r":root\s*\{[^}]*\}", "", frame_style.group(1), flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", frame_without_tokens)

    # 2. P1 CSP tightening in viewer/index.html: frame-src 'self' with no unconfigured sandbox host
    index_html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    csp_match = re.search(
        r'<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"', index_html
    )
    assert csp_match is not None
    csp_val = csp_match.group(1)
    assert "frame-src 'self';" in csp_val
    assert "sandbox.mysyke.com" not in index_html

    # 3. Real behavioral execution of frame.html's inline script in Node vm across attack & valid cases
    script_match = re.search(r"<script>(.*?)</script>", frame_html, re.S)
    assert script_match is not None
    frame_script = script_match.group(1)

    out = _run_node_module(
        f"""
        import vm from "node:vm";

        const SCRIPT = {json.dumps(frame_script)};

        function runCase({{ origin, isTop, search, storageBehavior }}) {{
          const readyPosts = [];
          const listeners = [];
          let written = null;
          let opened = 0;
          let closed = 0;
          const notice = {{ hidden: true, textContent: "" }};
          const body = {{ className: "" }};
          const parentObj = {{
            postMessage(msg, target) {{
              readyPosts.push({{ msg, target }});
            }},
          }};

          const win = {{
            origin,
            location: {{ search }},
            addEventListener(type, fn) {{
              listeners.push({{ type, fn }});
            }},
          }};
          win.top = isTop ? win : {{ isTopFrame: true }};
          win.parent = isTop ? win : parentObj;

          Object.defineProperty(win, "localStorage", {{
            get() {{
              if (storageBehavior === "security_error") {{
                const e = new Error("Blocked in opaque origin");
                e.name = "SecurityError";
                throw e;
              }}
              if (storageBehavior === "type_error") {{
                throw new TypeError("Unexpected");
              }}
              return {{ length: 0 }};
            }},
          }});

          const doc = {{
            body,
            getElementById(id) {{
              return id === "sandboxNotice" ? notice : null;
            }},
            open() {{ opened += 1; }},
            write(html) {{ written = html; }},
            close() {{ closed += 1; }},
          }};

          const ctx = vm.createContext({{
            window: win,
            document: doc,
            URLSearchParams,
          }});
          vm.runInContext(SCRIPT, ctx);

          const msgListener = listeners.find((l) => l.type === "message");
          return {{
            listenerAttached: Boolean(msgListener),
            readyPosts,
            noticeHidden: notice.hidden,
            noticeText: notice.textContent,
            bodyClass: body.className,
            dispatch(event) {{
              if (msgListener) msgListener.fn(event);
            }},
            getResult() {{
              return {{ opened, closed, written }};
            }},
            parentObj,
          }};
        }}

        const topSameOrigin = runCase({{
          origin: "https://view.mysyke.com",
          isTop: true,
          search: "",
          storageBehavior: "accessible",
        }});
        const framedSameOrigin = runCase({{
          origin: "https://view.mysyke.com",
          isTop: false,
          search: "?n=1234567890abcdef1234",
          storageBehavior: "accessible",
        }});
        const nullTopLevel = runCase({{
          origin: "null",
          isTop: true,
          search: "?n=1234567890abcdef1234",
          storageBehavior: "security_error",
        }});
        const shortNonce = runCase({{
          origin: "null",
          isTop: false,
          search: "?n=short123",
          storageBehavior: "security_error",
        }});
        const badCharNonce = runCase({{
          origin: "null",
          isTop: false,
          search: "?n=bad!nonce!1234567890",
          storageBehavior: "security_error",
        }});
        const storageAccessible = runCase({{
          origin: "null",
          isTop: false,
          search: "?n=1234567890abcdef1234",
          storageBehavior: "accessible",
        }});
        const storageTypeError = runCase({{
          origin: "null",
          isTop: false,
          search: "?n=1234567890abcdef1234",
          storageBehavior: "type_error",
        }});

        const validNonce = "12345678-1234-4123-8123-123456789abc";
        const valid = runCase({{
          origin: "null",
          isTop: false,
          search: `?r=1&n=${{validNonce}}`,
          storageBehavior: "security_error",
        }});

        // Wrong source rejected
        valid.dispatch({{
          source: {{ evil: true }},
          data: {{ type: "syke-render", nonce: validNonce, html: "<p>evil-source</p>" }},
        }});
        const afterWrongSource = valid.getResult();

        // Wrong nonce rejected
        valid.dispatch({{
          source: valid.parentObj,
          data: {{ type: "syke-render", nonce: "wrong-nonce-1234567890", html: "<p>evil-nonce</p>" }},
        }});
        const afterWrongNonce = valid.getResult();

        // Matching parent + nonce renders once with CSP
        valid.dispatch({{
          source: valid.parentObj,
          data: {{ type: "syke-render", nonce: validNonce, html: "<!DOCTYPE html><html><body>ok</body></html>" }},
        }});
        const afterValidRender = valid.getResult();

        // Second render ignored (single-use)
        valid.dispatch({{
          source: valid.parentObj,
          data: {{ type: "syke-render", nonce: validNonce, html: "<p>second</p>" }},
        }});
        const afterSecondRender = valid.getResult();

        console.log(JSON.stringify({{
          topSameOrigin: {{
            listenerAttached: topSameOrigin.listenerAttached,
            readyCount: topSameOrigin.readyPosts.length,
            noticeHidden: topSameOrigin.noticeHidden,
            noticeText: topSameOrigin.noticeText,
          }},
          framedSameOrigin: {{
            listenerAttached: framedSameOrigin.listenerAttached,
            readyCount: framedSameOrigin.readyPosts.length,
            noticeHidden: framedSameOrigin.noticeHidden,
          }},
          nullTopLevel: {{
            listenerAttached: nullTopLevel.listenerAttached,
            readyCount: nullTopLevel.readyPosts.length,
          }},
          shortNonce: {{
            listenerAttached: shortNonce.listenerAttached,
            readyCount: shortNonce.readyPosts.length,
          }},
          badCharNonce: {{
            listenerAttached: badCharNonce.listenerAttached,
            readyCount: badCharNonce.readyPosts.length,
          }},
          storageAccessible: {{
            listenerAttached: storageAccessible.listenerAttached,
            readyCount: storageAccessible.readyPosts.length,
          }},
          storageTypeError: {{
            listenerAttached: storageTypeError.listenerAttached,
            readyCount: storageTypeError.readyPosts.length,
          }},
          valid: {{
            listenerAttached: valid.listenerAttached,
            readyPosts: valid.readyPosts,
            noticeHidden: valid.noticeHidden,
            afterWrongSource,
            afterWrongNonce,
            afterValidRender,
            afterSecondRender,
          }},
        }}));
        """
    )

    assert out["topSameOrigin"] == {
        "listenerAttached": False,
        "readyCount": 0,
        "noticeHidden": False,
        "noticeText": "This frame only renders inside a Syke sandbox.",
    }
    assert out["framedSameOrigin"] == {
        "listenerAttached": False,
        "readyCount": 0,
        "noticeHidden": False,
    }
    assert out["nullTopLevel"] == {"listenerAttached": False, "readyCount": 0}
    assert out["shortNonce"] == {"listenerAttached": False, "readyCount": 0}
    assert out["badCharNonce"] == {"listenerAttached": False, "readyCount": 0}
    assert out["storageAccessible"] == {"listenerAttached": False, "readyCount": 0}
    assert out["storageTypeError"] == {"listenerAttached": False, "readyCount": 0}

    valid_out = out["valid"]
    assert valid_out["listenerAttached"] is True
    assert valid_out["noticeHidden"] is True
    assert valid_out["readyPosts"] == [
        {
            "msg": {
                "type": "syke-sandbox-ready",
                "nonce": "12345678-1234-4123-8123-123456789abc",
            },
            "target": "*",
        }
    ]
    assert valid_out["afterWrongSource"]["written"] is None
    assert valid_out["afterWrongNonce"]["written"] is None
    assert valid_out["afterValidRender"]["opened"] == 1
    assert valid_out["afterValidRender"]["closed"] == 1
    assert 'http-equiv="Content-Security-Policy"' in valid_out["afterValidRender"]["written"]
    assert "<body>ok</body>" in valid_out["afterValidRender"]["written"]
    assert valid_out["afterSecondRender"]["opened"] == 1
    assert "second" not in valid_out["afterSecondRender"]["written"]


def test_track1_desktop_handoff_and_pairing_state_fixes() -> None:
    """Verify desktop vs mobile unpaired UX, buildLocalSykeUrl, pendingPostPairPageId, and #pair= scrub."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    peer_js = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")

    # 1. Desktop handoff markup: plain <a> link with target="_blank" rel="noopener noreferrer",
    #    secondary "Link this browser", quiet hint, Copy link, and open inline pairing guidance.
    open_local_tag = re.search(
        r'<a\b[^>]*id="openLocalSykeLink"[^>]*>Open on this computer</a>', html, re.S
    )
    assert open_local_tag is not None, "Missing Open on this computer anchor"
    tag_str = open_local_tag.group(0)
    assert 'href="http://127.0.0.1:8765/"' in tag_str
    assert 'target="_blank"' in tag_str
    assert 'rel="noopener noreferrer"' in tag_str
    assert "btn-accent" in tag_str

    assert 'id="desktopLinkBrowserBtn"' in html and ">Link this browser</button>" in html
    assert 'id="desktopCopyPageLinkBtn"' in html and ">Copy link</button>" in html
    assert "syke setup web --open" in html
    assert "Pair device" in html and "Other browser" in html and "syke peers pair --browser" in html

    # Zero unsolicited loopback fetch() in viewer scripts
    for js_name, js_src in (("app.js", app_js), ("peer_client.js", peer_js)):
        assert ".innerHTML" not in js_src
        assert not re.search(r"fetch\(\s*[`'\"][^`'\"]*127\.0\.0\.1", js_src), (
            f"Unsolicited loopback fetch() found in {js_name}"
        )
        assert not re.search(r"fetch\(\s*[`'\"][^`'\"]*localhost", js_src), (
            f"Unsolicited localhost fetch() found in {js_name}"
        )

    # 2. Extract and run real isMobileOrTabletDevice(), buildLocalSykeUrl(), and scrubPairingFromUrl() in Node
    mobile_fn = re.search(r"function isMobileOrTabletDevice\(\)\s*\{.*?\n\}", app_js, re.S)
    local_url_fn = re.search(r'function buildLocalSykeUrl\(pageId = ""\)\s*\{.*?\n\}', app_js, re.S)
    parse_hash_fn = re.search(
        r"function parseHashParams\(rawHash, rawSearch = window\.location\.search\)\s*\{.*?\n\}",
        app_js,
        re.S,
    )
    scrub_fn = re.search(r"function scrubPairingFromUrl\(\)\s*\{.*?\n\}", app_js, re.S)
    assert mobile_fn is not None, "isMobileOrTabletDevice not found"
    assert local_url_fn is not None, "buildLocalSykeUrl not found"
    assert parse_hash_fn is not None, "parseHashParams not found"
    assert scrub_fn is not None, "scrubPairingFromUrl not found"

    # Never use viewport width inside isMobileOrTabletDevice()
    assert "max-width" not in mobile_fn.group(0)
    assert "innerWidth" not in mobile_fn.group(0)
    assert "(pointer: coarse)" in mobile_fn.group(0)
    assert "(any-pointer: fine)" in mobile_fn.group(0)

    out = _run_node_module(
        f"""
        {mobile_fn.group(0)}
        {local_url_fn.group(0)}
        {parse_hash_fn.group(0)}

        let pendingPostPairPageId = null;
        let replacedUrls = [];
        function replaceHashSilently(nextUrl) {{
          replacedUrls.push(nextUrl);
        }}
        {scrub_fn.group(0)}

        function probeDevice({{ ua, platform = "", touch = 0, coarse = false, anyFine = true, width = 1440 }}) {{
          Object.defineProperty(globalThis, "navigator", {{
            value: {{ userAgent: ua, platform, maxTouchPoints: touch }},
            configurable: true,
          }});
          globalThis.window = {{
            innerWidth: width,
            matchMedia(q) {{
              if (q === "(pointer: coarse)") return {{ matches: coarse }};
              if (q === "(any-pointer: fine)") return {{ matches: anyFine }};
              if (q.includes("max-width")) return {{ matches: width <= 720 }};
              return {{ matches: false }};
            }},
          }};
          return isMobileOrTabletDevice();
        }}

        function probeScrub({{ pathname = "/", search = "", hash = "", pending = null }}) {{
          pendingPostPairPageId = pending;
          replacedUrls = [];
          globalThis.window = {{ location: {{ pathname, search, hash }} }};
          scrubPairingFromUrl();
          return replacedUrls;
        }}

        console.log(JSON.stringify({{
          devices: {{
            narrowDesktopSplit: probeDevice({{
              ua: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
              platform: "MacIntel",
              touch: 0,
              coarse: false,
              anyFine: true,
              width: 360,
            }}),
            touchLaptopWindows: probeDevice({{
              ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
              platform: "Win32",
              touch: 10,
              coarse: true,
              anyFine: true,
              width: 1280,
            }}),
            iphoneSafari: probeDevice({{
              ua: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
              platform: "iPhone",
              touch: 5,
              coarse: true,
              anyFine: false,
              width: 390,
            }}),
            ipadDesktopMode: probeDevice({{
              ua: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15",
              platform: "MacIntel",
              touch: 5,
              coarse: true,
              anyFine: false,
              width: 1024,
            }}),
            androidPhone: probeDevice({{
              ua: "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0.0.0 Mobile Safari/537.36",
              platform: "Linux armv8l",
              touch: 5,
              coarse: true,
              anyFine: false,
              width: 412,
            }}),
            androidDesktopSiteMode: probeDevice({{
              ua: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
              platform: "Linux x86_64",
              touch: 5,
              coarse: true,
              anyFine: false,
              width: 980,
            }}),
          }},
          localUrls: {{
            empty: buildLocalSykeUrl(""),
            nullVal: buildLocalSykeUrl(null),
            validHex: buildLocalSykeUrl("a1b2c3d4e5f6"),
            validSlug: buildLocalSykeUrl("doc_01-AB"),
            validSingleDot: buildLocalSykeUrl("report.v1"),
            validMultiSingleDots: buildLocalSykeUrl("note.2026.12"),
            tooShort: buildLocalSykeUrl("abc"),
            tooShortFive: buildLocalSykeUrl("ab123"),
            tooLong: buildLocalSykeUrl("a".repeat(65)),
            doubleDot: buildLocalSykeUrl("report..v1"),
            leadingDot: buildLocalSykeUrl(".leading123"),
            trailingDot: buildLocalSykeUrl("trailing123."),
            slashInject: buildLocalSykeUrl("dir/file.v1"),
            traversal: buildLocalSykeUrl("../evil"),
            queryInject: buildLocalSykeUrl("abcd?x=1"),
            hashInject: buildLocalSykeUrl("abcd#evil"),
            jsScheme: buildLocalSykeUrl("javascript:alert(1)"),
          }},
          scrub: {{
            hashPairOnly: probeScrub({{ hash: "#pair=sp2_abc123" }}),
            searchPairOnly: probeScrub({{ search: "?p=sp2_abc123" }}),
            hashPairWithPage: probeScrub({{ hash: "#pair=sp2_abc123&page=deadbeef1234" }}),
            hashPairWithPending: probeScrub({{ hash: "#pair=sp2_abc123", pending: "deadbeef1234" }}),
            pageOnlyUntouched: probeScrub({{ hash: "#page=deadbeef1234", pending: "deadbeef1234" }}),
          }},
        }}));
        """
    )

    assert out["devices"] == {
        "narrowDesktopSplit": False,
        "touchLaptopWindows": False,
        "iphoneSafari": True,
        "ipadDesktopMode": True,
        "androidPhone": True,
        "androidDesktopSiteMode": True,
    }
    assert out["localUrls"] == {
        "empty": "http://127.0.0.1:8765/",
        "nullVal": "http://127.0.0.1:8765/",
        "validHex": "http://127.0.0.1:8765/#page=a1b2c3d4e5f6",
        "validSlug": "http://127.0.0.1:8765/#page=doc_01-AB",
        "validSingleDot": "http://127.0.0.1:8765/#page=report.v1",
        "validMultiSingleDots": "http://127.0.0.1:8765/#page=note.2026.12",
        "tooShort": "http://127.0.0.1:8765/",
        "tooShortFive": "http://127.0.0.1:8765/",
        "tooLong": "http://127.0.0.1:8765/",
        "doubleDot": "http://127.0.0.1:8765/",
        "leadingDot": "http://127.0.0.1:8765/",
        "trailingDot": "http://127.0.0.1:8765/",
        "slashInject": "http://127.0.0.1:8765/",
        "traversal": "http://127.0.0.1:8765/",
        "queryInject": "http://127.0.0.1:8765/",
        "hashInject": "http://127.0.0.1:8765/",
        "jsScheme": "http://127.0.0.1:8765/",
    }
    assert out["scrub"] == {
        "hashPairOnly": ["/"],
        "searchPairOnly": ["/"],
        "hashPairWithPage": ["/#page=deadbeef1234"],
        "hashPairWithPending": ["/#page=deadbeef1234"],
        "pageOnlyUntouched": [],
    }

    # 3. Structural invariants: desktop NEVER reveals qrCtaBox; pendingPostPairPageId preserved;
    #    #pair= scrubbed before startBrowserPairing.
    qr_show_matches = re.findall(r"qrCtaBox\.hidden\s*=\s*false", app_js)
    assert len(qr_show_matches) == 1, (
        "qrCtaBox.hidden = false must only exist inside showUnpairedControls mobile branch"
    )
    unpaired_fn = re.search(r"function showUnpairedControls\([^\)]*\)\s*\{.*?\n\}", app_js, re.S)
    assert unpaired_fn is not None
    assert "if (!isMobileOrTabletDevice())" in unpaired_fn.group(0)
    assert unpaired_fn.group(0).index("qrCtaBox.hidden = true;") < unpaired_fn.group(0).index(
        "qrCtaBox.hidden = false;"
    )

    exec_pair_fn = re.search(
        r"async function executePairing\(rawInvite\)\s*\{.*?\n\}", app_js, re.S
    )
    assert exec_pair_fn is not None
    ep = exec_pair_fn.group(0)
    assert "scrubPairingFromUrl();" in ep
    assert ep.index("scrubPairingFromUrl();") < ep.index("startBrowserPairing(")
    assert "const targetPageId = pendingPostPairPageId || null;" in ep
    assert "await activatePairedViewer(paired, { requestedPageId: targetPageId });" in ep
    assert "showUnpairedControls(" in ep
    assert "pendingPostPairPageId = parsed.page;" in app_js

    stop_qr_block = re.search(r'stopQrScanBtn\.addEventListener\("click".*?\n\}\);', app_js, re.S)
    assert stop_qr_block is not None
    assert "qrCtaBox.hidden = false" not in stop_qr_block.group(0)
    assert "showUnpairedControls(" in stop_qr_block.group(0)


def test_page_delete_broadcast_and_viewer_remove_ux() -> None:
    """Verify sendPageDelete NIP-59 fan-out, closed-socket resilience, Remove UI/CSS, and mirror parity."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    nostr_bundle_path = str(VIEWER_DIR / "vendor" / "nostr-tools.bundle.mjs")
    sample_sha = "a" * 64

    out = _run_node_module(
        f"""
        import {{ bytesToHex, generateSecretKey, getPublicKey }} from {json.dumps(nostr_bundle_path)};
        import {{ sendPageDelete, unwrapGiftWrapEvent }} from {json.dumps(peer_js_path)};

        const senderSk = generateSecretKey();
        const senderPk = getPublicKey(senderSk);
        const peer1Sk = generateSecretKey();
        const peer1Pk = getPublicKey(peer1Sk);
        const peer2Sk = generateSecretKey();
        const peer2Pk = getPublicKey(peer2Sk);

        const certJson = JSON.stringify({{ stub: "device-cert" }});
        const sent = [];
        const mockSock = {{ sendEvent(evt) {{ sent.push(evt); }} }};

        // 1. Fan-out across paired.peers (deduping duplicates and excluding self)
        const pairedArr = {{
          skHex: bytesToHex(senderSk),
          devicePubkey: senderPk,
          deviceCertJson: certJson,
          peers: [peer1Pk, peer2Pk, senderPk, peer1Pk],
        }};
        const resArr = await sendPageDelete(mockSock, pairedArr, "page-del-42", {json.dumps(sample_sha)});

        const u1 = unwrapGiftWrapEvent({{ skHex: bytesToHex(peer1Sk) }}, sent[0]);
        const u2 = unwrapGiftWrapEvent({{ skHex: bytesToHex(peer2Sk) }}, sent[1]);

        // 2. Object-map peers + default empty sha256
        const sentObj = [];
        const mockSockObj = {{ sendEvent(evt) {{ sentObj.push(evt); }} }};
        const pairedObj = {{
          skHex: bytesToHex(senderSk),
          devicePubkey: senderPk,
          deviceCertJson: certJson,
          peers: {{
            [peer1Pk]: {{ pubkey: peer1Pk, name: "workstation" }},
            [peer2Pk]: {{ name: "tablet" }},
          }},
        }};
        const resObj = await sendPageDelete(mockSockObj, pairedObj, "page-no-sha");
        const uObj1 = unwrapGiftWrapEvent({{ skHex: bytesToHex(peer1Sk) }}, sentObj[0]);

        // 3. Closed/throwing socket and null socket MUST NEVER throw
        const closedSock = {{
          sendEvent() {{
            throw new Error("Relay socket not open");
          }},
        }};
        const resClosed = await sendPageDelete(closedSock, pairedArr, "page-offline", {json.dumps(sample_sha)});
        const resNull = await sendPageDelete(null, pairedArr, "page-null", {json.dumps(sample_sha)});

        console.log(JSON.stringify({{
          resArr,
          sentLen: sent.length,
          u1: {{
            senderMatches: u1.senderPubkey === senderPk,
            proto: u1.envelope.proto,
            msgType: u1.envelope.type,
            ttlS: u1.envelope.ttl_s,
            payload: u1.envelope.payload,
            certMatches: u1.envelope.device_cert === certJson,
          }},
          u2: {{
            senderMatches: u2.senderPubkey === senderPk,
            proto: u2.envelope.proto,
            msgType: u2.envelope.type,
            ttlS: u2.envelope.ttl_s,
            payload: u2.envelope.payload,
            certMatches: u2.envelope.device_cert === certJson,
          }},
          resObj,
          uObj1Payload: uObj1.envelope.payload,
          uObj1Type: uObj1.envelope.type,
          resClosed,
          resNull,
        }}));
        """
    )

    assert out["resArr"] == {"sentCount": 2, "totalPeers": 2}
    assert out["sentLen"] == 2
    for key in ("u1", "u2"):
        assert out[key] == {
            "senderMatches": True,
            "proto": "syke.protocol.v2",
            "msgType": "page/delete",
            "ttlS": 7 * 86400,
            "payload": {"card_id": "page-del-42", "sha256": sample_sha},
            "certMatches": True,
        }
    assert out["resObj"] == {"sentCount": 2, "totalPeers": 2}
    assert out["uObj1Type"] == "page/delete"
    assert out["uObj1Payload"] == {"card_id": "page-no-sha", "sha256": ""}
    assert out["resClosed"] == {"sentCount": 0, "totalPeers": 2}
    assert out["resNull"] == {"sentCount": 0, "totalPeers": 2}

    # Static & CSS checks on viewer/index.html, viewer/app.js, viewer/peer_client.js
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    peer_js = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")

    # 1. #removePageBtn markup: hidden by default, neutral .btn-remove class, NEVER .btn-accent
    remove_btn_tag = re.search(r'<button\b[^>]*id="removePageBtn"[^>]*>Remove</button>', html, re.S)
    assert remove_btn_tag is not None, "Missing #removePageBtn in viewer/index.html"
    remove_tag_str = remove_btn_tag.group(0)
    assert " hidden" in remove_tag_str
    assert "btn-remove" in remove_tag_str
    assert "btn-accent" not in remove_tag_str

    # 2. CSS destructive rules: neutral resting border, --status-err hover, NEVER --accent-acid
    btn_remove_match = re.search(r"\.btn-remove\s*\{([^}]*)\}", html, re.S)
    btn_remove_hover_match = re.search(
        r"\.btn-remove:hover,\s*\.btn-remove:focus-visible\s*\{([^}]*)\}", html, re.S
    )
    row_remove_match = re.search(r"\.page-row-remove\s*\{([^}]*)\}", html, re.S)
    row_remove_hover_match = re.search(
        r"\.page-row-remove:hover,\s*\.page-row-remove:focus-visible\s*\{([^}]*)\}", html, re.S
    )
    assert btn_remove_match is not None and btn_remove_hover_match is not None
    assert row_remove_match is not None and row_remove_hover_match is not None

    for css_block in (
        btn_remove_match.group(1),
        btn_remove_hover_match.group(1),
        row_remove_match.group(1),
        row_remove_hover_match.group(1),
    ):
        assert "--accent-acid" not in css_block, (
            "Destructive remove button must never use --accent-acid"
        )

    assert "var(--border-soft)" in btn_remove_match.group(1)
    assert "var(--status-err)" in btn_remove_hover_match.group(1)
    assert "var(--status-err-tint)" in btn_remove_hover_match.group(1)
    assert "var(--status-err)" in row_remove_hover_match.group(1)
    assert "var(--status-err-tint)" in row_remove_hover_match.group(1)

    # Mobile touch targets inside @media (max-width: 720px)
    mobile_block = re.search(r"@media \(max-width: 720px\)\s*\{(.*)\n  \}\n\n  @media", html, re.S)
    assert mobile_block is not None
    mob_css = mobile_block.group(1)
    assert ".btn-remove" in mob_css
    row_remove_mob = re.search(r"\.page-row-remove\s*\{([^}]*)\}", mob_css, re.S)
    assert row_remove_mob is not None
    assert "min-width: 32px;" in row_remove_mob.group(1)
    assert "min-height: 32px;" in row_remove_mob.group(1)

    # 3. Zero raw hex outside :root / [data-theme] token blocks
    style_match = re.search(r"<style>(.*?)</style>", html, re.S)
    assert style_match is not None
    style_body = style_match.group(1)
    without_tokens = re.sub(
        r':root,\s*\[data-theme="dark"\]\s*\{[^}]*\}', "", style_body, flags=re.S
    )
    without_tokens = re.sub(r'\[data-theme="light"\]\s*\{[^}]*\}', "", without_tokens, flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", without_tokens), (
        "Hardcoded hex color leaked outside CSS :root/[data-theme] token definitions"
    )

    # 4. Zero .innerHTML across viewer scripts
    for js_src in (app_js, peer_js):
        assert ".innerHTML" not in js_src
        assert ".outerHTML" not in js_src
        assert "insertAdjacentHTML" not in js_src
        assert "document.write(" not in js_src

    # 5. Viewer app.js removeSavedPage, Friend Link isolation, row × stopPropagation, & 0-page empty state
    assert "async function removeSavedPage(pageId)" in app_js
    assert (
        'Remove "${title}" from Syke across your devices?\\n\\nYour original file on disk stays untouched.'
        in app_js
    )
    assert "sendPageDelete(activeSocket, pairedState, cid, sha)" in app_js
    assert "await evictSavedPageLocally(cid, sha);" in app_js
    assert "await evictSavedPageLocally(targetId, targetSha);" in app_js
    assert 'removePageBtn.hidden = !(appMode === "paired" && Boolean(activeCard));' in app_js
    assert 'removeBtn.className = "btn page-row-remove";' in app_js
    assert 'removeBtn.textContent = "×";' in app_js
    assert 'sandboxFrame.src = "about:blank";' in app_js
    assert 'await saveLastPageId("");' in app_js

    # 6. Byte-for-byte mirror parity across ALL viewer files (excluding CNAME)
    viewer_files = {
        p.relative_to(VIEWER_DIR)
        for p in VIEWER_DIR.rglob("*")
        if p.is_file() and p.name != "CNAME"
    }
    asset_files = {p.relative_to(ASSETS_DIR) for p in ASSETS_DIR.rglob("*") if p.is_file()}
    assert viewer_files == asset_files
    for rel in sorted(viewer_files):
        assert (VIEWER_DIR / rel).read_bytes() == (ASSETS_DIR / rel).read_bytes(), (
            f"Mirror drift in {rel}"
        )
