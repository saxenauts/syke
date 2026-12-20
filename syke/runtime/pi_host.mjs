#!/usr/bin/env node
/**
 * Syke bundled Pi 0.87.1 RPC host.
 *
 * Boots directly from the pre-bundled Pi ESM bundle with Node's V8 compile
 * cache enabled and registers Syke's tools and harness hooks via inline
 * extensionFactories (zero jiti startup overhead).
 *
 * Speaks strict LF-only JSONL RPC over stdin/stdout, supporting Pi's native
 * session/steering/thinking/model commands plus Syke's dynamic
 * `set_turn_context` command for zero-restart per-turn Space/MEMEX/IPC updates.
 */

import module from "node:module";
import path from "node:path";
import process from "node:process";
import { StringDecoder } from "node:string_decoder";

if (typeof module.enableCompileCache === "function") {
  try {
    const cacheDir =
      process.env.SYKE_V8_COMPILE_CACHE ||
      (process.env.SYKE_SANDBOX_RUNTIME
        ? path.join(process.env.SYKE_SANDBOX_RUNTIME, "v8-cache")
        : undefined);
    module.enableCompileCache(cacheDir);
  } catch {
    // Compile cache is purely an optimization; ignore restricted paths.
  }
}

process.env.PI_CODING_AGENT = "true";
process.env.AI_AGENT = "pi";
process.emitWarning = () => {};

const {
  SessionManager,
  SettingsManager,
  compact,
  createAgentSessionFromServices,
  createAgentSessionRuntime,
  createAgentSessionServices,
  getAgentDir,
  resolveCliModel,
} = await import("./node_modules/@earendil-works/pi-coding-agent/dist/bundle/index.js");

const {
  createSykeToolsExtension,
  shutdownSykeTools,
} = await import("./syke-tools.mjs");

// ---------------------------------------------------------------------------
// Strict LF-only JSONL framing (mirrors Pi's dist/modes/rpc/jsonl.js)
// ---------------------------------------------------------------------------

function serializeJsonLine(value) {
  return `${JSON.stringify(value)}\n`;
}

function attachJsonlLineReader(stream, onLine) {
  const decoder = new StringDecoder("utf8");
  let buffer = "";
  const emitLine = (line) => {
    onLine(line.endsWith("\r") ? line.slice(0, -1) : line);
  };
  const onData = (chunk) => {
    buffer += typeof chunk === "string" ? chunk : decoder.write(chunk);
    while (true) {
      const nl = buffer.indexOf("\n");
      if (nl === -1) return;
      emitLine(buffer.slice(0, nl));
      buffer = buffer.slice(nl + 1);
    }
  };
  const onEnd = () => {
    buffer += decoder.end();
    if (buffer.length > 0) {
      emitLine(buffer);
      buffer = "";
    }
  };
  stream.on("data", onData);
  stream.on("end", onEnd);
  return () => {
    stream.off("data", onData);
    stream.off("end", onEnd);
  };
}

function toJsonAssistantMessageEvent(event) {
  if (event && event.type === "toolcall_start" && event.partial) {
    const toolCall = event.partial.content?.[event.contentIndex];
    if (toolCall?.type === "toolCall") {
      const { partial: _partial, ...rest } = event;
      return { ...rest, id: toolCall.id, toolName: toolCall.name };
    }
  }
  if (!event || !("partial" in event)) return event;
  const { partial: _partial, ...rest } = event;
  return rest;
}

function toJsonEvent(event) {
  if (!event || event.type !== "message_update") return event;
  if (event.message?.role !== "assistant") return event;
  return {
    type: "message_update",
    usage: event.message.usage,
    assistantMessageEvent: toJsonAssistantMessageEvent(event.assistantMessageEvent),
  };
}

// ---------------------------------------------------------------------------
// CLI flag parser (matches PiRuntime._build_rpc_launch_command)
// ---------------------------------------------------------------------------

function parseArgs(argv) {
  const parsed = {
    provider: undefined,
    model: undefined,
    thinking: undefined,
    sessionDir: undefined,
    systemPrompt: undefined,
    skills: [],
    useSandboxTools: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--provider" && i + 1 < argv.length) {
      parsed.provider = argv[++i];
    } else if (arg === "--model" && i + 1 < argv.length) {
      parsed.model = argv[++i];
    } else if (arg === "--thinking" && i + 1 < argv.length) {
      parsed.thinking = argv[++i];
    } else if (arg === "--session-dir" && i + 1 < argv.length) {
      parsed.sessionDir = argv[++i];
    } else if (arg === "--system-prompt" && i + 1 < argv.length) {
      parsed.systemPrompt = argv[++i];
    } else if (arg === "--skill" && i + 1 < argv.length) {
      parsed.skills.push(argv[++i]);
    } else if (arg === "--syke-sandbox-tools") {
      parsed.useSandboxTools = true;
    }
  }
  return parsed;
}

const COMPACTION_CHECKPOINT_INSTRUCTIONS = [
  "Summarize the conversation concisely so Syke can continue seamlessly without losing grounding.",
  "Always preserve these exact sections when present:",
  "## Active Space & Scope",
  "## Active Constraints & Preferences",
  "## Open Request or Ongoing Work",
  "## Exact Identifiers, Paths & Memory IDs",
  "## Running Background Workers or Peer Checks",
  "## Unverified Claims (keep observed separate from inferred)",
].join("\n");

// ---------------------------------------------------------------------------
// Host startup
// ---------------------------------------------------------------------------

const args = parseArgs(process.argv.slice(2));
const cwd = process.cwd();
const agentDir = getAgentDir();

const rawStdoutWrite = process.stdout.write.bind(process.stdout);
// Route stray console.log from dependencies to stderr so stdout remains pure JSONL.
console.log = (...items) => {
  process.stderr.write(`${items.map(String).join(" ")}\n`);
};

function emit(obj) {
  rawStdoutWrite(serializeJsonLine(obj));
}

function okResponse(id, command, data) {
  if (data === undefined) {
    return { id, type: "response", command, success: true };
  }
  return { id, type: "response", command, success: true, data };
}

function errResponse(id, command, message) {
  return { id, type: "response", command, success: false, error: String(message) };
}

// Per-turn mutable host context (updated via `set_turn_context`, never requires restart).
let turnContext = {
  customPrompt: null,
  sections: null,
  ipcToken: null,
  askHop: null,
  askVisited: null,
  spaceId: null,
  threadId: null,
  turnId: null,
  mode: "standard",
  blockingBudgetMs: 0,
  waitWorkersDefault: true,
};

function getTurnContext() {
  return turnContext;
}

const sykeHarnessExtension = (pi) => {
  pi.on("before_agent_start", async (event) => {
    const ctx = getTurnContext();
    if (event && event.systemPromptOptions) {
      if (typeof ctx.customPrompt === "string" && ctx.customPrompt.trim()) {
        event.systemPromptOptions.customPrompt = ctx.customPrompt;
      }
      if (ctx.sections && typeof ctx.sections === "object") {
        const nextSections = { ...(event.systemPromptOptions.sections || {}) };
        for (const [key, val] of Object.entries(ctx.sections)) {
          if (!key || key === "preamble") continue;
          if (val === null || val === undefined || val === "") {
            delete nextSections[key];
          } else {
            nextSections[key] = String(val);
          }
        }
        event.systemPromptOptions.sections = nextSections;
      }
    }
  });

  pi.on("session_before_compact", async (event, ctx) => {
    try {
      if (
        !event?.preparation ||
        !ctx?.model ||
        typeof ctx?.modelRegistry?.getApiKeyAndHeaders !== "function"
      ) {
        return undefined;
      }
      const auth = await ctx.modelRegistry.getApiKeyAndHeaders(ctx.model);
      if (!auth?.ok || !auth.apiKey) return undefined;
      const result = await compact(
        event.preparation,
        ctx.model,
        auth.apiKey,
        auth.headers,
        COMPACTION_CHECKPOINT_INSTRUCTIONS,
        event.signal,
      );
      if (result) {
        return { compaction: result };
      }
    } catch (err) {
      process.stderr.write(`Syke compaction hook fallback: ${err?.message || err}\n`);
    }
    return undefined;
  });
};

const extensionFactories = [sykeHarnessExtension];
if (args.useSandboxTools || process.env.SYKE_SANDBOX_BACKEND || process.env.SYKE_TOOL_READONLY === "1") {
  extensionFactories.unshift(
    createSykeToolsExtension({
      getTurnContext,
      emitHostEvent: emit,
    }),
  );
}

const useCustomTools = extensionFactories.length > 1;
const sessionManager = args.sessionDir
  ? SessionManager.create(cwd, args.sessionDir)
  : SessionManager.create(cwd);

let activeThinkingLevel = args.thinking;

const createRuntime = async ({ cwd: rtCwd, agentDir: rtAgentDir, sessionManager: sm, sessionStartEvent }) => {
  const settingsManager = SettingsManager.create(rtCwd, rtAgentDir, { projectTrusted: true });
  const services = await createAgentSessionServices({
    cwd: rtCwd,
    agentDir: rtAgentDir,
    settingsManager,
    modelRuntimeSignal: AbortSignal.timeout(15_000),
    resourceLoaderOptions: {
      additionalSkillPaths: args.skills,
      noExtensions: true,
      noSkills: true,
      noPromptTemplates: true,
      noThemes: true,
      noContextFiles: true,
      systemPrompt: args.systemPrompt,
      extensionFactories,
    },
  });

  let selectedModel;
  if (args.model) {
    const resolved = await resolveCliModel({
      cliProvider: args.provider,
      cliModel: args.model,
      modelRuntime: services.modelRuntime,
      signal: AbortSignal.timeout(15_000),
    });
    if (resolved?.error) {
      throw new Error(resolved.error);
    }
    selectedModel = resolved?.model;
  }

  const isResumedSession =
    sessionStartEvent?.reason === "resume" || sessionStartEvent?.reason === "fork";
  const savedThinkingEntries =
    isResumedSession && typeof sm?.getBranch === "function"
      ? sm.getBranch().filter((entry) => entry?.type === "thinking_level_change" && entry?.thinkingLevel)
      : [];
  const hasSavedThinking = savedThinkingEntries.length > 0;
  const savedThinkingLevel = hasSavedThinking
    ? savedThinkingEntries[savedThinkingEntries.length - 1].thinkingLevel
    : undefined;

  const created = await createAgentSessionFromServices({
    services,
    sessionManager: sm,
    sessionStartEvent,
    model: selectedModel,
    thinkingLevel: hasSavedThinking ? savedThinkingLevel : activeThinkingLevel,
    noTools: useCustomTools,
  });

  if (created.session.model && !hasSavedThinking && activeThinkingLevel) {
    created.session.setThinkingLevel(activeThinkingLevel);
  }

  return {
    ...created,
    services,
    diagnostics: services.diagnostics || [],
  };
};

const runtimeHost = await createAgentSessionRuntime(createRuntime, {
  cwd,
  agentDir,
  sessionManager,
});

let session = runtimeHost.session;
let unsubscribe = null;
let shuttingDown = false;

async function rebindSession() {
  session = runtimeHost.session;
  await session.bindExtensions({
    uiContext: {
      select: async () => undefined,
      confirm: async () => false,
      input: async () => undefined,
      editor: async () => undefined,
      notify: (message, type) => {
        emit({ type: "extension_ui_notify", message, level: type || "info" });
      },
      setStatus: () => {},
      setWorkingMessage: () => {},
      setWidget: () => {},
      setFooter: () => {},
      setHeader: () => {},
      setTitle: () => {},
      custom: async () => undefined,
      pasteToEditor: () => {},
      setEditorText: () => {},
      getEditorText: () => "",
      setEditorComponent: () => {},
      getToolsExpanded: () => false,
      setToolsExpanded: () => {},
    },
    commandContextActions: {
      waitForIdle: () => session.agent.waitForIdle(),
      newSession: (options) => runtimeHost.newSession(options),
      fork: (entryId) => runtimeHost.fork(entryId),
      navigateTree: async () => ({ cancelled: true }),
      switchSession: (sessionPath, options) => runtimeHost.switchSession(sessionPath, options),
      reload: () => session.reload(),
    },
    shutdownHandler: () => {
      void shutdown(0);
    },
    onError: (err) => {
      emit({
        type: "extension_error",
        extensionPath: err?.extensionPath,
        event: err?.event,
        error: err?.error,
      });
    },
  });

  if (unsubscribe) {
    try {
      unsubscribe();
    } catch {
      // ignore prior unsubscribe errors
    }
  }
  unsubscribe = session.subscribe((event) => {
    emit(toJsonEvent(event));
  });
}

async function shutdown(code = 0) {
  if (shuttingDown) return;
  shuttingDown = true;
  try {
    shutdownSykeTools();
  } catch {
    // ignore
  }
  try {
    if (unsubscribe) unsubscribe();
  } catch {
    // ignore
  }
  try {
    await runtimeHost.dispose?.();
  } catch {
    try {
      await session.dispose?.();
    } catch {
      // ignore
    }
  }
  process.exit(code);
}

for (const sig of process.platform === "win32" ? ["SIGTERM"] : ["SIGTERM", "SIGHUP"]) {
  process.on(sig, () => {
    void shutdown(sig === "SIGHUP" ? 129 : 143);
  });
}

await rebindSession();

async function handleCommand(command) {
  const id = command.id;
  switch (command.type) {
    case "set_turn_context": {
      const patch = command.context && typeof command.context === "object" ? command.context : {};
      if (command.reset) {
        turnContext = {
          customPrompt: null,
          sections: null,
          ipcToken: null,
          askHop: null,
          askVisited: null,
          spaceId: null,
          threadId: null,
          turnId: null,
          mode: "standard",
          blockingBudgetMs: 0,
          waitWorkersDefault: true,
        };
      }
      turnContext = { ...turnContext, ...patch };
      return okResponse(id, "set_turn_context", { applied: true });
    }
    case "prompt": {
      let preflightSucceeded = false;
      void session
        .prompt(command.message, {
          images: command.images,
          streamingBehavior: command.streamingBehavior,
          source: "rpc",
          preflightResult: (didSucceed) => {
            if (didSucceed) {
              preflightSucceeded = true;
              emit(okResponse(id, "prompt"));
            }
          },
        })
        .catch((err) => {
          if (!preflightSucceeded) {
            emit(errResponse(id, "prompt", err?.message || err));
          } else {
            emit({ type: "error", message: String(err?.message || err) });
          }
        });
      return undefined;
    }
    case "steer": {
      await session.steer(command.message, command.images, { source: "rpc" });
      return okResponse(id, "steer");
    }
    case "follow_up": {
      await session.followUp(command.message, command.images, { source: "rpc" });
      return okResponse(id, "follow_up");
    }
    case "abort": {
      await session.abort();
      return okResponse(id, "abort");
    }
    case "clear_queue": {
      return okResponse(id, "clear_queue", session.clearQueue());
    }
    case "new_session": {
      const options = command.parentSession ? { parentSession: command.parentSession } : undefined;
      const result = await runtimeHost.newSession(options);
      if (!result.cancelled) {
        await rebindSession();
      }
      return okResponse(id, "new_session", result);
    }
    case "switch_session": {
      const result = await runtimeHost.switchSession(command.sessionPath);
      if (!result.cancelled) {
        await rebindSession();
      }
      return okResponse(id, "switch_session", result);
    }
    case "get_state": {
      return okResponse(id, "get_state", {
        model: session.model,
        thinkingLevel: session.thinkingLevel,
        isStreaming: session.isStreaming,
        isCompacting: session.isCompacting,
        steeringMode: session.steeringMode,
        followUpMode: session.followUpMode,
        sessionFile: session.sessionFile,
        sessionId: session.sessionId,
        sessionName: session.sessionName,
        autoCompactionEnabled: session.autoCompactionEnabled,
        messageCount: session.messages.length,
        pendingMessageCount: session.pendingMessageCount,
      });
    }
    case "get_session_stats": {
      return okResponse(id, "get_session_stats", session.getSessionStats());
    }
    case "set_session_name": {
      const name = String(command.name || "").trim();
      if (!name) return errResponse(id, "set_session_name", "Session name cannot be empty");
      session.setSessionName(name);
      return okResponse(id, "set_session_name");
    }
    case "set_model": {
      const models = session.modelRuntime.getAvailableSnapshot();
      const target = models.find(
        (m) => m.provider === command.provider && m.id === command.modelId,
      );
      if (!target) {
        return errResponse(id, "set_model", `Model not found: ${command.provider}/${command.modelId}`);
      }
      await session.setModel(target);
      return okResponse(id, "set_model", target);
    }
    case "set_thinking_level": {
      session.setThinkingLevel(command.level);
      activeThinkingLevel = session.thinkingLevel || command.level;
      return okResponse(id, "set_thinking_level", { thinkingLevel: session.thinkingLevel });
    }
    case "set_steering_mode": {
      session.setSteeringMode(command.mode);
      return okResponse(id, "set_steering_mode");
    }
    case "set_follow_up_mode": {
      session.setFollowUpMode(command.mode);
      return okResponse(id, "set_follow_up_mode");
    }
    case "compact": {
      const result = await session.compact(command.customInstructions);
      return okResponse(id, "compact", result);
    }
    case "set_auto_compaction": {
      session.setAutoCompactionEnabled(Boolean(command.enabled));
      return okResponse(id, "set_auto_compaction");
    }
    case "set_auto_retry": {
      session.setAutoRetryEnabled(Boolean(command.enabled));
      return okResponse(id, "set_auto_retry");
    }
    case "abort_retry": {
      session.abortRetry();
      return okResponse(id, "abort_retry");
    }
    case "get_messages": {
      return okResponse(id, "get_messages", { messages: session.messages });
    }
    case "get_entries": {
      let entries = session.sessionManager.getEntries();
      if (command.since !== undefined) {
        const idx = entries.findIndex((e) => e.id === command.since);
        if (idx === -1) return errResponse(id, "get_entries", `Entry not found: ${command.since}`);
        entries = entries.slice(idx + 1);
      }
      return okResponse(id, "get_entries", {
        entries,
        leafId: session.sessionManager.getLeafId(),
      });
    }
    case "get_last_assistant_text": {
      return okResponse(id, "get_last_assistant_text", { text: session.getLastAssistantText() });
    }
    default:
      return errResponse(id, command.type || "unknown", `Unknown command: ${command.type}`);
  }
}

attachJsonlLineReader(process.stdin, (line) => {
  if (!line.trim()) return;
  let parsed;
  try {
    parsed = JSON.parse(line);
  } catch (err) {
    emit(errResponse(undefined, "parse", `Failed to parse command: ${err?.message || err}`));
    return;
  }
  if (parsed?.type === "extension_ui_response") {
    return;
  }
  void handleCommand(parsed)
    .then((resp) => {
      if (resp) emit(resp);
    })
    .catch((err) => {
      emit(errResponse(parsed?.id, parsed?.type || "unknown", err?.message || err));
    });
});

process.stdin.on("end", () => {
  void shutdown(0);
});
