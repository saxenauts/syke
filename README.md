# Syke

[![PyPI](https://img.shields.io/pypi/v/syke)](https://pypi.org/project/syke/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://python.org)
[![CI](https://github.com/saxenauts/syke/actions/workflows/ci.yml/badge.svg)](https://github.com/saxenauts/syke/actions/workflows/ci.yml)
[![License: AGPL-3.0-only](https://img.shields.io/badge/license-AGPL--3.0--only-blue.svg)](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/syke-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/syke-light.png">
  <img alt="Syke — ambient always-on, self-learning harness across your machines" src="docs/syke-light.png">
</picture>

**AI memory should be an agent.** Syke is an ambient, always-on harness that learns its own job.

One continuous agent runs on each of your computers. It reads what your coding agents do, keeps a current map of your work and answers when you or any agent asks. What it rewrites about itself is plain text — `OPERATING.md` and `skills/`, never model weights. Runtime changes wait for your 1-tap approval.

Yes, it gives your agents memory across harnesses. Work started in Claude Code continues in Codex without you explaining it again. It now does much more. Threads stream live and take steering mid-turn. Long investigations go to parallel background workers. Syke writes its own `skills/`, switches models, clusters and Pi versions from chat with one tap, keeps local encrypted pages and reaches your other machines and your phone through an own-device encrypted mesh.

## Step 1 — Start on this computer

No account, no server, no relay.

```bash
uv tool install syke     # or: pipx install syke
syke setup               # find harnesses, sign in to a model, start the background service
syke setup web --open    # local web UI at 127.0.0.1:8765
```

For the latest `main` instead of the PyPI release, run `uv tool install git+https://github.com/saxenauts/syke.git`.

Syke works out of the box with your own provider — a subscription login, an API key or a local Ollama or vLLM server. [Providers](docs/PROVIDERS.md) lists them all. The network layer opens zero sockets until you pair a device or save a page.

**Let your coding agent install it.** Paste this into Claude Code, Codex or any terminal agent:

```text
Install or upgrade Syke from https://github.com/saxenauts/syke with `uv` using Python 3.12+.
Run `syke setup --agent` and follow its JSON `status` and `next_steps`.
Setup is complete only after Syke's background service is running.
If provider login is needed, present `provider_choices` and run the selected
`auth_options` command; Pi opens the browser or shows a device code.
Never ask me for API keys in chat.
```

**Wire up your agents.** `syke setup harnesses --fix` installs the Syke skill, plus session hooks where the harness supports them. Your agents then read the MEMEX and call `syke ask` and `syke record` themselves.

**Use the web UI.** Ask threads stream, keep their history and take a follow-up while Syke is still working. Graph shows memory, past runs and every `MEMEX.md` change.

## Step 2 — For the nerds: your own encrypted relay

Add your phone and your other machines. Every device talks through a blind relay that carries NIP-59 gift-wrapped ciphertext — it routes envelopes it can't open.

Zero SSH. Zero open inbound ports. Zero merged databases.

- **Every device dials out.** Outbound HTTPS and WebSocket only, so there is no VPN, no port forwarding and no shell access to any machine.
- **Each machine keeps its own `syke.db`.** Peers swap short notes about their work. Syke keeps those apart from its own memory and never merges another machine's database.
- **Asks travel.** `syke ask --on <peer> "what is the build doing?"` runs on that machine and streams back. A sleeping machine queues the question instead of hanging.
- **Walls hold.** A `--local` Space never leaves its machine — not to peers, not to the relay, not through `syke record --share`.

The default relay at `relay.mysyke.com` accepts only allowlisted keys. It is not an open public relay. Run your own in three commands:

```bash
syke setup relay id                              # print the owner key your relay should allow
docker compose up -d                             # on your server, in deploy/relay/, with that key in .env
syke setup relay use https://relay.example.com   # point each machine at it
```

`syke setup relay check` confirms the relay answers and accepts this machine's key. [`deploy/relay/README.md`](deploy/relay/README.md) covers Fly.io and bare metal.

Then pair. You scan once and confirm a 6-digit code on both screens.

```bash
syke peers pair --browser       # QR code for your phone, tablet or a browser
syke peers pair                 # invite code for another computer
syke peers join <sp2_invite>    # run on the other computer
```

Add the phone page to your Home Screen. From there you can ask, read your pages and approve the changes Syke proposes. `syke page save ./report.html` keeps the file where it is and gives you a link that opens full-screen on every paired device. Edit the file and the same link updates.

## How it works

A wake has no one waiting. An ask has a caller waiting.

**Wakes.** Every 15 minutes the background service starts a wake. Syke reads new activity from your harnesses in place, then updates its memory, its map and its own notes. The host checks the result and commits it in one step — or rolls `syke.db` back to the last good state.

**Asks.** An agent, the web UI or your phone asks and waits. Syke answers from memory and follows pointers back to the source when a claim needs checking. Notes saved with `syke record` show up in asks at once and fold into memory on the next wake.

Everything lives in `~/.syke/workspace/` on that machine.

| File | What it holds |
|---|---|
| `syke.db` | The memory graph. Free-form memories, links between them and full-text search, all in SQLite. |
| `MEMEX.md` | A map of current work, capped at 2,000 tokens. Agents read it first. |
| `OPERATING.md` | Syke's notes on how to do its own job. Every run sees them. |
| `skills/` | Tools Syke wrote for itself. They load into every run. |

Syke learns from asks, its past runs, its failures and the steps it keeps repeating. Lessons go to `OPERATING.md`. Tools it will need again go to `skills/`. Both survive a memory rollback, and a decision made in chat reaches memory on the next wake without anyone recording it. Switching models, upgrading the runtime, sharing a page beyond your devices — those wait for you.

## Under the hood

**The harness**

- **Reads 9 harnesses in place.** Prose Markdown adapters tell Syke where each harness keeps its history and how to read it. No brittle parsers, no transcript copies. Memory is SQLite + FTS5 — no embeddings.
- **Learns its own job, safely.** `OPERATING.md` and self-authored `skills/` load into every run, and a new skill reloads the warm pools before the next turn. A failed wake rolls `syke.db` back cleanly.
- **Built for live interaction.** 4 bounded warm Pi pools keep chat apart from wakes. Threads persist and stream over SSE with replay, take steering mid-turn and hand long jobs to background workers.

**The boundaries**

- **Real OS sandboxes.** Model tools run in `seatbelt` on macOS, `bwrap` on Linux and a fail-closed `restricted_js` elsewhere. Credentials, `.env` files and Syke's control sockets stay out of reach. `--local` Spaces never cross the network.
- **Own-device encrypted mesh.** [`syke.protocol.v2`](docs/PROTOCOL.md) is dedicated to the public domain under CC0-1.0 and runs on NIP-59 gift wraps and Blossom blobs. One QR scan and a 6-digit code pair a device. No machine merges another's `syke.db`.
- **1-tap runtime control from chat.** Syke discovers models live from each provider's `/models` and upgrades its unpinned Pi (`>= 0.87.1`) on your approval. Model and provider changes pass a 35-second canary or roll back byte-for-byte; Pi upgrades pass a staged smoke test before swapping.

`syke trust` prints the exact boundary on this machine. `syke trust doctor --fix` repairs what it can.

## Commands

```bash
syke --json                                    # orientation: health, peers, pages, next actions
syke memex                                     # read MEMEX.md (--peer <name> for a peer's notes)
syke ask "what changed this week?"             # ask Syke (--on <peer|auto> for another machine)
syke record "Decision: keep pages in place."   # save a note (--space <id>, --share to tell peers)
syke page save ./report.html --title "Report"  # save a page (also list, open, remove)
syke peers                                     # paired devices: pair, join, ping, notes
syke share ./report.html                       # [human-gated] friend link or public snapshot
syke trust                                     # boundary, doctor --fix, status, cost
syke setup                                     # setup, auth, pi, spaces, relay, daemon, web
```

For long notes or text with shell characters, pipe it in: `printf '%s\n' "$NOTE" | syke record`.

## Harnesses and platforms

Syke reads Claude Code, Claude Desktop, Codex, Pi, OpenCode, Cursor, GitHub Copilot, Google Antigravity and Hermes. Session hooks cover Claude Code, Codex and Antigravity. [PLATFORMS.md](PLATFORMS.md) lists every artifact path.

Syke is pre-1.0. macOS and Linux have full support. Windows is experimental and runs best under WSL2 with systemd. Phones, tablets and browsers join as paired clients.

## Shipped and next

Everything above ships today. Next is proactive Syke — short updates when a worker finishes, opt-in watches and digests, a native desktop shell. After that, smoother continuity across your own devices. See the [roadmap](docs/ROADMAP.md).

- [Setup guide](docs/SETUP.md)
- [Providers and runtime control](docs/PROVIDERS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Wire protocol (`syke.protocol.v2`)](docs/PROTOCOL.md)
- [Config reference](docs/CONFIG_REFERENCE.md)
- [Self-hosting the relay](deploy/relay/README.md)
- [Docs index](docs/README.md)
- [License (AGPL-3.0-only)](LICENSE) · [Trademark policy](TRADEMARKS.md)
