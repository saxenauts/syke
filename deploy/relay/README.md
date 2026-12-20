# Self-hosting `syke-relay`

**Do you need this?** Not to start — local Syke runs with zero relay. This is for tech nerds who want their own private encrypted relay so a phone and other machines can sync.

`syke-relay` is the server your Syke machines, phone, and browsers talk through. It never sees plaintext. It runs three things on one domain:

1. A blind Nostr relay (`wss://relay.example.com`) that carries NIP-59 gift-wrapped messages between your devices.
2. A Blossom locker (`/upload`, `/<sha256>`, `/blob/<sha256>`) for encrypted pages from `syke page save` and `syke share`.
3. Public pages (`/public/<slug>`) for snapshots you publish with `syke share --public`, served with a sandbox CSP.

Only keys you allow can write. Your owner key is allowed from the start, and devices you pair get added automatically.

## Quickstart: Docker in about two minutes

You need a server with Docker, ports 80 and 443 open, and a DNS `A` record for `relay.example.com` that points at it.

**1. Print your owner key** on your main Syke machine:

```bash
syke setup relay id
```

It prints a line like `SYKE_OWNER_PUBKEYS=3f9a…` (64 hex characters). The key is public, so pasting it anywhere is safe. On a fresh machine this command also creates the key.

**2. Start the relay** on your server:

```bash
git clone --depth 1 https://github.com/saxenauts/syke.git
cd syke/deploy/relay
cp .env.example .env     # set SYKE_RELAY_DOMAIN, SYKE_ACME_EMAIL, SYKE_OWNER_PUBKEYS
docker compose up -d
```

Caddy gets a Let's Encrypt certificate on first start. Check it with `curl https://relay.example.com/healthz`; `owner_count` should be `1`.

**3. Point Syke at it** on every machine:

```bash
syke setup relay use https://relay.example.com
```

This saves the relay, sets public pages to `https://relay.example.com/public`, then checks that the relay answers and accepts this machine's key. Run `syke setup relay check` any time to repeat the check. Then pair your other devices with `syke peers pair`.

You do not need to host the viewer. The hosted viewer at `https://view.mysyke.com` runs in your browser and works with any HTTPS relay, because each page link and pairing invite names the relay to fetch from.

## Fly.io

Run these from `deploy/relay` with `flyctl` installed:

```bash
fly launch --no-deploy --copy-config --name <your-app>
fly volumes create syke_relay_data --size 1
fly secrets set SYKE_RELAY_DOMAIN=<your-app>.fly.dev SYKE_OWNER_PUBKEYS=<hex from syke setup relay id>
fly deploy
fly scale count 1
syke setup relay use https://<your-app>.fly.dev
```

`fly.toml` mounts the volume at `/data`, health-checks `/healthz`, and keeps one machine running so WebSockets stay open. Keep exactly one machine: the relay stores its data in a single local database on that volume.

Other container hosts work the same way. Set `SYKE_OWNER_PUBKEYS` and `SYKE_RELAY_DOMAIN`, mount a volume at `/data`, and terminate TLS in front of port `3334`. The relay listens on `PORT` when the host sets it, as Railway does.

## Bare metal with systemd

`deploy-relay.sh` installs the binary, a dedicated `syke-caddy` service, and hardened systemd units on Ubuntu or Debian. It never touches an existing `/etc/caddy/Caddyfile`. It needs Caddy at `/usr/bin/caddy` and Go 1.26 or newer on your build machine.

Build a static Linux binary and copy it with the deploy files:

```bash
cd deploy/relay
GOTOOLCHAIN=local go test -race ./...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o /tmp/syke-relay-linux-amd64 ./cmd/syke-relay
scp /tmp/syke-relay-linux-amd64 user@your-vps:/tmp/syke-relay-linux-amd64
scp -r . user@your-vps:/tmp/syke-relay-deploy
```

On the server, run the script once with your three values:

```bash
SYKE_RELAY_DOMAIN=relay.example.com \
SYKE_ACME_EMAIL=you@example.com \
SYKE_OWNER_PUBKEYS=<hex from syke setup relay id> \
bash /tmp/syke-relay-deploy/deploy-relay.sh /tmp/syke-relay-linux-amd64 /tmp/syke-relay-deploy
```

On first run it writes `/etc/syke-relay/config.json`, `allowlist.json`, and `caddy.env` from those values. Later runs keep your existing files and only upgrade the binary and units. After you edit `/etc/syke-relay/allowlist.json`, reload without downtime with `sudo systemctl reload syke-relay`.

> **Cloudflare:** set the relay record to DNS only (grey cloud). WebSockets then reach Caddy directly, and Caddy can complete its ACME challenge.

## Configuration

Environment variables override `config.json`. The container needs only the first two.

| Variable | Meaning |
| --- | --- |
| `SYKE_OWNER_PUBKEYS` | Comma-separated 64-hex owner keys from `syke setup relay id`. Merged with `owner_pubkeys` in `config.json` and `allowlist.json`. |
| `SYKE_RELAY_DOMAIN` | Public hostname, such as `relay.example.com`. NIP-42 AUTH checks clients against it. A pasted `https://` URL also works. |
| `SYKE_DATA_DIR` | Base directory for the database, blobs, public pages, and `allowlist.json`. The image sets `/data`. |
| `SYKE_RELAY_LISTEN` | Listen address, such as `0.0.0.0:3334`. |
| `PORT` | Listen on `0.0.0.0:$PORT` when `SYKE_RELAY_LISTEN` is unset. |

With no owner key configured, the relay still starts but logs `NO OWNER PUBKEYS CONFIGURED` and rejects every write. `/healthz` reports `owner_count: 0` in that state.

## How the allowlist works after you pair

Two lists decide who can write.

- **Owners** come from `SYKE_OWNER_PUBKEYS` and `owner_pubkeys` in `allowlist.json`. Owners can always write. Only an owner key can change the device list.
- **Devices** start as `allowed_pubkeys` in `allowlist.json`, which is usually empty. The first time you pair, your owner key publishes a signed device list (a Nostr `kind:30000` event tagged `syke-allowlist`). From then on that list replaces `allowed_pubkeys` completely.

The relay keeps the latest device list in `<data>/db/allowlist-state.json`, so it survives restarts. It ignores any list older than the current one. When you run `syke peers revoke`, the new list drops the device, and a static `allowed_pubkeys` entry cannot bring it back.

After the first pairing you never edit `allowlist.json` for devices. You only touch owner keys, and only when you change owners.

Pairing itself works before a device is enrolled. The relay accepts a pairing request when either side is allowed, rate-limited per key.

## Public pages

`syke share --public --slug <name>` publishes to `https://relay.example.com/public/<name>`. Each page gets a sandboxed CSP with no network access, `nosniff`, and `noindex`.

To serve public pages from a second domain instead, uncomment the `SYKE_PUBLIC_DOMAIN` block in `Caddyfile.example` and run `syke setup relay use https://relay.example.com --public-url https://p.example.com`.

## Health checks and backups

`ops/backup-and-watch.sh` runs from any operator workstation. It checks relay health or pulls timestamped backups of `/etc/syke-relay`, the device list, and `/var/www/syke-public` into `~/.syke/backups/relay/`, keeping the latest 30:

```bash
export SYKE_RELAY_HOST=ubuntu@relay.example.com
export SYKE_RELAY_DOMAIN=relay.example.com
bash deploy/relay/ops/backup-and-watch.sh health
bash deploy/relay/ops/backup-and-watch.sh backup
```

For Docker, back up the `relay-data` volume instead.

## Self-hosting the viewer (optional)

`viewer/` is a static web app with no build step. Host it only if you want your own viewer domain:

- **GitHub Pages:** fork the repository and enable Pages with GitHub Actions as the source. Set the repository variable `VIEWER_CNAME` for a custom domain.
- **Same server:** copy `viewer/` to `/var/www/syke-viewer`, set `SYKE_VIEWER_DOMAIN`, uncomment the viewer block in the Caddyfile, and run `syke setup relay use https://relay.example.com --viewer https://view.example.com`.
