import { spawn } from "node:child_process";
import { accessSync, constants, existsSync, lstatSync, readdirSync, realpathSync, statSync } from "node:fs";
import { access, mkdir, open, readFile, stat, writeFile } from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { StringDecoder } from "node:string_decoder";

const _piBundleUrl = new URL(
  "./node_modules/@earendil-works/pi-coding-agent/dist/bundle/index.js",
  import.meta.url,
);
const _piPkg = existsSync(_piBundleUrl)
  ? await import(_piBundleUrl.href)
  : await import("@earendil-works/pi-coding-agent");
const { createBashTool, createEditTool, createReadTool, createWriteTool } = _piPkg;

const MAX_SANDBOX_READ_BYTES = 20 * 1024 * 1024; // 20 MiB cap prevents base64 JSONL OOM
const FILE_WORKER_OP_TIMEOUT_MS = 15_000;
const _activeFileWorkers = new Set();
const _trackedBashChildren = new Set();

function killChildGroup(child) {
  if (!child || child.exitCode !== null) return;
  try {
    if (process.platform !== "win32" && typeof child.pid === "number" && child.pid > 0) {
      process.kill(-child.pid, "SIGTERM");
    } else {
      child.kill("SIGTERM");
    }
  } catch {
    try {
      child.kill("SIGTERM");
    } catch {
      // ignore
    }
  }
}

export function shutdownSykeTools() {
  for (const closeFn of Array.from(_activeFileWorkers)) {
    try {
      closeFn();
    } catch {
      // ignore shutdown cleanup errors
    }
  }
  _activeFileWorkers.clear();
  for (const child of Array.from(_trackedBashChildren)) {
    killChildGroup(child);
  }
  _trackedBashChildren.clear();
}

process.once("exit", () => {
  shutdownSykeTools();
});

export function callDaemonRoIpc(
  request,
  { env = process.env, getTurnContext = null, timeoutMs = 15_000 } = {},
) {
  const ctx = typeof getTurnContext === "function" ? getTurnContext() : null;
  const sockPath = String(env.SYKE_DAEMON_RO_SOCKET || "").trim();
  const token = String((ctx && ctx.ipcToken) || env.SYKE_IPC_TOKEN || "").trim();
  const userId = String(
    (request && request.user_id) || (ctx && ctx.userId) || env.SYKE_USER || "",
  ).trim();
  if (!sockPath || !existsSync(sockPath)) {
    return Promise.reject(new Error("Syke daemon restricted IPC socket is unavailable"));
  }
  const payload = {
    ...request,
    protocol: 1,
    user_id: userId,
    ...(token ? { ipc_token: token } : {}),
  };
  return new Promise((resolve, reject) => {
    const client = net.createConnection({ path: sockPath });
    let buffer = "";
    let settled = false;
    const finish = (err, data) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        client.destroy();
      } catch {
        // ignore
      }
      if (err) reject(err);
      else resolve(data);
    };
    const timer = setTimeout(() => {
      finish(new Error(`Daemon IPC request '${request.type}' timed out`));
    }, timeoutMs);

    client.on("connect", () => {
      client.write(`${JSON.stringify(payload)}\n`);
    });
    client.on("data", (chunk) => {
      buffer += chunk.toString("utf8");
      const nl = buffer.indexOf("\n");
      if (nl === -1) return;
      const rawLine = buffer.slice(0, nl).trim();
      if (!rawLine) return;
      let parsed;
      try {
        parsed = JSON.parse(rawLine);
      } catch (err) {
        finish(new Error(`Invalid JSON from daemon IPC: ${err?.message || err}`));
        return;
      }
      if (parsed.type === "error" || parsed.error) {
        finish(new Error(String(parsed.error || "Daemon IPC error")));
        return;
      }
      if (parsed.type === "peer_error" && parsed.peer_error) {
        finish(
          new Error(
            String(parsed.peer_error.message || parsed.peer_error.code || "Peer IPC error"),
          ),
        );
        return;
      }
      finish(null, parsed.data !== undefined ? parsed.data : parsed);
    });
    client.on("error", (err) => finish(err));
    client.on("end", () => {
      if (!settled) finish(new Error("Daemon IPC closed before responding"));
    });
  });
}

function makeSandboxedBashOperations(spawnHook, { env = process.env } = {}) {
  return {
    exec: (command, cwd, { onData, signal, timeout, env: execEnv }) => {
      if (signal && signal.aborted) {
        return Promise.reject(new Error("aborted"));
      }
      const hooked = spawnHook({ command, cwd, env: execEnv });
      const effectiveCwd = hooked.cwd || cwd;
      const effectiveEnv = hooked.env || modelToolEnvironment({ ...env, ...(execEnv || {}) });

      return new Promise((resolve, reject) => {
        const useDetached = process.platform !== "win32";
        const child = spawn("/bin/sh", ["-c", hooked.command], {
          cwd: effectiveCwd,
          env: effectiveEnv,
          stdio: ["ignore", "pipe", "pipe"],
          detached: useDetached,
        });
        _trackedBashChildren.add(child);

        let settled = false;
        let explicitTimer = null;

        const cleanupTimers = () => {
          if (explicitTimer) {
            clearTimeout(explicitTimer);
            explicitTimer = null;
          }
        };

        const onAbort = () => {
          cleanupTimers();
          killChildGroup(child);
          if (!settled) {
            settled = true;
            reject(new Error("aborted"));
          }
        };

        if (signal) {
          if (signal.aborted) {
            onAbort();
            return;
          }
          signal.addEventListener("abort", onAbort, { once: true });
        }

        if (timeout && timeout > 0) {
          explicitTimer = setTimeout(() => {
            if (settled) return;
            cleanupTimers();
            killChildGroup(child);
            settled = true;
            reject(new Error(`timeout:${timeout}`));
          }, timeout * 1000);
        }

        const handleChunk = (chunk) => {
          try {
            onData(chunk);
          } catch {
            // ignore
          }
        };

        child.stdout?.on("data", handleChunk);
        child.stderr?.on("data", handleChunk);

        child.on("error", (err) => {
          _trackedBashChildren.delete(child);
          cleanupTimers();
          if (signal) signal.removeEventListener("abort", onAbort);
          if (!settled) {
            settled = true;
            reject(err);
          }
        });

        child.on("close", (code) => {
          _trackedBashChildren.delete(child);
          cleanupTimers();
          if (signal) signal.removeEventListener("abort", onAbort);
          if (!settled) {
            settled = true;
            resolve({ exitCode: code });
          }
        });
      });
    },
  };
}

function registerSykeNativeAgentTools(pi, { env, readOnly, noIpc, getTurnContext }) {
  if (!getTurnContext || noIpc) return;
  if (Number(env.SYKE_WORKER_DEPTH || 0) >= 1) return; // Monotonic ward: workers never spawn nested workers or create runtime proposals.
  const denyNet = env.SYKE_SANDBOX_DENY_NET === "1";

  // 1. Native `syke_remember` — works on macOS, Linux, AND Windows restricted_js (no bash needed!).
  // Enabled for local foreground chats AND direct own-device remote chats (server-side IPC enforces SCOPE_RECORD_ADMIT).
  if (readOnly) {
    pi.registerTool({
      name: "syke_remember",
      label: "Remember",
      description:
        "Save a concise durable fact, preference, todo, decision, or milestone immediately into Syke's write-ahead records so future turns and background consolidation keep it. Always stays local to the current Space.",
      parameters: {
        type: "object",
        properties: {
          text: {
            type: "string",
            description: "Concise factual line or note to remember.",
          },
          topic: {
            type: "string",
            description: "Optional short topic label (default: 'record').",
          },
        },
        required: ["text"],
      },
      execute: async (_toolCallId, params) => {
        const ctx = getTurnContext();
        const envAllows = env.SYKE_ALLOW_REMEMBER === "1";
        const ctxAllows = ctx?.allowRemember;
        const permitted = denyNet ? (ctxAllows === true || envAllows) : ctxAllows !== false;
        if (!permitted) {
          return {
            content: [
              {
                type: "text",
                text: "syke_remember is unavailable in this read-only session.",
              },
            ],
            details: { ok: false, error: "remember_not_permitted" },
            isError: true,
          };
        }
        const data = await callDaemonRoIpc(
          {
            type: "record_admit",
            text: String(params?.text || ""),
            topic: params?.topic ? String(params.topic) : "record",
            space_id: ctx?.spaceId || undefined,
            share: false,
          },
          { env, getTurnContext },
        );
        return {
          content: [
            {
              type: "text",
              text: `Remembered (${data?.record_id || "saved"}).`,
            },
          ],
          details: data,
        };
      },
    });
  }

  // 2. Native `spawn_worker` — unified async background sub-agent & sibling Syke peer delegation.
  pi.registerTool({
    name: "spawn_worker",
    label: "Background Worker",
    description:
      "Delegate deep multi-file investigation, long tasks, untrusted content reading (`untrusted: true`), or an agent-to-agent question to another paired machine's Syke (`on_peer: \"<peer>\"`) so you can keep talking with the user immediately without blocking.",
    parameters: {
      type: "object",
      properties: {
        task: {
          type: "string",
          description: "Clear self-contained task or question for the worker or sibling Syke.",
        },
        fork: {
          type: "boolean",
          description: "If true, fork the current conversation history out-of-band so the worker inherits context.",
        },
        untrusted: {
          type: "boolean",
          description: "If true, run in a zero-network, zero-IPC read-only sandbox for untrusted external files/content.",
        },
        on_peer: {
          type: "string",
          description: "Optional paired peer machine name to ask agent-to-agent over the encrypted mesh.",
        },
        wait: {
          type: "boolean",
          description:
            "Wait synchronously for completion (defaults to false in interactive chat — keep false in live chat so you reply immediately and the worker pushes its result back into the thread when done; defaults to true in one-shot CLI).",
        },
        notify: {
          type: "boolean",
          description:
            "If true, wake the user's paired phone with a push notification when this background worker finishes (default false — stay silent for routine sub-investigations and set true only when the user wants a ping on completion).",
        },
      },
      required: ["task"],
    },
    execute: async (_toolCallId, params) => {
      const ctx = getTurnContext();
      const onPeer = params?.on_peer ? String(params.on_peer).trim() : "";
      const rawHop = ctx?.askHop ?? env.SYKE_ASK_HOP ?? 0;
      const currentHop = Number(rawHop || 0);
      if (onPeer && Number.isFinite(currentHop) && currentHop >= 2) {
        return {
          content: [
            {
              type: "text",
              text:
                `Peer delegation hop limit reached (max 2 hops; current hop=${currentHop}). ` +
                `Cannot delegate to '${onPeer}' over the mesh — check cached peer snapshots under ~/.syke/mesh/peers/ instead.`,
            },
          ],
          details: {
            status: "error",
            error: "hop_limit_reached",
            hop_count: currentHop,
            on_peer: onPeer,
          },
          isError: true,
        };
      }
      const wait =
        typeof params?.wait === "boolean"
          ? params.wait
          : Boolean(ctx && ctx.waitWorkersDefault);
      const data = await callDaemonRoIpc(
        {
          type: "worker_spawn",
          task: String(params?.task || ""),
          fork: Boolean(params?.fork),
          untrusted: Boolean(params?.untrusted),
          on_peer: onPeer || undefined,
          wait,
          notify: Boolean(params?.notify),
          thread_id: ctx?.threadId || undefined,
          space_id: ctx?.spaceId || undefined,
          hop_count: Number.isFinite(currentHop) ? currentHop : 0,
          visited_pubkeys: ctx?.askVisited
            ? String(ctx.askVisited)
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean)
            : [],
        },
        { env, getTurnContext, timeoutMs: wait ? 310_000 : 15_000 },
      );
      const text =
        data?.status === "completed" && data?.summary
          ? String(data.summary)
          : JSON.stringify(data);
      return {
        content: [{ type: "text", text }],
        details: data,
      };
    },
  });

  // 3. Native `syke_runtime` — read-only runtime inspection & human-approved proposal cards.
  const RUNTIME_PROPOSAL_ACTION_MAP = {
    propose_switch_model: "switch_model",
    propose_configure_provider: "configure_provider",
    propose_oauth_login: "start_oauth",
    propose_upgrade_pi: "upgrade_pi",
    propose_update_config: "update_config",
  };
  pi.registerTool({
    name: "syke_runtime",
    label: "Runtime Control",
    description:
      "Inspect the active provider, model, thinking level, config timeouts/intervals, monthly spend vs cap across all providers, live provider /models catalog + Pi catalog, and Pi runtime version (read-only, zero secrets), or create a human-approved card in chat to switch models, update Syke config (ask.interactive_timeout, ask.timeout, ask.thinking_level, ask.max_parallel, synthesis.thinking_level, synthesis.timeout, daemon.interval, budget.monthly_usd), add a custom provider/cluster, start OAuth login, or upgrade Pi. Proposals never take effect until the user approves them in the card; never ask the user to paste API keys in chat (set needs_api_key: true instead).",
    parameters: {
      type: "object",
      properties: {
        action: {
          type: "string",
          enum: [
            "inspect",
            "propose_switch_model",
            "propose_configure_provider",
            "propose_oauth_login",
            "propose_upgrade_pi",
            "propose_update_config",
          ],
          description: "Runtime control action to perform.",
        },
        config_key: {
          type: "string",
          enum: [
            "ask.interactive_timeout",
            "ask.timeout",
            "ask.thinking_level",
            "ask.max_parallel",
            "synthesis.thinking_level",
            "synthesis.timeout",
            "daemon.interval",
            "budget.monthly_usd",
          ],
          description: "Target ~/.syke/config.toml setting key for propose_update_config.",
        },
        config_value: {
          type: "string",
          description:
            "New value for propose_update_config as a string (e.g. '300', 'high', '1800').",
        },
        provider: {
          type: "string",
          description: "Provider ID to inspect models for, or target provider for a proposal.",
        },
        model: {
          type: "string",
          description: "Target model ID.",
        },
        base_url: {
          type: "string",
          description: "Base URL for custom OpenAI/Anthropic-compatible clusters or endpoints.",
        },
        api: {
          type: "string",
          description:
            "API dialect for custom providers (e.g. 'openai-completions', 'anthropic-messages', 'openai-responses').",
        },
        thinking_level: {
          type: "string",
          enum: ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
          description: "Optional thinking level.",
        },
        needs_api_key: {
          type: "boolean",
          description:
            "Set true when the user needs to enter a new API key in the host approval card — never ask the user to paste keys in chat.",
        },
        target_version: {
          type: "string",
          description: "Target Pi version for propose_upgrade_pi (e.g. 'latest' or '1.10.0').",
        },
        method: {
          type: "string",
          enum: ["auto", "browser", "device-code"],
          description: "OAuth login method for propose_oauth_login.",
        },
        check_pi_updates: {
          type: "boolean",
          description: "For 'inspect', check npm for the latest available Pi version.",
        },
        live_models: {
          type: "boolean",
          description:
            "For 'inspect', query configured providers' live /models endpoint (default true) in addition to Pi's bundled catalog so newly released models appear immediately.",
        },
      },
      required: ["action"],
    },
    execute: async (_toolCallId, params) => {
      const ctx = getTurnContext();
      const action = String(params?.action || "").trim();
      if (action === "inspect") {
        const req = {
          type: "runtime_inspect",
          ...(params?.provider ? { provider: String(params.provider).trim() } : {}),
          check_pi_updates: Boolean(params?.check_pi_updates),
          live_models: params?.live_models === undefined ? true : Boolean(params.live_models),
        };
        const data = await callDaemonRoIpc(req, { env, getTurnContext, timeoutMs: 20_000 });
        return {
          content: [{ type: "text", text: JSON.stringify(data, null, 2) }],
          details: data,
        };
      }
      const mappedAction = RUNTIME_PROPOSAL_ACTION_MAP[action];
      if (!mappedAction) {
        return {
          content: [
            {
              type: "text",
              text: `Unsupported syke_runtime action: '${action}'.`,
            },
          ],
          details: { ok: false, error: "invalid_action", action },
          isError: true,
        };
      }
      const threadId = typeof ctx?.threadId === "string" ? ctx.threadId.trim() : "";
      const mode = typeof ctx?.mode === "string" ? ctx.mode.trim() : "";
      const rawHop = ctx?.askHop ?? env.SYKE_ASK_HOP ?? 0;
      const currentHop = Number(rawHop || 0);
      if (
        !threadId ||
        (mode !== "foreground" && mode !== "remote_interactive") ||
        (Number.isFinite(currentHop) && currentHop > 1)
      ) {
        return {
          content: [
            {
              type: "text",
              text:
                "Runtime change proposals can only be created inside a direct interactive chat " +
                "thread (not from background workers, synthesis wakes, CLI asks, or multi-hop " +
                "peer delegations).",
            },
          ],
          details: {
            ok: false,
            error: "proposal_not_permitted",
            mode: mode || null,
            thread_id: threadId || null,
            hop_count: Number.isFinite(currentHop) ? currentHop : 0,
          },
          isError: true,
        };
      }
      const proposalParams = {};
      for (const key of [
        "provider",
        "model",
        "base_url",
        "api",
        "thinking_level",
        "target_version",
        "method",
        "config_key",
        "config_value",
      ]) {
        if (params?.[key] !== undefined && params?.[key] !== null && String(params[key]).trim()) {
          proposalParams[key] = String(params[key]).trim();
        }
      }
      if (typeof params?.needs_api_key === "boolean") {
        proposalParams.needs_api_key = params.needs_api_key;
      }
      const data = await callDaemonRoIpc(
        {
          type: "runtime_propose",
          action: mappedAction,
          thread_id: threadId,
          params: proposalParams,
        },
        { env, getTurnContext, timeoutMs: 15_000 },
      );
      const prop = (data && data.proposal) || data || {};
      const propId = prop.id || "(created)";
      const propTitle = prop.title || mappedAction;
      const keyNote = prop.needs_api_key
        ? " The approval card includes a secure password field for the API key."
        : "";
      return {
        content: [
          {
            type: "text",
            text:
              `Created approval card '${propTitle}' (${propId}). ` +
              `No change has been applied yet — it will only take effect after the user taps Approve in the card.${keyNote}`,
          },
        ],
        details: prop,
      };
    },
  });
}

const nativeRealpath = typeof realpathSync.native === "function" ? realpathSync.native : realpathSync;

const modelToolEnvKeys = [
  "HOME",
  "PATH",
  "TMPDIR",
  "TMP",
  "TEMP",
  "USER",
  "LOGNAME",
  "LANG",
  "LC_ALL",
  "SHELL",
  "TERM",
  "COLORTERM",
  "NO_COLOR",
  "FORCE_COLOR",
  "SYKE_USER",
  "SYKE_ASK_HOP",
  "SYKE_ASK_VISITED",
  "SYKE_DAEMON_RO_SOCKET",
  "SYKE_IPC_TOKEN",
  "SYKE_SANDBOX_BACKEND",
  "SYKE_TOOL_SANDBOX_PROFILE",
  // Windows system and profile variables
  "USERPROFILE",
  "HOMEDRIVE",
  "HOMEPATH",
  "SYSTEMROOT",
  "WINDIR",
  "COMSPEC",
  "PATHEXT",
  "APPDATA",
  "LOCALAPPDATA",
];

function modelToolEnvironment(source = process.env) {
  const env = {};
  for (const key of modelToolEnvKeys) {
    if (source[key]) env[key] = source[key];
  }
  return env;
}

function findExecutableOnPath(name, env = process.env) {
  const rawPath = env.PATH || "";
  for (const dir of rawPath.split(path.delimiter)) {
    if (!dir) continue;
    const candidate = path.join(dir, name);
    try {
      if (existsSync(candidate) && lstatSync(candidate).isFile()) {
        return candidate;
      }
    } catch {
      // ignore unreadable PATH segments
    }
  }
  return null;
}

function resolveBwrapBinary(env = process.env) {
  for (const fixed of ["/usr/bin/bwrap", "/bin/bwrap"]) {
    if (existsSync(fixed)) return fixed;
  }
  return findExecutableOnPath("bwrap", env);
}

export function resolveSandboxBackend(env = process.env) {
  const raw = String(env.SYKE_SANDBOX_BACKEND || "").trim().toLowerCase();
  const profile = String(env.SYKE_TOOL_SANDBOX_PROFILE || "").trim();

  if (raw === "seatbelt") {
    if (profile && process.platform === "darwin" && existsSync("/usr/bin/sandbox-exec")) {
      return "seatbelt";
    }
    // Fail closed if Seatbelt was requested without a valid profile or sandbox-exec.
    return "restricted_js";
  }
  if (raw === "bwrap") {
    if (process.platform === "linux" && resolveBwrapBinary(env)) {
      return "bwrap";
    }
    return "restricted_js";
  }
  if (raw === "restricted_js") {
    return "restricted_js";
  }
  if (raw) {
    // Unknown sandbox backend -> fail closed.
    return "restricted_js";
  }

  // Default (backwards-compatible with direct Seatbelt callers):
  if (profile && process.platform === "darwin" && existsSync("/usr/bin/sandbox-exec")) {
    return "seatbelt";
  }
  return "restricted_js";
}

function pathModuleFor(platform = process.platform) {
  return platform === "win32" ? path.win32 : path;
}

function normalizeForCompare(p, platform = process.platform) {
  const pm = pathModuleFor(platform);
  const resolved = pm.resolve(p);
  return platform === "win32" || platform === "darwin" ? resolved.toLowerCase() : resolved;
}

function realpathOrResolved(targetPath, platform = process.platform) {
  const pm = pathModuleFor(platform);
  const abs = pm.resolve(targetPath);
  if (platform !== process.platform) {
    return abs;
  }
  try {
    return nativeRealpath(abs);
  } catch {
    let cur = abs;
    const suffix = [];
    while (true) {
      const parent = pm.dirname(cur);
      if (parent === cur) break;
      suffix.unshift(pm.basename(cur));
      cur = parent;
      try {
        return pm.join(nativeRealpath(cur), ...suffix);
      } catch {
        // continue walking to deepest existing ancestor
      }
    }
    return abs;
  }
}

export function isDeniedEnvBasename(filePath) {
  const raw = String(filePath);
  const base = path.basename(raw.replace(/\\/g, "/")).toLowerCase();
  return base === ".env" || base.startsWith(".env.") || base === ".envrc";
}

function hasDeniedEnvSegment(filePath) {
  const parts = String(filePath).split(/[\\/]+/);
  for (const part of parts) {
    if (!part || part === "." || part === "..") continue;
    const lower = part.toLowerCase();
    if (lower === ".env" || lower.startsWith(".env.") || lower === ".envrc") {
      return true;
    }
  }
  return false;
}

function isPathUnder(candidate, rootDir, platform = process.platform) {
  const pm = pathModuleFor(platform);
  const c = normalizeForCompare(candidate, platform);
  const d = normalizeForCompare(rootDir, platform);
  if (c === d) return true;
  const prefix = d.endsWith(pm.sep) ? d : d + pm.sep;
  return c.startsWith(prefix);
}

function isRestrictedDaemonSocketPath(filePath) {
  const base = path.basename(String(filePath).replace(/\\/g, "/")).toLowerCase();
  return base.endsWith("-ro.sock") || (base.startsWith("r-") && base.endsWith(".sock"));
}

const CLAUDE_CODE_CREDENTIAL_FILES = [
  ".credentials.json",
  ".credentials.json.sealed",
  "credentials.json",
  "auth.json",
];

const CLAUDE_DESKTOP_CREDENTIAL_ENTRIES = [
  "Cookies",
  "Cookies-journal",
  "config.json",
  "claude_desktop_config.json",
  "buddy-tokens.json",
  "cli-session-handles.key",
  "Local Storage",
  "Session Storage",
  "Network Persistent State",
  "Partitions",
];

function isDeniedClaudeSettingsPath(candidate, env = process.env, platform = process.platform) {
  const pm = pathModuleFor(platform);
  const home = pm.resolve(env.HOME || env.USERPROFILE || os.homedir());
  const claudeRaw = pm.join(home, ".claude");
  const claudeDirs = [claudeRaw, realpathOrResolved(claudeRaw, platform)];
  const homeReal = realpathOrResolved(home, platform);
  if (homeReal !== home) {
    claudeDirs.push(pm.join(homeReal, ".claude"));
  }
  const candNorm = normalizeForCompare(candidate, platform);
  for (const claudeDir of claudeDirs) {
    const dirNorm = normalizeForCompare(claudeDir, platform);
    const prefix = dirNorm.endsWith(pm.sep) ? dirNorm : dirNorm + pm.sep;
    if (!candNorm.startsWith(prefix)) continue;
    const rest = candNorm.slice(prefix.length);
    const firstSeg = rest.split(/[\\/]/)[0];
    if (firstSeg && /^settings-[^/\\]+\.json$/i.test(firstSeg)) {
      return true;
    }
  }
  return false;
}

function collectDenyPaths(env = process.env, { platform = process.platform } = {}) {
  const pm = pathModuleFor(platform);
  const paths = [];
  if (env.SYKE_SANDBOX_DENY_PATHS) {
    try {
      const parsed = JSON.parse(env.SYKE_SANDBOX_DENY_PATHS);
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          if (typeof item === "string" && item.trim()) {
            paths.push(pm.resolve(item.trim()));
          }
        }
      }
    } catch {
      // ignore malformed env JSON and still apply built-in denylist below
    }
  }

  const home = pm.resolve(env.HOME || env.USERPROFILE || os.homedir());
  const defaults = [
    pm.join(home, ".syke", "pi-agent"),
    pm.join(home, ".syke", "network"),
    pm.join(home, ".syke", "network", "keys"),
    pm.join(home, ".ssh"),
    pm.join(home, ".aws"),
    pm.join(home, ".gnupg"),
    pm.join(home, ".netrc"),
    pm.join(home, ".config", "gh"),
    pm.join(home, ".codex", "auth.json"),
    pm.join(home, ".pi", "agent", "auth.json"),
    pm.join(home, ".local", "share", "opencode", "auth.json"),
    ...CLAUDE_CODE_CREDENTIAL_FILES.map((name) => pm.join(home, ".claude", name)),
    pm.join(home, ".claude.json"),
    pm.join(home, ".kube"),
    pm.join(home, ".docker"),
    pm.join(home, ".npmrc"),
    pm.join(home, ".pypirc"),
  ];
  if (env.SYKE_PI_AGENT_DIR) {
    defaults.push(pm.resolve(env.SYKE_PI_AGENT_DIR));
  }
  const claudeDesktopRoots = [
    pm.join(home, "Library", "Application Support", "Claude"),
    pm.join(home, ".config", "Claude"),
    pm.join(home, "AppData", "Roaming", "Claude"),
  ];
  if (env.APPDATA && String(env.APPDATA).trim()) {
    const appdata = pm.resolve(String(env.APPDATA).trim());
    defaults.push(pm.join(appdata, "GitHub CLI"));
    claudeDesktopRoots.push(pm.join(appdata, "Claude"));
  }
  for (const desktopRoot of claudeDesktopRoots) {
    for (const entry of CLAUDE_DESKTOP_CREDENTIAL_ENTRIES) {
      defaults.push(pm.join(desktopRoot, entry));
    }
  }
  if (platform === process.platform) {
    const configDir = pm.join(home, ".config");
    try {
      if (existsSync(configDir)) {
        for (const entry of readdirSync(configDir)) {
          const lower = entry.toLowerCase();
          if (lower === "gh" || lower.startsWith("gh-")) {
            defaults.push(pm.join(configDir, entry));
          }
        }
      }
    } catch {
      // ignore unreadable ~/.config
    }
    const claudeDir = pm.join(home, ".claude");
    try {
      if (existsSync(claudeDir)) {
        for (const entry of readdirSync(claudeDir)) {
          if (/^settings-[^/\\]+\.json$/i.test(entry)) {
            defaults.push(pm.join(claudeDir, entry));
          }
        }
      }
    } catch {
      // ignore unreadable ~/.claude
    }
  }

  const seen = new Set();
  const out = [];
  for (const p of [...paths, ...defaults]) {
    const resolved = pm.resolve(p);
    const key = normalizeForCompare(resolved, platform);
    if (!seen.has(key)) {
      seen.add(key);
      out.push(resolved);
    }
  }
  return out;
}

export function assertPathAllowed(targetPath, env = process.env, opts = {}) {
  const platform = opts.platform || process.platform;
  const pm = pathModuleFor(platform);
  const raw = String(targetPath);

  if (raw.includes("\0")) {
    throw new Error(`Permission denied by Syke sandbox: invalid NUL byte in path`);
  }

  if (platform === "win32") {
    // Reject Windows extended-length / device namespace paths (\\?\, \\.\, //?/, //./).
    if (/^[\\/]{2}[?.][\\/]/.test(raw)) {
      throw new Error(`Permission denied by Syke sandbox: extended/device path ${targetPath}`);
    }
    // Reject NTFS Alternate Data Streams (any ':' after optional drive prefix ^[a-zA-Z]:).
    const afterDrive = /^[a-zA-Z]:/.test(raw) ? raw.slice(2) : raw;
    if (afterDrive.includes(":")) {
      throw new Error(`Permission denied by Syke sandbox: NTFS alternate data stream ${targetPath}`);
    }
    // Reject trailing dots or spaces on any segment (Win32 silently strips them).
    const segments = raw.split(/[\\/]+/).filter((s) => s.length > 0 && s !== "." && s !== "..");
    for (const seg of segments) {
      if (/[. ]$/.test(seg)) {
        throw new Error(
          `Permission denied by Syke sandbox: trailing dot or space in path ${targetPath}`,
        );
      }
    }
  }

  const abs = pm.resolve(raw);
  const real = realpathOrResolved(abs, platform);

  for (const candidate of [raw, abs, real]) {
    if (isDeniedEnvBasename(candidate) || hasDeniedEnvSegment(candidate)) {
      throw new Error(`Permission denied by Syke sandbox: cannot access ${targetPath}`);
    }
  }

  for (const candidate of [abs, real]) {
    if (isDeniedClaudeSettingsPath(candidate, env, platform)) {
      throw new Error(`Permission denied by Syke sandbox: credential path ${targetPath}`);
    }
  }

  const denyPaths = collectDenyPaths(env, { platform });
  for (const denied of denyPaths) {
    const deniedReal = realpathOrResolved(denied, platform);
    for (const candidate of [abs, real]) {
      if (
        isPathUnder(candidate, denied, platform) ||
        isPathUnder(candidate, deniedReal, platform)
      ) {
        throw new Error(`Permission denied by Syke sandbox: credential path ${targetPath}`);
      }
    }
  }

  // Block privileged host daemon IPC sockets (case-insensitive on .sock).
  for (const candidate of [abs, real]) {
    const base = pm.basename(candidate).toLowerCase();
    if (base.endsWith(".sock") && !isRestrictedDaemonSocketPath(candidate)) {
      const parentName = pm.basename(pm.dirname(candidate)).toLowerCase();
      if (parentName === "syke" || parentName === "run" || parentName.startsWith("syke-uid-")) {
        throw new Error(`Permission denied by Syke sandbox: privileged socket ${targetPath}`);
      }
    }
  }
}

const PROTECTED_DB_BASENAMES = new Set(["syke.db", "syke.db-wal", "syke.db-shm"]);
const PROTECTED_CONTROL_SUBDIRS = ["sessions", "receipts", "records", "recovery"];

function getRestrictedJsWriteRoots(env = process.env, platform = process.platform) {
  const pm = pathModuleFor(platform);
  const roots = [];
  for (const raw of [env.SYKE_SANDBOX_WORKSPACE, env.SYKE_SANDBOX_RUNTIME]) {
    if (typeof raw === "string" && raw.trim()) {
      const resolved = pm.resolve(raw.trim());
      const real = realpathOrResolved(resolved, platform);
      roots.push({ raw: resolved, real });
    }
  }
  return roots;
}

export function assertWritePathAllowed(targetPath, env = process.env, opts = {}) {
  const platform = opts.platform || process.platform;
  const pm = pathModuleFor(platform);
  assertPathAllowed(targetPath, env, { platform });

  const roots = getRestrictedJsWriteRoots(env, platform);
  if (roots.length === 0) {
    throw new Error(`Permission denied by Syke sandbox: no writable roots configured`);
  }

  const abs = pm.resolve(String(targetPath));
  const real = realpathOrResolved(abs, platform);

  // Protect SQLite database & WAL files from direct overwrite via write/edit tools.
  for (const candidate of [abs, real]) {
    const base = pm.basename(candidate).toLowerCase();
    if (PROTECTED_DB_BASENAMES.has(base)) {
      throw new Error(`Permission denied by Syke sandbox: protected database file ${targetPath}`);
    }
  }

  // Explicitly deny protected control subtrees (sessions, receipts, records, recovery).
  if (env.SYKE_SANDBOX_RUNTIME && String(env.SYKE_SANDBOX_RUNTIME).trim()) {
    const runtimeReal = realpathOrResolved(String(env.SYKE_SANDBOX_RUNTIME).trim(), platform);
    const controlRoot = pm.dirname(runtimeReal);
    for (const sub of PROTECTED_CONTROL_SUBDIRS) {
      const protectedDir = pm.join(controlRoot, sub);
      if (isPathUnder(abs, protectedDir, platform) || isPathUnder(real, protectedDir, platform)) {
        throw new Error(`Permission denied by Syke sandbox: protected control path ${targetPath}`);
      }
    }
  }

  // Target must resolve inside an authorized write root (workspace or runtime).
  const matchedRoot = roots.find((r) => isPathUnder(real, r.real, platform));
  if (!matchedRoot) {
    throw new Error(
      `Permission denied by Syke sandbox: write outside workspace/runtime ${targetPath}`,
    );
  }

  // Also ensure the unresolved path itself enters through the authorized root (not via external symlink)
  // and reject any symlink on the target or any intermediate component inside the root.
  const absUnderRaw = isPathUnder(abs, matchedRoot.raw, platform);
  const absUnderReal = isPathUnder(abs, matchedRoot.real, platform);
  if (!absUnderRaw && !absUnderReal) {
    throw new Error(`Permission denied by Syke sandbox: symlink traversal ${targetPath}`);
  }

  if (platform === process.platform) {
    const stopKeyRaw = normalizeForCompare(matchedRoot.raw, platform);
    const stopKeyReal = normalizeForCompare(matchedRoot.real, platform);
    let cur = abs;
    while (true) {
      const curKey = normalizeForCompare(cur, platform);
      if (curKey === stopKeyRaw || curKey === stopKeyReal) break;
      try {
        if (lstatSync(cur).isSymbolicLink()) {
          throw new Error(`Permission denied by Syke sandbox: symlink target ${targetPath}`);
        }
      } catch (err) {
        if (err && err.code !== "ENOENT") {
          throw err;
        }
      }
      const parent = pm.dirname(cur);
      if (parent === cur) break;
      cur = parent;
    }
  }
}

function imageMime(buffer) {
  if (
    buffer.length >= 8 &&
    buffer.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))
  ) {
    return "image/png";
  }
  if (buffer.length >= 3 && buffer[0] === 0xff && buffer[1] === 0xd8 && buffer[2] === 0xff) {
    return "image/jpeg";
  }
  const head = buffer.subarray(0, 6).toString("ascii");
  if (head === "GIF87a" || head === "GIF89a") return "image/gif";
  if (
    buffer.length >= 12 &&
    buffer.subarray(0, 4).toString("ascii") === "RIFF" &&
    buffer.subarray(8, 12).toString("ascii") === "WEBP"
  ) {
    return "image/webp";
  }
  return null;
}

async function readImageHeader12(filePath) {
  const fh = await open(filePath, "r");
  try {
    const st = await fh.stat();
    if (!st.isFile()) return null;
    const buf = Buffer.alloc(12);
    const { bytesRead } = await fh.read(buf, 0, 12, 0);
    return imageMime(buf.subarray(0, bytesRead));
  } finally {
    await fh.close();
  }
}

const persistentWorkerScript = String.raw`
import { constants } from "node:fs";
import { access, lstat, mkdir, open, readFile, writeFile } from "node:fs/promises";
import { StringDecoder } from "node:string_decoder";

const MAX_READ_BYTES = 20 * 1024 * 1024;

function imageMime(buffer) {
  if (buffer.length >= 8 && buffer.subarray(0, 8).equals(
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
  )) return "image/png";
  if (buffer.length >= 3 && buffer[0] === 0xff && buffer[1] === 0xd8 && buffer[2] === 0xff) {
    return "image/jpeg";
  }
  const head = buffer.subarray(0, 6).toString("ascii");
  if (head === "GIF87a" || head === "GIF89a") return "image/gif";
  if (
    buffer.length >= 12
    && buffer.subarray(0, 4).toString("ascii") === "RIFF"
    && buffer.subarray(8, 12).toString("ascii") === "WEBP"
  ) return "image/webp";
  return null;
}

async function handleRequest(request) {
  const { id, op } = request;
  try {
    let result = {};
    if (op === "readFile") {
      const fh = await open(request.path, "r");
      try {
        const st = await fh.stat();
        if (!st.isFile()) {
          throw new Error("Refusing to read non-regular file: " + request.path);
        }
        if (st.size > MAX_READ_BYTES) {
          throw new Error(
            "File exceeds 20 MiB read limit (" + st.size + " bytes): " + request.path,
          );
        }
        const data = await fh.readFile();
        result = { data: data.toString("base64") };
      } finally {
        await fh.close();
      }
    } else if (op === "access") {
      await access(request.path, request.mode ?? constants.R_OK);
    } else if (op === "detectImageMimeType") {
      const fh = await open(request.path, "r");
      try {
        const st = await fh.stat();
        if (!st.isFile()) {
          result = { mime: null };
        } else {
          const buf = Buffer.alloc(12);
          const { bytesRead } = await fh.read(buf, 0, 12, 0);
          result = { mime: imageMime(buf.subarray(0, bytesRead)) };
        }
      } finally {
        await fh.close();
      }
    } else if (op === "writeFile") {
      await writeFile(request.path, request.content, "utf8");
    } else if (op === "mkdir") {
      await mkdir(request.path, { recursive: true });
    } else if (op === "lstat") {
      const st = await lstat(request.path);
      result = { isFile: st.isFile(), isDirectory: st.isDirectory(), isSymbolicLink: st.isSymbolicLink() };
    } else {
      throw new Error("Unknown Syke tool operation: " + op);
    }
    process.stdout.write(JSON.stringify({ id, ok: true, ...result }) + "\n");
  } catch (error) {
    process.stdout.write(JSON.stringify({
      id,
      ok: false,
      error: String(error && error.message ? error.message : error),
    }) + "\n");
  }
}

const decoder = new StringDecoder("utf8");
let buffer = "";
process.stdin.on("data", (chunk) => {
  buffer += typeof chunk === "string" ? chunk : decoder.write(chunk);
  while (true) {
    const nl = buffer.indexOf("\n");
    if (nl === -1) break;
    const raw = buffer.slice(0, nl).replace(/\r$/, "");
    buffer = buffer.slice(nl + 1);
    if (!raw.trim()) continue;
    let req;
    try {
      req = JSON.parse(raw);
    } catch {
      continue;
    }
    void handleRequest(req);
  }
});
process.stdin.on("end", () => {
  process.exit(0);
});
`;

function createPersistentFileWorker(spawnSpecFn, env = process.env) {
  let child = null;
  let nextId = 1;
  const pending = new Map();
  let decoder = null;
  let stdoutBuf = "";
  let stderrTail = "";

  const failAllPending = (reason) => {
    for (const [id, entry] of Array.from(pending.entries())) {
      pending.delete(id);
      if (entry.timer) clearTimeout(entry.timer);
      entry.reject(new Error(reason));
    }
  };

  const closeWorker = () => {
    _activeFileWorkers.delete(closeWorker);
    const current = child;
    child = null;
    if (current) {
      try {
        current.stdin?.end();
      } catch {
        // ignore
      }
      try {
        current.kill("SIGTERM");
      } catch {
        // ignore
      }
    }
    failAllPending("Sandboxed file worker closed");
  };

  _activeFileWorkers.add(closeWorker);

  const ensureWorker = () => {
    if (child && child.exitCode === null && !child.killed) {
      return child;
    }
    _activeFileWorkers.add(closeWorker);
    const { bin, args } = spawnSpecFn();
    const workerEnv = modelToolEnvironment(env);
    // File-ops worker never needs daemon IPC credentials.
    delete workerEnv.SYKE_IPC_TOKEN;
    delete workerEnv.SYKE_DAEMON_RO_SOCKET;

    const proc = spawn(bin, args, {
      cwd: process.cwd(),
      env: workerEnv,
      stdio: ["pipe", "pipe", "pipe"],
    });
    child = proc;
    decoder = new StringDecoder("utf8");
    stdoutBuf = "";
    stderrTail = "";

    proc.stdout.on("data", (chunk) => {
      stdoutBuf += decoder.write(chunk);
      while (true) {
        const nl = stdoutBuf.indexOf("\n");
        if (nl === -1) break;
        const line = stdoutBuf.slice(0, nl).replace(/\r$/, "");
        stdoutBuf = stdoutBuf.slice(nl + 1);
        if (!line.trim()) continue;
        let resp;
        try {
          resp = JSON.parse(line);
        } catch {
          continue;
        }
        const entry = pending.get(resp.id);
        if (!entry) continue;
        pending.delete(resp.id);
        if (entry.timer) clearTimeout(entry.timer);
        if (resp.ok) {
          entry.resolve(resp);
        } else {
          entry.reject(new Error(resp.error || "Sandboxed file operation failed"));
        }
      }
    });

    proc.stderr.on("data", (chunk) => {
      stderrTail = (stderrTail + chunk.toString("utf8")).slice(-1024);
    });

    const onTermination = (detail) => {
      if (child === proc) {
        child = null;
      }
      failAllPending(detail || stderrTail.trim() || "Sandboxed file worker exited unexpectedly");
    };

    proc.on("error", (err) => onTermination(String(err?.message || err)));
    proc.on("exit", (code, signal) => {
      onTermination(
        stderrTail.trim() || `Sandboxed file worker exited (${signal || code})`,
      );
    });

    return proc;
  };

  const runOp = (request) => {
    if (request && request.path) {
      assertPathAllowed(request.path, env);
    }
    return new Promise((resolve, reject) => {
      let proc;
      try {
        proc = ensureWorker();
      } catch (err) {
        reject(err);
        return;
      }
      const id = nextId++;
      const timer = setTimeout(() => {
        if (!pending.has(id)) return;
        pending.delete(id);
        // Kill wedged worker so next call gets a clean respawn.
        closeWorker();
        reject(new Error(`Sandboxed file operation timed out after ${FILE_WORKER_OP_TIMEOUT_MS}ms`));
      }, FILE_WORKER_OP_TIMEOUT_MS);
      pending.set(id, { resolve, reject, timer });
      try {
        proc.stdin.write(`${JSON.stringify({ ...request, id })}\n`);
      } catch (err) {
        pending.delete(id);
        clearTimeout(timer);
        closeWorker();
        reject(err);
      }
    });
  };

  return { runOp, close: closeWorker };
}

export function buildBwrapArgs({
  readOnly,
  denyNetwork = undefined,
  includeRoSocket = true,
  env = process.env,
}) {
  // Isolate PID and IPC namespaces BEFORE mounting /proc so /proc/*/environ
  // cannot expose the parent Pi runtime's API keys or daemon environment.
  const args = [
    "--ro-bind",
    "/",
    "/",
    "--dev",
    "/dev",
    "--unshare-pid",
    "--unshare-ipc",
    "--proc",
    "/proc",
    "--die-with-parent",
  ];
  const home = path.resolve(env.HOME || os.homedir());
  const workspace = env.SYKE_SANDBOX_WORKSPACE ? path.resolve(env.SYKE_SANDBOX_WORKSPACE) : null;
  const runtimeRoot = env.SYKE_SANDBOX_RUNTIME ? path.resolve(env.SYKE_SANDBOX_RUNTIME) : null;
  const roSocket =
    includeRoSocket && env.SYKE_SANDBOX_NO_IPC !== "1" && env.SYKE_DAEMON_RO_SOCKET
      ? path.resolve(env.SYKE_DAEMON_RO_SOCKET)
      : null;
  const effectiveDenyNetwork =
    denyNetwork !== undefined
      ? Boolean(denyNetwork)
      : env.SYKE_SANDBOX_DENY_NET === "1"
        ? true
        : env.SYKE_SANDBOX_DENY_NET === "0"
          ? false
          : Boolean(readOnly);

  if (effectiveDenyNetwork) {
    args.push("--unshare-net");
  }
  if (readOnly) {
    const runtimeTmp = runtimeRoot ? path.join(runtimeRoot, "tmp") : null;
    if (runtimeTmp && existsSync(runtimeTmp)) {
      args.push("--bind", runtimeTmp, runtimeTmp);
    } else {
      args.push("--tmpfs", "/tmp");
    }
  } else {
    if (workspace && existsSync(workspace)) {
      args.push("--bind", workspace, workspace);
    }
    if (runtimeRoot && existsSync(runtimeRoot)) {
      args.push("--bind", runtimeRoot, runtimeRoot);
    } else {
      args.push("--tmpfs", "/tmp");
    }
  }

  // Mask IPC socket directories (including XDG_RUNTIME_DIR and tmpdir UID fallbacks)
  // so privileged daemon-<user>.sock is hidden, then selectively expose ONLY the
  // restricted RO socket if present.
  const ipcMaskDirs = new Set([
    path.join(home, ".config", "syke"),
    path.join(home, ".syke", "run"),
  ]);
  if (env.XDG_RUNTIME_DIR && String(env.XDG_RUNTIME_DIR).trim()) {
    ipcMaskDirs.add(path.join(path.resolve(String(env.XDG_RUNTIME_DIR).trim()), "syke"));
  }
  if (typeof process.getuid === "function") {
    ipcMaskDirs.add(path.join(os.tmpdir(), `syke-uid-${process.getuid()}`));
  }
  if (roSocket) {
    ipcMaskDirs.add(path.dirname(roSocket));
  }
  const maskedIpc = new Set();
  for (const dir of ipcMaskDirs) {
    const candidates = [path.resolve(dir)];
    try {
      const realDir = nativeRealpath(dir);
      if (realDir && realDir !== candidates[0]) candidates.push(realDir);
    } catch {
      // ignore non-existent dirs
    }
    for (const candidate of candidates) {
      if (maskedIpc.has(candidate)) continue;
      try {
        if (existsSync(candidate) && statSync(candidate).isDirectory()) {
          maskedIpc.add(candidate);
          args.push("--tmpfs", candidate);
        }
      } catch {
        // ignore
      }
    }
  }
  if (roSocket && isRestrictedDaemonSocketPath(roSocket) && existsSync(roSocket)) {
    args.push("--bind", roSocket, roSocket);
  }

  // Helper to mask both a path and its symlink target cleanly (tmpfs for dirs, /dev/null for files).
  const maskedTargets = new Set();
  const maskTarget = (target) => {
    const resolved = path.resolve(target);
    if (maskedTargets.has(resolved)) return;
    let st;
    try {
      st = statSync(resolved);
    } catch {
      try {
        const lst = lstatSync(resolved);
        // Skip dangling symlinks so bwrap never crashes mounting over a missing target.
        if (lst.isSymbolicLink()) return;
        st = lst;
      } catch {
        return;
      }
    }
    maskedTargets.add(resolved);
    if (st.isDirectory()) {
      args.push("--tmpfs", resolved);
    } else {
      args.push("--ro-bind", "/dev/null", resolved);
    }
  };

  const maskPathAndReal = (target) => {
    maskTarget(target);
    try {
      const realTarget = nativeRealpath(target);
      if (realTarget && realTarget !== path.resolve(target)) {
        maskTarget(realTarget);
      }
    } catch {
      // ignore dangling symlinks
    }
  };

  // Mask credential directories with empty tmpfs and credential files with /dev/null.
  for (const denied of collectDenyPaths(env)) {
    try {
      maskPathAndReal(denied);
    } catch {
      // ignore
    }
  }

  // Mask .env, .env.*, .envrc in ~/.syke, workspace, and $HOME.
  const envScanDirs = [path.join(home, ".syke"), home];
  if (workspace) envScanDirs.push(workspace);
  for (const scanDir of envScanDirs) {
    try {
      if (!existsSync(scanDir) || !statSync(scanDir).isDirectory()) continue;
      for (const entry of readdirSync(scanDir)) {
        if (isDeniedEnvBasename(entry)) {
          maskPathAndReal(path.join(scanDir, entry));
        }
      }
    } catch {
      // ignore unreadable dirs
    }
  }
  return args;
}

function shellQuote(arg) {
  return `'${String(arg).replaceAll("'", "'\"'\"'")}'`;
}

function isExecutableFile(filePath) {
  try {
    accessSync(filePath, constants.X_OK);
    return statSync(filePath).isFile();
  } catch {
    return false;
  }
}

export function modelToolShell() {
  // Prefer modern bash when executable (honors TMPDIR and avoids stock macOS
  // bash 3.2 quirks); fall back to /bin/bash, then /bin/sh. Never inherit
  // $SHELL (e.g. zsh), whose heredoc scratch ignores TMPDIR and targets /tmp/zsh.
  for (const candidate of ["/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash"]) {
    if (isExecutableFile(candidate)) return candidate;
  }
  return "/bin/sh";
}

function makeSubprocessOperations(runOp) {
  const readOperations = {
    readFile: async (filePath) => {
      const response = await runOp({ op: "readFile", path: filePath });
      return Buffer.from(response.data, "base64");
    },
    access: async (filePath) => {
      await runOp({ op: "access", path: filePath, mode: constants.R_OK });
    },
    detectImageMimeType: async (filePath) => {
      const response = await runOp({ op: "detectImageMimeType", path: filePath });
      return response.mime;
    },
  };
  const writeOperations = {
    writeFile: async (filePath, content) => {
      await runOp({ op: "writeFile", path: filePath, content });
    },
    mkdir: async (filePath) => {
      await runOp({ op: "mkdir", path: filePath });
    },
  };
  const editOperations = {
    readFile: readOperations.readFile,
    writeFile: writeOperations.writeFile,
    access: async (filePath) => {
      await runOp({
        op: "access",
        path: filePath,
        mode: constants.R_OK | constants.W_OK,
      });
    },
  };
  return { readOperations, writeOperations, editOperations };
}

function makeRestrictedJsReadOperations(env = process.env) {
  return {
    readFile: async (filePath) => {
      assertPathAllowed(filePath, env);
      const st = await stat(filePath);
      if (!st.isFile()) {
        throw new Error(`Refusing to read non-regular file: ${filePath}`);
      }
      if (st.size > MAX_SANDBOX_READ_BYTES) {
        throw new Error(`File exceeds 20 MiB read limit (${st.size} bytes): ${filePath}`);
      }
      return await readFile(filePath);
    },
    access: async (filePath) => {
      assertPathAllowed(filePath, env);
      await access(filePath, constants.R_OK);
    },
    detectImageMimeType: async (filePath) => {
      assertPathAllowed(filePath, env);
      return await readImageHeader12(filePath);
    },
  };
}

function makeRestrictedJsWriteOperations(env = process.env) {
  return {
    writeFile: async (filePath, content) => {
      assertWritePathAllowed(filePath, env);
      await writeFile(filePath, content, "utf8");
    },
    mkdir: async (filePath) => {
      assertWritePathAllowed(filePath, env);
      await mkdir(filePath, { recursive: true });
    },
  };
}

function makeRestrictedJsEditOperations(env, readOperations, writeOperations) {
  return {
    readFile: readOperations.readFile,
    writeFile: writeOperations.writeFile,
    access: async (filePath) => {
      assertWritePathAllowed(filePath, env);
      await access(filePath, constants.R_OK | constants.W_OK);
    },
  };
}

function effectiveBashToolEnv(baseEnv, bashEnv, getTurnContext) {
  const merged = { ...baseEnv, ...(bashEnv || {}) };
  const ctx = typeof getTurnContext === "function" ? getTurnContext() : null;
  if (ctx) {
    if (ctx.ipcToken) merged.SYKE_IPC_TOKEN = String(ctx.ipcToken);
    else if (ctx.ipcToken === null && merged.SYKE_DYNAMIC_IPC_TOKEN === "1") {
      delete merged.SYKE_IPC_TOKEN;
    }
    if (ctx.askHop !== null && ctx.askHop !== undefined) {
      merged.SYKE_ASK_HOP = String(ctx.askHop);
    }
    if (ctx.askVisited !== null && ctx.askVisited !== undefined) {
      merged.SYKE_ASK_VISITED = String(ctx.askVisited);
    }
  }
  const out = modelToolEnvironment(merged);
  if (baseEnv.SYKE_SANDBOX_NO_IPC === "1") {
    delete out.SYKE_IPC_TOKEN;
    delete out.SYKE_DAEMON_RO_SOCKET;
  }
  return out;
}

export function createSykeToolsExtension({ getTurnContext = null } = {}) {
  return function registerSykeToolsWithOptions(pi) {
    const cwd = process.cwd();
    const env = process.env;
    const readOnly = env.SYKE_TOOL_READONLY === "1";
    const noIpc = env.SYKE_SANDBOX_NO_IPC === "1";
    const untrustedReadOnly = noIpc && readOnly && env.SYKE_SANDBOX_DENY_NET === "1";
    const rawBackend = String(env.SYKE_SANDBOX_BACKEND || "").trim().toLowerCase();
    const unknownBackend =
      Boolean(rawBackend) && !["seatbelt", "bwrap", "restricted_js"].includes(rawBackend);
    const backend = resolveSandboxBackend(env);

    const registerShutdownHook = (closeFn) => {
      if (typeof pi.on === "function") {
        pi.on("session_shutdown", () => {
          closeFn();
        });
      }
    };

    if (backend === "seatbelt") {
      const profile = String(env.SYKE_TOOL_SANDBOX_PROFILE || "").trim();
      const fileWorker = createPersistentFileWorker(
        () => ({
          bin: "/usr/bin/sandbox-exec",
          args: ["-f", profile, process.execPath, "--input-type=module", "-e", persistentWorkerScript],
        }),
        env,
      );
      registerShutdownHook(fileWorker.close);
      const { readOperations, writeOperations, editOperations } =
        makeSubprocessOperations(fileWorker.runOp);
      const sandboxedBashCommand = [
        "exec /usr/bin/sandbox-exec",
        '-f "$SYKE_TOOL_SANDBOX_PROFILE"',
        '"$SYKE_TOOL_SHELL" -c "$SYKE_TOOL_COMMAND"',
      ].join(" ");
      const seatbeltBashSpawn = ({ command, cwd: bashCwd, env: bashEnv }) => ({
        command: sandboxedBashCommand,
        cwd: bashCwd,
        env: {
          ...effectiveBashToolEnv(env, bashEnv, getTurnContext),
          SYKE_TOOL_SANDBOX_PROFILE: profile,
          SYKE_SANDBOX_BACKEND: "seatbelt",
          SYKE_TOOL_SHELL: modelToolShell(),
          SYKE_TOOL_COMMAND: command,
        },
      });
      pi.registerTool(createReadTool(cwd, { operations: readOperations }));
      if (!untrustedReadOnly) {
        pi.registerTool(
          createBashTool(cwd, {
            operations: makeSandboxedBashOperations(seatbeltBashSpawn, { env }),
          }),
        );
      }
      if (!readOnly) {
        pi.registerTool(createEditTool(cwd, { operations: editOperations }));
        pi.registerTool(createWriteTool(cwd, { operations: writeOperations }));
      }
      registerSykeNativeAgentTools(pi, { env, readOnly, noIpc, getTurnContext });
      return;
    }

    if (backend === "bwrap") {
      const bwrapBin = resolveBwrapBinary(env);
      if (bwrapBin) {
        const fileWorker = createPersistentFileWorker(
          () => ({
            bin: bwrapBin,
            args: [
              ...buildBwrapArgs({ readOnly, includeRoSocket: false, env }),
              "--",
              process.execPath,
              "--input-type=module",
              "-e",
              persistentWorkerScript,
            ],
          }),
          env,
        );
        registerShutdownHook(fileWorker.close);
        const { readOperations, writeOperations, editOperations } =
          makeSubprocessOperations(fileWorker.runOp);
        const bwrapBashSpawn = ({ command, cwd: bashCwd, env: bashEnv }) => {
          const effectiveEnv = { ...env, ...bashEnv };
          const bwrapArgs = buildBwrapArgs({ readOnly, includeRoSocket: !noIpc, env: effectiveEnv });
          const bwrapBashCommand = [
            `exec ${shellQuote(bwrapBin)}`,
            ...bwrapArgs.map(shellQuote),
            '-- "$SYKE_TOOL_SHELL" -c "$SYKE_TOOL_COMMAND"',
          ].join(" ");
          return {
            command: bwrapBashCommand,
            cwd: bashCwd,
            env: {
              ...effectiveBashToolEnv(env, bashEnv, getTurnContext),
              SYKE_SANDBOX_BACKEND: "bwrap",
              SYKE_TOOL_SHELL: modelToolShell(),
              SYKE_TOOL_COMMAND: command,
            },
          };
        };
        pi.registerTool(createReadTool(cwd, { operations: readOperations }));
        if (!untrustedReadOnly) {
          pi.registerTool(
            createBashTool(cwd, {
              operations: makeSandboxedBashOperations(bwrapBashSpawn, { env }),
            }),
          );
        }
        if (!readOnly) {
          pi.registerTool(createEditTool(cwd, { operations: editOperations }));
          pi.registerTool(createWriteTool(cwd, { operations: writeOperations }));
        }
        registerSykeNativeAgentTools(pi, { env, readOnly, noIpc, getTurnContext });
        return;
      }
    }

    // Fail-closed fallback (`restricted_js`): Windows or Linux without OS sandbox.
    const readOps = makeRestrictedJsReadOperations(env);
    pi.registerTool(createReadTool(cwd, { operations: readOps }));
    if (!readOnly && !unknownBackend && getRestrictedJsWriteRoots(env).length > 0) {
      const writeOps = makeRestrictedJsWriteOperations(env);
      const editOps = makeRestrictedJsEditOperations(env, readOps, writeOps);
      pi.registerTool(createEditTool(cwd, { operations: editOps }));
      pi.registerTool(createWriteTool(cwd, { operations: writeOps }));
    }
    registerSykeNativeAgentTools(pi, { env, readOnly, noIpc, getTurnContext });
  };
}

export default function registerSykeTools(pi) {
  return createSykeToolsExtension()(pi);
}
