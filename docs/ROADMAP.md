# Syke roadmap

Syke is one continuous agent per machine. Every track keeps three rules. Each machine owns its own `syke.db`. The relay sees only ciphertext. You approve anything that leaves your devices and any change to Syke's runtime.

## Track 1: Syke on your machines (shipped)

- Syke reads your agents' history in place across 9 harnesses: Claude Code, Claude Desktop, Codex, Pi, OpenCode, Cursor, GitHub Copilot, Google Antigravity and Hermes.
- Background wakes keep `syke.db` and `MEMEX.md` current. A failed wake rolls back to the last good state.
- You can ask Syke from a terminal agent, the local web UI at `127.0.0.1:8765`, or your phone. Threads stream, keep their history, and take follow-ups while Syke is still working.
- Syke learns its own job. It writes operating notes to `OPERATING.md` and saves its own tools as skills, and both load into the next run.
- Syke can hand long investigations to background workers and ask your other machines for what they know.
- Spaces keep chosen folders apart. A `--local` Space never leaves its machine.
- You pair computers, phones, tablets and browsers with one QR scan and a 6-digit code. Asks reach any paired machine without SSH, and a sleeping machine queues the question.
- `syke page save` turns an HTML file into a private link that opens on every paired device and updates when you edit the file.
- You can switch models, add a provider, sign in, or upgrade Pi from chat with one approval. Syke tests each change and rolls it back if it fails.
- You can run your own relay with Docker Compose or Fly.io and point Syke at it with `syke setup relay use <url>`.
- Model tools run in a sandbox on macOS, Linux and Windows, with credentials and `.env` files out of reach.

## Track 2: Proactive Syke (next)

- **Multi-bubble turns.** Syke sends a short update when a worker or a peer check finishes, instead of holding everything for one long reply.
- **Background watches and digests.** You opt in to what Syke watches and when it reports, such as a morning digest or a note when a thread you care about moves. Nothing runs until you turn it on.
- **Native desktop shell.** A desktop window over the local daemon and its SSE stream at `/api/events`. The daemon stays the single source of truth for the CLI, the web UI and the desktop window.

## Track 3: Multi-device continuity (planned)

- **Continuity across your own devices.** Spaces, threads and background work move more smoothly between your paired machines, so you can pick up on one where you left off on another.
- **Hard per-machine boundaries.** Each machine keeps its own `syke.db`, and `local_only` Spaces stay on the machine that owns them.

## Non-goals

- **No central cloud database.** No server holds or merges your machines' memory.
- **No silent external sharing.** Friend links and public snapshots happen only when you run `syke share` yourself.
- **No mandatory hosted relay.** The relay (`deploy/relay/`) and the viewer (`viewer/`) are open source. Independent own-device clients and self-hosted relays can implement `syke.protocol.v2`, which is dedicated under CC0-1.0 (this version only; see [`docs/PROTOCOL.md`](PROTOCOL.md)).
