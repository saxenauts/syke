# Syke architecture

Syke is one continuous agent per machine. Each run starts fresh. What carries Syke forward is what it keeps: its SQLite memory graph, `MEMEX.md`, `OPERATING.md`, its own skills, and the records of its past runs. Every machine keeps its own copy of all of these. Paired computers, phones, tablets and browsers coordinate through a relay that sees only ciphertext, with no SSH, no open inbound ports and no merged databases.

## System overview

```text
Local harnesses (9 active sources)              Paired computers, phones, browsers
   | read in place via source guides                          ^
   v                                                          | syke.protocol.v2
Wake (dedicated Pi process, every 15 min)                     | (NIP-59 E2EE + Blossom)
   | host validates, then commits or rolls back               v
   +--> workspace/syke.db, MEMEX.md,               Relay (self-hostable Go, sees ciphertext)
   |    OPERATING.md, skills/                                 ^
   |                                                          | outbound HTTPS/WSS
   v                                                          v
Syke daemon (launchd / user systemd / foreground) <--> SykeNetRuntime (dormant until paired)
   |-- 4 warm Pi pools (pi_host.mjs): foreground | remote_ro | worker_ro | worker_untrusted
   |-- Threads (control/threads.sqlite) + multiplexed SSE (/api/events)
   |-- Restricted read-only IPC (daemon-<user>-ro.sock) for native tools and sandboxed CLI
   +-- Loopback web UI (127.0.0.1:8765): Ask, Pages, Graph, approval cards, Pair device
                                         |
                     CLI, MEMEX.md, SKILL.md, SessionStart and PreToolUse hooks
```

Harness artifacts stay in the applications that created them. Syke does not copy transcripts into a second event store. Source guides under `~/.syke/workspace/adapters/` describe where each harness keeps its history and how to read it safely.

## Wakes and asks

A wake has no one waiting. An ask has a caller waiting. The two run in separate Pi processes, so a wake never blocks a conversation.

### Wakes

The daemon starts a wake every 15 minutes (`[daemon] interval = 900`), spaced start to start. A wake reads new harness activity, folds pending records into the graph, and may rewrite memories, `MEMEX.md`, `OPERATING.md` and skills. Before the wake starts, the host takes a recovery snapshot of `syke.db`. After it ends, the host checks graph integrity, identity invariants, token and size budgets, and FTS parity. If every check passes, the host accepts the wake in one step and writes an immutable receipt to `control/receipts/`. If a check fails or the wake is interrupted, the host restores the snapshot.

### Asks

Asks come from the CLI (`syke ask`), terminal agents through the Syke skill and hooks, the local web UI, paired phones and browsers, and other paired machines. During an ask the workspace is read-only. Records saved since the last wake appear as a read-only overlay, so a note recorded a minute ago is already visible.

Interactive and delegated work draw thread-affinity leases from four bounded warm pools (`syke/runtime/pool.py`):

| Pool | Max / warm | Workspace | Network | Read-only socket | Used for |
|---|---|---|---|---|---|
| `foreground` | `2 / 1` | Read-only | Open | Allowed | Local web UI and CLI chat |
| `remote_ro` | `2 / 1` | Read-only | Denied | Allowed | Asks from paired phones, tablets, browsers and peers |
| `worker_ro` | `2 / 0` | Read-only | Open | Allowed | Parallel local investigation workers |
| `worker_untrusted` | `2 / 0` | Read-only | Denied | Denied | Inspecting untrusted files and content |

## How Syke learns

Syke's job description (`syke/runtime/syke_self.md`) tells it to get better at its own work and to write down what it learns where the next run will see it. Three mechanisms carry that forward.

- **Operating notes.** Wakes may rewrite `workspace/OPERATING.md`. Every run sees it, up to 6,000 tokens, with a pointer to any overflow. The host reads it only as a regular file, never through a symlink.
- **Skills.** When Syke writes a tool it will need again, it saves it as `workspace/skills/<name>/SKILL.md` beside any script it runs. Every run's prompt lists Syke's skills. `skills_fingerprint()` tracks skill sizes and mtimes, so a new or edited skill reloads the warm pools before the next turn.
- **Reflection on conversations.** Interactive threads are saved as native Pi sessions named `syke:thread:<id>` under `control/sessions/`. The next wake sees them in its recent-run self-observation and can fold outcomes and lessons into `syke.db` and `OPERATING.md`.

Notes and skills live outside the graph, so a rolled-back wake does not erase what Syke learned in earlier runs.

## Memory and storage

Syke stores current memories as free-form text in SQLite (`memories`), linked by sparse natural-language edges (`links`) and indexed by FTS5 (`memories_fts`). A single row, `current_memex`, projects into `MEMEX.md`, capped at 2,000 tokens. No vector database or external graph service is involved.

- `syke record` and the native `syke_remember` tool append to write-ahead `control/records/` without calling the model. The next accepted wake folds them into `syke.db` and acknowledges them.
- Peer notes (`peer/note`) live only in `network/peer_state.sqlite` and `~/.syke/mesh/peers/*.md`. They never enter `control/records/` or `syke.db`, so a note cannot echo back across machines.

```text
~/.syke/
├── config.toml              local runtime configuration
├── spaces.json              optional Space isolation rules (0600)
├── source_selection.json    persisted harness selection
├── onboarding.json          first-run receipt
├── workspace/               writable during wakes, read-only during asks
│   ├── syke.db              schema-v3 memory graph (never merged across machines)
│   ├── MEMEX.md             bounded map (<= 2,000 tokens)
│   ├── OPERATING.md         Syke's operating notes (<= 6,000 tokens shown per run)
│   ├── adapters/            source-reading guides for observed harnesses
│   ├── skills/              Syke's own skills (*/SKILL.md)
│   ├── memex/spaces/        per-Space MEMEX projections for synced Spaces
│   └── spaces/<id>/         MEMEX projections for local_only Spaces
├── control/                 host-owned evidence, threads and recovery state
│   ├── threads.sqlite       threads, messages, workers, runtime proposals (0600)
│   ├── sessions/            native Pi sessions (wakes, asks, syke:thread:*, workers)
│   ├── receipts/            immutable host verdicts, one per wake
│   ├── records/             append-only write-ahead records
│   ├── recovery/            pre-wake graph snapshots
│   ├── prompts/             identity text and skill snapshots per version
│   └── runtime/             writable scratch (tmp/, V8 compile cache)
├── mesh/peers/              read-only peer note snapshots (*.md)
├── network/                 denied inside every model-tool sandbox (0700)
│   ├── config.json          relay, viewer, public URL, backup relays
│   ├── keys/                owner.nsec (co-admin hosts only) and device.nsec
│   ├── devices.json         paired device roster, certificates and revocations
│   ├── pins.json            saved page metadata and keys (0600)
│   ├── outbox.sqlite        encrypted outbox, replay cache, synced page cards
│   └── peer_state.sqlite    peer presence cards and peer notes
├── pi-agent/                host-managed Pi auth, settings and models.json (denied in sandbox)
├── pi/                      managed Pi runtime (>= 0.87.1), pi_host.mjs, syke-tools.mjs
└── bin/                     stable node and pi launchers
```

The graph and MEMEX are local files the user owns. Harness history stays local, except for the excerpts the configured model provider processes to run a wake or answer an ask. That provider's data-handling policy covers what it receives.

## Threads, workers and native tools

### Runtime host

`pi_host.mjs` boots Pi from its pre-bundled `dist/bundle/index.js` with Node's V8 compile cache (`module.enableCompileCache`) and inline `extensionFactories`. Between turns, `set_turn_context` updates the Space scope, system sections, the pending-record overlay, hop counters and scoped IPC tokens without restarting the warm process. A `session_before_compact` hook keeps structured sections through compaction: active Space and scope, constraints and preferences, the open request, exact identifiers and paths, running workers and peer checks, and unverified claims.

Interactive turns build the prompt in three bands so long threads keep their prefix cache. Band 0 is the static identity in `syke_self.md`. Band 1 is the cache-stable `syke_memory` section: the static contract, the live tool list, `OPERATING.md`, `MEMEX.md` and any Space MEMEX. Band 2 is the per-turn tail: `<turn_meta>`, `<active_workers>`, the pending-record overlay and the question (`prompt_context.py`).

### Threads and live streaming

- `control/threads.sqlite` (WAL, mode `0600`) stores threads, ordered messages, worker state and runtime proposals outside `syke.db`, so graph integrity checks and recovery snapshots never touch them.
- `GET /api/events` streams `turn_delta`, `turn_status`, `turn_done`, `thread_updated`, `thread_deleted`, `worker_update` and proposal updates, with `Last-Event-ID` replay.
- A message sent during an active turn goes to Pi's native `steer` or `follow_up` RPC on the same lease, and `abort` cancels cleanly. Remote devices send `task/steer` and `task/cancel` over the same lease.

### Native tools

`pi_tools.mjs` registers three tools next to the sandboxed file and shell tools. All three talk to the daemon only through the token-scoped `daemon-<user>-ro.sock`.

1. **`syke_remember`** saves a fact, decision or preference to `control/records/`, scoped to the current Space. It works without shell access, so it runs under `restricted_js` too. Remote read-only sessions do not get it.
2. **`spawn_worker`** hands a long local investigation to `worker_ro`, untrusted content to `worker_untrusted` (`untrusted: true`), or a question to another machine (`on_peer: "<peer>"`, at most 2 hops). `fork: true` copies the parent session out of band and strips any incomplete trailing `toolCall`. A depth guard stops workers from spawning workers.
3. **`syke_runtime`** inspects the runtime without exposing secrets and creates approval cards (`switch_model`, `configure_provider`, `start_oauth`, `upgrade_pi`). Only direct interactive threads may create cards.

## Spaces

`~/.syke/spaces.json` (mode `0600`) maps folder roots to named Spaces by longest-prefix match. Marking a Space `--local` (`local_only: true`) builds a wall around it:

- Its MEMEX lives at `workspace/spaces/<id>/MEMEX.md`. Synced Spaces use `workspace/memex/spaces/<id>.md`.
- It is left out of `peer/card` active projects, `peer/note` summaries, `thread/sync_res`, Blossom page uploads, and harness hooks outside that Space.
- `syke record --share`, `task/steer` and remote `control/action` refuse it.
- Remote and untrusted model-tool sandboxes deny its roots at the kernel level.

## Runtime control

Runtime changes proposed through `syke_runtime` take effect only after a person taps **Approve** in the local web UI or a paired phone (direct 1-hop E2EE `control/action`). Before writing `pi-agent/{auth,settings,models}.json`, the host takes a byte-for-byte snapshot, writes the candidate state, and runs a 35-second canary probe. If the probe fails, the host restores the snapshot. A `base_url` change on a provider that already has credentials requires a fresh API key, so stored keys never go to a new endpoint. OAuth runs in a host subprocess and streams its prompts back to the card.

Pi is unpinned above `0.87.1`. `syke setup pi upgrade` installs into a staging prefix, runs `pi --version`, imports the ESM entrypoint, checks 9 required exports and an offline `ModelRuntime.create()`, then swaps atomically and restores the backup on failure. [Providers and runtime control](PROVIDERS.md) has the full flow.

## Sandbox boundary

Syke separates learned state (`workspace/`) from host-owned evidence (`control/`), credentials (`pi-agent/`, `network/`) and recovery points. Model-invoked tools run behind one of three backends (`syke/runtime/sandbox.py`, `syke/runtime/pi_tools.mjs`):

| Backend | Platform | Mechanism |
|---|---|---|
| `seatbelt` | macOS | Deny-default `/usr/bin/sandbox-exec` profile around tool workers and shell commands. |
| `bwrap` | Linux | Bubblewrap mount, PID and IPC namespaces (`--ro-bind / /`, `--unshare-pid`, `--unshare-ipc`, `--proc /proc`, `--die-with-parent`, and `--unshare-net` when network is denied). Writable binds cover only the workspace and runtime, or `runtime/tmp` during asks. Credential directories are masked with empty `tmpfs` and credential files with `/dev/null`. Syke probes `bwrap` at startup, so AppArmor and container hosts fall back cleanly. |
| `restricted_js` | Windows, or Linux without usable `bwrap` | Fail-closed Node.js file-tool sandbox. Shell execution is off. Canonical realpath checks block symlinks, NUL bytes, NTFS alternate data streams and extended-length device paths. Writes stay inside authorized workspace and runtime roots, and `syke.db*` and `control/{sessions,receipts,records,recovery}` are protected. |

Every backend enforces these rules:

- **Credential denies.** Ordinary home files stay readable for observation. Credentials are blocked: `~/.syke/pi-agent`, `~/.syke/network`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, `~/.config/gh*`, `~/.codex/auth.json`, `~/.pi/agent/auth.json`, `~/.local/share/opencode/auth.json`, `~/.kube`, `~/.docker`, `~/.npmrc`, `~/.pypirc`, the `~/.claude` credential files (`.credentials.json`, `.credentials.json.sealed`, `credentials.json`, `auth.json`, `settings-*.json`, `~/.claude.json`), and the Claude Desktop credential entries (`Cookies`, `Cookies-journal`, `config.json`, `claude_desktop_config.json`, `buddy-tokens.json`, `cli-session-handles.key`, `Local Storage`, `Session Storage`, `Network Persistent State`, `Partitions`).
- **`.env*` denies.** `.env`, `.env.*` and `.envrc` cannot be read, written, renamed or deleted.
- **IPC and loopback denies.** The privileged daemon socket (`daemon-<user>.sock`) and the web UI port (`127.0.0.1:<SYKE_WEB_PORT>`, `[::1]`) are unreachable. Only the token-scoped `daemon-<user>-ro.sock` is exposed, and only where the pool allows it.
- **`local_only` Space denies.** Remote and untrusted runs cannot see `local_only` Space roots or their workspace subtrees.
- **Database unlink protection.** Model tools cannot delete or rename `syke.db`, `syke.db-wal` or `syke.db-shm`, so unsaved WAL pages survive.

## Own-device encrypted mesh

`SykeNetRuntime` opens no sockets until you pair a device or save a page. Once paired, one persistent `NIP-42` WebSocket carries live push, catches up after sleep with a 5-second clock-drift window, and moves every message as a `NIP-59` gift wrap. Payloads larger than 24 KiB spill into `syke-blob-v1` AES-256-GCM Blossom blobs. [The wire protocol](PROTOCOL.md) specifies every envelope.

- **Pairing.** Compact binary `sp2_` invites (`kind:21059`, NIP-44 v2) carry a deterministic 6-digit SAS code that both screens show. A second computer may receive co-admin authority. Phones, tablets and browsers are always non-admin and never hold the owner key.
- **Peer asks.** `syke ask --on <peer>` sends an A2A task. The peer streams `task/update` deltas back, and `task/steer` and `task/cancel` reach the same lease. A sleeping peer leaves the task queued (`--jobs`, `--job <id>`).
- **Peer notes.** Machines exchange 1-hop `peer/note` summaries that never re-forward, stored apart from `syke.db`.
- **Pages.** `syke page save` bundles an HTML file, scans it for secrets, encrypts it, and publishes a `page/card`. The link is `#page=<id>`, with no key in the URL. Edits to the source file republish under the same id. `syke page remove` sends `page/delete` to every device.
- **Relay.** `syke-relay` (`deploy/relay/`) is one Go binary that runs the Nostr relay, the Blossom locker and the `/public/` snapshot edge. It accepts writes only from allowlisted owner keys and the devices those keys enroll. You can run it with Docker Compose or Fly.io, configured through environment variables, or as a systemd service. `syke setup relay id` prints the key to allow, `syke setup relay use <url>` points this machine at a relay, and `syke setup relay check` confirms it answers.
- **Viewer.** The static PWA in `viewer/` is the phone and browser client. Each build is stamped with its commit (`version.json`, `?v=<short_sha>`). An installed PWA checks for a newer build and reloads when idle, or shows a `↻` control. A `#page=` link opened on an unpaired desktop offers a handoff to the local daemon at `127.0.0.1:8765`.

## Related docs

- [Setup guide](SETUP.md)
- [Providers and runtime control](PROVIDERS.md)
- [Config reference](CONFIG_REFERENCE.md)
- [Platform support](../PLATFORMS.md)
- [Wire protocol (`syke.protocol.v2`)](PROTOCOL.md)
- [Roadmap](ROADMAP.md)
