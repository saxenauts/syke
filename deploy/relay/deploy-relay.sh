#!/usr/bin/env bash
# Idempotent bootstrap/reprovision script for syke-relay + isolated syke-caddy on Ubuntu/Debian.
# Safe alongside any existing /etc/caddy/Caddyfile (never touches system caddy.service).
#
# First boot in one line (each value is used only when its file does not exist yet):
#   SYKE_RELAY_DOMAIN=relay.example.com SYKE_ACME_EMAIL=you@example.com \
#   SYKE_OWNER_PUBKEYS=<hex from `syke setup relay id`> \
#   bash deploy-relay.sh /tmp/syke-relay-linux-amd64 /tmp/syke-relay-deploy
set -euo pipefail

BIN_SRC="${1:-/tmp/syke-relay-linux-amd64}"
CFG_SRC_DIR="${2:-/tmp/syke-relay-deploy}"
RELAY_DOMAIN="${SYKE_RELAY_DOMAIN:-}"
RELAY_DOMAIN="${RELAY_DOMAIN#https://}"
RELAY_DOMAIN="${RELAY_DOMAIN#wss://}"
RELAY_DOMAIN="${RELAY_DOMAIN%/}"

OWNER_JSON=""
if [ -n "${SYKE_OWNER_PUBKEYS:-}" ]; then
  IFS=', ' read -r -a OWNER_LIST <<< "${SYKE_OWNER_PUBKEYS}"
  for pk in "${OWNER_LIST[@]}"; do
    [ -z "$pk" ] && continue
    pk="$(printf '%s' "$pk" | tr '[:upper:]' '[:lower:]')"
    if ! [[ "$pk" =~ ^[0-9a-f]{64}$ ]]; then
      echo "SYKE_OWNER_PUBKEYS entry '$pk' is not 64-char hex. Copy it from \`syke setup relay id\`." >&2
      exit 1
    fi
    OWNER_JSON="${OWNER_JSON:+$OWNER_JSON, }\"$pk\""
  done
fi

if [ ! -f "$BIN_SRC" ]; then
  cat >&2 <<EOF
Missing syke-relay binary at: $BIN_SRC
Build it from the repository root with:
  cd deploy/relay && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o "$BIN_SRC" ./cmd/syke-relay
Or pass a custom path:
  $0 /path/to/syke-relay /path/to/deploy/relay
EOF
  exit 1
fi

if [ ! -x /usr/bin/caddy ]; then
  cat >&2 <<'EOF'
Missing Caddy binary at /usr/bin/caddy.
Install Caddy on Ubuntu/Debian before running this script:
  sudo apt-get update
  sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update && sudo apt-get install -y caddy
EOF
  exit 1
fi

sudo groupadd -f syke-public
id -u syke-relay >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin -g syke-public syke-relay
id -u syke-caddy >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin -g syke-public syke-caddy

sudo install -d -m 0750 -o root -g syke-public /etc/syke-relay
sudo install -d -m 0750 -o syke-relay -g syke-public /var/lib/syke-relay /var/lib/syke-relay/db /var/lib/syke-relay/blobs /var/lib/syke-relay/tmp
sudo install -d -m 0750 -o syke-relay -g syke-public /var/www/syke-public
sudo install -d -m 0750 -o syke-caddy -g syke-public /var/lib/syke-caddy /etc/syke-caddy

sudo install -m 0755 -o root -g root "$BIN_SRC" /usr/local/bin/syke-relay.new
sudo mv -f /usr/local/bin/syke-relay.new /usr/local/bin/syke-relay

if ! sudo test -f /etc/syke-relay/Caddyfile; then
  CADDY_SRC="$CFG_SRC_DIR/Caddyfile.example"
  if [ ! -f "$CADDY_SRC" ] && [ -f "$CFG_SRC_DIR/Caddyfile" ]; then
    CADDY_SRC="$CFG_SRC_DIR/Caddyfile"
  fi
  if [ ! -f "$CADDY_SRC" ]; then
    echo "Missing Caddyfile.example in $CFG_SRC_DIR" >&2
    exit 1
  fi
  sudo install -m 0640 -o root -g syke-public "$CADDY_SRC" /etc/syke-relay/Caddyfile
fi

if ! sudo test -f /etc/syke-relay/config.json; then
  sudo install -m 0640 -o root -g syke-public "$CFG_SRC_DIR/config.example.json" /etc/syke-relay/config.json
  if [ -n "$RELAY_DOMAIN" ]; then
    sudo sed -i "s|\"relay_domain\": \"relay.example.com\"|\"relay_domain\": \"$RELAY_DOMAIN\"|" /etc/syke-relay/config.json
  fi
fi

if ! sudo test -f /etc/syke-relay/allowlist.json; then
  if [ -n "$OWNER_JSON" ]; then
    printf '{\n  "owner_pubkeys": [%s],\n  "allowed_pubkeys": []\n}\n' "$OWNER_JSON" \
      | sudo tee /etc/syke-relay/allowlist.json >/dev/null
    sudo chown root:syke-public /etc/syke-relay/allowlist.json
    sudo chmod 0640 /etc/syke-relay/allowlist.json
  else
    sudo install -m 0640 -o root -g syke-public "$CFG_SRC_DIR/allowlist.example.json" /etc/syke-relay/allowlist.json
    echo "Note: allowlist.json has no owner yet. Add your key from \`syke setup relay id\`, then: sudo systemctl reload syke-relay" >&2
  fi
fi

if ! sudo test -f /etc/syke-relay/caddy.env && [ -n "$RELAY_DOMAIN" ] && [ -n "${SYKE_ACME_EMAIL:-}" ]; then
  printf 'SYKE_ACME_EMAIL=%s\nSYKE_RELAY_DOMAIN=%s\n' "$SYKE_ACME_EMAIL" "$RELAY_DOMAIN" \
    | sudo tee /etc/syke-relay/caddy.env >/dev/null
  sudo chown root:syke-public /etc/syke-relay/caddy.env
  sudo chmod 0640 /etc/syke-relay/caddy.env
fi

sudo install -m 0644 -o root -g root "$CFG_SRC_DIR/syke-relay.service" /etc/systemd/system/syke-relay.service
sudo install -m 0644 -o root -g root "$CFG_SRC_DIR/syke-caddy.service" /etc/systemd/system/syke-caddy.service

# Validate isolated Caddyfile BEFORE starting syke-caddy
if sudo test -f /etc/syke-relay/caddy.env; then
  sudo -u syke-caddy bash -c 'set -a; . /etc/syke-relay/caddy.env; set +a; exec /usr/bin/caddy validate --config /etc/syke-relay/Caddyfile --adapter caddyfile'
else
  if sudo grep -q '{\$SYKE_' /etc/syke-relay/Caddyfile; then
    cat >&2 <<'EOF'
/etc/syke-relay/Caddyfile references {$SYKE_*} variables, but /etc/syke-relay/caddy.env does not exist yet.
Re-run this script with SYKE_RELAY_DOMAIN and SYKE_ACME_EMAIL set, or create
/etc/syke-relay/caddy.env (0640 root:syke-public) with:
  SYKE_ACME_EMAIL=you@example.com
  SYKE_RELAY_DOMAIN=relay.example.com
See deploy/relay/README.md for details.
EOF
    exit 1
  fi
  sudo -u syke-caddy /usr/bin/caddy validate --config /etc/syke-relay/Caddyfile --adapter caddyfile
fi

sudo systemctl daemon-reload
sudo systemctl enable --now syke-relay.service
sudo systemctl restart syke-relay.service
sudo systemctl enable --now syke-caddy.service
sudo systemctl restart syke-caddy.service

sleep 1
curl -fsS http://127.0.0.1:3334/healthz
echo ""
if [ -n "${SYKE_EXTRA_SERVICES:-}" ]; then
  read -r -a EXTRA_SERVICES <<< "${SYKE_EXTRA_SERVICES}"
  systemctl is-active syke-relay.service syke-caddy.service "${EXTRA_SERVICES[@]}"
else
  systemctl is-active syke-relay.service syke-caddy.service
fi
