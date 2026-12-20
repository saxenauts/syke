#!/usr/bin/env bash
# Runs on any operator machine (macOS / Linux):
# 1. Checks relay local /healthz, systemd services, and optional public HTTPS /healthz
# 2. Pulls /etc/syke-relay + allowlist-state + /var/www/syke-public snapshot into ~/.syke/backups/relay/
set -euo pipefail
umask 077

RELAY_HOST="${SYKE_RELAY_HOST:-}"
SSH_KEY="${SYKE_RELAY_SSH_KEY:-}"
BACKUP_ROOT="${SYKE_BACKUP_DIR:-$HOME/.syke/backups/relay}"
RELAY_DOMAIN="${SYKE_RELAY_DOMAIN:-}"
EXTRA_SERVICES="${SYKE_EXTRA_SERVICES:-}"
SERVICES_TO_CHECK="syke-relay.service syke-caddy.service${EXTRA_SERVICES:+ $EXTRA_SERVICES}"
MODE="${1:-health}"

if [ -z "$RELAY_HOST" ]; then
  echo "Set SYKE_RELAY_HOST (e.g. export SYKE_RELAY_HOST=ubuntu@relay.example.com)" >&2
  exit 2
fi

ssh_relay() {
  if [ -n "$SSH_KEY" ]; then
    ssh -o BatchMode=yes -o ConnectTimeout=8 -i "$SSH_KEY" "$RELAY_HOST" "$@"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=8 "$RELAY_HOST" "$@"
  fi
}

if [ "$MODE" = "health" ]; then
  HEALTH=$(ssh_relay "curl -fsS http://127.0.0.1:3334/healthz")
  # shellcheck disable=SC2086
  SERVICES=$(ssh_relay "systemctl is-active $SERVICES_TO_CHECK")
  echo "healthz: $HEALTH"
  echo "services: $(printf '%s' "$SERVICES" | tr '\n' ' ')"
  if [ -n "$RELAY_DOMAIN" ]; then
    PUBLIC_HEALTH=$(curl -fsS --max-time 8 "https://${RELAY_DOMAIN}/healthz")
    echo "public_healthz: $PUBLIC_HEALTH"
  fi
  exit 0
fi

if [ "$MODE" = "backup" ]; then
  STAMP=$(date -u +%Y%m%dT%H%M%SZ)
  mkdir -m 0700 -p "$BACKUP_ROOT"
  chmod 0700 "$BACKUP_ROOT"
  ARCHIVE="$BACKUP_ROOT/relay-syke-$STAMP.tar.gz"
  TMP_ARCHIVE="${ARCHIVE}.tmp.$$"
  trap 'rm -f "$TMP_ARCHIVE"' EXIT

  REMOTE_PATHS=$(ssh_relay '
    found=""
    for p in etc/syke-relay var/lib/syke-relay/db/allowlist-state.json var/www/syke-public; do
      if sudo test -e "/$p"; then
        found="${found:+$found }$p"
      fi
    done
    printf "%s" "$found"
  ')
  if [ -z "$REMOTE_PATHS" ]; then
    echo "Error: none of the expected relay paths exist on $RELAY_HOST" >&2
    exit 1
  fi

  ssh_relay "sudo tar -czf - -C / $REMOTE_PATHS" > "$TMP_ARCHIVE"
  chmod 0600 "$TMP_ARCHIVE"
  if ! tar -tzf "$TMP_ARCHIVE" >/dev/null 2>&1; then
    echo "Error: downloaded backup archive failed integrity check (tar -tzf)" >&2
    exit 1
  fi
  mv -f "$TMP_ARCHIVE" "$ARCHIVE"
  trap - EXIT

  # Retain last 30 snapshots (portable across macOS BSD and Linux GNU; no GNU xargs -r)
  COUNT=0
  while IFS= read -r old_file; do
    [ -n "$old_file" ] || continue
    COUNT=$((COUNT + 1))
    if [ "$COUNT" -gt 30 ]; then
      rm -f "$old_file"
    fi
  done < <(ls -1t "$BACKUP_ROOT"/relay-syke-*.tar.gz 2>/dev/null || true)

  echo "Backed up relay config + public edge -> $ARCHIVE ($(du -h "$ARCHIVE" | awk '{print $1}'))"
  exit 0
fi

echo "Usage: $0 [health|backup]" >&2
exit 2
