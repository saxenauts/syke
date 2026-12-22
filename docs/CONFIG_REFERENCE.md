# Syke Config Reference

Authoritative reference for `~/.syke/config.toml`, `~/.syke/spaces.json`, `~/.syke/network/config.json`, and runtime environment variables in the current runtime.

This document covers only configuration that actually exists in `syke/config_file.py`, `syke/config.py`, `syke/spaces.py`, `syke/net/keys.py`, and `syke/pi_state.py`.

---

## Precedence

Effective values resolve in this order:

1. Hardcoded defaults in `syke/config_file.py`
2. `~/.syke/config.toml`
3. Environment variables read by `syke/config.py` (including daemon-safe defaults loaded from `~/.syke/.env`) and the provider runtime

Config files are optional. Syke runs with sensible defaults when none exist.

---

## What Exists in `config.toml`

Current top-level config shape:

```toml
user = ""
timezone = "auto"

[synthesis]
[daemon]
[ask]
[budget]
[paths.distribution]
```

What does not currently exist as typed `config.toml` sections:

- `[sources]` (persisted separately in `~/.syke/source_selection.json`)
- `[distribution]`
- `[privacy]` (Spaces isolation lives in `~/.syke/spaces.json`)

---

## CLI Commands

```bash
# Local config (~/.syke/config.toml)
syke setup config init [--force]
syke setup config show [--raw | --json]
syke setup config set <key> <value> [--json]
syke setup config path

# Network endpoints (~/.syke/network/config.json)
syke setup config set-network \
  [--relay <https-or-wss-url>] \
  [--viewer <https-url>] \
  [--public-url <https-url>] \
  [--add-backup-relay <https-or-wss-url>] \
  [--clear-backup-relays] \
  [--json]

# Workspace Spaces (~/.syke/spaces.json)
syke setup spaces [list] [--json]
syke setup spaces add <id> <root> [--root <extra-root>] [--name <label>] [--local] [--json]
syke setup spaces remove <id> [--json]
syke setup spaces check [path] [--json]

# Managed Pi runtime (~/.syke/pi/)
syke setup pi status [--check] [--json]
syke setup pi upgrade [--version latest|<semver>] [--json]
```

---

## Top-Level Keys

| Key | Type | Default | Meaning | Env override |
|---|---|---|---|---|
| `user` | `string` | `""` | Default user ID; resolves to system username if empty | `SYKE_USER` |
| `timezone` | `string` | `"auto"` | Timezone mode for rendering/parsing | `SYKE_TIMEZONE` |

---

## `[synthesis]`

| Key | Type | Default | Meaning | Env override |
|---|---|---|---|---|
| `thinking_level` | `string` | `"medium"` | Pi thinking level for synthesis: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` | `SYKE_SYNC_THINKING_LEVEL` |
| `timeout` | `int` | `600` | Wall-clock timeout in seconds | `SYKE_SYNC_TIMEOUT` |
| `first_run_timeout` | `int` | `1500` | Wall-clock timeout for the first synthesis run | `SYKE_SYNC_FIRST_RUN_TIMEOUT` |

---

## `[daemon]`

| Key | Type | Default | Meaning | Env override |
|---|---|---|---|---|
| `interval` | `int` | `900` | Seconds between synthesis wake cycles (start-to-start) | `SYKE_DAEMON_INTERVAL` |

---

## `[ask]`

| Key | Type | Default | Meaning | Env override |
|---|---|---|---|---|
| `thinking_level` | `string` | `"high"` | Pi reasoning level for `syke ask`: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` (Pi clamps per provider; override per call via `syke ask --thinking <level>`) | `SYKE_ASK_THINKING_LEVEL` |
| `timeout` | `int` | `600` | One-shot CLI / batch ask timeout in seconds; durable config only, not caller env | none |
| `interactive_timeout` | `int` | `300` | Interactive web/phone/peer chat turn timeout in seconds; durable config only. Effective interactive turn budget is `min(timeout, interactive_timeout)`. | none |
| `max_parallel` | `int` | `8` | Max concurrent daemon-owned temporary ask workers when the warm runtime is busy (`0` = unlimited) | `SYKE_MAX_PARALLEL_ASKS` |

---

## `[budget]`

Provider-agnostic monthly spend cap computed directly from native Pi JSONL sessions across all configured providers combined.

| Key | Type | Default | Meaning | Env override |
|---|---|---|---|---|
| `monthly_usd` | `float` | `0` | Hard monthly USD cap across all providers (`0` = unlimited). Live spend is surfaced in Syke's self-observation so it can notice burn early; at 100%, wakes, workers, and new asks pause cleanly with a single factual alert (bypass for one-off CLI runs with `SYKE_IGNORE_BUDGET=1`). | `SYKE_MONTHLY_BUDGET_USD` |
| `period_start` | `string` | `""` | Optional ISO-8601 UTC start timestamp within the current month; automatically rolls over to the 1st of each new calendar month. | `SYKE_BUDGET_PERIOD_START` |

---

## `[paths.distribution]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `skills_dirs` | `array[string]` | `DEFAULT_SKILLS_DIRS` (`.agents`, Pi, Claude, Antigravity plugin/CLI, Hermes, Codex, Cursor, OpenCode) | Capability installation targets (legacy Antigravity CLI skill dir is skipped automatically when the native plugin is installed). |
| `extra_skills_dirs` | `array[string]` | `[]` | Optional additional skill directories appended to the merged target list. |

`DEFAULT_SKILLS_DIRS` is always merged with `skills_dirs` and `extra_skills_dirs` (deduplicated in order), so older `config.toml` files never silently drop newly added built-in harness directories.

Example:

```toml
[paths.distribution]
skills_dirs = [
    "~/.agents/skills",
    "~/.pi/agent/skills",
    "~/.claude/skills",
    "~/.gemini/config/plugins/syke/skills",
    "~/.gemini/antigravity-cli/skills",
    "~/.hermes/skills",
    "~/.codex/skills",
    "~/.cursor/skills",
    "~/.config/opencode/skills",
]
extra_skills_dirs = []
```

---

## Workspace Spaces (`~/.syke/spaces.json`)

Spaces provide structural folder-to-context isolation (mode `0600`, stored outside the agent-writable workspace). When `~/.syke/spaces.json` is absent or empty, Syke runs with zero Space overhead.

Each Space has 4 fields:

```json
{
  "version": 1,
  "spaces": [
    {
      "id": "work",
      "name": "Work",
      "roots": ["/path/to/work"],
      "local_only": true
    }
  ]
}
```

- `id`: lowercase slug (`[a-z0-9][a-z0-9_-]{0,47}`).
- `name`: display label (defaults to `id`).
- `roots`: canonical folder paths matched by longest-prefix resolution (checking both raw and symlink-resolved real paths; ties prefer `local_only`).
- `local_only`: when `true` (`--local` / `--local-only`), enforces a hard local wall — excluded from `peer/note`, `peer/card`, `thread/sync_res`, `task/steer`, `control/action`, and Blossom cloud uploads; refused by `syke record --share`; and kernel-denied to remote and untrusted tool sandboxes.

---

## Network Config (`~/.syke/network/config.json`)

Network endpoints are stored separately from `config.toml` in `~/.syke/network/config.json` (mode `0600`) and managed via `syke setup config set-network`:

```json
{
  "relay_url": "https://relay.mysyke.com",
  "viewer_url": "https://view.mysyke.com",
  "public_url": "https://p.mysyke.com",
  "backup_relays": [],
  "lan_peers": []
}
```

- `relay.mysyke.com` uses an owner-pubkey allowlist and is **not** an open anonymous public relay. To run your own blind relay and swap endpoints, follow [`deploy/relay/README.md`](../deploy/relay/README.md): run `syke setup relay id` to print your 64-hex `owner_pubkey` (read-only; never prints `nsec`), start the relay, and run `syke setup relay use https://relay.example.com` (or `syke setup config set-network --relay https://relay.example.com`; `wss://` is also accepted and normalized).
- `SYKE_RELAY_URL`, `SYKE_VIEWER_URL`, and `SYKE_PUBLIC_URL` override the corresponding JSON fields per process.

---

## Pi Agent State & Runtime

Provider, model, auth, and endpoint state live under `~/.syke/pi-agent/` (never in `config.toml`):

- `~/.syke/pi-agent/auth.json` — API keys and Pi OAuth tokens (mode `0600`)
- `~/.syke/pi-agent/settings.json` — active `defaultProvider` and `defaultModel`
- `~/.syke/pi-agent/models.json` — custom providers, base URLs, and API dialects (`openai-completions`, `openai-responses`, `anthropic-messages`)

Manage with:

```bash
syke setup
syke setup auth
syke setup auth status
syke setup auth set openai --api-key KEY --model gpt-5.6-luna --use
syke setup auth login openai-codex --use
syke setup auth set localproxy --base-url URL --model MODEL --use
syke setup pi status --check
syke setup pi upgrade
```

---

## Installation Directory Layout (`~/.syke/`)

There is no `data/{user}/` nesting. The physical ownership boundary is:

```text
~/.syke/
├── config.toml              installation configuration
├── spaces.json              optional Space isolation rules (0600)
├── source_selection.json    persisted harness selection
├── onboarding.json          first-run bootstrap receipt
├── workspace/               controller-writable during synthesis (read-only during asks)
│   ├── syke.db              current schema-v3 SQLite memory graph
│   ├── MEMEX.md             current bounded MEMEX projection
│   ├── OPERATING.md         self-learned operating notes (<= 6,000 tokens)
│   ├── adapters/            harness source-reading guides
│   ├── skills/              Syke's own learned skills (*/SKILL.md)
│   ├── memex/spaces/        synced per-Space MEMEX projections
│   └── spaces/<id>/         isolated local_only Space MEMEX projections
├── control/                 host-owned operational evidence & runtime
│   ├── threads.sqlite       persistent interactive chat threads, messages, workers & proposals (0600)
│   ├── sessions/            native Pi ask, thread, worker & synthesis JSONL sessions
│   ├── receipts/            immutable host verdicts per synthesis cycle
│   ├── records/             append-only write-ahead records from `syke record` / `syke_remember`
│   ├── recovery/            pre-synthesis graph recovery snapshots
│   ├── prompts/             versioned launch identity & skill snapshots
│   └── runtime/             writable scratch (`tmp/`, V8 compile cache)
├── mesh/
│   └── peers/               partitioned read-only sibling peer note snapshots (*.md)
├── network/                 denied inside all model tool sandboxes (0700)
│   ├── config.json          relay, viewer, public URL, backup relays
│   ├── keys/                `owner.nsec` (co-admin hosts only) and `device.nsec`
│   ├── devices.json         paired device roster, certs & revocation set
│   ├── pins.json            saved local HTML page metadata & keys (0600)
│   ├── outbox.sqlite        durable encrypted outbox, replay cache & synced page cards
│   └── peer_state.sqlite    partitioned peer cards & anti-echo peer notes
├── pi-agent/                host-managed Pi auth, settings & models.json (denied in sandbox)
├── pi/                      managed local Pi runtime (>= 0.87.1) + `pi_host.mjs` + `syke-tools.mjs`
└── bin/                     stable `node` and `pi` launchers
```

---

## Minimal `config.toml` Example

```toml
user = "your-name"
timezone = "auto"

[synthesis]
thinking_level = "medium"
timeout = 600
first_run_timeout = 1500

[daemon]
interval = 900

[ask]
thinking_level = "high"
timeout = 600
interactive_timeout = 120
max_parallel = 8

[paths.distribution]
extra_skills_dirs = []
```

---

## Additional Environment Variables

These environment variables are not `config.toml` keys but are read by the runtime:

| Env Var | Default | Meaning |
|---|---|---|
| `SYKE_PROVIDER` | — | Per-process provider override |
| `SYKE_WORKSPACE_ROOT` | `~/.syke/workspace` | Override the controller-writable workspace root |
| `SYKE_CONTROL_ROOT` | `~/.syke/control` | Override the host-owned control directory |
| `SYKE_DB` | `~/.syke/workspace/syke.db` | Override the SQLite graph database path directly |
| `SYKE_PI_AGENT_DIR` | `~/.syke/pi-agent` | Override host-managed Pi agent state directory |
| `SYKE_PI_STATE_AUDIT_PATH` | `~/.config/syke/pi-state-audit.log` | Override Pi credential/provider mutation audit log path |
| `SYKE_WEB_PORT` | `8765` | Local loopback web UI TCP port (`127.0.0.1:<port>`) |
| `SYKE_WEB_ENABLED` | `1` | Set to `0` or `false` to disable the daemon's local web UI |
| `SYKE_DISABLE_SANDBOX` | unset | Set to `1`/`true`/`yes` to disable the model-tool sandbox on local writable runs |
| `SYKE_RELAY_URL` | `https://relay.mysyke.com` | Override primary E2EE relay / Blossom HTTPS URL |
| `SYKE_VIEWER_URL` | `https://view.mysyke.com` | Override static viewer base URL |
| `SYKE_PUBLIC_URL` | `https://p.mysyke.com` | Override public snapshot edge base URL |
| `SYKE_NET_DISABLED` | unset | Set to `1` to keep the daemon's `SykeNetRuntime` dormant (zero relay sockets) |

---

## Notes

- Unknown keys in typed sections are ignored with warnings.
- Provider/model/auth state does not live in `config.toml`. Use `syke setup auth`, `syke setup`, or chat approval cards for persisted Pi-native state; override per-process with `SYKE_PROVIDER` or per-command with `--provider`.
- Pi writes native ask, thread, worker, and synthesis sessions directly to `control/sessions/`; Syke does not duplicate them.
- The synthesis recovery point protects only `workspace/syke.db`. If Syke cannot create a recovery point for a large graph DB, synthesis fails closed before handing control to Pi.
- Removed path keys and legacy `[rebuild]`, `[models]`, and `[providers]` sections from older configs are ignored.
