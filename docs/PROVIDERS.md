# Syke providers and runtime control

Ask Syke from your phone or computer what models your provider offers today, and switch to one with a single tap. You can also upgrade Pi whenever you like, and if a change fails its live check, Syke rolls it back on its own.

This page is the reference for providers, the Pi runtime, live model discovery and approved runtime changes.

---

## Fast path

Pick a provider you already trust, activate it, then confirm the resolved runtime:

```bash
syke setup auth set openai --api-key <key> --model gpt-5.6-luna --use
syke setup auth status
```

`syke setup auth set` stores Pi-native credentials and config under `~/.syke/pi-agent/`. Add `--use` to activate that provider after a live probe succeeds.

---

## Unpinned Pi runtime (`>= 0.87.1`)

Syke runs on Pi (`@earendil-works/pi-coding-agent`) installed locally under `~/.syke/pi/` using Node.js 22.19+.

Pi is **unpinned above the minimum floor (`>= 0.87.1`)**: you can upgrade Pi anytime to pick up new provider adapters, auth fixes, or built-in model definitions without waiting for a new Syke release:

```bash
syke setup pi status --check            # show installed Pi version and query npm latest
syke setup pi upgrade                   # stage, smoke-test, and swap to latest
syke setup pi upgrade --version 1.2.0   # or target a specific semver >= 0.87.1
```

How `syke setup pi upgrade` stays safe:

1. **Staged install:** Installs `@earendil-works/pi-coding-agent@<version>` and its matching `typebox` dependency into a temporary staging prefix (`--save-exact --ignore-scripts --no-audit --no-fund`).
2. **Full pre-swap smoke test:** Runs `pi --version` on the staged CLI, imports Pi's ESM entrypoint, verifies all 9 required exports (`SessionManager`, `SettingsManager`, `compact`, `createAgentSessionFromServices`, `createAgentSessionRuntime`, `createAgentSessionServices`, `getAgentDir`, `resolveCliModel`, `ModelRuntime`), and runs an offline `ModelRuntime.create()` check.
3. **Atomic swap + automatic rollback:** Renames `~/.syke/pi` to a timestamped backup before moving the staged install into place, refreshes `~/.syke/bin/pi`, `syke-tools.mjs`, and `pi_host.mjs`, and automatically restores the backup if validation fails.
4. **Automatic reload:** Clears the in-process catalog cache and evicts idle slots across all warm Pi pools so interactive asks and synthesis wakes pick up the new Pi immediately.

---

## Provider resolution order

Syke resolves provider selection in this exact order (`syke/llm/env.py::resolve_provider()`):

1. CLI flag: `--provider <id>`
2. Env var: `SYKE_PROVIDER`
3. Pi settings: `~/.syke/pi-agent/settings.json` `defaultProvider`

Important:

- `--provider` and `SYKE_PROVIDER` are per-process routing overrides.
- The daemon-safe active provider path is persisted Pi-owned state under `~/.syke/pi-agent/`.
- `syke setup`, `syke setup auth set ... --use`, `syke setup auth login ... --use`, `syke setup auth use`, and approved runtime control cards in chat are the supported ways to update persisted active state.

---

## Live `/models` discovery

Pi ships a static provider/model catalog, but providers launch new models continuously. Whenever Syke inspects runtime options (for example through the `syke_runtime` tool in chat), the trusted host queries configured providers' live `/models` endpoints directly (up to 3 configured providers per inspect) and merges the result with Pi's static catalog and custom `models.json` entries:

- **Immediate visibility:** New chat-capable models appear as soon as the provider lists them, sorted by `release_date` or `last_updated` and with context and tool metadata, without waiting for the next Pi release.
- **Auth & dialect aware:** Sends `Authorization: Bearer <token>` for OpenAI-compatible endpoints or `x-api-key` + `anthropic-version: 2023-06-01` for Anthropic-compatible endpoints, using host-side credentials that never enter the tool sandbox.
- **Strict safety bounds:** 5-second timeout, 2 MiB response cap, **same-origin redirect enforcement** (refuses cross-origin redirects so auth headers never leave the configured host), and fail-open offline behavior (falls back cleanly to Pi's cached catalog if unreachable).

---

## Provider matrix and custom clusters

| Provider Class | Example | Notes |
|---|---|---|
| API-key Pi provider | `syke setup auth set openrouter --api-key <key> --model openai/gpt-5.1-codex --use` | Any built-in Pi provider ID (`openai`, `anthropic`, `openrouter`, `zai`, `kimi-coding`, `azure-openai-responses`, etc.). |
| Pi-native OAuth provider | `syke setup auth login openai-codex --use` | Uses Pi's native browser or `--method device-code` flow and stores tokens in `~/.syke/pi-agent/auth.json`. |
| Custom OpenAI- & Anthropic-compatible clusters | `syke setup auth set localproxy --base-url URL --model MODEL --use` | Self-hosted proxies, vLLM, Ollama, LiteLLM, or private inference clusters via `~/.syke/pi-agent/models.json` or chat approval cards. |

### Custom provider dialects (`models.json` and chat cards)

Custom providers in `~/.syke/pi-agent/models.json` (or configured via chat approval cards) support multiple wire dialects via the `api` field:

- `openai-completions`: standard OpenAI `/v1/chat/completions` (default for custom CLI providers)
- `openai-responses`: OpenAI Responses API
- `anthropic-messages`: Anthropic Messages API (`/v1/messages`)

Example `~/.syke/pi-agent/models.json` entry:

```json
{
  "providers": {
    "my-cluster": {
      "baseUrl": "https://inference.internal.example/v1",
      "api": "openai-completions",
      "models": [
        { "id": "llama-3.3-70b-instruct" }
      ]
    }
  }
}
```

---

## Runtime control from chat

In interactive chat (the local loopback Web UI on `127.0.0.1:8765` or a paired phone/tablet/browser PWA over direct 1-hop E2EE `control/action`), Syke exposes a native `syke_runtime` tool:

1. **Secret-free inspection:** Syke can call `syke_runtime(action="inspect")` to see the active provider/model/thinking level, configured providers, merged live `/models` + Pi catalog, and the installed and latest Pi versions. No API key or token ever reaches the model.
2. **Approval cards:** To change anything, Syke creates a typed proposal card rendered inline in chat:
   - `switch_model`: switch active provider, model, and optional `[ask] thinking_level`
   - `configure_provider`: configure a built-in or custom OpenAI/Anthropic-compatible provider (`base_url`, `api`, `model`, optional `thinking_level`, and `needs_api_key: true` when a key is needed)
   - `start_oauth`: launch Pi's native OAuth flow for an OAuth-capable provider
   - `upgrade_pi`: run the staged, smoke-tested Pi runtime upgrade (`latest` or explicit semver)
3. **Human approval gate:** Proposals are validated host-side and **never** take effect until you click **Approve** in the card. Proposals are rejected if they contain secret keys or values in params; instead, `needs_api_key: true` renders a dedicated password input directly inside the host approval card so API keys never enter chat history or model context. Proposals are permitted only in direct interactive threads (blocked in background workers, synthesis wakes, CLI asks, and multi-hop peer delegations).
4. **35-second canary probe & byte-for-byte rollback:** Before committing `switch_model` or `configure_provider`, the host snapshots `auth.json`, `settings.json`, and `models.json` byte-for-byte, writes the candidate state, and runs a 35-second non-tool canary probe (`probe_pi_provider_connection`). If the canary fails or raises, the exact byte snapshot is restored atomically and every known provider secret is scrubbed from error output. On success, idle warm Pi pool slots are evicted immediately.
5. **`base_url` credential-exfiltration guard:** If a proposal changes `base_url` for a provider that already has stored credentials or environment auth, the host enforces `requires_fresh_api_key` and refuses to reuse existing credentials against a different endpoint.
6. **Headless OAuth bridging:** Approving a `start_oauth` card runs Pi's OAuth flow inside a host subprocess and streams `auth_url`, `device_code`, and `prompt_input` states back to the card:
   - For remote/phone sessions, Syke automatically prefers `device-code` when the provider supports it so you don't need a localhost callback on your phone.
   - When a browser redirect URL is used, the card provides a **Copy link** button alongside localhost redirect guidance (*"If your browser says it can't connect to localhost after signing in, copy the full URL from the address bar and paste it below"*), feeding the pasted code/URL securely back to the host process via `oauth_input`.

---

## Auth commands

| Command | What it does |
|---|---|
| `syke setup auth set <provider> ... --use` | Store credentials/config and make that provider active after live probe |
| `syke setup auth login <provider> [--method auto\|browser\|device-code] --use` | Run Pi's native OAuth login flow and activate |
| `syke setup auth use <provider>` | Switch the active provider to an already configured provider |
| `syke setup auth status [--json]` | Show resolved runtime, auth source, model, endpoint, and configured providers |
| `syke setup auth unset <provider>` | Remove stored credentials for provider; clears active provider if removed |

Storage & audit details:

- Credentials live in `~/.syke/pi-agent/auth.json` (mode `0600`).
- Active provider and model live in `~/.syke/pi-agent/settings.json`.
- Provider overrides and custom clusters live in `~/.syke/pi-agent/models.json`.
- Every credential and provider mutation is redacted and audit-logged to `~/.config/syke/pi-state-audit.log` (override with `SYKE_PI_STATE_AUDIT_PATH`).
- Override the Pi agent state directory with `SYKE_PI_AGENT_DIR`.

Source: `syke/pi_state.py`, `syke/llm/pi_install.py`, `syke/llm/pi_catalog.py`, `syke/llm/runtime_control.py`, `syke/cli_support/providers.py`, `syke/llm/env.py`.

---

## Quick setup flows

### API-key provider

```bash
syke setup auth set openai --api-key <key> --model gpt-5.6-luna --use
```

### Pi-native OAuth provider

```bash
syke setup auth login openai-codex --use
```

Pi opens browser login when available and otherwise prints the provider's device flow. On headless or remote terminals, pass `--method device-code`.

### Other providers and custom endpoints

```bash
syke setup auth set openrouter --api-key <key> --model openai/gpt-5.1-codex --use
syke setup auth set zai --api-key <key> --model glm-5 --use
syke setup auth set kimi-coding --api-key <key> --model k2p5 --use
syke setup auth set azure-openai-responses --api-key <key> --endpoint URL --model gpt-5.4-mini --use
syke setup auth set localproxy --base-url URL --model MODEL --use
```

Notes:

- `azure-openai-responses` requires a base URL or resource endpoint before activation.
- Advanced Azure API-version overrides are Pi-native env config, not persisted by Syke.
- Activation is probe-gated and daemon-safe: Syke only commits active state after persisted auth/config is verified with a live Pi request.
