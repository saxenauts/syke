# Syke setup guide

Syke is an ambient, always-on harness that learns its own job. Setup comes in two steps. Step 1 runs it on this computer with no account, no server and no relay. Step 2 adds your own encrypted relay so your phone and your other machines can join. This guide covers both, plus Spaces, Pi upgrades and repair, for people and for agents.

Setup makes Syke safe to run on a real machine. It shows what it found and asks before it writes anything. It saves your chosen sources and provider, and leaves the daemon in a state that `syke trust status`, `syke trust doctor` and the local web UI can explain.

## Step 1 — Local: install and run setup

```bash
uv tool install syke    # or: pipx install syke
syke setup
```

For the latest `main` instead of the PyPI release, run `uv tool install git+https://github.com/saxenauts/syke.git`.

Step 1 needs only your own model provider — a subscription login, an API key or a local Ollama or vLLM server. The network layer opens zero sockets until you pair a device or save a page.

`syke setup` inspects first and applies second. It checks the Node and Pi runtime, provider auth and local harnesses, shows the planned actions, and applies them when you confirm.

A healthy first run ends with:

- A provider selected and probe-verified under `~/.syke/pi-agent/`.
- Detected harnesses selected, or skipped on purpose, with adapters written under `~/.syke/workspace/adapters/`.
- `~/.syke/workspace/syke.db` and `~/.syke/workspace/MEMEX.md` initialized.
- Native sessions and receipts under `~/.syke/control/{sessions,receipts}/`.
- The background service running (`launchd` on macOS, user `systemd` on Linux).
- macOS protected-folder access verified, or reported as blocked.
- The local web UI reachable at `http://127.0.0.1:8765/`.

## Keep folders local with Spaces

Set up Spaces before you pair any device, so the walls exist before anything syncs. A Space maps a folder to a name. A `--local` Space never leaves this machine.

```bash
syke setup spaces add work ~/work --name "Work" --local
syke setup spaces list
syke setup spaces check ~/work/repo
syke setup spaces remove work
```

- Spaces live in `~/.syke/spaces.json` (mode `0600`), outside the workspace Syke can write.
- `--local` (also `--local-only`) means files, records, threads and saved pages under that folder never upload to the relay or sync to paired devices. `syke record --share` refuses them, and remote and untrusted tool sandboxes cannot read them. Pages you already saved under that folder become `local_only` too.

## Your first thread

1. Open the local web UI. On Linux this also unlocks the browser session for pairing and other changes.

	```bash
	syke setup web --open
	```

2. In **Ask**, type a question such as "What was I working on yesterday?" The answer streams in. To redirect Syke mid-answer, send another message.

Step 1 ends here. To reach Syke from your phone or another machine, continue with Step 2.

## Step 2 — Self-hosted relay

Your devices talk through a blind relay that sees only ciphertext. The default relay at `https://relay.mysyke.com` accepts only allowlisted keys. It is not an open public relay. To run your own:

1. Print the owner key your relay should allow.

	```bash
	syke setup relay id
	```

2. In `deploy/relay/`, set `SYKE_OWNER_PUBKEYS` to that key and start the relay.

	```bash
	docker compose up -d
	```

3. Point this machine at the relay, then confirm it answers.

	```bash
	syke setup relay use https://relay.example.com
	syke setup relay check
	```

[`deploy/relay/README.md`](../deploy/relay/README.md) covers Fly.io (`fly.toml`) and a systemd install behind Caddy. `syke setup config set-network` sets the viewer URL (`--viewer`), the public snapshot URL (`--public-url`) and backup relays (`--add-backup-relay`, `--clear-backup-relays`). Both `https://` and `wss://` relay URLs work.

## Pair your devices

In the web UI, click **Pair device**, choose **Phone / tablet**, and scan the QR code with your phone's camera. Confirm that both screens show the same 6-digit code. Add the page to your Home Screen, and your phone can now ask, open your pages and approve the changes Syke proposes.

The **Pair device** modal has three tabs:

1. **Phone / tablet** shows a compact `sp2_` QR code (`https://view.mysyke.com/?p=sp2_...`). On iOS and iPadOS Safari, adding the page to the Home Screen keeps `?p=`, so the installed app pairs on first launch.
2. **Another Syke** creates an invite for a second computer.
3. **Other browser** creates a browser-scoped, non-admin pairing link.

Phones, tablets and browsers never receive the owner key. From the CLI:

```bash
# On the machine that already runs Syke:
syke peers pair             # invite for another computer
syke peers pair --browser   # QR code for a phone, tablet or browser

# On the new computer:
syke setup --agent          # or interactive `syke setup`
syke peers join <sp2_...>
```

A second computer receives co-admin authority unless you pass `--no-admin` to `syke peers pair`.

Opening a `https://view.mysyke.com/#page=<id>` link in a desktop browser that is not paired offers a handoff to your local Syke at `http://127.0.0.1:8765/#page=<id>`. An installed phone app checks for a newer verified build and reloads when idle, or shows a `↻` button in the top bar.

## Upgrade Pi and change models from chat

Syke's local Pi runtime (`~/.syke/pi/`) is unpinned above `0.87.1`, so you can upgrade Pi without waiting for a Syke release:

```bash
syke setup pi status --check            # installed Pi vs npm latest
syke setup pi upgrade                   # stage, smoke-test, swap
syke setup pi upgrade --version 1.2.0   # a specific semver >= 0.87.1
```

You can also ask Syke in chat, in the web UI or on your phone, which models your provider offers. Syke proposes a change as a card. Tap **Approve** and Syke tests the change, keeping it only if the test passes. [Providers and runtime control](PROVIDERS.md) has the details.

## Agent mode

Any terminal agent can install and run Syke. The 9 harnesses Syke reads are listed in [PLATFORMS.md](../PLATFORMS.md), and the installing agent does not have to be one of them.

```bash
syke setup --agent
```

`--agent` returns JSON with `status` and exact `next_steps`:

- `needs_runtime`: install Node.js 22.19 or newer, then run the returned command.
- `needs_provider`: present `provider_choices`, then run the matching `auth_options` command.
- `complete`: setup finished.
- `failed`: inspect the returned `error`.

To automate setup:

1. Run `syke setup --agent` and parse `status`.
2. Follow the returned `next_steps`. They keep any `--source` flags you passed.
3. For `needs_provider`, present `provider_choices` and run the selected `auth_options` command. Pi opens the browser or shows a device code. Never ask for API keys in chat or print them.
4. On macOS and Linux, treat a background-service failure as a setup failure.

To bootstrap from a source checkout without prompts:

```bash
bash install_syke.sh
```

Automated runners can pass provider auth through the environment:

```bash
SYKE_PROVIDER=openai \
SYKE_API_KEY=<KEY> \
SYKE_MODEL=gpt-5.6-luna \
bash install_syke.sh
```

## First wake

The first wake stitches your harness history together:

1. Detect the selected harness roots and files.
2. Read event traces in place through the adapter guides.
3. Build one memory graph across harnesses in `~/.syke/workspace/syke.db`.
4. Write `~/.syke/workspace/MEMEX.md`.
5. Keep the native Pi session in `~/.syke/control/sessions/` and write one immutable verdict to `~/.syke/control/receipts/`.

The setup receipt lives at `~/.syke/onboarding.json`. Until real wakes land, the web UI's Graph tab shows its state: `MEMEX is bootstrapping`, `MEMEX bootstrap is waiting`, or `No harness history detected yet`.

## Provider setup

Let interactive `syke setup` guide you, or configure a provider directly:

```bash
syke setup auth set openai --api-key <KEY> --model gpt-5.6-luna --use
syke setup auth login openai-codex --use
syke setup auth set openrouter --api-key <KEY> --model openai/gpt-5.1-codex --use
syke setup auth set azure-openai-responses --api-key <KEY> --endpoint <URL> --model gpt-5.4-mini --use
syke setup auth set localproxy --base-url <URL> --model <MODEL> --use
syke setup auth status
```

Syke resolves the provider in this order: `--provider`, then `SYKE_PROVIDER`, then `~/.syke/pi-agent/settings.json` (`defaultProvider`). The first two override one process. The daemon uses the persisted Pi state under `~/.syke/pi-agent/`.

## Source selection

- Interactive `syke setup` asks which detected harnesses to read.
- Automation may pass repeated `--source` flags to `syke setup` or `syke memex refresh`.
- Selections persist at `~/.syke/source_selection.json`.
- With no selection file, Syke reads every detected source. If the file is corrupt or names an unknown source, Syke reads none.

## What setup writes

Under `~/.syke/`:

- `workspace/{syke.db,MEMEX.md,OPERATING.md,adapters/,skills/,memex/spaces/,spaces/}`
- `control/{threads.sqlite,sessions/,receipts/,records/,recovery/,prompts/,runtime/}`
- `pi-agent/{auth.json,settings.json,models.json}` (host-managed, mode `0600`)
- `network/{config.json,keys/,devices.json,pins.json,outbox.sqlite,peer_state.sqlite}` (mode `0700` or `0600`, denied in sandboxes)
- `mesh/peers/` (read-only peer note snapshots)
- `pi/` and `bin/` (managed Pi `>= 0.87.1` and stable launchers)
- `config.toml`, `spaces.json`, `source_selection.json`, `onboarding.json`

Outside `~/.syke/`:

- `~/.config/syke/daemon.log`
- `~/Library/LaunchAgents/com.syke.daemon.plist` (macOS `launchd`)
- `~/.config/systemd/user/syke-daemon.service` (Linux user `systemd`)

## Upgrade from a pre-v3 database

Schema v3 does not migrate databases from `0.5.10` and earlier. Back up `~/.syke` and let `syke setup` create a clean layout:

```bash
syke setup daemon stop
mv ~/.syke ~/.syke.pre-v3-backup
syke setup
```

## Verify and repair

```bash
syke trust status                 # provider, sources, daemon and IPC
syke setup auth status            # resolved provider, model, auth and endpoint
syke setup daemon status          # process, service, IPC and warm pools
syke setup daemon restart         # restart the daemon and web UI
syke setup pi status --check      # managed Pi version and npm latest
syke setup relay check            # relay reachability
syke setup harnesses --fix        # install or repair adapters, SKILL.md and hooks
syke trust doctor                 # full health check (interactive macOS rechecks folder access)
syke trust doctor --fix --skills  # audit and repair agent skills and harness hooks
```

## Background service by OS

| Platform | Background service | Local web UI (`127.0.0.1:8765`) |
|---|---|---|
| macOS | `launchd` LaunchAgent (`RunAtLoad`, `KeepAlive`). | Serves Ask, Pages, Graph, approval cards and Pair device on loopback. |
| Linux | User `systemd` unit (`Restart=always`). Run `loginctl enable-linger <user>` to keep it running after logout and across boots. | Read-only views open directly. Changes and pairing need the session unlock from `syke setup web --open`, which sets an HttpOnly loopback cookie through `#auth=<session-token>`. |
| Windows (experimental) | WSL2 with systemd is recommended. On native Windows, run the daemon in the foreground with `syke setup daemon run`. | Available while the daemon runs. |

## Permissions and sandbox

Model-invoked tools run inside the strongest sandbox each OS offers.

- **macOS (`seatbelt`).** A deny-default `/usr/bin/sandbox-exec` profile wraps tool workers and shell commands. Pi's host process stays outside it, so it can use provider credentials and write native sessions. Ordinary `$HOME` folders are readable. Writes go only to `workspace/` and `control/runtime/`, or `control/runtime/tmp/` during asks. Tools cannot write `control/{sessions,receipts,records,recovery}` and cannot delete or rename `syke.db`, `-wal` or `-shm`.
- **macOS protected folders.** Desktop, Documents and Downloads need your consent. Setup runs a one-shot `launchd` probe with the exact installed launcher, Python and Node binaries, and Seatbelt profile, so macOS prompts once and Syke verifies access right away. To allow a blocked folder later, use **System Settings > Privacy & Security > Files & Folders**, then run interactive `syke trust doctor`.
- **Linux (`bwrap`, with `restricted_js` fallback).** When Bubblewrap is installed and user namespaces are allowed, tools run in isolated mount, PID and IPC namespaces, with network removed on network-denied runs. Credential directories are masked with empty `tmpfs` and credential files with `/dev/null`. If `bwrap` or user namespaces are unavailable, as in some containers and AppArmor policies, Syke falls back to `restricted_js`.
- **Windows and fallback (`restricted_js`).** A fail-closed Node.js file-tool sandbox. Shell execution is off. Realpath checks block symlinks, NTFS alternate data streams and device paths, and writes stay inside authorized workspace and runtime roots.

Every backend denies credentials (`~/.syke/pi-agent`, `~/.syke/network`, `~/.ssh`, `~/.aws`, `~/.gnupg`, cloud and package-manager tokens, and the credential files of Claude, Codex, Pi and OpenCode), `.env*` files, the privileged daemon socket, the web UI port, and `local_only` Space folders on remote and untrusted runs. [Architecture](ARCHITECTURE.md#sandbox-boundary) lists every path.

## Troubleshooting

- **`needs_runtime` from `syke setup --agent`.** Install Node.js 22.19 or newer, with Zstandard support, and rerun.
- **Provider or auth failures.** Run `syke setup auth status`, then `syke trust doctor`.
- **Relay rejects uploads or pairing (`403`, `restricted`).** Confirm your key is allowlisted on the relay with `syke setup relay id`, or run your own relay and point Syke at it with `syke setup relay use <url>`.
- **Linux web UI asks for session authentication.** Run `syke setup web --open`.
- **Stale skills or hooks in Antigravity, Claude Code or Codex.** Run `syke setup harnesses --fix` or `syke trust doctor --fix --skills`.
- **Empty or old MEMEX.** Run `syke memex refresh`, then `syke memex`.
- **macOS folder reported as blocked.** Allow it under **System Settings > Privacy & Security > Files & Folders**, then run interactive `syke trust doctor`.
- **Warm runtime out of date after a config or Pi change.** Run `syke setup daemon restart`, then check `syke setup daemon status`.

## Related docs

- [README](../README.md)
- [Providers and runtime control](PROVIDERS.md)
- [Config reference](CONFIG_REFERENCE.md)
- [Architecture](ARCHITECTURE.md)
- [Wire protocol (`syke.protocol.v2`)](PROTOCOL.md)
- [Platform support](../PLATFORMS.md)
- [Roadmap](ROADMAP.md)
