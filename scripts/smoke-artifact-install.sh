#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ $# -ne 1 ]]; then
  echo "usage: $0 /path/to/syke.whl-or-sdist" >&2
  exit 1
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
ARTIFACT_PATH="$1"

if [[ ! -f "$ARTIFACT_PATH" ]]; then
  echo "artifact not found: $ARTIFACT_PATH" >&2
  exit 1
fi

"$PYTHON_BIN" "$SCRIPT_DIR/check_artifact_contents.py" "$ARTIFACT_PATH"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

VENV_DIR="$TMP_ROOT/venv"
HOME_DIR="$TMP_ROOT/home"
AUTH_JSON="$TMP_ROOT/auth-status.json"
DOCTOR_JSON="$TMP_ROOT/doctor.json"
STATUS_JSON="$TMP_ROOT/status.json"
SETUP_JSON="$TMP_ROOT/setup.json"
SETUP_AGENT_JSON="$TMP_ROOT/setup-agent.json"
SETUP_AGENT_EXIT="$TMP_ROOT/setup-agent.exit"
ORIENT_JSON="$TMP_ROOT/orient.json"
SEARCH_JSON="$TMP_ROOT/search.json"
SCHEMA_ASK_JSON="$TMP_ROOT/schema-ask.json"

mkdir -p "$HOME_DIR"

echo "[smoke] creating isolated environment"
"$PYTHON_BIN" -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip >/dev/null

echo "[smoke] installing built artifact"
"$VENV_DIR/bin/pip" install "$ARTIFACT_PATH" >/dev/null

export HOME="$HOME_DIR"
SYKE_BIN="$VENV_DIR/bin/syke"

# Ensure inline Python checks import the installed wheel, not the checkout.
cd "$TMP_ROOT"

echo "[smoke] basic CLI commands"
"$SYKE_BIN" --version >/dev/null
"$SYKE_BIN" --help >/dev/null
"$SYKE_BIN" setup --help >/dev/null
"$SYKE_BIN" setup web --help >/dev/null
"$SYKE_BIN" _macos-filesystem-probe --help >/dev/null
"$SYKE_BIN" setup auth --help >/dev/null
"$SYKE_BIN" trust doctor --help >/dev/null

echo "[smoke] discovery & schema surfaces"
"$SYKE_BIN" --json >"$ORIENT_JSON"
"$SYKE_BIN" --search "pair phone" --json >"$SEARCH_JSON"
"$SYKE_BIN" --schema ask >"$SCHEMA_ASK_JSON"

echo "[smoke] JSON status surfaces"
"$SYKE_BIN" setup auth status --json >"$AUTH_JSON"
set +e
"$SYKE_BIN" trust doctor --json >"$DOCTOR_JSON"
doctor_exit=$?
set -e
"$SYKE_BIN" trust status --json >"$STATUS_JSON"
"$SYKE_BIN" setup --json >"$SETUP_JSON"

echo "[smoke] agent setup JSON contract"
set +e
"$SYKE_BIN" setup --agent >"$SETUP_AGENT_JSON"
agent_exit=$?
set -e
printf '%s' "$agent_exit" >"$SETUP_AGENT_EXIT"

echo "[smoke] package assets and clean-install behavior"
"$VENV_DIR/bin/python" - "$AUTH_JSON" "$DOCTOR_JSON" "$STATUS_JSON" "$SETUP_JSON" "$SETUP_AGENT_JSON" "$SETUP_AGENT_EXIT" "$doctor_exit" "$ORIENT_JSON" "$SEARCH_JSON" "$SCHEMA_ASK_JSON" <<'PY'
import json
import sys
from importlib.resources import files

(
    auth_path,
    doctor_path,
    status_path,
    setup_path,
    setup_agent_path,
    setup_agent_exit_path,
    doctor_exit_raw,
    orient_path,
    search_path,
    schema_ask_path,
) = sys.argv[1:11]
doctor_exit = int(doctor_exit_raw)

with open(auth_path, encoding="utf-8") as fh:
    auth = json.load(fh)

with open(doctor_path, encoding="utf-8") as fh:
    doctor = json.load(fh)

with open(status_path, encoding="utf-8") as fh:
    status = json.load(fh)

with open(setup_path, encoding="utf-8") as fh:
    setup = json.load(fh)

with open(setup_agent_path, encoding="utf-8") as fh:
    setup_agent = json.load(fh)

with open(setup_agent_exit_path, encoding="utf-8") as fh:
    setup_agent_exit = int(fh.read().strip())

with open(orient_path, encoding="utf-8") as fh:
    orient = json.load(fh)

with open(search_path, encoding="utf-8") as fh:
    search = json.load(fh)

with open(schema_ask_path, encoding="utf-8") as fh:
    schema_ask = json.load(fh)

assert auth["ok"] is True
assert auth["selected_provider"]["id"] is None

assert doctor["ok"] is False
assert doctor_exit == 1
assert "provider" in doctor["checks"]
assert "pi_runtime" in doctor["checks"]

assert status["ok"] is True
assert "daemon" in status
assert "runtime_signals" in status

assert setup["ok"] is True
assert setup["mode"] == "inspect"
assert "daemon" in setup
assert "runtime" in setup

assert setup_agent["status"] in {"needs_runtime", "needs_provider", "complete"}
assert setup_agent["exit_code"] in {0, 1, 2, 3, 4}
assert setup_agent_exit == setup_agent["exit_code"]

assert orient["ok"] is True
assert orient["schema"] == "syke.orientation.v1"
assert "local_url" in orient["data"]["pages"]

assert search["ok"] is True
assert search["matches"], "expected matches from `syke --search`"

assert schema_ask["ok"] is True
assert schema_ask["command"] == "syke ask"

distribution_skill = files("syke.distribution").joinpath("SKILL.md")
assert distribution_skill.is_file(), "missing packaged Syke distribution skill"
skill_text = distribution_skill.read_text(encoding="utf-8")
assert "syke --json" in skill_text
assert "syke page save" in skill_text

sandbox_frame = files("syke").joinpath("viewer_assets", "sandbox", "frame.html")
assert sandbox_frame.is_file(), "missing packaged viewer_assets/sandbox/frame.html"
assert "syke-render" in sandbox_frame.read_text(encoding="utf-8")

from syke.observe.catalog import active_sources

assert active_sources(), "no active harnesses discovered from packaged Observe catalog"
PY

echo "[smoke] artifact install passed"
