"""Cross-OS native plugin, hook, and skill-drift manager for AGY, Claude Code, and Codex.

All generated hook scripts are pure Python (zero bash/jq dependencies) so they run
identically on macOS, Linux, and native Windows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SYKE_MARKER_START = "<!-- syke:start -->"
SYKE_MARKER_END = "<!-- syke:end -->"

_AGY_RULES_MD = """\
---
trigger: always_on
---
# Syke Personal Memory Sidekick

- Startup `<syke_memex>` (and `<syke_mesh>` when paired) are injected at session start. Run `syke --json` (<50ms offline) anytime for full orientation (peers, saved pages, health, next actions) or `syke --search "<intent>"` to find any command.
- When you need recall beyond the memex, ask your sidekick with `syke ask "<question>"`. To ask a paired peer, use `syke ask --on <peer> "<question>"` (zero SSH — never fall back to SSH).
- After completing a durable milestone, decision, or preference, record one concise factual line via `printf '%s\\n' '...' | syke record` (add `--share` to notify paired machines immediately).
- When you create a user-requested HTML page/report, save it privately for your paired devices with `syke page save <file.html> --title "..."` (files stay untouched in place; returns a key-free `#page=<id>` link).
- **Hard safety boundary:** NEVER run `syke share` (private friend links or `--public`), `syke page save --direct-key`, or `syke trust panic` without explicit user instruction and confirmation.
"""

_CODEX_AGENTS_BLOCK = f"""\
{SYKE_MARKER_START}
## Syke Personal Memory Sidekick
- Read startup `<syke_memex>` / `<syke_mesh>` or run `syke --json` (<50ms offline) for cross-harness and peer context.
- For recall beyond the memex, run `syke ask "<question>"` (or `syke ask --on <peer> "<question>"` for a paired peer — zero SSH).
- After durable decisions or milestones, run `printf '%s\\n' '...' | syke record` (add `--share` to notify peers immediately).
- For user-requested HTML visuals, save privately via `syke page save <file.html> --title "..."`.
- **Safety boundary:** NEVER run `syke share` (private links or `--public`), `--direct-key`, or `syke trust panic` without explicit user instruction and confirmation.
{SYKE_MARKER_END}
"""

_SESSION_START_FOOTER_SOLO = (
    'Syke sidekick: discover via `syke --json`; ask via `syke ask "<q>"`; '
    "record via `syke record`; save user-requested HTML via `syke page save <file.html>`. "
    "NEVER auto-run `syke share`."
)
_SESSION_START_FOOTER_MESH = (
    'Syke sidekick: discover via `syke --json`; ask via `syke ask "<q>"` (or `--on <peer>`, zero SSH); '
    "record via `syke record [--share]`; save user-requested HTML via `syke page save <file.html>`. "
    "NEVER auto-run `syke share`."
)

_MESH_SNIPPET = """\
def _build_mesh_line() -> str:
    try:
        net_dir = Path.home() / ".syke" / "network"
        dev_path = net_dir / "devices.json"
        if not dev_path.is_file():
            return ""
        devices = json.loads(dev_path.read_text(encoding="utf-8"))
        if not isinstance(devices, dict):
            return ""
        revoked = devices.get("revoked") if isinstance(devices.get("revoked"), dict) else {}
        peers_raw = devices.get("peers") if isinstance(devices.get("peers"), dict) else {}
        this_dev = devices.get("this_device") if isinstance(devices.get("this_device"), dict) else {}
        this_name = str(this_dev.get("name") or "this-machine")
        now = int(time.time())

        last_seen_map = {}
        card_os_map = {}
        caps_map = {}
        peer_db = net_dir / "peer_state.sqlite"
        if peer_db.is_file():
            try:
                conn = sqlite3.connect(f"{peer_db.as_uri()}?mode=ro", uri=True, timeout=0.2)
                try:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(peer_cards)")}
                    has_os = "os_name" in cols
                    has_caps = "capabilities_json" in cols
                    select_cols = ["peer_pubkey", "last_seen_at"]
                    if has_os:
                        select_cols.append("os_name")
                    if has_caps:
                        select_cols.append("capabilities_json")
                    for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM peer_cards"):
                        pk_key = str(row[0]).lower()
                        last_seen_map[pk_key] = int(row[1] or 0)
                        idx = 2
                        if has_os:
                            card_os_map[pk_key] = str(row[idx] or "")
                            idx += 1
                        if has_caps:
                            try:
                                parsed_caps = json.loads(row[idx] or "{}")
                                if isinstance(parsed_caps, dict):
                                    caps_map[pk_key] = parsed_caps
                            except Exception:
                                pass
                finally:
                    conn.close()
            except Exception:
                pass

        active_peers = []
        name_counts = {}
        for pk, info in peers_raw.items():
            pk_lc = str(pk).lower()
            if pk_lc in revoked or not isinstance(info, dict):
                continue
            name = str(info.get("name") or pk_lc[:10])
            name_lc = name.strip().lower()
            name_counts[name_lc] = name_counts.get(name_lc, 0) + 1
            active_peers.append((pk_lc, info, name))

        peer_tags = []
        has_askable = False
        for pk_lc, info, name in active_peers:
            ts = last_seen_map.get(pk_lc, 0)
            if ts <= 0:
                state = "asleep"
            elif now - ts <= 900:
                state = "awake"
            elif now - ts <= 3600:
                state = "recent"
            else:
                state = "asleep"
            os_name = str(info.get("os") or card_os_map.get(pk_lc) or "unknown")
            caps = caps_map.get(pk_lc) or {}
            name_lc = name.strip().lower()
            parts_name = name_lc.split()
            is_client_name = name_lc in {"browser", "iphone", "ipad", "android", "phone"} or (
                len(parts_name) == 2
                and parts_name[0] in {"browser", "iphone", "ipad", "android", "phone"}
                and parts_name[1].isdigit()
            )
            is_browser = (
                any(
                    m in os_name.lower()
                    for m in (
                        "browser",
                        "ipad",
                        "iphone",
                        "macintel",
                        "ios",
                        "android",
                        "mobile",
                        "phone",
                        "pwa",
                    )
                )
                or is_client_name
            )
            if bool(caps.get("remote_ask", not is_browser)):
                has_askable = True
            display_name = (
                f"{name}({pk_lc[:6]})"
                if name_counts.get(name_lc, 0) > 1
                else name
            )
            peer_tags.append(f"{display_name}({state})")
        if not peer_tags:
            return ""

        pages_cnt = 0
        pins_path = net_dir / "pins.json"
        if pins_path.is_file():
            try:
                pins = json.loads(pins_path.read_text(encoding="utf-8"))
                if isinstance(pins, list):
                    pages_cnt = len(pins)
            except Exception:
                pass
        hint = "syke --json | syke ask --on <peer>" if has_askable else "syke --json"
        return (
            f'<syke_mesh this="{this_name}" peers="{",".join(peer_tags)}" '
            f'pages="{pages_cnt}" hint="{hint}"/>'
        )
    except Exception:
        return ""
"""

_SPACES_HOOK_SNIPPET = r"""
_SPACE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _resolve_hook_cwd(raw_stdin: str) -> str:
    if raw_stdin and raw_stdin.strip():
        try:
            payload = json.loads(raw_stdin)
            if isinstance(payload, dict):
                for key in ("cwd", "workingDirectory", "workspacePath", "workspace_path"):
                    val = payload.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except Exception:
            pass
    try:
        return os.getcwd()
    except OSError:
        return ""


def _norm_abs(raw: str) -> str:
    return os.path.normcase(
        unicodedata.normalize("NFC", os.path.abspath(os.path.expanduser(raw)))
    )


def _norm_real(raw: str) -> str:
    return os.path.normcase(
        unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(raw)))
    )


def _is_rel(cand: str, root: str) -> bool:
    try:
        return Path(cand).is_relative_to(Path(root))
    except ValueError:
        return False


def _resolve_space_for_cwd(cwd: str):
    if not cwd:
        return None
    try:
        spaces_path = Path.home() / ".syke" / "spaces.json"
        lst = os.lstat(spaces_path)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return None
        raw = json.loads(spaces_path.read_text(encoding="utf-8"))
        items = raw.get("spaces") if isinstance(raw, dict) else None
        if not isinstance(items, list) or not items:
            return None
    except Exception:
        return None

    cand_raw = _norm_abs(cwd)
    cand_real = _norm_real(cwd)
    best = None
    seen_ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        sp_id = str(item.get("id") or "").strip().lower()
        if not sp_id or sp_id in seen_ids or not _SPACE_ID_RE.match(sp_id):
            continue
        seen_ids.add(sp_id)
        sp_name = str(item.get("name") or sp_id).strip()[:64] or sp_id
        local_only = bool(item.get("local_only", False))
        if str(item.get("sync") or "").strip().lower() == "local_only":
            local_only = True
        roots = item.get("roots")
        if not isinstance(roots, list):
            continue
        for r in roots:
            if not isinstance(r, str) or not r.strip():
                continue
            root_raw = _norm_abs(r.strip())
            root_real = _norm_real(r.strip())
            matched_len = 0
            if _is_rel(cand_real, root_real):
                matched_len = max(matched_len, len(root_real))
            if _is_rel(cand_raw, root_raw):
                matched_len = max(matched_len, len(root_raw))
            if _is_rel(cand_real, root_raw):
                matched_len = max(matched_len, len(root_raw))
            if matched_len > 0:
                rank = (matched_len, local_only)
                if best is None or rank > (best[0], best[1]):
                    best = (
                        matched_len,
                        local_only,
                        {"id": sp_id, "name": sp_name, "local_only": local_only},
                    )
    return best[2] if best is not None else None


def _read_regular_space_file(ws_root: Path, target: Path, max_bytes: int) -> str:
    try:
        ws_lst = os.lstat(ws_root)
        if stat.S_ISLNK(ws_lst.st_mode) or not stat.S_ISDIR(ws_lst.st_mode):
            return ""
        ws_real = ws_root.resolve(strict=True)
        rel = target.relative_to(ws_root)
        cur = ws_real
        for part in rel.parts:
            cur = cur / part
            lst = os.lstat(cur)
            if stat.S_ISLNK(lst.st_mode):
                return ""
        lst = os.lstat(cur)
        if not stat.S_ISREG(lst.st_mode):
            return ""
        if not cur.resolve(strict=True).is_relative_to(ws_real):
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(cur), flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return ""
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(max_bytes)
        finally:
            if fd != -1:
                os.close(fd)
        return data.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _build_memex_and_mesh(raw_stdin: str) -> tuple[list[str], str]:
    ws_root = Path.home() / ".syke" / "workspace"
    memex_path = ws_root / "MEMEX.md"
    cwd = _resolve_hook_cwd(raw_stdin)
    space = _resolve_space_for_cwd(cwd)

    core_raw = ""
    if memex_path.is_file() and not memex_path.is_symlink():
        try:
            candidate = memex_path.read_text(encoding="utf-8")[:MAX_BYTES].strip()
            if (
                candidate
                and not candidate.startswith("[First run")
                and not candidate.startswith("[No ")
            ):
                core_raw = candidate
        except OSError:
            pass

    parts: list[str] = []
    if space is None:
        if core_raw:
            parts.append(f'<syke_memex source="~/.syke/workspace/MEMEX.md">\n{core_raw}\n</syke_memex>')
        mesh_line = _build_mesh_line()
        if mesh_line:
            parts.append(mesh_line)
        return parts, mesh_line

    sp_id = space["id"]
    sp_name = space["name"]
    sp_local = bool(space["local_only"])
    if sp_local:
        sp_memex_path = ws_root / "spaces" / sp_id / "MEMEX.md"
    else:
        sp_memex_path = ws_root / "memex" / "spaces" / f"{sp_id}.md"
    space_raw = _read_regular_space_file(ws_root, sp_memex_path, MAX_BYTES)

    sections: list[str] = []
    if core_raw:
        sections.append(core_raw)
    if space_raw:
        sections.append(f"## Space: {sp_name} ({sp_id})\n{space_raw}")
    if sections:
        combined = "\n\n".join(sections)
        parts.append(f'<syke_memex space="{sp_id}">\n{combined}\n</syke_memex>')

    if sp_local:
        return parts, ""

    mesh_line = _build_mesh_line()
    if mesh_line:
        parts.append(mesh_line)
    return parts, mesh_line
""".lstrip("\n")


def _python_cmd() -> str:
    return "python3" if sys.platform != "win32" else "python"


def _write_if_changed(target: Path, content: str, *, executable: bool = False) -> bool:
    try:
        if target.read_text(encoding="utf-8") == content:
            if executable and sys.platform != "win32":
                current = target.stat().st_mode & 0o777
                if current != 0o755:
                    os.chmod(target, 0o755)
            return False
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    if executable and sys.platform != "win32":
        os.chmod(tmp, 0o755)
    tmp.replace(target)
    return True


def _agy_session_start_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"AGY SessionStart hook: inject MEMEX.md + <syke_mesh> once at session start (<30ms, fail-open).\"\"\"
import json
import os
import re
import sqlite3
import stat
import sys
import time
import unicodedata
from pathlib import Path

MAX_BYTES = 12_000


{_MESH_SNIPPET}

{_SPACES_HOOK_SNIPPET}

def main() -> None:
    raw_stdin = ""
    try:
        raw_stdin = sys.stdin.read()
    except Exception:
        pass

    parts, _mesh_line = _build_memex_and_mesh(raw_stdin)
    if not parts:
        print("{{}}")
        return

    # AGY's always_on rules/AGENTS.md already carries the Syke sidekick commands, so omit duplicate footer.
    msg = "\\n".join(parts)
    print(json.dumps({{"injectSteps": [{{"systemMessage": {{"systemMessage": msg}}}}]}}))


if __name__ == "__main__":
    main()
"""


_GUARD_CLASSIFIER_SNIPPET = """\
_ROOT_VALUE_FLAGS = {"-u", "--user", "-p", "--provider", "--search"}
_SPLIT_OPS = {";", "&&", "||", "|", "&", "\\n", "(", ")"}
_WRAPPER_CMDS = {"env", "command", "builtin", "nohup", "sudo", "exec"}
_PY_RE = re.compile(r"^python(?:3(?:\\.\\d+)?)?$")
_SUBSHELL_RE = re.compile(r"\\$\\(([^()]*)\\)|`([^`]*)`")


def _split_segments(cmd: str) -> list[list[str]]:
    normalized = cmd.replace("\\\\\\n", " ")
    lex = shlex.shlex(normalized, posix=True, punctuation_chars=";&|()\\n")
    lex.whitespace_split = True
    lex.whitespace = " \\t\\r"
    segments: list[list[str]] = []
    cur: list[str] = []
    try:
        for tok in lex:
            if tok in _SPLIT_OPS or all(c in ";&|()\\n" for c in tok):
                if cur:
                    segments.append(cur)
                    cur = []
            else:
                cur.append(tok)
    except ValueError:
        # Unclosed quote fallback: still inspect raw whitespace tokens safely
        cur.extend(normalized.split())
    if cur:
        segments.append(cur)
    return segments


def _extract_syke_args(tokens: list[str]) -> list[str] | None:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Skip shell env assignments like FOO=bar
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            i += 1
            continue
        base = tok.rsplit("/", 1)[-1]
        if base in _WRAPPER_CMDS:
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 1
            continue
        if base == "uv" and i + 1 < n and tokens[i + 1] == "run":
            i += 2
            while i < n and tokens[i].startswith("-"):
                i += 1
            continue
        if base == "syke":
            return tokens[i + 1 :]
        if _PY_RE.match(base):
            j = i + 1
            while j < n:
                t = tokens[j]
                if t == "-msyke":
                    return tokens[j + 1 :]
                if t == "-m" and j + 1 < n:
                    if tokens[j + 1] == "syke":
                        return tokens[j + 2 :]
                    return None
                if t.startswith("-"):
                    j += 1
                    continue
                return None
            return None
        return None
    return None


def _classify_segment(tokens: list[str]) -> str | None:
    args = _extract_syke_args(tokens)
    if args is None:
        return None
    i = 0
    root_flags: list[str] = []
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok in _ROOT_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _ROOT_VALUE_FLAGS):
            i += 1
            continue
        if tok.startswith("-"):
            root_flags.append(tok)
            i += 1
            continue
        break
    if i >= len(args):
        return None
    sub = args[i]
    rest = args[i + 1 :]

    if sub == "page" and any(t == "--direct-key" for t in rest):
        return "deny_direct_key"
    if sub == "trust" and any(t == "panic" for t in rest):
        return "deny_panic"
    if sub == "share":
        if any(t == "--approve" or t.startswith("--approve=") for t in rest):
            return "deny_approve"
        # Match Click's `_ShareGroup.parse_args`: read-only `audit` is ONLY safe as first arg
        if rest and rest[0] == "audit":
            return None
        # Purely read-only help / schema introspection (never alongside files or action flags)
        _readonly_introspect = {"--help", "-h", "--schema"}
        if (
            rest
            and all(t in (_readonly_introspect | {"--json"}) for t in rest)
            and any(t in _readonly_introspect for t in rest)
        ):
            return None
        if not rest and "--schema" in root_flags:
            return None
        is_public = any(t == "--public" for t in rest)
        has_yes = any(t in {"-y", "--yes", "--force"} for t in rest)
        if is_public and has_yes:
            return "deny_public_yes"
        return "gate_share_public" if is_public else "gate_share_private"
    return None


def classify_command(cmd: str, _depth: int = 0) -> str | None:
    priority = {
        "deny_direct_key": 6,
        "deny_panic": 5,
        "deny_approve": 4,
        "deny_public_yes": 3,
        "gate_share_public": 2,
        "gate_share_private": 1,
    }
    best: str | None = None
    for seg in _split_segments(cmd):
        hit = _classify_segment(seg)
        if hit and (best is None or priority[hit] > priority[best]):
            best = hit
        if _depth < 3:
            for tok in seg:
                for m in _SUBSHELL_RE.finditer(tok):
                    inner = m.group(1) if m.group(1) is not None else m.group(2)
                    if inner:
                        sub_hit = classify_command(inner, _depth + 1)
                        if sub_hit and (best is None or priority[sub_hit] > priority[best]):
                            best = sub_hit
    return best
"""


def _agy_guard_share_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"AGY PreToolUse guard: require human confirmation on `syke share`, block `--direct-key` & `panic`.\"\"\"
import json
import re
import shlex
import sys

{_GUARD_CLASSIFIER_SNIPPET}

def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print("{{}}")
        return

    tool_call = payload.get("toolCall") or {{}}
    if tool_call.get("name") != "run_command":
        print("{{}}")
        return

    cmd = str((tool_call.get("args") or {{}}).get("CommandLine") or "")
    action = classify_command(cmd)
    if action is None:
        print("{{}}")
        return
    if action == "deny_direct_key":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": (
                        "Blocked: `--direct-key` exposes a raw decryption key and is human-only. "
                        "Use plain `syke page save <file.html>` instead."
                    ),
                }}
            )
        )
        return
    if action == "deny_panic":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": "Blocked: `syke trust panic` is a human-only emergency command.",
                }}
            )
        )
        return
    if action == "deny_approve":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": (
                        "Blocked: `syke share --approve` is human-only and never allowed for agents."
                    ),
                }}
            )
        )
        return
    if action == "deny_public_yes":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": (
                        "Blocked: agents may never combine `syke share --public` with `-y/--yes`."
                    ),
                }}
            )
        )
        return

    mode = (
        "PUBLIC UNENCRYPTED INTERNET snapshot"
        if action == "gate_share_public"
        else "external private friend link"
    )
    print(
        json.dumps(
            {{
                "decision": "force_ask",
                "reason": f"Syke safety boundary: confirm creating a {{mode}} (`{{cmd[:140]}}`).",
            }}
        )
    )


if __name__ == "__main__":
    main()
"""


def _claude_session_start_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"Claude Code SessionStart hook: inject MEMEX.md + <syke_mesh> once per session.\"\"\"
import json
import os
import re
import sqlite3
import stat
import sys
import time
import unicodedata
from pathlib import Path

MAX_BYTES = 12_000
FOOTER_SOLO = {_SESSION_START_FOOTER_SOLO!r}
FOOTER_MESH = {_SESSION_START_FOOTER_MESH!r}


{_MESH_SNIPPET}

{_SPACES_HOOK_SNIPPET}

def main() -> None:
    raw_stdin = ""
    try:
        raw_stdin = sys.stdin.read()
    except Exception:
        pass

    parts, mesh_line = _build_memex_and_mesh(raw_stdin)
    if not parts:
        return

    parts.append(FOOTER_MESH if mesh_line else FOOTER_SOLO)
    msg = "\\n".join(parts)
    print(
        json.dumps(
            {{"hookSpecificOutput": {{"hookEventName": "SessionStart", "additionalContext": msg}}}}
        )
    )


if __name__ == "__main__":
    main()
"""


def _claude_guard_share_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"Claude Code PreToolUse (Bash) guard: gate `syke share`, block `--direct-key` & `panic`.\"\"\"
import json
import re
import shlex
import sys

{_GUARD_CLASSIFIER_SNIPPET}

def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return

    cmd = str((payload.get("tool_input") or {{}}).get("command") or "")
    action = classify_command(cmd)
    if action is None:
        return
    if action == "deny_direct_key":
        print(
            json.dumps(
                {{
                    "hookSpecificOutput": {{
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            "Blocked: `--direct-key` exposes a raw decryption key and is human-only. "
                            "Use plain `syke page save <file.html>` instead."
                        ),
                    }}
                }}
            )
        )
        return
    if action == "deny_panic":
        print(
            json.dumps(
                {{
                    "hookSpecificOutput": {{
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            "Blocked: `syke trust panic` is a human-only emergency command."
                        ),
                    }}
                }}
            )
        )
        return
    if action == "deny_approve":
        print(
            json.dumps(
                {{
                    "hookSpecificOutput": {{
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            "Blocked: `syke share --approve` is human-only and never allowed for agents."
                        ),
                    }}
                }}
            )
        )
        return
    if action == "deny_public_yes":
        print(
            json.dumps(
                {{
                    "hookSpecificOutput": {{
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            "Blocked: agents may never combine `syke share --public` with `-y/--yes`."
                        ),
                    }}
                }}
            )
        )
        return

    mode = (
        "PUBLIC UNENCRYPTED INTERNET snapshot"
        if action == "gate_share_public"
        else "external private friend link"
    )
    print(
        json.dumps(
            {{
                "hookSpecificOutput": {{
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": (
                        f"Syke safety boundary: confirm creating a {{mode}} via `syke share`."
                    ),
                }}
            }}
        )
    )


if __name__ == "__main__":
    main()
"""


def _codex_session_start_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"Codex SessionStart hook: emit MEMEX.md + <syke_mesh> plain text once per session.\"\"\"
import json
import os
import re
import sqlite3
import stat
import sys
import time
import unicodedata
from pathlib import Path

MAX_BYTES = 12_000
FOOTER_SOLO = {_SESSION_START_FOOTER_SOLO!r}
FOOTER_MESH = {_SESSION_START_FOOTER_MESH!r}


{_MESH_SNIPPET}

{_SPACES_HOOK_SNIPPET}

def main() -> None:
    raw_stdin = ""
    try:
        raw_stdin = sys.stdin.read()
    except Exception:
        pass

    parts, mesh_line = _build_memex_and_mesh(raw_stdin)
    if not parts:
        return

    parts.append(FOOTER_MESH if mesh_line else FOOTER_SOLO)
    print("\\n".join(parts))


if __name__ == "__main__":
    main()
"""


def _codex_guard_share_script() -> str:
    return f"""\
#!/usr/bin/env python3
\"\"\"Codex PreToolUse (Bash) guard: block unapproved `syke share`, `--direct-key`, and `panic`.\"\"\"
import json
import re
import shlex
import sys

{_GUARD_CLASSIFIER_SNIPPET}

def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return

    cmd = str((payload.get("tool_input") or {{}}).get("command") or "")
    action = classify_command(cmd)
    if action is None:
        return
    if action == "deny_direct_key":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": (
                        "Blocked: `--direct-key` exposes a raw decryption key and is human-only. "
                        "Use plain `syke page save <file.html>` instead."
                    ),
                }}
            )
        )
        return
    if action == "deny_panic":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": "Blocked: `syke trust panic` is a human-only emergency command.",
                }}
            )
        )
        return
    if action == "deny_approve":
        print(
            json.dumps(
                {{
                    "decision": "deny",
                    "reason": (
                        "Blocked: `syke share --approve` is human-only and never allowed for agents."
                    ),
                }}
            )
        )
        return

    print(
        json.dumps(
            {{
                "decision": "deny",
                "reason": (
                    "Syke safety boundary: `syke share` requires explicit human execution/approval."
                ),
            }}
        )
    )


if __name__ == "__main__":
    main()
"""


def _upsert_managed_markdown_block(path: Path, block: str) -> bool:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if SYKE_MARKER_START in existing and SYKE_MARKER_END in existing:
        head, rest = existing.split(SYKE_MARKER_START, 1)
        _, tail = rest.split(SYKE_MARKER_END, 1)
        updated = head.rstrip() + ("\n\n" if head.strip() else "") + block.strip() + tail
    else:
        sep = "\n\n" if existing.strip() else ""
        updated = existing.rstrip() + sep + block.strip() + "\n"
    return _write_if_changed(path, updated)


def _merge_claude_settings(settings_path: Path, hooks_dir: Path) -> bool:
    data: dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Skipping invalid Claude settings %s: %s", settings_path, exc)
            return False

    hooks_root = data.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        return False

    py = _python_cmd()
    session_cmd = f'{py} "{hooks_dir / "claude_session_start.py"}"'
    guard_cmd = f'{py} "{hooks_dir / "claude_share_guard.py"}"'

    # Merge SessionStart cleanly without disturbing existing hooks (e.g. custom local checks)
    ss_list = hooks_root.setdefault("SessionStart", [])
    if isinstance(ss_list, list):
        ss_list[:] = [
            entry
            for entry in ss_list
            if not (
                isinstance(entry, dict)
                and any(
                    "claude_session_start.py" in str(h.get("command", ""))
                    for h in (entry.get("hooks") or [])
                    if isinstance(h, dict)
                )
            )
        ]
        ss_list.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": session_cmd,
                        "timeout": 5,
                        "statusMessage": "Loading Syke MEMEX",
                    }
                ]
            }
        )

    # Merge PreToolUse (Bash) share guard cleanly
    pre_list = hooks_root.setdefault("PreToolUse", [])
    if isinstance(pre_list, list):
        pre_list[:] = [
            entry
            for entry in pre_list
            if not (
                isinstance(entry, dict)
                and any(
                    "claude_share_guard.py" in str(h.get("command", ""))
                    for h in (entry.get("hooks") or [])
                    if isinstance(h, dict)
                )
            )
        ]
        pre_list.append(
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": guard_cmd,
                        "timeout": 5,
                    }
                ],
            }
        )

    rendered = json.dumps(data, indent=2) + "\n"
    return _write_if_changed(settings_path, rendered)


def _merge_codex_hooks(hooks_path: Path, hooks_dir: Path) -> bool:
    data: dict[str, Any] = {}
    if hooks_path.exists():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Skipping invalid Codex hooks %s: %s", hooks_path, exc)
            return False

    py = _python_cmd()
    session_cmd = f'{py} "{hooks_dir / "codex_session_start.py"}"'
    guard_cmd = f'{py} "{hooks_dir / "codex_share_guard.py"}"'

    ss_list = data.setdefault("SessionStart", [])
    if isinstance(ss_list, list):
        ss_list[:] = [
            entry
            for entry in ss_list
            if not (
                isinstance(entry, dict)
                and any(
                    "codex_session_start.py" in str(h.get("command", ""))
                    for h in (entry.get("hooks") or [])
                    if isinstance(h, dict)
                )
            )
        ]
        ss_list.append(
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": session_cmd, "timeout": 5}],
            }
        )

    pre_list = data.setdefault("PreToolUse", [])
    if isinstance(pre_list, list):
        pre_list[:] = [
            entry
            for entry in pre_list
            if not (
                isinstance(entry, dict)
                and any(
                    "codex_share_guard.py" in str(h.get("command", ""))
                    for h in (entry.get("hooks") or [])
                    if isinstance(h, dict)
                )
            )
        ]
        pre_list.append(
            {
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": guard_cmd, "timeout": 5}],
            }
        )

    rendered = json.dumps(data, indent=2) + "\n"
    return _write_if_changed(hooks_path, rendered)


def install_harness_integrations(skill_content: str, *, home: Path | None = None) -> list[Path]:
    """Install native AGY plugin + Claude Code / Codex hooks cleanly and idempotently."""
    base = (home or Path.home()).expanduser().resolve()
    hooks_dir = base / ".syke" / "hooks"
    written: list[Path] = []

    # 1. Antigravity native plugin (~/.gemini/config/plugins/syke/)
    gemini_config = base / ".gemini" / "config"
    gemini_legacy = base / ".gemini" / "antigravity-cli"
    if gemini_config.exists() or gemini_legacy.exists():
        plugin_root = gemini_config / "plugins" / "syke"
        py = _python_cmd()
        from syke import __version__

        plugin_manifest = (
            json.dumps(
                {
                    "name": "syke",
                    "displayName": "Syke Memory Sidekick",
                    "version": __version__,
                    "description": (
                        "Cross-harness personal memory sidekick (SessionStart MEMEX injection "
                        "and deterministic share safety guardrails)."
                    ),
                },
                indent=2,
            )
            + "\n"
        )
        agy_hooks = (
            json.dumps(
                {
                    "syke-memory-and-safety": {
                        "enabled": True,
                        "SessionStart": [
                            {
                                "type": "command",
                                "command": f"{py} ./scripts/session_start.py",
                                "timeout": 5,
                            }
                        ],
                        "PreToolUse": [
                            {
                                "matcher": "run_command",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": f"{py} ./scripts/guard_share.py",
                                        "timeout": 5,
                                    }
                                ],
                            }
                        ],
                    }
                },
                indent=2,
            )
            + "\n"
        )
        agy_files: list[tuple[Path, str, bool]] = [
            (plugin_root / "plugin.json", plugin_manifest, False),
            (plugin_root / "hooks.json", agy_hooks, False),
            (plugin_root / "rules" / "AGENTS.md", _AGY_RULES_MD, False),
            (plugin_root / "skills" / "syke" / "SKILL.md", skill_content, False),
            (plugin_root / "scripts" / "session_start.py", _agy_session_start_script(), True),
            (plugin_root / "scripts" / "guard_share.py", _agy_guard_share_script(), True),
        ]
        for target, body, exe in agy_files:
            if _write_if_changed(target, body, executable=exe):
                written.append(target)
        # Clean up duplicate legacy AGY skill so Antigravity does not load SKILL.md twice.
        legacy_agy_skill = gemini_legacy / "skills" / "syke" / "SKILL.md"
        if legacy_agy_skill.is_file() and (plugin_root / "skills" / "syke" / "SKILL.md").is_file():
            try:
                legacy_agy_skill.unlink()
                try:
                    legacy_agy_skill.parent.rmdir()
                except OSError:
                    pass
            except OSError:
                pass

    # 2. Claude Code hooks (~/.claude/settings.json + ~/.syke/hooks/)
    claude_dir = base / ".claude"
    if claude_dir.exists():
        for name, body in (
            ("claude_session_start.py", _claude_session_start_script()),
            ("claude_share_guard.py", _claude_guard_share_script()),
        ):
            target = hooks_dir / name
            if _write_if_changed(target, body, executable=True):
                written.append(target)
        settings_path = claude_dir / "settings.json"
        if _merge_claude_settings(settings_path, hooks_dir):
            written.append(settings_path)

    # 3. OpenAI Codex (~/.agents/skills + ~/.codex/hooks.json + managed AGENTS.md block)
    codex_dir = base / ".codex"
    if codex_dir.exists():
        agents_skill = base / ".agents" / "skills" / "syke" / "SKILL.md"
        if _write_if_changed(agents_skill, skill_content):
            written.append(agents_skill)
        for name, body in (
            ("codex_session_start.py", _codex_session_start_script()),
            ("codex_share_guard.py", _codex_guard_share_script()),
        ):
            target = hooks_dir / name
            if _write_if_changed(target, body, executable=True):
                written.append(target)
        if _merge_codex_hooks(codex_dir / "hooks.json", hooks_dir):
            written.append(codex_dir / "hooks.json")
        if _upsert_managed_markdown_block(codex_dir / "AGENTS.md", _CODEX_AGENTS_BLOCK):
            written.append(codex_dir / "AGENTS.md")

    return written


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _dry_run_guard(script: Path, sample_payload: dict[str, Any]) -> tuple[bool, int, str]:
    if not script.is_file():
        return False, 0, "missing"
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(sample_payload),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, int((time.monotonic() - started) * 1000), str(exc)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        return False, elapsed_ms, f"exit {proc.returncode}: {proc.stderr.strip()}"
    try:
        parsed = json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError as exc:
        return False, elapsed_ms, f"invalid JSON: {exc}"
    text = json.dumps(parsed)
    blocked = "deny" in text or "force_ask" in text or '"ask"' in text
    return blocked, elapsed_ms, "blocks unsafe share" if blocked else "did not gate share"


def audit_skills_and_hooks(skill_content: str, *, home: Path | None = None) -> dict[str, Any]:
    """Audit installed skills, hooks, legacy dead paths, and guard scripts across harnesses."""
    base = (home or Path.home()).expanduser().resolve()
    expected_sha = _sha256_text(skill_content)
    checks: list[dict[str, Any]] = []

    def _check_skill(label: str, path: Path) -> None:
        if not path.is_file():
            checks.append({"name": label, "ok": False, "detail": f"missing ({path})"})
            return
        actual = _sha256_text(path.read_text(encoding="utf-8"))
        ok = actual == expected_sha
        checks.append(
            {
                "name": label,
                "ok": ok,
                "detail": (
                    f"sha256 {actual} matches"
                    if ok
                    else f"stale sha256 {actual} != {expected_sha} ({path})"
                ),
            }
        )

    # Antigravity
    gemini_config = base / ".gemini" / "config"
    if gemini_config.exists() or (base / ".gemini" / "antigravity-cli").exists():
        plugin_root = gemini_config / "plugins" / "syke"
        _check_skill("AGY plugin SKILL.md", plugin_root / "skills" / "syke" / "SKILL.md")
        checks.append(
            {
                "name": "AGY plugin hooks.json",
                "ok": (plugin_root / "hooks.json").is_file(),
                "detail": str(plugin_root / "hooks.json"),
            }
        )
        ok_guard, ms, detail = _dry_run_guard(
            plugin_root / "scripts" / "guard_share.py",
            {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "syke share foo.html --public --yes"},
                }
            },
        )
        checks.append({"name": "AGY share guard", "ok": ok_guard, "detail": f"{detail} ({ms}ms)"})

    # Claude Code
    if (base / ".claude").exists():
        _check_skill("Claude SKILL.md", base / ".claude" / "skills" / "syke" / "SKILL.md")
        ok_guard, ms, detail = _dry_run_guard(
            base / ".syke" / "hooks" / "claude_share_guard.py",
            {"tool_input": {"command": "syke share foo.html --public --yes"}},
        )
        checks.append(
            {"name": "Claude share guard", "ok": ok_guard, "detail": f"{detail} ({ms}ms)"}
        )

    # Codex
    if (base / ".codex").exists():
        _check_skill("Codex ~/.agents SKILL.md", base / ".agents" / "skills" / "syke" / "SKILL.md")
        _check_skill("Codex ~/.codex SKILL.md", base / ".codex" / "skills" / "syke" / "SKILL.md")
        ok_guard, ms, detail = _dry_run_guard(
            base / ".syke" / "hooks" / "codex_share_guard.py",
            {"tool_input": {"command": "syke share foo.html --public"}},
        )
        checks.append({"name": "Codex share guard", "ok": ok_guard, "detail": f"{detail} ({ms}ms)"})

    return {
        "ok": all(c["ok"] for c in checks) if checks else True,
        "expected_skill_sha": expected_sha,
        "checks": checks,
    }
