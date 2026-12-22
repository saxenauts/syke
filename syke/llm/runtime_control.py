"""Host-side runtime inspection, proposal validation, and safe execution engine.

Provides secret-free runtime visibility, strict proposal validation, atomic
snapshot/rollback around provider/model mutations with canary verification,
staged Pi runtime upgrades, and interactive OAuth login bridging.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from syke import config as syke_config
from syke import config_file
from syke.cli_support.providers import describe_provider, resolve_source
from syke.config_file import THINKING_LEVELS
from syke.llm import pi_install
from syke.llm.env import resolve_provider
from syke.llm.pi_catalog import (
    PiProviderCatalogEntry,
    get_pi_provider_catalog,
    invalidate_pi_catalog_cache,
    probe_pi_provider_connection,
)
from syke.llm.pi_install import (
    PI_MIN_VERSION,
    PI_PACKAGE_VERSION,
    _version_tuple,
    check_pi_updates,
    ensure_node_binary,
    get_installed_pi_version,
    upgrade_pi_runtime,
)
from syke.pi_state import (
    build_pi_agent_env,
    get_credential,
    get_default_model,
    get_default_provider,
    get_pi_agent_dir,
    get_provider_base_url,
    get_provider_override,
    list_credential_providers,
    load_pi_models,
    set_api_key,
    set_default_provider_and_model,
    upsert_provider_override,
)
from syke.runtime.child_env import PROVIDER_HOST_ENV_ALLOWLIST, build_child_process_env
from syke.runtime.pool import get_runtime_pools

logger = logging.getLogger(__name__)

VALID_PROPOSAL_ACTIONS = frozenset(
    {"switch_model", "configure_provider", "start_oauth", "upgrade_pi", "update_config"}
)

CONFIG_UPDATE_SPECS: dict[str, dict[str, Any]] = {
    "ask.interactive_timeout": {
        "section": "ask",
        "key": "interactive_timeout",
        "type": "int",
        "min": 30,
        "max": 1800,
        "attr": "INTERACTIVE_ASK_TIMEOUT",
        "unit": "s",
    },
    "ask.timeout": {
        "section": "ask",
        "key": "timeout",
        "type": "int",
        "min": 60,
        "max": 3600,
        "attr": "ASK_TIMEOUT",
        "unit": "s",
    },
    "ask.thinking_level": {
        "section": "ask",
        "key": "thinking_level",
        "type": "thinking",
        "attr": "ASK_THINKING_LEVEL",
        "unit": "",
    },
    "ask.max_parallel": {
        "section": "ask",
        "key": "max_parallel",
        "type": "int",
        "min": 0,
        "max": 32,
        "attr": "ASK_MAX_PARALLEL",
        "unit": "",
    },
    "synthesis.thinking_level": {
        "section": "synthesis",
        "key": "thinking_level",
        "type": "thinking",
        "attr": "SYNC_THINKING_LEVEL",
        "unit": "",
    },
    "synthesis.timeout": {
        "section": "synthesis",
        "key": "timeout",
        "type": "int",
        "min": 60,
        "max": 3600,
        "attr": "SYNC_TIMEOUT",
        "unit": "s",
    },
    "daemon.interval": {
        "section": "daemon",
        "key": "interval",
        "type": "int",
        "min": 60,
        "max": 86400,
        "attr": "DAEMON_INTERVAL",
        "unit": "s",
    },
    "budget.monthly_usd": {
        "section": "budget",
        "key": "monthly_usd",
        "type": "float",
        "min": 0.0,
        "max": 100000.0,
        "attr": "MONTHLY_BUDGET_USD",
        "unit": " USD/mo",
    },
    "budget.period_start": {
        "section": "budget",
        "key": "period_start",
        "type": "iso_or_empty",
        "attr": "BUDGET_PERIOD_START",
        "unit": "",
    },
}

PROPOSAL_TTL_S = 900.0

_PROVIDER_SLUG_RE = re.compile(r"\A[a-zA-Z0-9._-]{1,64}\Z")
_API_SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
_TARGET_VERSION_RE = re.compile(r"\A(?:latest|\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\Z")
_VALID_OAUTH_METHODS = frozenset({"auto", "browser", "device-code"})
_OAUTH_EVENT_PREFIX = "SYKE_OAUTH_EVENT:"
_DEFAULT_OAUTH_TIMEOUT_S = 300.0
_CANARY_TIMEOUT_S = 35
_AGENT_SNAPSHOT_FILES = ("auth.json", "settings.json", "models.json")
_PRIVATE_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR
_PRIVATE_DIR_MODE = stat.S_IRWXU

_SECRET_PARAM_ERROR = (
    "Do not pass API keys or secrets in proposals; set needs_api_key=true "
    "so the user enters it directly into the host approval card."
)

_SECRET_EXACT_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "secret",
        "password",
        "authorization",
        "proxy_authorization",
        "cookie",
        "bearer",
        "access_token",
        "refresh_token",
        "auth_token",
        "client_secret",
        "headers",
    }
)

_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+)\S+")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{8,}")
_AIZA_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}")
_GSK_KEY_RE = re.compile(r"\bgsk_[0-9A-Za-z_-]{10,}")
_XAI_KEY_RE = re.compile(r"\bxai-[0-9A-Za-z_-]{10,}")
_GH_TOKEN_RE = re.compile(r"\bgh[pousr]_[0-9A-Za-z_]{10,}")
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(x-api-key|authorization)(\s*[:=]\s*)(?:(?:bearer|basic)\s+)?\S+"
)
_QUERY_SECRET_RE = re.compile(r"(?i)\b(api_key|apikey|key|token|secret|password|code)=[^&\s\"']+")

_OAUTH_LOGIN_NODE_SCRIPT = """
import { createInterface } from "node:readline";
import { stdin, stdout } from "node:process";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";

const provider = process.env.SYKE_PI_LOGIN_PROVIDER;
const requestedMethod = process.env.SYKE_PI_LOGIN_METHOD ?? "auto";
const preferDeviceCode = process.env.SYKE_PI_PREFER_DEVICE_CODE === "1";
if (!provider) {
  throw new Error("Missing SYKE_PI_LOGIN_PROVIDER");
}

const emit = (payload) => {
  stdout.write(`SYKE_OAUTH_EVENT:${JSON.stringify(payload)}\\n`);
};

const normalizeMethod = (value) => String(value).replaceAll("-", "_");

const rl = createInterface({ input: stdin, terminal: false });
const bufferedLines = [];
const waiters = [];
let stdinClosed = false;

rl.on("line", (line) => {
  if (waiters.length > 0) {
    const next = waiters.shift();
    next.resolve(line);
  } else {
    bufferedLines.push(line);
  }
});

rl.on("close", () => {
  stdinClosed = true;
  while (waiters.length > 0) {
    const next = waiters.shift();
    next.resolve("");
  }
});

const readLine = (signal) => {
  if (signal?.aborted) return Promise.resolve("");
  if (bufferedLines.length > 0) return Promise.resolve(bufferedLines.shift());
  if (stdinClosed) return Promise.resolve("");
  return new Promise((resolve) => {
    const waiter = { resolve: null };
    const onAbort = () => {
      const idx = waiters.indexOf(waiter);
      if (idx !== -1) waiters.splice(idx, 1);
      resolve("");
    };
    waiter.resolve = (val) => {
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve(val);
    };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    waiters.push(waiter);
  });
};

try {
  const runtime = await ModelRuntime.create({
    allowModelNetwork: false,
    refreshOnCreate: false,
  });
  const interaction = {
    notify: (event) => {
      if (!event || typeof event !== "object") return;
      if (event.type === "auth_url") {
        emit({
          type: "auth_url",
          url: event.url ?? "",
          instructions: event.instructions ?? "",
        });
      } else if (event.type === "device_code") {
        emit({
          type: "device_code",
          url: event.verificationUri ?? "",
          code: event.userCode ?? "",
          instructions:
            event.verificationUri && event.userCode
              ? `Open ${event.verificationUri} and enter code ${event.userCode}`
              : "",
        });
      } else if (event.type === "info" || event.type === "progress") {
        emit({
          type: "info",
          message: event.message ?? "",
          links: Array.isArray(event.links) ? event.links : [],
        });
      }
    },
    prompt: async (prompt) => {
      if (prompt.type === "select") {
        if (!Array.isArray(prompt.options) || prompt.options.length === 0) {
          throw new Error("Pi offered no login methods");
        }
        if (requestedMethod === "auto") {
          if (preferDeviceCode) {
            const deviceOpt = prompt.options.find(
              (option) => normalizeMethod(option.id) === "device_code",
            );
            if (deviceOpt) return deviceOpt.id;
          }
          return prompt.options[0].id;
        }
        const requested = normalizeMethod(requestedMethod);
        const selected = prompt.options.find(
          (option) => normalizeMethod(option.id) === requested,
        );
        if (!selected) {
          const supported = prompt.options.map((option) => option.id).join(", ");
          throw new Error(
            `Pi does not offer ${requestedMethod} login here (supported: ${supported})`,
          );
        }
        return selected.id;
      }
      emit({
        type: "prompt_input",
        prompt_type: prompt.type ?? "text",
        message: prompt.message ?? "Paste the authorization code or callback URL",
        placeholder: prompt.placeholder ?? "",
      });
      return await readLine(prompt.signal);
    },
  };
  await runtime.login(provider, "oauth", interaction);
  emit({ type: "done", provider });
} catch (err) {
  emit({ type: "error", message: String(err?.message || err) });
  process.exitCode = 1;
} finally {
  rl.close();
}
"""


# ---------------------------------------------------------------------------
# Secret hygiene & input validation helpers
# ---------------------------------------------------------------------------


def _is_secret_param_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in {"needs_api_key", "requires_fresh_api_key"}:
        return False
    if normalized in _SECRET_EXACT_KEYS:
        return True
    return (
        normalized.endswith("_api_key")
        or normalized.endswith("_apikey")
        or normalized.endswith("_token")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
    )


def _has_non_empty_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple, set)):
        return len(value) > 0
    return True


def _reject_secrets_in_params(obj: Any) -> None:
    if isinstance(obj, dict):
        for raw_key, value in obj.items():
            norm = str(raw_key).strip().lower().replace("-", "_")
            if norm in {"needs_api_key", "requires_fresh_api_key"}:
                if value is not None and not isinstance(value, bool):
                    raise ValueError(f"{norm} must be a boolean")
                continue
            if _is_secret_param_key(str(raw_key)) and _has_non_empty_value(value):
                raise ValueError(_SECRET_PARAM_ERROR)
            _reject_secrets_in_params(value)
    elif isinstance(obj, list):
        for item in obj:
            _reject_secrets_in_params(item)


def _strip_url_credentials(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    try:
        parsed = urlparse(raw)
        if (
            parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and "?" not in raw
            and "#" not in raw
        ):
            return raw
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return urlunparse(parsed._replace(netloc=netloc, query="", fragment=""))
    except ValueError:
        return raw


def _normalize_base_url_for_compare(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    stripped = _strip_url_credentials(url.strip()) or url.strip()
    return stripped.rstrip("/")


def _sanitize_error(
    text: str,
    *,
    secret: str | None = None,
    secrets: Iterable[str | None] | str | None = None,
) -> str:
    cleaned = str(text or "").strip()
    secret_values: list[str] = []
    if isinstance(secret, str) and secret.strip():
        secret_values.append(secret.strip())
    if isinstance(secrets, str):
        if secrets.strip():
            secret_values.append(secrets.strip())
    elif secrets is not None:
        for item in secrets:
            if isinstance(item, str) and item.strip():
                secret_values.append(item.strip())
    for sec in sorted(set(secret_values), key=len, reverse=True):
        if sec:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    cleaned = _HEADER_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SK_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _AIZA_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _GSK_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _XAI_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _GH_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1=[REDACTED]", cleaned)
    return cleaned[:500]


def _collect_provider_secrets(
    provider_id: str,
    *,
    extra: Iterable[str | None] = (),
) -> list[str]:
    """Gather known secrets for a provider so error messages never leak them."""
    collected: list[str] = []
    for item in extra:
        if isinstance(item, str) and item.strip():
            collected.append(item.strip())

    cred = get_credential(provider_id)
    if isinstance(cred, dict):
        for field_name in ("key", "access", "refresh", "token", "api_key"):
            val = cred.get(field_name)
            if isinstance(val, str) and val.strip() and val.strip().lower() != "local":
                collected.append(val.strip())

    ov = get_provider_override(provider_id)
    if isinstance(ov, dict):
        ov_key = ov.get("apiKey")
        if (
            isinstance(ov_key, str)
            and ov_key.strip()
            and ov_key.strip().lower() not in {"local", "none", "dummy"}
            and len(ov_key.strip()) >= 6
        ):
            collected.append(ov_key.strip())
        ov_headers = ov.get("headers")
        if isinstance(ov_headers, dict):
            for h_key, h_val in ov_headers.items():
                if not isinstance(h_val, str) or not h_val.strip():
                    continue
                hk_norm = str(h_key).strip().lower()
                if any(
                    tok in hk_norm for tok in ("auth", "key", "token", "secret", "cookie", "pass")
                ):
                    collected.append(h_val.strip())

    allowlist = PROVIDER_HOST_ENV_ALLOWLIST.get(provider_id, frozenset())
    for env_key in allowlist:
        if env_key.endswith("_KEY") or env_key.endswith("_TOKEN"):
            env_val = os.environ.get(env_key, "").strip()
            if env_val:
                collected.append(env_val)

    return collected


def _validate_provider_slug(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Provider is required")
    provider = raw.strip()
    if not _PROVIDER_SLUG_RE.match(provider):
        raise ValueError(f"Invalid provider identifier: {provider!r}")
    return provider


def _validate_model_id(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Model ID is required")
    model = raw.strip()
    if len(model) > 128 or any(ord(ch) < 32 for ch in model):
        raise ValueError("Invalid model ID (must be 1..128 printable characters)")
    return model


def _validate_base_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("base_url must be a non-empty http:// or https:// URL")
    url = raw.strip()
    if len(url) > 512 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("Invalid base_url")
    if not url.startswith(("http://", "https://")):
        raise ValueError("base_url must start with http:// or https://")
    parsed = urlparse(url)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("base_url must include a valid hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Do not embed credentials in base_url")
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        raise ValueError("base_url must not contain query parameters or fragments")
    return url


def _validate_thinking_level(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"thinking_level must be one of: {', '.join(THINKING_LEVELS)}")
    level = raw.strip().lower()
    if level not in THINKING_LEVELS:
        raise ValueError(
            f"Invalid thinking_level {raw!r}; expected one of: {', '.join(THINKING_LEVELS)}"
        )
    return level


# ---------------------------------------------------------------------------
# Runtime inspection (100% secret-free)
# ---------------------------------------------------------------------------


def _custom_model_ids(override: dict[str, Any] | None) -> list[str]:
    if not isinstance(override, dict):
        return []
    raw_models = override.get("models")
    if not isinstance(raw_models, list):
        return []
    ids: list[str] = []
    for item in raw_models:
        if isinstance(item, dict):
            model_id = item.get("id")
            if isinstance(model_id, str) and model_id.strip():
                ids.append(model_id.strip())
        elif isinstance(item, str) and item.strip():
            ids.append(item.strip())
    return sorted(set(ids))


def _has_env_auth_for_provider(provider_id: str) -> bool:
    allowlist = PROVIDER_HOST_ENV_ALLOWLIST.get(provider_id, frozenset())
    for key in allowlist:
        if (key.endswith("_KEY") or key.endswith("_TOKEN")) and os.environ.get(key):
            return True
    return False


def _classify_provider_auth_type(
    provider_id: str,
    catalog_entry: PiProviderCatalogEntry | None = None,
    override: dict[str, Any] | None = None,
) -> str:
    cred = get_credential(provider_id)
    if isinstance(cred, dict):
        ctype = cred.get("type")
        if ctype == "oauth":
            return "oauth"
        if ctype == "api_key":
            return "api_key"

    ov = override if override is not None else get_provider_override(provider_id)
    if isinstance(ov, dict) and (ov.get("apiKey") or ov.get("headers") or ov.get("authHeader")):
        return "api_key"

    if _has_env_auth_for_provider(provider_id):
        return "env"
    if catalog_entry is not None and catalog_entry.available_models:
        return "env"
    return "none"


def _read_live_thinking_levels() -> tuple[str, str]:
    cfg_path = config_file.CONFIG_PATH
    ask_level = syke_config._read_ask_thinking_level(cfg_path)
    synth_cfg: str | None = None
    if cfg_path.is_file():
        try:
            with open(cfg_path, "rb") as handle:
                raw = tomllib.load(handle)
            section = raw.get("synthesis")
            if isinstance(section, dict):
                val = section.get("thinking_level")
                if isinstance(val, str) and val in THINKING_LEVELS:
                    synth_cfg = val
        except (OSError, tomllib.TOMLDecodeError):
            pass
    synth_env = os.getenv("SYKE_SYNC_THINKING_LEVEL")
    synth_level = synth_env or synth_cfg or syke_config.SYNC_THINKING_LEVEL
    if synth_level not in THINKING_LEVELS:
        synth_level = "medium"
    return ask_level, synth_level


_LIVE_MODELS_TIMEOUT_S = 5.0
_LIVE_MODELS_MAX_BYTES = 2 * 1024 * 1024
_LIVE_MODELS_MAX_PROVIDERS = 3
_LIVE_NON_CHAT_TYPES = frozenset(
    {"embedding", "embeddings", "audio", "tts", "stt", "transcription", "image", "video", "rerank"}
)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse cross-origin redirects so auth headers never leave the configured host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_parsed = urlparse(req.full_url)
        new_parsed = urlparse(newurl)
        if (
            old_parsed.scheme.lower() != new_parsed.scheme.lower()
            or (old_parsed.hostname or "").lower() != (new_parsed.hostname or "").lower()
            or old_parsed.port != new_parsed.port
        ):
            raise urllib.error.HTTPError(
                newurl,
                code,
                "Refused cross-origin redirect during live model discovery",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _resolve_provider_live_token(
    provider_id: str,
    override: dict[str, Any] | None = None,
) -> str | None:
    """Resolve host-side auth token for live `/models` discovery (never exposed)."""
    cred = get_credential(provider_id)
    if isinstance(cred, dict):
        for field_name in ("key", "access", "accessToken", "token"):
            val = cred.get(field_name)
            if isinstance(val, str) and val.strip():
                return val.strip()

    ov = override if override is not None else get_provider_override(provider_id)
    if isinstance(ov, dict):
        ov_key = ov.get("apiKey")
        if isinstance(ov_key, str) and ov_key.strip():
            # Pi models.json allows literal keys or ENV_VAR names; resolve env if matched.
            candidate = ov_key.strip()
            env_val = os.environ.get(candidate)
            return env_val.strip() if env_val and env_val.strip() else candidate

    allowlist = PROVIDER_HOST_ENV_ALLOWLIST.get(provider_id, frozenset())
    for env_key in sorted(allowlist):
        if env_key.endswith("_KEY") or env_key.endswith("_TOKEN"):
            val = os.environ.get(env_key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _is_chat_capable_live_model(item: dict[str, Any]) -> bool:
    raw_type = str(item.get("type") or "").strip().lower()
    if raw_type in _LIVE_NON_CHAT_TYPES:
        return False
    if raw_type == "decision":
        return False
    if raw_type == "chat":
        return True
    mid = str(item.get("id") or "").strip().lower()
    if any(
        marker in mid
        for marker in (
            "embedding",
            "-embed",
            "whisper",
            "-tts",
            "-transcribe",
            "dall-e",
            "imagen",
            "veo-",
            "seedance",
            "seedream",
        )
    ):
        return False
    return True


def _fetch_live_provider_models(
    provider_id: str,
    *,
    base_url: str | None,
    override: dict[str, Any] | None = None,
    timeout_s: float = _LIVE_MODELS_TIMEOUT_S,
) -> dict[str, Any]:
    """Query a configured provider's live `/models` endpoint (host-side, secret-free output)."""
    clean_base = _strip_url_credentials(base_url)
    if not clean_base:
        return {"ok": False, "error": "No base URL available for live model query"}
    parsed = urlparse(clean_base)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return {"ok": False, "error": "Unsupported base URL scheme for live model query"}

    models_url = clean_base.rstrip("/")
    if not models_url.endswith("/models"):
        models_url = f"{models_url}/models"

    token = _resolve_provider_live_token(provider_id, override=override)
    secrets_to_scrub = [token] if token else []
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "syke-runtime-inspect",
    }
    api_hint = str((override or {}).get("api") or "").strip().lower()
    is_anthropic = (
        "anthropic" in provider_id.lower()
        or "anthropic" in api_hint
        or "anthropic.com" in (parsed.hostname or "").lower()
    )
    if token:
        if is_anthropic:
            headers["x-api-key"] = token
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {token}"

    opener = urllib.request.build_opener(_SameOriginRedirectHandler)
    req = urllib.request.Request(models_url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read(_LIVE_MODELS_MAX_BYTES + 1)
            if len(raw_bytes) > _LIVE_MODELS_MAX_BYTES:
                return {
                    "ok": False,
                    "endpoint": models_url,
                    "error": "Live /models payload too large",
                }
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception as exc:
        return {
            "ok": False,
            "endpoint": models_url,
            "error": _sanitize_error(str(exc), secrets=secrets_to_scrub),
        }

    raw_items: Any = None
    if isinstance(payload, dict):
        raw_items = payload.get("data")
        if not isinstance(raw_items, list):
            raw_items = payload.get("models")
    elif isinstance(payload, list):
        raw_items = payload

    if not isinstance(raw_items, list):
        return {
            "ok": False,
            "endpoint": models_url,
            "error": "Unexpected /models response format",
        }

    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("name")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        mid = raw_id.strip()
        if mid in seen_ids:
            continue
        seen_ids.add(mid)

        limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        reasoning_cap = caps.get("reasoning") if isinstance(caps.get("reasoning"), dict) else {}
        tools_cap = caps.get("tools") if isinstance(caps.get("tools"), dict) else {}

        ctx_window = (
            limit.get("context")
            or item.get("context_window")
            or item.get("context_length")
            or item.get("input_token_limit")
        )
        max_out = limit.get("output") or item.get("max_output_tokens")
        release_date = (
            str(item.get("release_date")).strip()
            if isinstance(item.get("release_date"), str) and item.get("release_date").strip()
            else None
        )
        last_updated = (
            str(item.get("last_updated")).strip()
            if isinstance(item.get("last_updated"), str) and item.get("last_updated").strip()
            else None
        )
        display_name = (
            str(item.get("name")).strip()
            if isinstance(item.get("name"), str) and item.get("name").strip()
            else None
        )
        model_type = (
            str(item.get("type")).strip().lower()
            if isinstance(item.get("type"), str) and item.get("type").strip()
            else None
        )
        desc_raw = item.get("description")
        description = (
            " ".join(str(desc_raw).split()).strip()[:160]
            if isinstance(desc_raw, str) and desc_raw.strip()
            else None
        )
        chat_capable = _is_chat_capable_live_model(item)

        entry_out: dict[str, Any] = {
            "id": mid,
            "chat": chat_capable,
        }
        if display_name and display_name != mid:
            entry_out["name"] = display_name
        if release_date:
            entry_out["release_date"] = release_date
        if last_updated and last_updated != release_date:
            entry_out["last_updated"] = last_updated
        if model_type:
            entry_out["type"] = model_type
        if isinstance(ctx_window, int) and ctx_window > 0:
            entry_out["context_window"] = ctx_window
        if isinstance(max_out, int) and max_out > 0:
            entry_out["max_output"] = max_out
        if "supported" in reasoning_cap:
            entry_out["reasoning"] = bool(reasoning_cap.get("supported"))
        if "supported" in tools_cap:
            entry_out["tools"] = bool(tools_cap.get("supported"))
        if description:
            entry_out["description"] = description
        entries.append(entry_out)

    # Sort newest-released chat models first, then non-chat models alphabetically.
    chat_entries = [e for e in entries if e.get("chat")]
    other_entries = sorted(
        (e for e in entries if not e.get("chat")),
        key=lambda e: e["id"].lower(),
    )
    chat_entries.sort(
        key=lambda e: (str(e.get("last_updated") or e.get("release_date") or ""), e["id"].lower()),
        reverse=True,
    )
    sorted_entries = chat_entries + other_entries

    return {
        "ok": True,
        "endpoint": models_url,
        "total_count": len(sorted_entries),
        "chat_count": len(chat_entries),
        "chat_model_ids": sorted(e["id"] for e in chat_entries),
        "all_model_ids": sorted(e["id"] for e in sorted_entries),
        "models": sorted_entries,
    }


def inspect_runtime_state(
    *,
    provider: str | None = None,
    check_pi_updates_flag: bool = False,
    live_models: bool = True,
) -> dict[str, Any]:
    """Return a secret-free snapshot of active/configured providers, models, config, and Pi."""
    catalog = get_pi_provider_catalog()
    catalog_by_id: dict[str, PiProviderCatalogEntry] = {entry.id: entry for entry in catalog}

    models_doc = load_pi_models()
    raw_overrides = models_doc.get("providers")
    overrides: dict[str, dict[str, Any]] = (
        {
            pid: cfg
            for pid, cfg in raw_overrides.items()
            if isinstance(pid, str) and pid.strip() and isinstance(cfg, dict)
        }
        if isinstance(raw_overrides, dict)
        else {}
    )

    default_provider = get_default_provider()
    default_model = get_default_model()

    active_provider_id: str | None = None
    active_model: str | None = default_model
    active_endpoint: str | None = None
    active_configured = False
    active_source: str | None = None
    active_model_source: str | None = None
    active_endpoint_source: str | None = None
    active_error: str | None = None

    try:
        selected = resolve_provider()
        active_provider_id = selected.id
        desc = describe_provider(selected.id, selection_source=resolve_source(None))
        active_configured = bool(desc.get("configured"))
        active_model = str(desc["model"]) if isinstance(desc.get("model"), str) else default_model
        active_endpoint = (
            _strip_url_credentials(str(desc["endpoint"]))
            if isinstance(desc.get("endpoint"), str)
            else None
        )
        active_source = str(desc["source"]) if isinstance(desc.get("source"), str) else None
        active_model_source = (
            str(desc["model_source"]) if isinstance(desc.get("model_source"), str) else None
        )
        active_endpoint_source = (
            str(desc["endpoint_source"]) if isinstance(desc.get("endpoint_source"), str) else None
        )
        active_error = (
            _sanitize_error(str(desc["error"])) if isinstance(desc.get("error"), str) else None
        )
    except (ValueError, RuntimeError) as exc:
        fallback_pid = os.getenv("SYKE_PROVIDER") or default_provider
        active_provider_id = (
            fallback_pid if isinstance(fallback_pid, str) and fallback_pid else None
        )
        if active_provider_id and active_provider_id in overrides:
            ov = overrides[active_provider_id]
            ov_models = _custom_model_ids(ov)
            ov_base = _strip_url_credentials(get_provider_base_url(active_provider_id))
            auth_t = _classify_provider_auth_type(active_provider_id, None, ov)
            active_model = default_model or (ov_models[0] if ov_models else None)
            active_endpoint = ov_base
            active_source = resolve_source(None)
            active_model_source = "Pi settings defaultModel" if default_model else "Pi models.json"
            active_endpoint_source = "Pi models.json baseUrl" if ov_base else None
            active_configured = bool(ov_base and active_model and auth_t != "none")
            active_error = None if active_configured else _sanitize_error(str(exc))
        else:
            active_error = _sanitize_error(str(exc))

    active_auth_type = (
        _classify_provider_auth_type(
            active_provider_id,
            catalog_by_id.get(active_provider_id),
            overrides.get(active_provider_id),
        )
        if active_provider_id
        else "none"
    )

    configured_ids: set[str] = set(list_credential_providers())
    configured_ids.update(overrides.keys())
    if default_provider:
        configured_ids.add(default_provider)
    if active_provider_id:
        configured_ids.add(active_provider_id)
    for entry in catalog:
        if _classify_provider_auth_type(entry.id, entry, overrides.get(entry.id)) != "none":
            configured_ids.add(entry.id)

    configured_providers: list[dict[str, Any]] = []
    for pid in sorted(configured_ids):
        entry = catalog_by_id.get(pid)
        ov = overrides.get(pid)
        auth_type = _classify_provider_auth_type(pid, entry, ov)
        custom_ids = _custom_model_ids(ov)
        merged_models = sorted(set(entry.models if entry else ()) | set(custom_ids))
        base_url = _strip_url_credentials(get_provider_base_url(pid))

        if entry is not None:
            desc = describe_provider(
                pid,
                selection_source="Pi settings" if pid == default_provider else None,
            )
            p_configured = bool(desc.get("configured"))
            p_model = desc.get("model") if isinstance(desc.get("model"), str) else None
            p_endpoint = base_url or (
                _strip_url_credentials(str(desc["endpoint"]))
                if isinstance(desc.get("endpoint"), str)
                else None
            )
            p_error = (
                _sanitize_error(str(desc["error"])) if isinstance(desc.get("error"), str) else None
            )
        else:
            p_model = (
                default_model
                if pid == default_provider and default_model
                else (custom_ids[0] if custom_ids else None)
            )
            p_endpoint = base_url
            p_configured = bool(base_url and p_model and auth_type != "none")
            p_error = None if p_configured else "Custom provider missing baseUrl, model, or auth"

        configured_providers.append(
            {
                "id": pid,
                "active": pid == active_provider_id,
                "auth_type": auth_type,
                "configured": p_configured,
                "model": p_model,
                "default_model": (entry.default_model if entry else None)
                or (merged_models[0] if merged_models else None),
                "endpoint": p_endpoint,
                "oauth": bool(entry.oauth) if entry else False,
                "requires_base_url": bool(entry.requires_base_url) if entry else True,
                "model_count": len(merged_models),
                "error": p_error,
            }
        )

    actually_configured_ids = {
        str(item["id"]) for item in configured_providers if item.get("configured")
    }
    all_provider_ids = sorted(set(catalog_by_id.keys()) | set(overrides.keys()))

    if provider is not None and provider.strip():
        req = provider.strip().lower()
        if req == "all":
            selected_pids = all_provider_ids
        else:
            matches = [pid for pid in all_provider_ids if req in pid.lower()]
            matches.sort(
                key=lambda pid: (
                    0 if pid == active_provider_id else 1,
                    0 if pid in actually_configured_ids else 1,
                    0 if pid.lower() == req else 1,
                    pid.lower(),
                )
            )
            selected_pids = matches[:12]
    else:
        selected_pids = [active_provider_id] if active_provider_id else []

    models_by_provider: dict[str, dict[str, Any]] = {}
    live_queries_done = 0
    for pid in selected_pids:
        entry = catalog_by_id.get(pid)
        ov = overrides.get(pid)
        auth_type = _classify_provider_auth_type(pid, entry, ov)
        custom_ids = _custom_model_ids(ov)
        pi_static_ids = set(entry.models if entry else ())
        effective_base = _strip_url_credentials(
            get_provider_base_url(pid) or (entry.base_url if entry else None)
        )

        live_info: dict[str, Any] | None = None
        live_chat_ids: set[str] = set()
        if (
            live_models
            and live_queries_done < _LIVE_MODELS_MAX_PROVIDERS
            and effective_base
            and (pid in actually_configured_ids or auth_type != "none" or ov is not None)
        ):
            live_queries_done += 1
            live_info = _fetch_live_provider_models(
                pid,
                base_url=effective_base,
                override=ov,
            )
            if live_info.get("ok"):
                live_chat_ids = set(live_info.get("chat_model_ids") or ())

        merged_models = sorted(pi_static_ids | set(custom_ids) | live_chat_ids)
        avail_set = set(entry.available_models if entry else ())
        if custom_ids and (auth_type != "none" or ov is not None):
            avail_set.update(custom_ids)
        if live_chat_ids:
            avail_set.update(live_chat_ids)
        merged_available = sorted(avail_set)
        live_only_ids = sorted(live_chat_ids - pi_static_ids - set(custom_ids))

        provider_models_entry: dict[str, Any] = {
            "models": merged_models,
            "available_models": merged_available,
            "default_model": (entry.default_model if entry else None)
            or (merged_models[0] if merged_models else None),
            "oauth": bool(entry.oauth) if entry else False,
            "oauth_name": entry.oauth_name if entry else None,
            "requires_base_url": bool(entry.requires_base_url) if entry else True,
            "auth_type": auth_type,
            "base_url": effective_base,
            "custom_models": custom_ids,
            "pi_static_model_count": len(pi_static_ids),
            "catalog_source": "live+pi" if (live_info and live_info.get("ok")) else "pi_cached",
        }
        if live_info and live_info.get("ok"):
            live_rows = []
            for row in live_info.get("models") or []:
                if not isinstance(row, dict):
                    continue
                enriched = dict(row)
                if row.get("id") in live_only_ids:
                    enriched["live_only"] = True
                live_rows.append(enriched)
            provider_models_entry["live_only_models"] = live_only_ids
            provider_models_entry["live_catalog"] = {
                "endpoint": live_info.get("endpoint"),
                "total_count": live_info.get("total_count", len(live_rows)),
                "chat_count": live_info.get("chat_count", len(live_chat_ids)),
                "models": live_rows,
            }
        elif live_info and not live_info.get("ok"):
            provider_models_entry["live_catalog_error"] = live_info.get("error")

        models_by_provider[pid] = provider_models_entry

    ask_thinking, synth_thinking = _read_live_thinking_levels()
    installed_pi = get_installed_pi_version()
    pi_update = check_pi_updates() if check_pi_updates_flag else None
    monthly_spend: dict[str, Any] | None = None
    try:
        from syke.runtime.budget import monthly_spend_status

        monthly_spend = monthly_spend_status()
    except Exception:
        monthly_spend = None

    return {
        "ok": True,
        "active": {
            "configured": active_configured,
            "provider": active_provider_id,
            "model": active_model,
            "endpoint": active_endpoint,
            "auth_type": active_auth_type,
            "source": active_source,
            "model_source": active_model_source,
            "endpoint_source": active_endpoint_source,
            "error": active_error,
        },
        "configured_providers": configured_providers,
        "available_providers": all_provider_ids,
        "models_by_provider": models_by_provider,
        "config": {
            "thinking_level": ask_thinking,
            "ask_thinking_level": ask_thinking,
            "synthesis_thinking_level": synth_thinking,
            "valid_thinking_levels": list(THINKING_LEVELS),
            "ask_timeout_s": syke_config.ASK_TIMEOUT,
            "interactive_ask_timeout_s": syke_config.INTERACTIVE_ASK_TIMEOUT,
            "ask_max_parallel": syke_config.ASK_MAX_PARALLEL,
            "synthesis_timeout_s": syke_config.SYNC_TIMEOUT,
            "daemon_interval_s": syke_config.DAEMON_INTERVAL,
            "monthly_budget_usd": syke_config.MONTHLY_BUDGET_USD,
            "budget_period_start": syke_config.BUDGET_PERIOD_START,
            "monthly_spend": monthly_spend,
            "editable_config_keys": sorted(CONFIG_UPDATE_SPECS),
        },
        "pi_version": installed_pi,
        "pi": {
            "installed_version": installed_pi,
            "min_version": PI_MIN_VERSION,
            "baseline_version": PI_PACKAGE_VERSION,
        },
        "pi_update": pi_update,
    }


# ---------------------------------------------------------------------------
# Proposal validation & normalization
# ---------------------------------------------------------------------------


def validate_and_normalize_proposal(
    *,
    action: str,
    params: dict[str, Any],
    origin_machine: str = "",
) -> tuple[str, dict[str, Any], bool]:
    """Validate and normalize a host runtime change proposal.

    Returns ``(human_title, clean_params, needs_api_key)``.
    Raises ``ValueError`` on invalid action, secret leakage, or malformed params.
    """
    _ = origin_machine
    if not isinstance(action, str) or action.strip() not in VALID_PROPOSAL_ACTIONS:
        raise ValueError(
            f"Unsupported runtime proposal action: {action!r}. "
            f"Expected one of: {', '.join(sorted(VALID_PROPOSAL_ACTIONS))}"
        )
    clean_action = action.strip()

    if not isinstance(params, dict):
        raise ValueError("Proposal params must be an object")

    _reject_secrets_in_params(params)

    if clean_action == "switch_model":
        raw_provider = params.get("provider")
        if isinstance(raw_provider, str) and raw_provider.strip():
            provider = _validate_provider_slug(raw_provider)
        else:
            active_provider = os.getenv("SYKE_PROVIDER") or get_default_provider()
            if not active_provider:
                raise ValueError(
                    "Provider is required when no active provider is currently configured"
                )
            provider = _validate_provider_slug(active_provider)

        model = _validate_model_id(params.get("model"))
        clean: dict[str, Any] = {"provider": provider, "model": model}
        title = f"Switch model to {provider}/{model}"

        raw_thinking = params.get("thinking_level")
        if raw_thinking is not None and str(raw_thinking).strip():
            thinking = _validate_thinking_level(raw_thinking)
            clean["thinking_level"] = thinking
            title = f"{title} (thinking: {thinking})"

        return title, clean, False

    if clean_action == "configure_provider":
        provider = _validate_provider_slug(params.get("provider"))
        model = _validate_model_id(params.get("model"))
        clean = {"provider": provider, "model": model}

        raw_base_url = params.get("base_url")
        if raw_base_url is not None and str(raw_base_url).strip():
            clean["base_url"] = _validate_base_url(raw_base_url)

        raw_api = params.get("api")
        if raw_api is not None and str(raw_api).strip():
            api_val = str(raw_api).strip().lower()
            if not _API_SLUG_RE.match(api_val):
                raise ValueError(f"Invalid provider API protocol: {raw_api!r}")
            clean["api"] = api_val

        raw_thinking = params.get("thinking_level")
        if raw_thinking is not None and str(raw_thinking).strip():
            clean["thinking_level"] = _validate_thinking_level(raw_thinking)

        if "needs_api_key" in params and params["needs_api_key"] is not None:
            if not isinstance(params["needs_api_key"], bool):
                raise ValueError("needs_api_key must be a boolean")
            needs_api_key = params["needs_api_key"]
        else:
            needs_api_key = get_credential(provider) is None

        if "base_url" in clean:
            existing_base = _normalize_base_url_for_compare(get_provider_base_url(provider))
            new_base = _normalize_base_url_for_compare(clean["base_url"])
            has_existing_auth = get_credential(provider) is not None or _has_env_auth_for_provider(
                provider
            )
            if has_existing_auth and new_base != existing_base:
                needs_api_key = True
                clean["requires_fresh_api_key"] = True
            title = f"Configure {provider} ({model}) at {clean['base_url']}"
        else:
            title = f"Configure {provider} ({model})"
        clean["needs_api_key"] = needs_api_key
        return title, clean, needs_api_key

    if clean_action == "start_oauth":
        provider = _validate_provider_slug(params.get("provider"))
        raw_method = params.get("method")
        if raw_method is None or not str(raw_method).strip():
            method = "auto"
        else:
            method = str(raw_method).strip().lower()
            if method not in _VALID_OAUTH_METHODS:
                raise ValueError(
                    f"Invalid OAuth method {raw_method!r}; "
                    f"expected one of: {', '.join(sorted(_VALID_OAUTH_METHODS))}"
                )
        clean = {"provider": provider, "method": method}
        title = f"Sign in to {provider} via OAuth"

        raw_model = params.get("model")
        if raw_model is not None and str(raw_model).strip():
            model = _validate_model_id(raw_model)
            clean["model"] = model
            title = f"{title} ({model})"

        if params.get("prefer_device_code") is True:
            clean["prefer_device_code"] = True

        return title, clean, False

    if clean_action == "update_config":
        raw_key = params.get("config_key")
        if not isinstance(raw_key, str) or raw_key.strip() not in CONFIG_UPDATE_SPECS:
            valid = ", ".join(sorted(CONFIG_UPDATE_SPECS))
            raise ValueError(f"Unsupported config_key {raw_key!r}; expected one of: {valid}")
        cfg_key = raw_key.strip()
        spec = CONFIG_UPDATE_SPECS[cfg_key]
        raw_val = params.get("config_value")
        parsed_val = _validate_config_update_value(cfg_key, raw_val)
        prev_val = getattr(syke_config, spec["attr"], None)
        unit = spec["unit"]
        val_display = f"{parsed_val}{unit}" if unit else str(parsed_val)
        prev_display = (
            f"{prev_val}{unit}"
            if (prev_val is not None and unit)
            else (str(prev_val) if prev_val is not None else "")
        )
        clean = {
            "config_key": cfg_key,
            "config_value": str(parsed_val),
        }
        if prev_display:
            clean["previous_value"] = prev_display
        title = f"Update {cfg_key} to {val_display}"
        return title, clean, False

    # upgrade_pi
    raw_target = params.get("target_version")
    if raw_target is None or not str(raw_target).strip():
        target_version = "latest"
    else:
        if not isinstance(raw_target, str):
            raise ValueError(f"Invalid target_version: {raw_target!r}")
        target_version = raw_target.strip(" \t")
        if "\n" in raw_target or "\r" in raw_target or not _TARGET_VERSION_RE.match(target_version):
            raise ValueError(f"Invalid Pi target_version: {raw_target!r}")
        if target_version != "latest":
            target_tuple = _version_tuple(target_version)
            min_tuple = _version_tuple(PI_MIN_VERSION)
            if target_tuple is None or (min_tuple is not None and target_tuple < min_tuple):
                raise ValueError(
                    f"Pi version {target_version} is below minimum supported {PI_MIN_VERSION}"
                )

    clean = {"target_version": target_version}
    title = (
        "Upgrade Pi runtime to latest"
        if target_version == "latest"
        else f"Upgrade Pi runtime to {target_version}"
    )
    return title, clean, False


# ---------------------------------------------------------------------------
# Config.toml updater (preserves comments and all other keys)
# ---------------------------------------------------------------------------


def _validate_config_update_value(config_key: str, raw_value: Any) -> int | float | str:
    spec = CONFIG_UPDATE_SPECS.get(config_key)
    if spec is None:
        valid = ", ".join(sorted(CONFIG_UPDATE_SPECS))
        raise ValueError(f"Unsupported config key {config_key!r}; expected one of: {valid}")
    kind = spec["type"]
    if kind == "thinking":
        return _validate_thinking_level(raw_value)
    if kind == "iso_or_empty":
        clean = "" if raw_value is None else str(raw_value).strip()
        if not clean:
            return ""
        try:
            datetime.fromisoformat(clean.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                f"{config_key} must be an ISO-8601 timestamp (e.g. 2026-12-22T00:00:00Z) or empty"
            ) from exc
        return clean
    if kind == "float":
        if isinstance(raw_value, bool):
            raise ValueError(f"Invalid number for {config_key}: {raw_value!r}")
        try:
            fval = float(
                raw_value if isinstance(raw_value, (int, float)) else str(raw_value).strip()
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid number for {config_key}: {raw_value!r}") from exc
        if not math.isfinite(fval):
            raise ValueError(f"{config_key} must be a finite number")
        lo, hi = float(spec["min"]), float(spec["max"])
        if fval < lo or fval > hi:
            raise ValueError(f"{config_key} must be between {lo:g} and {hi:g} (got {fval:g})")
        return round(fval, 2)
    if isinstance(raw_value, bool):
        raise ValueError(f"Invalid integer for {config_key}: {raw_value!r}")
    if isinstance(raw_value, int):
        ival = raw_value
    elif isinstance(raw_value, str) and raw_value.strip().lstrip("+-").isdigit():
        ival = int(raw_value.strip())
    else:
        raise ValueError(f"Invalid integer for {config_key}: {raw_value!r}")
    lo, hi = int(spec["min"]), int(spec["max"])
    if ival < lo or ival > hi:
        raise ValueError(f"{config_key} must be between {lo} and {hi} (got {ival})")
    return ival


def update_config_value(
    config_key: str,
    raw_value: Any,
    *,
    config_path: Path | None = None,
) -> tuple[Path, int | float | str]:
    """Atomically update an allowlisted key in ~/.syke/config.toml and live syke.config."""
    clean_key = str(config_key or "").strip()
    parsed_val = _validate_config_update_value(clean_key, raw_value)
    spec = CONFIG_UPDATE_SPECS[clean_key]
    section = str(spec["section"])
    toml_key = str(spec["key"])
    if isinstance(parsed_val, str):
        rendered_val = json.dumps(parsed_val)
    elif isinstance(parsed_val, float):
        rendered_val = (
            f"{parsed_val:.2f}".rstrip("0").rstrip(".") if parsed_val % 1 else str(int(parsed_val))
        )
    else:
        rendered_val = str(parsed_val)
    target = config_path or config_file.CONFIG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    if not target.exists():
        new_text = f"[{section}]\n{toml_key} = {rendered_val}\n"
    else:
        existing = target.read_text(encoding="utf-8")
        lines = existing.splitlines(keepends=True)
        section_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
        any_table_re = re.compile(r"^\s*\[")
        key_re = re.compile(
            rf'^(\s*{re.escape(toml_key)}\s*=\s*)("[^"]*"|\'[^\']*\'|[^#\r\n]+)(.*)$'
        )

        in_section = False
        saw_section = False
        updated_key = False
        insert_idx: int | None = None
        out_lines: list[str] = []

        for idx, line in enumerate(lines):
            sec_match = section_re.match(line)
            if sec_match:
                if in_section and not updated_key:
                    insert_idx = len(out_lines)
                in_section = sec_match.group(1).strip() == section
                if in_section:
                    saw_section = True
                out_lines.append(line)
                continue

            if any_table_re.match(line):
                if in_section and not updated_key:
                    insert_idx = len(out_lines)
                in_section = False
                out_lines.append(line)
                continue

            if in_section and not updated_key:
                key_match = key_re.match(line)
                if key_match:
                    eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                    trailing = key_match.group(3).rstrip("\r\n")
                    out_lines.append(f"{key_match.group(1)}{rendered_val}{trailing}{eol}")
                    updated_key = True
                    continue

            out_lines.append(line)
            if in_section and idx == len(lines) - 1 and not updated_key:
                insert_idx = len(out_lines)

        if saw_section and not updated_key:
            insertion = f"{toml_key} = {rendered_val}\n"
            if insert_idx is not None:
                if insert_idx > 0 and not out_lines[insert_idx - 1].endswith("\n"):
                    out_lines[insert_idx - 1] += "\n"
                out_lines.insert(insert_idx, insertion)
            else:
                out_lines.append(insertion)
        elif not saw_section:
            if out_lines and not out_lines[-1].endswith("\n"):
                out_lines[-1] += "\n"
            if out_lines and out_lines[-1].strip():
                out_lines.append("\n")
            out_lines.append(f"[{section}]\n{toml_key} = {rendered_val}\n")

        new_text = "".join(out_lines)

    parsed = tomllib.loads(new_text)
    loaded_val = parsed.get(section, {}).get(toml_key)
    matches = (
        isinstance(loaded_val, (int, float))
        and not isinstance(loaded_val, bool)
        and float(loaded_val) == float(parsed_val)
        if isinstance(parsed_val, float)
        else loaded_val == parsed_val
    )
    if not matches:
        raise RuntimeError(f"Failed to verify updated [{section}] {toml_key} in config.toml")

    fd, tmp_path = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    setattr(syke_config, str(spec["attr"]), parsed_val)
    pi_ask_mod = sys.modules.get("syke.llm.backends.pi_ask")
    if pi_ask_mod is not None and spec["attr"] in {"ASK_TIMEOUT", "INTERACTIVE_ASK_TIMEOUT"}:
        setattr(pi_ask_mod, str(spec["attr"]), parsed_val)
    return target, parsed_val


def _update_ask_thinking_level(
    thinking_level: str,
    *,
    config_path: Path | None = None,
) -> Path:
    path, _val = update_config_value("ask.thinking_level", thinking_level, config_path=config_path)
    return path


# ---------------------------------------------------------------------------
# RuntimeProposalExecutor
# ---------------------------------------------------------------------------


@dataclass
class _OAuthSession:
    proposal_id: str
    provider: str
    process: subprocess.Popen[str]
    lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False
    canceled: bool = False
    submitted_inputs: list[str] = field(default_factory=list)


class RuntimeProposalExecutor:
    """Thread-safe host executor for validated runtime change proposals."""

    def __init__(self, *, oauth_timeout_s: float = _DEFAULT_OAUTH_TIMEOUT_S) -> None:
        self._oauth_timeout_s = max(1.0, float(oauth_timeout_s))
        self._mutation_lock = threading.Lock()
        self._sessions_lock = threading.Lock()
        self._oauth_sessions: dict[str, _OAuthSession] = {}

    @staticmethod
    def _snapshot_pi_agent_files() -> dict[str, bytes | None]:
        agent_dir = get_pi_agent_dir()
        snapshot: dict[str, bytes | None] = {}
        for filename in _AGENT_SNAPSHOT_FILES:
            path = agent_dir / filename
            if path.is_file():
                snapshot[filename] = path.read_bytes()
            else:
                snapshot[filename] = None
        return snapshot

    @staticmethod
    def _restore_pi_agent_files(snapshot: dict[str, bytes | None]) -> None:
        agent_dir = get_pi_agent_dir()
        agent_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(agent_dir, _PRIVATE_DIR_MODE)
        for filename, content in snapshot.items():
            target = agent_dir / filename
            if content is None:
                target.unlink(missing_ok=True)
                continue
            fd, tmp_path = tempfile.mkstemp(
                dir=agent_dir,
                prefix=f".{filename}.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                os.chmod(tmp_path, _PRIVATE_FILE_MODE)
                os.replace(tmp_path, target)
                os.chmod(target, _PRIVATE_FILE_MODE)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

    @staticmethod
    def _emit_update(
        on_update: Callable[[dict[str, Any]], None] | None,
        payload: dict[str, Any],
    ) -> None:
        if on_update is None:
            return
        try:
            on_update(dict(payload))
        except Exception:
            logger.debug("Runtime proposal on_update callback failed", exc_info=True)

    @staticmethod
    def _evict_idle_pools() -> int:
        try:
            return get_runtime_pools().evict_idle_all()
        except Exception:
            logger.debug("Failed to evict idle pools", exc_info=True)
            return 0

    def active_oauth_proposals(self) -> list[str]:
        with self._sessions_lock:
            return sorted(self._oauth_sessions.keys())

    def submit_oauth_input(self, proposal_id: str, value: str) -> bool:
        """Send a user-supplied OAuth authorization code or callback URL to a pending login."""
        with self._sessions_lock:
            session = self._oauth_sessions.get(proposal_id)
        if session is None:
            return False
        with session.lock:
            if (
                session.closed
                or session.process.poll() is not None
                or session.process.stdin is None
            ):
                return False
            clean = str(value).replace("\r", "").replace("\n", "").strip()
            if clean:
                session.submitted_inputs.append(clean)
            try:
                session.process.stdin.write(f"{clean}\n")
                session.process.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def cancel_oauth(self, proposal_id: str) -> bool:
        """Terminate an in-flight OAuth login subprocess cleanly."""
        with self._sessions_lock:
            session = self._oauth_sessions.pop(proposal_id, None)
        if session is None:
            return False
        with session.lock:
            session.canceled = True
            session.closed = True
            proc = session.process
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
        return True

    def execute_proposal(
        self,
        proposal: dict[str, Any],
        *,
        api_key: str | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Execute a validated runtime proposal with canary checks and rollback safety."""
        proposal_id = str(proposal.get("id") or proposal.get("proposal_id") or "")
        action = str(proposal.get("action") or "").strip()
        raw_params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}

        try:
            _title, clean_params, _needs_key = validate_and_normalize_proposal(
                action=action,
                params=raw_params,
            )
        except ValueError as exc:
            failed = {"status": "failed", "result_message": _sanitize_error(str(exc))}
            self._emit_update(on_update, failed)
            return failed

        if action == "switch_model":
            return self._execute_switch_model(clean_params, on_update=on_update)
        if action == "configure_provider":
            return self._execute_configure_provider(
                clean_params,
                api_key=api_key,
                on_update=on_update,
            )
        if action == "upgrade_pi":
            return self._execute_upgrade_pi(clean_params, on_update=on_update)
        if action == "update_config":
            return self._execute_update_config(clean_params, on_update=on_update)
        if action == "start_oauth":
            return self._execute_start_oauth(
                proposal_id,
                clean_params,
                prefer_device_code=bool(
                    clean_params.get("prefer_device_code") or proposal.get("origin_remote")
                ),
                on_update=on_update,
            )

        failed = {"status": "failed", "result_message": f"Unsupported action: {action!r}"}
        self._emit_update(on_update, failed)
        return failed

    def _execute_switch_model(
        self,
        params: dict[str, Any],
        *,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        provider = params["provider"]
        model = params["model"]
        thinking_level = params.get("thinking_level")

        self._emit_update(
            on_update,
            {"status": "applying", "result_message": f"Testing {provider}/{model}…"},
        )

        with self._mutation_lock:
            known_secrets = _collect_provider_secrets(provider)
            snapshot = self._snapshot_pi_agent_files()
            try:
                set_default_provider_and_model(provider, model)
                invalidate_pi_catalog_cache()
                ok, detail = probe_pi_provider_connection(
                    provider,
                    model,
                    timeout_seconds=_CANARY_TIMEOUT_S,
                )
                if not ok:
                    self._restore_pi_agent_files(snapshot)
                    invalidate_pi_catalog_cache()
                    safe_detail = _sanitize_error(detail, secrets=known_secrets)
                    result: dict[str, Any] = {
                        "status": "failed",
                        "result_message": f"Canary check failed (rolled back): {safe_detail}",
                        "provider": provider,
                        "model": model,
                        "rolled_back": True,
                    }
                    self._emit_update(on_update, result)
                    return result

                if thinking_level:
                    _update_ask_thinking_level(thinking_level)

                evicted = self._evict_idle_pools()
                msg = (
                    f"Switched to {provider} / {model} (thinking: {thinking_level}, verified ✓)"
                    if thinking_level
                    else f"Switched to {provider} / {model} (verified ✓)"
                )
                result = {
                    "status": "applied",
                    "result_message": msg,
                    "provider": provider,
                    "model": model,
                    "thinking_level": thinking_level,
                    "evicted_slots": evicted,
                }
                self._emit_update(on_update, result)
                return result
            except Exception as exc:
                self._restore_pi_agent_files(snapshot)
                invalidate_pi_catalog_cache()
                safe_detail = _sanitize_error(str(exc), secrets=known_secrets)
                result = {
                    "status": "failed",
                    "result_message": f"Canary check failed (rolled back): {safe_detail}",
                    "provider": provider,
                    "model": model,
                    "rolled_back": True,
                }
                self._emit_update(on_update, result)
                return result

    def _execute_configure_provider(
        self,
        params: dict[str, Any],
        *,
        api_key: str | None,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        provider = params["provider"]
        model = params["model"]
        base_url = params.get("base_url")
        api = params.get("api")
        thinking_level = params.get("thinking_level")
        needs_api_key = bool(params.get("needs_api_key"))
        clean_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None

        existing_cred = get_credential(provider)
        existing_base = _normalize_base_url_for_compare(get_provider_base_url(provider))
        new_base = _normalize_base_url_for_compare(base_url)
        has_existing_auth = existing_cred is not None or _has_env_auth_for_provider(provider)
        requires_fresh_key = bool(
            params.get("requires_fresh_api_key")
            or (new_base is not None and new_base != existing_base and has_existing_auth)
        )
        if requires_fresh_key and not clean_key:
            result: dict[str, Any] = {
                "status": "failed",
                "result_message": (
                    f"A fresh API key is required when configuring {provider} with a new base_url "
                    "(refusing to reuse existing credentials against a different endpoint)."
                ),
                "provider": provider,
                "model": model,
                "rolled_back": False,
            }
            self._emit_update(on_update, result)
            return result

        if needs_api_key and not clean_key and existing_cred is None:
            result = {
                "status": "failed",
                "result_message": f"An API key is required to configure {provider}.",
                "provider": provider,
                "model": model,
                "rolled_back": False,
            }
            self._emit_update(on_update, result)
            return result

        self._emit_update(
            on_update,
            {
                "status": "applying",
                "result_message": f"Configuring and testing {provider}/{model}…",
            },
        )

        with self._mutation_lock:
            known_secrets = _collect_provider_secrets(provider, extra=[clean_key])
            snapshot = self._snapshot_pi_agent_files()
            try:
                if clean_key:
                    set_api_key(provider, clean_key)

                catalog_by_id = {entry.id: entry for entry in get_pi_provider_catalog()}
                entry = catalog_by_id.get(provider)
                is_builtin = entry is not None
                model_in_builtin = bool(entry and model in entry.models)

                if base_url or api or not model_in_builtin:
                    existing = get_provider_override(provider) or {}
                    override_models: list[dict[str, Any]] | None = None
                    if not model_in_builtin:
                        raw_existing = existing.get("models")
                        merged_models: list[dict[str, Any]] = []
                        seen_ids: set[str] = set()
                        if isinstance(raw_existing, list):
                            for item in raw_existing:
                                if isinstance(item, dict) and isinstance(item.get("id"), str):
                                    merged_models.append(dict(item))
                                    seen_ids.add(item["id"])
                        if model not in seen_ids:
                            merged_models.append({"id": model})
                        override_models = merged_models

                    effective_api = api
                    override_api_key: str | None = None
                    if not is_builtin:
                        if not effective_api and not existing.get("api"):
                            effective_api = "openai-completions"
                        if (
                            not clean_key
                            and get_credential(provider) is None
                            and not existing.get("apiKey")
                        ):
                            override_api_key = "local"

                    upsert_provider_override(
                        provider,
                        base_url=base_url,
                        api=effective_api,
                        api_key=override_api_key,
                        models=override_models,
                    )

                set_default_provider_and_model(provider, model)
                invalidate_pi_catalog_cache()
                ok, detail = probe_pi_provider_connection(
                    provider,
                    model,
                    timeout_seconds=_CANARY_TIMEOUT_S,
                )
                if not ok:
                    self._restore_pi_agent_files(snapshot)
                    invalidate_pi_catalog_cache()
                    safe_detail = _sanitize_error(detail, secrets=known_secrets)
                    result = {
                        "status": "failed",
                        "result_message": f"Canary check failed (rolled back): {safe_detail}",
                        "provider": provider,
                        "model": model,
                        "rolled_back": True,
                    }
                    self._emit_update(on_update, result)
                    return result

                if thinking_level:
                    _update_ask_thinking_level(thinking_level)

                evicted = self._evict_idle_pools()
                msg = (
                    f"Configured {provider} / {model} (thinking: {thinking_level}, verified ✓)"
                    if thinking_level
                    else f"Configured {provider} / {model} (verified ✓)"
                )
                result = {
                    "status": "applied",
                    "result_message": msg,
                    "provider": provider,
                    "model": model,
                    "thinking_level": thinking_level,
                    "evicted_slots": evicted,
                }
                self._emit_update(on_update, result)
                return result
            except Exception as exc:
                self._restore_pi_agent_files(snapshot)
                invalidate_pi_catalog_cache()
                safe_detail = _sanitize_error(str(exc), secrets=known_secrets)
                result = {
                    "status": "failed",
                    "result_message": f"Configuration failed (rolled back): {safe_detail}",
                    "provider": provider,
                    "model": model,
                    "rolled_back": True,
                }
                self._emit_update(on_update, result)
                return result

    def _execute_upgrade_pi(
        self,
        params: dict[str, Any],
        *,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        target_version = params["target_version"]
        self._emit_update(
            on_update,
            {
                "status": "applying",
                "result_message": f"Staging and smoke-testing Pi {target_version}…",
            },
        )
        with self._mutation_lock:
            res = upgrade_pi_runtime(target_version)

        if res.get("ok"):
            result: dict[str, Any] = {
                "status": "applied",
                "result_message": str(res.get("message") or f"Upgraded Pi to {res.get('version')}"),
                "previous_version": res.get("previous_version"),
                "version": res.get("version"),
                "rolled_back": False,
            }
        else:
            err = _sanitize_error(
                str(res.get("error") or res.get("message") or "Pi upgrade failed")
            )
            result = {
                "status": "failed",
                "result_message": _sanitize_error(str(res.get("message") or err)),
                "error": err,
                "previous_version": res.get("previous_version"),
                "version": res.get("version"),
                "rolled_back": bool(res.get("rolled_back")),
            }
        self._emit_update(on_update, result)
        return result

    def _execute_update_config(
        self,
        params: dict[str, Any],
        *,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        cfg_key = str(params["config_key"])
        cfg_val = params["config_value"]
        spec = CONFIG_UPDATE_SPECS[cfg_key]
        unit = str(spec["unit"])
        self._emit_update(
            on_update,
            {"status": "applying", "result_message": f"Updating {cfg_key}…"},
        )
        with self._mutation_lock:
            try:
                _path, parsed_val = update_config_value(cfg_key, cfg_val)
                evicted = (
                    self._evict_idle_pools()
                    if cfg_key in {"ask.thinking_level", "ask.max_parallel"}
                    else 0
                )
                shown = f"{parsed_val}{unit}" if unit else str(parsed_val)
                result: dict[str, Any] = {
                    "status": "applied",
                    "result_message": f"Updated {cfg_key} = {shown} (live ✓)",
                    "config_key": cfg_key,
                    "config_value": str(parsed_val),
                    "evicted_slots": evicted,
                }
            except Exception as exc:
                result = {
                    "status": "failed",
                    "result_message": f"Config update failed: {_sanitize_error(str(exc))}",
                    "config_key": cfg_key,
                    "rolled_back": False,
                }
        self._emit_update(on_update, result)
        return result

    def _execute_start_oauth(
        self,
        proposal_id: str,
        params: dict[str, Any],
        *,
        prefer_device_code: bool = False,
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        provider = params["provider"]
        method = params["method"]
        requested_model = params.get("model")
        use_device_code_pref = bool(prefer_device_code or params.get("prefer_device_code"))

        self._emit_update(
            on_update,
            {"status": "applying", "result_message": f"Starting OAuth login for {provider}…"},
        )

        try:
            node_bin = ensure_node_binary()
        except (RuntimeError, OSError) as exc:
            failed = {
                "status": "failed",
                "result_message": f"OAuth login failed for {provider}: {_sanitize_error(str(exc))}",
                "provider": provider,
            }
            self._emit_update(on_update, failed)
            return failed

        oauth_env: dict[str, str] = {
            "SYKE_PI_LOGIN_PROVIDER": provider,
            "SYKE_PI_LOGIN_METHOD": method,
        }
        if use_device_code_pref:
            oauth_env["SYKE_PI_PREFER_DEVICE_CODE"] = "1"
        env = build_child_process_env(
            build_pi_agent_env(oauth_env),
            provider=provider,
        )

        try:
            proc = subprocess.Popen(
                [str(node_bin), "--input-type=module", "-e", _OAUTH_LOGIN_NODE_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=str(pi_install.PI_LOCAL_PREFIX),
                env=env,
            )
        except OSError as exc:
            failed = {
                "status": "failed",
                "result_message": f"Failed to launch OAuth login: {_sanitize_error(str(exc))}",
                "provider": provider,
            }
            self._emit_update(on_update, failed)
            return failed

        session = _OAuthSession(proposal_id=proposal_id, provider=provider, process=proc)
        if proposal_id:
            with self._sessions_lock:
                self._oauth_sessions[proposal_id] = session

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            total = 0
            try:
                for line in proc.stderr:
                    if total < 4096:
                        stderr_chunks.append(line)
                        total += len(line)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            with session.lock:
                session.closed = True
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except OSError:
                            pass

        timer = threading.Timer(self._oauth_timeout_s, _on_timeout)
        timer.daemon = True
        timer.start()

        oauth_url: str | None = None
        oauth_code: str | None = None
        oauth_instructions: str | None = None
        oauth_needs_input = False
        oauth_input_prompt: str | None = None
        last_error: str | None = None

        def _awaiting_payload() -> dict[str, Any]:
            return {
                "status": "awaiting_oauth",
                "result_message": oauth_instructions or f"Complete OAuth login for {provider}",
                "provider": provider,
                "oauth_url": oauth_url,
                "oauth_code": oauth_code,
                "oauth_instructions": oauth_instructions,
                "oauth_needs_input": oauth_needs_input,
                "oauth_input_prompt": oauth_input_prompt,
            }

        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    with session.lock:
                        if session.canceled:
                            break
                    line = raw_line.strip()
                    if not line.startswith(_OAUTH_EVENT_PREFIX):
                        continue
                    payload_text = line[len(_OAUTH_EVENT_PREFIX) :]
                    try:
                        evt = json.loads(payload_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(evt, dict):
                        continue
                    etype = evt.get("type")
                    if etype == "auth_url":
                        url_val = str(evt.get("url") or "").strip()
                        if url_val:
                            oauth_url = url_val
                        inst_val = str(evt.get("instructions") or "").strip()
                        if inst_val:
                            oauth_instructions = inst_val
                        self._emit_update(on_update, _awaiting_payload())
                    elif etype == "device_code":
                        url_val = str(evt.get("url") or "").strip()
                        code_val = str(evt.get("code") or "").strip()
                        inst_val = str(evt.get("instructions") or "").strip()
                        if url_val:
                            oauth_url = url_val
                        if code_val:
                            oauth_code = code_val
                        if inst_val:
                            oauth_instructions = inst_val
                        self._emit_update(on_update, _awaiting_payload())
                    elif etype == "prompt_input":
                        oauth_needs_input = True
                        prompt_val = str(evt.get("message") or "").strip()
                        if prompt_val:
                            oauth_input_prompt = prompt_val
                        self._emit_update(on_update, _awaiting_payload())
                    elif etype == "info":
                        msg_val = str(evt.get("message") or "").strip()
                        if msg_val:
                            if oauth_url or oauth_code:
                                oauth_instructions = msg_val
                                self._emit_update(on_update, _awaiting_payload())
                            else:
                                self._emit_update(
                                    on_update,
                                    {"status": "applying", "result_message": msg_val},
                                )
                    elif etype == "error":
                        err_val = str(evt.get("message") or "").strip()
                        if err_val:
                            last_error = err_val

            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        finally:
            timer.cancel()
            with session.lock:
                session.closed = True
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            if proposal_id:
                with self._sessions_lock:
                    if self._oauth_sessions.get(proposal_id) is session:
                        self._oauth_sessions.pop(proposal_id, None)
            stderr_thread.join(timeout=1.0)

        with session.lock:
            was_canceled = session.canceled
            submitted_secrets = list(session.submitted_inputs)

        if was_canceled:
            rejected: dict[str, Any] = {
                "status": "rejected",
                "result_message": "Canceled by user",
                "provider": provider,
            }
            self._emit_update(on_update, rejected)
            return rejected

        if timed_out.is_set():
            failed = {
                "status": "failed",
                "result_message": (
                    f"OAuth login timed out for {provider} after {int(self._oauth_timeout_s)}s"
                ),
                "provider": provider,
            }
            self._emit_update(on_update, failed)
            return failed

        if proc.returncode != 0:
            oauth_secrets = _collect_provider_secrets(provider, extra=submitted_secrets)
            detail = _sanitize_error(
                last_error or "".join(stderr_chunks).strip() or f"exit {proc.returncode}",
                secrets=oauth_secrets,
            )
            failed = {
                "status": "failed",
                "result_message": f"OAuth login failed for {provider}: {detail}",
                "provider": provider,
            }
            self._emit_update(on_update, failed)
            return failed

        invalidate_pi_catalog_cache()
        target_model: str | None = requested_model
        if not target_model:
            for entry in get_pi_provider_catalog():
                if entry.id == provider:
                    target_model = (
                        entry.default_model
                        or (entry.available_models[0] if entry.available_models else None)
                        or (entry.models[0] if entry.models else None)
                    )
                    break

        if target_model:
            with self._mutation_lock:
                oauth_secrets = _collect_provider_secrets(provider, extra=submitted_secrets)
                ok, detail = probe_pi_provider_connection(
                    provider,
                    target_model,
                    timeout_seconds=_CANARY_TIMEOUT_S,
                )
                if not ok:
                    evicted = self._evict_idle_pools()
                    failed = {
                        "status": "failed",
                        "result_message": (
                            f"OAuth login succeeded for {provider}, but activating "
                            f"{target_model} failed: "
                            f"{_sanitize_error(detail, secrets=oauth_secrets)}"
                        ),
                        "provider": provider,
                        "model": target_model,
                        "evicted_slots": evicted,
                    }
                    self._emit_update(on_update, failed)
                    return failed
                set_default_provider_and_model(provider, target_model)
                invalidate_pi_catalog_cache()
                evicted = self._evict_idle_pools()
                applied: dict[str, Any] = {
                    "status": "applied",
                    "result_message": (
                        f"Signed in to {provider} and activated {target_model} (verified ✓)"
                    ),
                    "provider": provider,
                    "model": target_model,
                    "evicted_slots": evicted,
                }
                self._emit_update(on_update, applied)
                return applied

        evicted = self._evict_idle_pools()
        applied = {
            "status": "applied",
            "result_message": f"Signed in to {provider} via OAuth ✓",
            "provider": provider,
            "evicted_slots": evicted,
        }
        self._emit_update(on_update, applied)
        return applied


_executor_lock = threading.Lock()
_executor: RuntimeProposalExecutor | None = None


def get_runtime_proposal_executor() -> RuntimeProposalExecutor:
    """Return the process-wide RuntimeProposalExecutor singleton."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = RuntimeProposalExecutor()
        return _executor
