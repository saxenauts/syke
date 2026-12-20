#!/usr/bin/env bash
# Agent-friendly Syke bootstrap for a fresh machine.
#
# This script is intentionally non-interactive by default for agent use.
# It installs Syke from the current checkout, runs `setup --agent`, and
# optionally completes provider auth when env vars are set.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$SCRIPT_DIR"

SYKE_BIN="${SYKE_BIN:-syke}"
SYKE_REUSE_EXISTING="${SYKE_REUSE_EXISTING:-0}"

SYKE_PROVIDER="${SYKE_PROVIDER:-}"
SYKE_API_KEY="${SYKE_API_KEY:-}"
SYKE_MODEL="${SYKE_MODEL:-}"
SYKE_BASE_URL="${SYKE_BASE_URL:-}"
SYKE_USER_VALUE="${SYKE_USER:-}"

log() {
  printf '[syke-install] %s\n' "$*"
}

die() {
  printf '[syke-install] ERROR: %s\n' "$*" >&2
  exit 1
}

json_get() {
  local json_file="$1"
  local key="$2"
  python3 - "$json_file" "$key" <<'PY'
import json
import sys

path = sys.argv[1]
key = sys.argv[2]
with open(path, encoding="utf-8") as fh:
    payload = json.load(fh)
value = payload
for part in key.split("."):
    if isinstance(value, dict):
        value = value.get(part)
    else:
        value = None
        break
if value is None:
    print("")
elif isinstance(value, (dict, list)):
    print(json.dumps(value))
else:
    print(str(value))
PY
}

ensure_syke_installed() {
  if [[ "$SYKE_REUSE_EXISTING" == "1" ]] && command -v "$SYKE_BIN" >/dev/null 2>&1; then
    SYKE_BIN="$(command -v "$SYKE_BIN")"
    log "using existing '$SYKE_BIN' on PATH (SYKE_REUSE_EXISTING=1)"
    return
  fi

  if command -v uv >/dev/null 2>&1; then
    log "installing Syke from current checkout via uv tool install"
    uv tool install --force --directory "$REPO_DIR" . >/dev/null
    local uv_bin_dir
    uv_bin_dir="$(uv tool dir --bin)"
    if [[ -x "$uv_bin_dir/syke" ]]; then
      SYKE_BIN="$uv_bin_dir/syke"
      return
    fi
    if command -v syke >/dev/null 2>&1; then
      SYKE_BIN="$(command -v syke)"
      return
    fi
    die "uv installed Syke but no syke executable was found in '$uv_bin_dir'"
  fi

  if command -v pipx >/dev/null 2>&1; then
    log "installing Syke from current checkout via pipx"
    pipx install --force "$REPO_DIR" >/dev/null
    if command -v syke >/dev/null 2>&1; then
      SYKE_BIN="$(command -v syke)"
      return
    fi
    if [[ -x "$HOME/.local/bin/syke" ]]; then
      SYKE_BIN="$HOME/.local/bin/syke"
      return
    fi
    die "pipx installed Syke but no syke executable was found on PATH or in ~/.local/bin"
  fi

  if command -v "$SYKE_BIN" >/dev/null 2>&1; then
    SYKE_BIN="$(command -v "$SYKE_BIN")"
    log "uv/pipx unavailable; falling back to existing '$SYKE_BIN'"
    return
  fi

  die "missing installer: install uv or pipx, or install syke manually first"
}

build_user_args() {
  if [[ -n "$SYKE_USER_VALUE" ]]; then
    printf -- "--user\n%s\n" "$SYKE_USER_VALUE"
  fi
}

run_setup_agent() {
  local out_json="$1"
  local -a cmd
  cmd=("$SYKE_BIN")
  while IFS= read -r line; do
    cmd+=("$line")
  done < <(build_user_args)
  cmd+=("setup" "--agent")

  set +e
  "${cmd[@]}" >"$out_json"
  local code=$?
  set -e
  printf '%s' "$code"
}

configure_provider_from_env() {
  [[ -n "$SYKE_PROVIDER" ]] || return 1
  if [[ -z "$SYKE_API_KEY" && ( -z "$SYKE_BASE_URL" || -z "$SYKE_MODEL" ) ]]; then
    return 1
  fi

  local -a cmd
  cmd=("$SYKE_BIN")
  while IFS= read -r line; do
    cmd+=("$line")
  done < <(build_user_args)
  cmd+=("setup" "auth" "set" "$SYKE_PROVIDER")
  if [[ -n "$SYKE_API_KEY" ]]; then
    cmd+=("--api-key" "$SYKE_API_KEY")
  fi
  cmd+=("--use")
  if [[ -n "$SYKE_MODEL" ]]; then
    cmd+=("--model" "$SYKE_MODEL")
  fi
  if [[ -n "$SYKE_BASE_URL" ]]; then
    cmd+=("--base-url" "$SYKE_BASE_URL")
  fi

  log "configuring provider from environment: $SYKE_PROVIDER"
  "${cmd[@]}" >/dev/null
}

main() {
  ensure_syke_installed

  tmp_dir="$(mktemp -d)"
  trap "rm -rf '$tmp_dir'" EXIT

  local setup_json="$tmp_dir/setup-agent.json"

  local setup_exit
  setup_exit="$(run_setup_agent "$setup_json")"
  local status
  status="$(json_get "$setup_json" "status")"

  log "setup status: ${status:-unknown} (exit=${setup_exit})"

  if [[ "$status" == "needs_runtime" ]]; then
    log "$(json_get "$setup_json" "error")"
    die "runtime missing. Install Node.js 22.19 or newer and rerun."
  fi

  if [[ "$status" == "needs_provider" ]]; then
    local has_any_auth_env=0
    local has_valid_auth_env=0
    if [[ -n "$SYKE_PROVIDER" || -n "$SYKE_API_KEY" || -n "$SYKE_BASE_URL" || -n "$SYKE_MODEL" ]]; then
      has_any_auth_env=1
    fi
    if [[ -n "$SYKE_PROVIDER" ]] && { [[ -n "$SYKE_API_KEY" ]] || { [[ -n "$SYKE_BASE_URL" && -n "$SYKE_MODEL" ]]; }; }; then
      has_valid_auth_env=1
    fi

    if [[ "$has_any_auth_env" == "1" && "$has_valid_auth_env" == "0" ]]; then
      log "Set SYKE_PROVIDER with SYKE_API_KEY (or SYKE_BASE_URL + SYKE_MODEL for a local OpenAI-compatible endpoint) to configure auth non-interactively."
      exit 3
    fi

    if configure_provider_from_env; then
      log "provider configured; rerunning setup --agent"
      setup_exit="$(run_setup_agent "$setup_json")"
      status="$(json_get "$setup_json" "status")"
      log "setup status after auth: ${status:-unknown} (exit=${setup_exit})"
    elif [[ "$has_valid_auth_env" == "1" ]]; then
      log "provider configuration failed for '$SYKE_PROVIDER'. Inspect the auth error above."
      exit 3
    else
      local setup_hint="syke setup --agent"
      log "provider is required but SYKE_PROVIDER/SYKE_API_KEY (or SYKE_BASE_URL + SYKE_MODEL) were not set."
      log "next steps:"
      log "  syke setup auth set <provider> --api-key <KEY> --use"
      log "  # or for a local OpenAI-compatible endpoint:"
      log "  syke setup auth set <provider> --base-url <URL> --model <MODEL> --use"
      log "  $setup_hint"
      exit 3
    fi
  fi

  if [[ "$status" != "complete" ]]; then
    log "setup payload:"
    cat "$setup_json"
    die "setup did not complete"
  fi

  log "$(json_get "$setup_json" "instructions")"
  log "estimated minutes: $(json_get "$setup_json" "estimated_minutes")"
  log "estimate basis files: $(json_get "$setup_json" "total_files")"

  local -a harness_cmd
  harness_cmd=("$SYKE_BIN")
  while IFS= read -r line; do
    harness_cmd+=("$line")
  done < <(build_user_args)
  harness_cmd+=("setup" "harnesses" "--fix" "--json")
  if "${harness_cmd[@]}" >/dev/null 2>&1; then
    log "harnesses synced (SKILL.md + SessionStart/PreToolUse hooks)"
  fi

  log "orient anytime with: syke --json"
  log "done"
}

main "$@"
