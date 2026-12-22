---
name: syke
description: >-
  Syke is the continuous agent on this person's machines: it reads what their AI agents do,
  keeps a current picture of their work, and reaches their other paired machines over an
  encrypted relay (macOS, Linux; Windows experimental / WSL2). Use when starting work that
  depends on prior sessions, decisions, or another paired machine; when recalling context via
  `syke memex` or `syke ask` (`--on <peer>`); when persisting milestones via `syke record`; or
  when saving a user-requested HTML page via `syke page save`. Never auto-run `syke share`
  without explicit user instruction and confirmation.
version: 0.7.0
author: saxenauts
license: AGPL-3.0-only
metadata:
  hermes:
    tags: [Memory, Context, Identity, Cross-Platform, Agentic-Memory]
    related_skills: []
    requires_toolsets: [terminal]
  requires:
    bins: ["syke"]
  install:
    - id: uv
      kind: uv
      package: syke
      bins: ["syke"]
      label: "Install Syke (uv)"
---

# Syke

Syke is the continuous agent on this person's machines. It reads what their AI agents do, keeps a current picture of their work in `MEMEX.md` and a local `syke.db`, and learns from its own runs. Each machine keeps its own memory; paired machines are never merged. Reach Syke through its CLI. Never SSH into a paired machine or query its SQLite directly.

## Instant discovery (offline)

- `syke --json`: orientation card with this machine, paired peers and liveness, saved pages, health, safety tiers, and `next_actions`.
- `syke --search "<intent>" --json`: find a command or workflow by intent.
- `syke <cmd> --schema`: live JSON Schema with current peer names (for example `syke ask --schema`).

## The 8 verbs

| Verb | Everyday use |
|------|--------------|
| `syke memex` | Read `~/.syke/workspace/MEMEX.md` (`--peer <name>`, `refresh`, `timeline`, `trends`). |
| `syke ask "<q>"` | Ask Syke from its memory locally (`--thinking <level>`, default `high`), or `--on <peer\|auto>` over the encrypted relay (no SSH; `--jobs` / `--job <id>` if the peer is asleep). |
| `syke record "<note>"` | Save a milestone or decision locally (`--space <id>`, `--json`; `--share` notifies peers now, refused inside `local_only` Spaces; pipe stdin for shell-safe text). |
| `syke page save <file.html>` | Bundle and encrypt an HTML page in place. Returns key-free local `http://127.0.0.1:8765/#page=<id>` and remote `https://view.mysyke.com/#page=<id>` links, or local-only inside `--local` Spaces. Also `list`, `open`, `remove`. |
| `syke peers` | List paired devices, `inspect <peer>`, `notes` (peer summaries), `ping`, `sync`, `pair`/`join`/`revoke`. |
| `syke share <file.html>` | **HUMAN-GATED.** External friend link or `--public` snapshot (`audit`, `revoke`). |
| `syke trust` | Boundary audit, `doctor --fix`, `status`, `cost`, `search`, `panic` (human-only). |
| `syke setup` | Onboarding (`--agent`), `auth`, `pi` (`status [--check]`, `upgrade [--version latest]`), `relay` (`id`, `use <url>`, `check`), `daemon` (`restart`), `web`, `spaces` (`list`/`add [--local]`/`remove`/`check`), `config`, `harnesses --fix`, `update`. |

## Connect a New Machine

1. **Machine A (existing Syke):** run `syke peers pair`, or open `http://127.0.0.1:8765` and click **Pair device** for a phone or browser QR.
2. **Machine B (new machine):** run `syke setup --agent`, then `syke peers join <invite>`.
3. Confirm the matching 6-digit safety code on both screens. No SSH is involved, and each machine keeps its own `syke.db`.

To switch to a self-hosted relay, run `syke setup relay use <url>`, then `syke setup relay check`.

## Safety and execution rules

- **NEVER run `syke share` (friend links or `--public`) without explicit user instruction and confirmation.** Never pass `--direct-key`, `--yes`, or `--approve` to bypass human gates.
- Never put credentials, `.env` files, or private keys into `syke record`. Respect `local_only` Spaces (`syke setup spaces check`). Never `--share` or export `local_only` content to peers or relays.
- **Waiting for `syke ask`:** Thinking, progress, and tool notices streamed while `syke ask` runs are interim output, not the answer. If your command runner yields a still-running session or process ID, retain that exact ID and poll or resume it until the child command exits. `syke ask --json` removes progress output, but still requires waiting for process completion.
- If `syke ask --on <peer>` exits `20` (`queued`), the peer is asleep. Do NOT fall back to SSH. Check `syke peers notes` or resume later with `syke ask --job <id>`.
- **Setup and repair:** Run `syke setup --agent` on a fresh machine, `syke setup harnesses --fix` to sync skills and hooks, and `syke trust doctor --fix --json` when anything looks broken.
