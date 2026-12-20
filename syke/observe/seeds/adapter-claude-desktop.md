# claude-desktop

Claude Desktop is Anthropic's native desktop client for `claude.ai` chat, Cowork local-agent sessions, and integrated Desktop Code sessions. It stores local agent metadata and session files alongside an Electron IndexedDB cache of recent `claude.ai` conversation metadata.

## Where

macOS (`~/Library/Application Support/Claude`):
```
~/Library/Application Support/Claude/local-agent-mode-sessions/**/*.jsonl
~/Library/Application Support/Claude/local-agent-mode-sessions/**/*.json
~/Library/Application Support/Claude/claude-code-sessions/**/*.json
~/Library/Application Support/Claude/claude-code-sessions/**/*.jsonl
~/Library/Application Support/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.ldb
~/Library/Application Support/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.log
```

Linux (`~/.config/Claude`):
```
~/.config/Claude/local-agent-mode-sessions/**/*.jsonl
~/.config/Claude/local-agent-mode-sessions/**/*.json
~/.config/Claude/claude-code-sessions/**/*.json
~/.config/Claude/claude-code-sessions/**/*.jsonl
~/.config/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.ldb
~/.config/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.log
```

Windows (`%APPDATA%/Claude`, typically `~/AppData/Roaming/Claude`):
```
~/AppData/Roaming/Claude/local-agent-mode-sessions/**/*.jsonl
~/AppData/Roaming/Claude/local-agent-mode-sessions/**/*.json
~/AppData/Roaming/Claude/claude-code-sessions/**/*.json
~/AppData/Roaming/Claude/claude-code-sessions/**/*.jsonl
~/AppData/Roaming/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.ldb
~/AppData/Roaming/Claude/IndexedDB/https_claude.ai_0.indexeddb.leveldb/*.log
```

Desktop Code tabs also write full JSONL conversation transcripts into `~/.claude/projects/**/*.jsonl` with `entrypoint: "claude-desktop"`. Cross-reference `claude-code` project logs when inspecting Desktop Code turns.

Credential and session-auth stores in the same application directory (`Cookies`, `Cookies-journal`, `config.json`, `buddy-tokens.json`, `cli-session-handles.key`, `Local Storage`, `Session Storage`, `Network Persistent State`, and `Partitions`) are denied by the sandbox and must never be read.

## Sessions

Local evidence spans three distinct stores:

1. **`local-agent-mode-sessions/`** — Cowork and local-agent mode sessions stored as JSON metadata files and JSONL event streams, grouped under nested workspace/session directories.
2. **`claude-code-sessions/`** — Desktop Code session metadata and local state JSON/JSONL files. Full turn-by-turn transcripts for these sessions are written to `~/.claude/projects/` with `entrypoint: "claude-desktop"`.
3. **`IndexedDB/https_claude.ai_0.indexeddb.leveldb/`** — Chromium LevelDB backing store for `https://claude.ai` IndexedDB. Caches recent conversation metadata, titles, timestamps, and text summaries locally.

Recency is determined by file `st_mtime` and timestamps inside session JSON/JSONL records.

## Format

Mixed: JSON and JSONL for local agent and Desktop Code session stores; binary LevelDB (`*.ldb` SSTables and `*.log` write-ahead logs) for the `claude.ai` IndexedDB cache.

### Local agent sessions (`local-agent-mode-sessions/`)

JSON files hold session descriptors (title, working directory, creation/update timestamps, session identifiers). JSONL files hold per-event records (user prompts, tool invocations, tool results, and assistant turns).

### Desktop Code sessions (`claude-code-sessions/`)

JSON and JSONL metadata records track Desktop Code tabs, project paths, and session IDs. Use the matching `~/.claude/projects/` JSONL file (identifiable by `sessionId` and `entrypoint: "claude-desktop"`) for complete assistant text, thinking blocks, and tool calls.

### IndexedDB LevelDB cache (`IndexedDB/https_claude.ai_0.indexeddb.leveldb/`)

- `*.ldb` files are binary LevelDB SSTables whose data blocks are **Snappy-compressed**.
- `*.log` files are LevelDB write-ahead logs containing recent mutations:
  - Framed in 32 KiB (32,768-byte) blocks. Each record has a 7-byte little-endian `<IHB` header (`crc32`, `length`, `type`: `1`=FULL, `2`=FIRST, `3`=MIDDLE, `4`=LAST).
  - Reassembled records are LevelDB WriteBatches with a 12-byte little-endian `<QI` header (`sequence`, `count`), followed by `tag=1` (Put) entries with base-128 varint `klen`, `key`, varint `vlen`, `val` (and `tag=0` Delete entries with varint `klen`, `key`).
- **Chromium Blink IDB value-level Snappy compression:** even inside uncompressed `.log` WAL files, IndexedDB values (such as `react-query-cache` entries) containing the 3-byte marker `\xff\x11\x02` within `val[:8]` store a **raw Snappy-compressed Blink V8 StructuredClone payload** starting immediately after `\xff\x11\x02` (`val[val.index(b"\xff\x11\x02") + 3:]`). Decompressing that slice (via `ctypes.CDLL('/opt/homebrew/lib/libsnappy.dylib')` `snappy_uncompressed_length` + `snappy_uncompress` on macOS, `libsnappy.so` on Linux, or a pure-Python Snappy decode fallback) yields clean UTF-8 / UTF-16LE JSON/string content directly.
- Always read file bytes into memory once (or copy to `$TMPDIR`) because live Claude Desktop appends to `*.log` concurrently. Do **not** use plain `cat` on `.ldb` or `.log` files, and never open the database for write while Claude Desktop is running.
- This store is a local client cache of metadata and truncated conversation summaries, not a full archive: full `claude.ai` message bodies live on `claude.ai` and are not stored on disk.

### What to ignore

- Binary LevelDB metadata files (`LOCK`, `CURRENT`, `MANIFEST-*`, `LOG`, `LOG.old`).
- Multi-GB non-conversation VM, binary, and cache directories in the parent `Claude/` directory (`vm_bundles/`, `claude-code*`, `Cache.noindex/`, `Code Cache/`, `Shared Dictionary/`) — stay inside the three session/IndexedDB stores above instead of recursively grepping `Claude/`.
- Any sandbox-denied credential, token, MCP config, or cookie files in the parent `Claude/` directory.
- Empty or truncated cache entries in `.log` write-ahead files.

## Project instructions

Desktop Code sessions resolve project instructions from the session's workspace directory in the same way as Claude Code:

- `AGENTS.md` and `CLAUDE.md` in the project root
- `.claude/CLAUDE.md` and `.claude/rules/` in the project root
- `~/.claude/CLAUDE.md` for user-level global instructions

Cowork and `claude.ai` chat sessions may also receive project instructions configured inside `claude.ai` Projects, which are cloud-side unless cached in local session records.

## Harness memory

No separate local durable memory surface is confirmed. `local-agent-mode-sessions/` and `claude-code-sessions/` hold session history, and `IndexedDB/https_claude.ai_0.indexeddb.leveldb/` caches `claude.ai` conversation metadata. Cloud-side Claude memory lives on `claude.ai` rather than in local files; Desktop Code sessions share Claude Code's project auto-memory under `~/.claude/projects/<project-key>/memory/MEMORY.md`.

## Distribution

To share durable context back with Claude Desktop workflows:

- Write project instructions to `CLAUDE.md` or `.claude/CLAUDE.md` in the project root, or `~/.claude/CLAUDE.md` globally (loaded by Desktop Code sessions).
- Do not directly mutate Claude Desktop's binary LevelDB cache or sandbox-denied application config files (`config.json`, `Cookies`, `Local Storage`).
