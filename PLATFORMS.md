# Syke platform support

## Operating systems and devices

| Platform | Status | Background service | Model-tool sandbox | Notes |
|---|---|---|---|---|
| **macOS** | Full native | `launchd` (`~/Library/LaunchAgents/com.syke.daemon.plist`) | `seatbelt` (`/usr/bin/sandbox-exec`) | Full TCC protected-folder verification via background launcher. |
| **Linux** | Full native | User `systemd` (`~/.config/systemd/user/syke-daemon.service`) | `bwrap` (Bubblewrap) with fail-closed `restricted_js` fallback | Enable boot persistence via `loginctl enable-linger <user>`. Unlock local web mutations/pairing with `syke setup web --open`. |
| **Windows** | Experimental (**WSL2 with systemd recommended**) | Foreground only (`syke setup daemon run`) natively; full user `systemd` inside WSL2 | `restricted_js` (fail-closed Node.js file sandbox; no shell tool) | Native Windows background service is not yet supported; WSL2 with systemd provides full Linux parity. |
| **Phone, tablet and browser (PWA)** | Paired client | None. Talks to your machines through the relay. | Not applicable. Pages render in a sandboxed frame. | Pages, Ask and approval cards. Pair by scanning the QR from **Pair device** or `syke peers pair --browser`. Always non-admin and never holds the owner key. |

## Ingestion: what Syke reads

This table lists the **9 active harnesses** whose native local history Syke observes (`syke/observe/catalog.py`). Any terminal agent can still install and query Syke via its CLI even if it is not listed here.

| Platform | Source ID | Local artifact contract | Status |
|---|---|---|---|
| **Claude Code** | `claude-code` | `~/.claude/projects/**/*.jsonl`, `~/.claude/transcripts/*.jsonl` | Active |
| **Claude Desktop** | `claude-desktop` | macOS `~/Library/Application Support/Claude`, Linux `~/.config/Claude`, Windows `~/AppData/Roaming/Claude`: `local-agent-mode-sessions/**/*.{jsonl,json}`, `claude-code-sessions/**/*.{json,jsonl}`, `IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.{ldb,log}` *(IndexedDB caches conversation metadata and truncated summaries; full `claude.ai` message bodies remain cloud-side; Desktop Code transcripts also write to `~/.claude/projects/`)* | Active |
| **Codex** | `codex` | `~/.codex` (`**/*.jsonl`, `**/*.db`, `**/*.sqlite`, `config.toml`; rollout JSONL under `sessions/` & `archived_sessions/`, `session_index.jsonl`, SQLite metadata) | Active |
| **Pi coding agent** | `pi` | `~/.pi/agent/sessions/**/*.jsonl` *(custom session directories are not auto-discovered)* | Active |
| **OpenCode** | `opencode` | `~/.local/share/opencode/*.db`, `*.sqlite` *(including channel-named DBs)* | Active |
| **Cursor** | `cursor` | macOS `~/Library/Application Support/Cursor/User/` and Linux `~/.config/Cursor/User/`: `workspaceStorage/{**/chatSessions/*.{json,jsonl},**/state.vscdb,**/state.vscdb_backup}` and `globalStorage/{state.vscdb,state.vscdb_backup}` | Active |
| **GitHub Copilot** | `copilot` | Copilot CLI `~/.copilot/session-state/{**/events.jsonl,**/workspace.yaml}`, plus VS Code `workspaceStorage/**/chatSessions/*.{json,jsonl}` and `globalStorage/emptyWindowChatSessions/*.{json,jsonl}` (macOS `~/Library/Application Support/Code/User/`, Linux `~/.config/Code/User/`) | Active |
| **Google Antigravity** | `antigravity` | `~/.gemini/antigravity`, `~/.gemini/antigravity-cli`, and `~/.gemini/antigravity-ide`: `brain/*/.system_generated/logs/transcript.jsonl`, `brain/**/*.md`, `brain/**/*.md.metadata.json`, plus `browser_recordings/*/metadata.json` under `~/.gemini/antigravity` | Active |
| **Hermes** | `hermes` | `~/.hermes/state.db` and `~/.hermes/sessions/*.json` | Active |

Requested but not active yet:

| Platform | Status |
|---|---|
| Amp | Needs verified local artifact contract |
| Windsurf | Needs verified local artifact contract |
| Cline / Roo-Code | Needs verified local artifact contract |
| Goose | Needs verified local artifact contract |

## Distribution: how agents reach Syke

Agents reach Syke's memory and commands through four surfaces:

| Surface | Path or contract | Status |
|---|---|---|
| **CLI (8 verbs + offline discovery)** | `syke memex`, `syke ask`, `syke record`, `syke page`, `syke peers`, `syke share`, `syke trust`, `syke setup` plus `<50ms` offline `syke --json`, `syke --search "<intent>"`, and `syke <cmd> --schema` | Active |
| **MEMEX projection** | Exported local map at `~/.syke/workspace/MEMEX.md` (plus per-Space projections under `workspace/memex/spaces/` or `workspace/spaces/<id>/MEMEX.md`) | Active |
| **Capability registration** | Canonical `SKILL.md` installed to detected skill directories (`DEFAULT_SKILLS_DIRS` + `extra_skills_dirs`), plus native wrappers where needed | Active |
| **Native harness hooks** | Pure-Python `SessionStart` hooks (Space-aware `<syke_memex>` + `<syke_mesh>` injection, `<30ms` fail-open) and `PreToolUse` safety guards (human-gating `syke share`, blocking `--direct-key` and `syke trust panic`) for **Google Antigravity**, **Claude Code**, and **Codex** (`syke setup harnesses --fix`) | Active |
