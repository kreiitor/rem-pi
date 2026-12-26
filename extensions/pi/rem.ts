import { randomUUID } from "node:crypto";
import { RemClient, repositoryIdFor, type ClientOptions } from "./client.ts";
import { Type } from "typebox";
import { memoryCommand } from "./commands.ts";
import { quotedIntentScope } from "./episode.ts";
import { engineTimeouts, reviewTools, semanticLimits, taskCheckpointsEnabled } from "./settings.ts";
import {
  configuredSemanticRecall, formatGeneralRecall, generalObservations, recallGeneral,
  type GeneralRecallRanker, type RecallCard, type SemanticRecall,
} from "./general-memory.ts";
import { configuredMemoryModel, memoryEndpoint, type MemoryModel } from "./memory-model.ts";
import { checkNpmResolution, readNpmProject } from "./npm-project.ts";
import { ProjectMemoryTurn } from "./project-memory.ts";
import { probeScopes } from "./probes.ts";
import type {
  ExtensionAPI,
  ExtensionContext,
  ToolExecutionEndEvent,
  ToolExecutionStartEvent,
} from "@earendil-works/pi-coding-agent";

type JsonObject = Record<string, unknown>;
type RemOptions = ClientOptions & {
  autoStart?: boolean;
  memoryModel?: MemoryModel;
  recallRanker?: GeneralRecallRanker;
  semanticRecall?: SemanticRecall;
};
type Runtime = {
  client: RemClient;
  sessionId: string;
  turnId: string;
  token: string;
  mode: "suggest";
  toolActions: number;
  memoryInputBound: number;
  projectMemory?: ProjectMemoryTurn;
  general?: { prompt: string; anchor?: string; cards?: RecallCard[] };
};

const MEMORY_INPUT_LIMIT = 384;

function asObject(value: unknown): JsonObject {
  return value && typeof value === "object" ? value as JsonObject : {};
}

export function registerRem(pi: ExtensionAPI, options: RemOptions = {}) {
  let runtime: Runtime | null = null;
  let activation: "automatic" | "enabled" | "disabled" = "automatic";
  let startFailure: string | undefined;

  function generalEnabled() {
    return process.env.REM_GENERAL_MEMORY !== "0";
  }

  let semantic: SemanticRecall | undefined = options.semanticRecall;
  let semanticError: string | undefined;
  let semanticGate: ReturnType<typeof semanticLimits> = {};
  try {
    semanticGate = semanticLimits();
    semantic ??= configuredSemanticRecall();
  } catch (error) {
    semantic = undefined;
    semanticError = error instanceof Error ? error.message : "Invalid semantic recall configuration.";
  }
  let relevance: MemoryModel | undefined;
  if (semantic && !options.recallRanker && process.env.REM_RECALL_RELEVANCE !== "0") {
    try {
      relevance = options.memoryModel ?? (memoryEndpoint() ? configuredMemoryModel() : undefined);
    } catch {
      // The deterministic relevance rules remain available without a chat model.
    }
  }
  function retrieveGeneral(prompt: string, call: (operation: string, payload: JsonObject) => Promise<JsonObject>, diagnostics = false) {
    return recallGeneral(prompt, call, options.recallRanker, semantic, semanticGate, relevance, diagnostics);
  }

  function memoryCall(active: Runtime) {
    return async (operation: string, payload: JsonObject) => {
      const tagged = ["save_episode", "capture_memory", "general_search_page", "recall_general", "deliver_general"];
      if (tagged.includes(operation) && process.env.REM_CONTEXT) {
        try {
          payload = { ...payload, context: JSON.parse(process.env.REM_CONTEXT) };
        } catch {
          throw new Error("INVALID_CONTEXT");
        }
      }
      return active.client.call(operation, {
        token: active.token, ...(operation === "get_episode" || operation === "save_episode" ? {} : { turn_id: active.turnId }), ...payload,
      }, active.sessionId);
    };
  }

  async function closeSession(stop: "shutdown" | "disabled") {
    const previous = runtime;
    runtime = null;
    if (!previous) return;
    try {
      await previous.client.call("close", {
        token: previous.token,
        turn_id: previous.turnId,
        stop,
        usage: { tool_actions: previous.toolActions },
      }, previous.sessionId);
    } catch {
      // Shutting down Pi must not wait for a failed engine.
    }
    previous.client.close();
  }

  async function startSession(ctx: ExtensionContext, reason: string): Promise<Runtime> {
    if (runtime) await closeSession("shutdown");
    let client: RemClient;
    try {
      client = new RemClient(ctx.cwd, options);
    } catch (error) {
      startFailure = error instanceof Error && error.message.startsWith("REM_ENGINE_")
        ? error.message : "REM could not start the configured Python interpreter.";
      throw error;
    }
    const sessionId = ctx.sessionManager.getSessionId();
    const mode = "suggest";
    try {
      const started = await client.call("open", {
        worktree: repositoryIdFor(ctx.cwd),
        mode,
        reason,
      }, sessionId);
      runtime = {
        client,
        sessionId,
        turnId: randomUUID(),
        token: String(started.token),
        mode,
        toolActions: 0,
        memoryInputBound: 0,
      };
      startFailure = undefined;
      return runtime;
    } catch (error) {
      client.close();
      const code = error instanceof Error ? error.message : "";
      const detail = code === "REM timeout" ? " (startup timed out)"
        : /^[A-Z][A-Z_]{2,40}$/.test(code) ? " (" + code + ")" : "";
      startFailure = "REM engine did not start" + detail
        + ". Install Python 3.12 with SQLite or set REM_PYTHON, and check project-directory permissions.";
      throw error;
    }
  }

  pi.on("session_start", async (event, ctx) => {
    const automatic = options.autoStart || process.env.REM_MODE === "suggest"
      || (process.env.REM_MODE !== "off" && (options.memoryModel !== undefined || Boolean(memoryEndpoint())));
    if (activation === "disabled" || (activation === "automatic" && !automatic)) {
      await closeSession("shutdown");
      return;
    }
    try {
      await startSession(ctx, event.reason);
    } catch {
      runtime = null;
    }
  });

  if (taskCheckpointsEnabled()) {
    pi.registerTool({
      name: "rem_checkpoint",
      label: "Manage REM task checkpoint",
      description: "Start, read or update a plan scoped to a REM task ID. Read before writing and use its current revision.",
      parameters: Type.Object({
        action: Type.Union([Type.Literal("start"), Type.Literal("read"), Type.Literal("write")]),
        task: Type.Optional(Type.String({ minLength: 6, maxLength: 45 })),
        checkpoint: Type.Optional(Type.String({ minLength: 1, maxLength: 3000 })),
        revision: Type.Optional(Type.Integer({ minimum: 0 })),
        hours: Type.Optional(Type.Integer({ minimum: 1, maximum: 720 })),
      }, { additionalProperties: false }),
      execute: async (_id, params, _signal, _update, ctx) => {
        const active = runtime;
        if (!active || !ctx.sessionManager.getSessionFile() || ctx.sessionManager.getSessionId() !== active.sessionId) {
          throw new Error("A persisted Pi session with REM enabled is required.");
        }
        if (!["start", "read", "write"].includes(params.action)) throw new Error("Unsupported checkpoint action.");
        const result = await memoryCall(active)("task_checkpoint", params);
        return { content: [{ type: "text", text: JSON.stringify(result) }], details: {} };
      },
    });
  }

  if (process.env.REM_AGENT_PROPOSALS === "1") {
    pi.registerTool({
      name: "rem_propose_memory",
      label: "Propose REM memory",
      description: "Call with no arguments for citable entries and failures. Propose a reviewable experience only if it changes a future decision. Skip facts available from the repository, transient readings and one-off requests. State the choice in decision, without the answer. For intentions cite the user, quote their instruction in statement and quote the trigger in scope. Beliefs and skills need a successful observation beyond file inspection. Cite failures separately in failure_entries and untested boundaries in unknown. Use replaces with fresh evidence, including to resolve or reopen a question. Preserve scope, verification order and search cues.",
      parameters: Type.Object({
        candidate: Type.Optional(Type.Object({
          kind: Type.Union([Type.Literal("belief"), Type.Literal("skill"), Type.Literal("intention"), Type.Literal("uncertainty")]),
          statement: Type.String({ minLength: 1, maxLength: 280 }),
          decision: Type.String({ minLength: 1, maxLength: 240 }),
          unknown: Type.Optional(Type.String({ minLength: 1, maxLength: 160 })),
          failure_entries: Type.Optional(Type.Array(Type.String({ minLength: 1, maxLength: 80 }), { maxItems: 3 })),
          scope: Type.String({ minLength: 1, maxLength: 240 }),
          verify: Type.String({ minLength: 1, maxLength: 500 }),
          terms: Type.Array(Type.String({ minLength: 1, maxLength: 40 }), { minItems: 1, maxItems: 6 }),
          entries: Type.Array(Type.String({ minLength: 1, maxLength: 80 }), { minItems: 1, maxItems: 6 }),
        }, { additionalProperties: false })),
        replaces: Type.Optional(Type.String({ pattern: "^gm[1-9][0-9]*$" })),
      }, { additionalProperties: false }),
      execute: async (id, { candidate, replaces }, _signal, _update, ctx) => {
        const active = runtime;
        if (!active || !active.projectMemory || !generalEnabled() || !ctx.sessionManager.getSessionFile()
          || ctx.sessionManager.getSessionId() !== active.sessionId) {
          throw new Error("Persistent Pi session memory is unavailable.");
        }
        const sources = active.projectMemory.proposalSources(ctx);
        if (!candidate) {
          const pending_review = active.general?.cards?.filter((card) => card.observation_tool
            && sources.results.some((result) => result.tool === card.observation_tool))
            .map(({ id, statement, scope, verify }) => ({ id, statement, scope, verify }));
          return { content: [{ type: "text", text: JSON.stringify({ ...sources, pending_review }) }], details: {} };
        }
        const allowed = new Set(sources.results.map((source) => source.entry_id));
        if (candidate.kind === "intention" || candidate.kind === "uncertainty") allowed.add(sources.user);
        let proposal = candidate;
        if (candidate.kind === "intention") {
          const scope = quotedIntentScope(ctx.sessionManager.getBranch(), sources.user, candidate.statement, candidate.scope);
          if (!scope || !candidate.entries.includes(sources.user)) {
            throw new Error("For an intention, quote the user instruction in statement and its recurring trigger in scope. Cite the user.");
          }
          proposal = { ...candidate, scope, entries: [sources.user] };
        }
        if (!candidate.entries.every((entry) => allowed.has(entry))) throw new Error("Cite eligible entries from the current run.");
        const failures = new Set(sources.failures.map((source) => source.entry_id));
        if (candidate.failure_entries?.some((entry) => !failures.has(entry))) throw new Error("Cite only reported failures from this run.");
        active.projectMemory.queueProposal(id, proposal, replaces);
        return { content: [{ type: "text", text: "Proposal queued for source validation and human review after this run." }], details: {} };
      },
    });
  }

  async function lookupNpm(active: Runtime, cwd: string, turnId: string) {
    const project = readNpmProject(cwd);
    if (!project) return null;
    const { beliefs } = await active.client.call("lookup", {
      token: active.token, turn_id: turnId, scope: project.scope, task_tag: "npm",
    }, active.sessionId);
    const belief = asObject(Array.isArray(beliefs) ? beliefs[0] : null);
    const refs = Array.isArray(belief.evidence_ids) ? belief.evidence_ids as string[] : [];
    const outcome = belief.status === "supported"
      ? belief.value === true ? "resolved in a previous check" : "was not found in a previous check"
      : belief.status === "conflicted" ? "has conflicting observations" : "has no usable evidence for this fingerprint";
    return { project, belief, refs, message: `${project.name} ${outcome}${refs.length ? " [" + refs.join(", ") + "]" : ""}.` };
  }

  async function recordNpmCheck(active: Runtime, cwd: string, turnId: string): Promise<string> {
    const project = readNpmProject(cwd);
    if (!project) return "Add .rem.json with npmDependency to configure a project check.";
    const { name, scope } = project;
    const call = { call_id: randomUUID(), action: "check", target: null, scope };
    const payload = { token: active.token, turn_id: turnId };
    await active.client.call("observe", { ...payload, events: [{ kind: "start", ...call }] }, active.sessionId);
    const start = Date.now();
    let outcome = checkNpmResolution(cwd, name);
    try {
      if (readNpmProject(cwd)?.scope.deps !== scope.deps) outcome = "environment_error";
    } catch {
      outcome = "environment_error";
    }
    const receipt = await active.client.call("observe", {
      ...payload,
      events: [{ kind: "end", ...call, outcome, executed: true, duration_ms: Date.now() - start }],
    }, active.sessionId);
    const result = receipt.events as JsonObject[];
    return `${name}: ${String(result[0].outcome)} [${String(result[0].event_id)}]`;
  }

  pi.on("before_agent_start", async (event, ctx) => {
    if (!runtime) return;
    const prompt = event.messageType === "user" ? event.prompt : event.message.content.toString();
    runtime.turnId = randomUUID();
    runtime.toolActions = 0;
    runtime.memoryInputBound = 0;
    runtime.projectMemory = undefined;
    runtime.general = undefined;
    if (event.messageType === "user") {
      const general = generalEnabled();
      let hasProbes = false;
      try {
        hasProbes = probeScopes(ctx.cwd).length > 0;
      } catch {
        ctx.ui.notify("REM could not read .rem-probes.json or its scope files.", "warning");
      }
      if (general || hasProbes) {
        const previous = ctx.sessionManager.getBranch().findLast((entry) => (
          entry.type === "message" && entry.message.role === "assistant"
        ));
        runtime.projectMemory = new ProjectMemoryTurn(prompt, previous?.id, hasProbes);
        if (general && ctx.sessionManager.getSessionFile()) runtime.general = { prompt };
      }
    }
  });

  pi.on("context", async (event, ctx) => {
    const base = event.messages.filter((message) => {
      const candidate = asObject(message);
      return candidate.role !== "custom" || candidate.customType !== "rem-context";
    });
    const withoutMemory = base.length === event.messages.length ? undefined : { messages: base };
    const active = runtime;
    if (!active) return withoutMemory;
    const projectMemory = active.projectMemory;
    if (projectMemory) {
      const call = memoryCall(active);
      const branch = ctx.sessionManager.getBranch();
      const start = branch.findLastIndex((entry) => entry.type === "message" && entry.message.role === "user");
      const anchor = branch[start]?.id;
      const probeHint = await projectMemory.recall(ctx.cwd, call, anchor).catch(() => "");
      const general = active.general;
      let generalHint = "";
      if (general) {
        if (anchor && !general.anchor) {
          general.anchor = anchor;
          const hint = await retrieveGeneral(general.prompt, call).catch(() => undefined);
          if (hint?.refs.length && runtime === active && active.projectMemory === projectMemory) {
            const receipt = await call("deliver_general", { after_entry: anchor, refs: hint.refs }).catch(() => null);
            if (receipt?.recorded) {
              projectMemory.setGeneralDelivery(hint.refs, anchor);
              general.cards = hint.cards;
            }
          }
        }
        if (general.anchor === anchor && general.cards?.length) {
          const observations = generalObservations(branch.slice(start + 1));
          const remaining: RecallCard[] = [];
          const notices: string[] = [];
          for (const card of general.cards) {
            const observed = card.observation_tool && observations.get(card.observation_tool);
            if (!observed) {
              remaining.push(card);
              continue;
            }
            projectMemory.markGeneralWithheld(card.id, observed);
            notices.push(JSON.stringify({ id: card.id, scope: card.scope,
              verify: card.verify, observation_entry: observed }));
          }
          const review = notices.length ? [
            "REM withheld prior beliefs or open questions after a result from their named verifier. Check the result, scope and operation order. If rem_propose_memory is enabled, calling it without arguments shows the previous notes and citable entries.",
            ...notices,
          ].join("\n") : "";
          generalHint = [formatGeneralRecall(remaining).content, review].filter(Boolean).join("\n\n");
        }
      }
      if (runtime !== active || active.projectMemory !== projectMemory) return withoutMemory;
      const currentProbe = probeHint && projectMemory.stillApplies(ctx.cwd) ? probeHint : "";
      const content = [currentProbe, generalHint].filter(Boolean).join("\n\n");
      if (content) {
        active.memoryInputBound += Buffer.byteLength(content, "utf8");
        return { messages: [...base, {
          role: "custom" as const, customType: "rem-context", content, display: false, timestamp: Date.now(),
        }] };
      }
      if (projectMemory.hasProbes) return withoutMemory;
    }
    try {
      const memory = await lookupNpm(active, ctx.cwd, active.turnId);
      if (!memory || (!memory.refs.length && memory.belief.status !== "unknown")) return withoutMemory;
      const content = "REM project memory (Node CommonJS resolution, last observations)\n" + memory.message;
      const size = Buffer.byteLength(content, "utf8");
      if (size > MEMORY_INPUT_LIMIT) return withoutMemory;
      await active.client.call("report_offer", {
        token: active.token, turn_id: active.turnId, scope: memory.project.scope,
        expected_revision: memory.belief.revision, decision: "injected", refs: memory.refs, input_bound: size,
      }, active.sessionId);
      if (runtime !== active) return withoutMemory;
      active.memoryInputBound += size;
      return { messages: [...base, {
        role: "custom" as const, customType: "rem-context", content, display: false, timestamp: Date.now(),
      }] };
    } catch {
      return withoutMemory;
    }
  });

  pi.on("tool_execution_start", async (event: ToolExecutionStartEvent, ctx) => {
    if (runtime?.projectMemory) {
      try {
        const input = asObject(event.args);
        runtime.projectMemory.toolStarted(event.toolCallId, event.toolName, input);
        if (event.toolName === "bash") runtime.projectMemory.start(ctx.cwd, event.toolCallId, input.command);
      } catch {
        // Misconfigured memory must not block Pi's tools.
      }
    }
    if (runtime) runtime.toolActions += 1;
  });

  pi.on("tool_execution_end", async (event: ToolExecutionEndEvent, ctx) => {
    if (!runtime || !runtime.turnId) return;
    try {
      runtime.projectMemory?.toolFinished(ctx.cwd, event.toolCallId, event.toolName, event.isError);
    } catch {
      // A malformed or temporarily incomplete file must not interrupt the host.
    }
    if (event.toolName === "bash") {
      runtime.projectMemory?.finish(ctx.cwd, event.toolCallId, event.isError, event.result.content);
    }
  });

  pi.on("agent_settled", async (event, ctx) => {
    const active = runtime;
    if (!active) return;
    if (!event.aborted && active.projectMemory) {
      try {
        await active.projectMemory.settle(ctx, (operation, payload) => active.client.call(operation, {
          token: active.token, ...payload,
        }, active.sessionId), active.turnId);
        for (const draft of active.projectMemory.reviewDrafts) {
          ctx.ui.notify(`REM has a pending draft. Inspect /rem draft ${draft} before publishing.`);
        }
        if (active.projectMemory.skippedProposals.length) {
          ctx.ui.notify("REM kept the episode without a draft: " + active.projectMemory.skippedProposals.join(", "));
        }
        if (active.projectMemory.proposalErrors.length) {
          ctx.ui.notify("REM rejected a queued proposal: " + active.projectMemory.proposalErrors.join(", "), "warning");
        }
      } catch {
        ctx.ui.notify("REM could not settle project memory for this run.", "warning");
      }
    }
    try {
      await active.client.call("close", {
        token: active.token,
        turn_id: active.turnId,
        stop: event.aborted ? "aborted" : "finished",
        usage: { tool_actions: active.toolActions, memory_input_bound: active.memoryInputBound },
      }, active.sessionId);
    } catch {
      return;
    }
  });

  pi.on("session_shutdown", () => closeSession("shutdown"));

  pi.registerCommand("rem", {
    description: "Inspect, check, or toggle REM project memory",
    handler: async (args, ctx) => {
      const [command] = args.trim().split(/\s+/, 1);
      let commandTurn: { runtime: Runtime; id: string } | undefined;
      try {
        if (command === "setup") {
          let engineError: string | undefined;
          try {
            engineTimeouts();
          } catch (error) {
            engineError = error instanceof Error ? error.message : "Invalid engine timeouts.";
          }
          let modelStatus = "Memory model configuration is valid. Use /rem distill to try it.";
          if (!options.memoryModel) {
            try {
              configuredMemoryModel();
            } catch (error) {
              modelStatus = error instanceof Error ? error.message : "Check your memory model configuration.";
            }
          }
          const episodeStatus = ctx.sessionManager.getSessionFile()
            ? (generalEnabled() ? "Automatic episode capture and recall are enabled when REM is on."
              : "General capture and recall are disabled by REM_GENERAL_MEMORY=0.")
            : "Start Pi with session persistence to capture episodes.";
          const recallStatus = semantic ? "Recall uses identifiers, BM25, and semantic retrieval."
            : "Recall uses identifiers and BM25. Set an embedding endpoint or model for semantic retrieval.";
          const relevanceStatus = options.recallRanker ? "The custom ranker selects cards."
            : relevance ? "The memory model selects cards when embeddings are available, with local fallback."
              : "Local relevance rules select cards.";
          let probeStatus: string;
          try {
            const probes = probeScopes(ctx.cwd);
            probeStatus = probes.length
              ? `Project probes: ${probes.length} available, ${probes.filter(({ probe }) => probe.review).length} require approval. Use /rem probes.`
              : "No active project probes. Configure .rem-probes.json for local measurements without a memory model.";
          } catch {
            probeStatus = "Invalid .rem-probes.json or unreadable scope files. Check /rem probes.";
          }
          ctx.ui.notify([runtime ? "REM is on." : "REM is off. Use /rem on.", episodeStatus, probeStatus,
            recallStatus, relevanceStatus, modelStatus, reviewTools().length
              ? "Local reading comparisons enabled for configured tools. Publication requires approval."
              : "Local reading comparisons off. Configure REM_REVIEW_TOOLS for trusted read-only tools.",
            semanticError, engineError ?? startFailure].filter(Boolean).join("\n"));
          return;
        }
        if (command === "off" || command === "disable") {
          activation = "disabled";
          await closeSession("disabled");
          ctx.ui.notify("REM disabled for this session");
          return;
        }
        if (command === "on" || command === "enable") {
          activation = "enabled";
          if (!runtime || !runtime.client.available || runtime.sessionId !== ctx.sessionManager.getSessionId()) {
            await startSession(ctx, "startup");
          }
          ctx.ui.notify("REM enabled in " + runtime?.mode + " mode");
          return;
        }
        if (!runtime) {
          ctx.ui.notify("REM is off. Use /rem on to enable memory for this session.");
          return;
        }
        if (command === "check" || command === "status" || !command) {
          const active = runtime;
          const turnId = randomUUID();
          commandTurn = { runtime: active, id: turnId };
          if (command === "check") {
            ctx.ui.notify(await recordNpmCheck(active, ctx.cwd, turnId));
          } else {
            const memory = await lookupNpm(active, ctx.cwd, turnId);
            ctx.ui.notify(memory?.message ?? "REM is on. Use /rem recall <task> to inspect project memory.");
          }
          return;
        }
        await memoryCommand(args, ctx, runtime.sessionId, memoryCall(runtime), options.memoryModel, retrieveGeneral);
      } catch (error) {
        if (startFailure && ["on", "enable"].includes(command)) {
          ctx.ui.notify(startFailure, "warning");
        } else if (error instanceof Error && ["status", "check", "probes", "capture", "episode", "recall", "why", "forget",
          "sources", "question", "distill", "rewrite", "dream", "drafts", "draft", "approve", "reject", "restore", "task", "cache"].includes(command)) {
          const messages: Record<string, string> = {
            INVALID_CONTEXT: "REM_CONTEXT must be a JSON object of up to eight short, non-sensitive labels.",
            DIFFERENT_CONTEXT: "The observed contexts differ. Distill a separate card instead of replacing this one.",
            REVISION_REUSES_EPISODE: "This episode already appears in the card's version history. Use fresh evidence or explicitly restore a historical version.",
            REVISION_REQUIRES_NEW_SOURCE: "The candidate needs a new cited tool result or user observation. Copied evidence does not count.",
            USER_INTENT_REQUIRED: "An intention needs a direct user entry from this episode.",
            INVALID_VERIFIER: "Use a named, read-only measurement tool or supply a plain verification step.",
            INVALID_CANDIDATE: "Check the draft fields and lengths. Use one-line text, a subject up to 40 characters, decision and scope up to 240 each, statement up to 280 and verification up to 500.",
            QUESTION_MEASUREMENT_REQUIRED: "This question needs a fresh result from its named verifier as the first action in a new request.",
            SUCCESSFUL_TOOL_EVIDENCE_REQUIRED: "A belief or skill needs a paired, successful tool observation. Keep an unanswered question open.",
            RESTORE_REQUIRES_HISTORICAL_VERSION: "Choose an earlier approved version of this card to restore.",
            STALE_REVISION: "Check the card's current version with /rem why before changing it.",
            PROBE_SCOPE_CHANGED: "The probe or its files changed. Measure again before approving this baseline.",
            PROBE_MEASUREMENT_REQUIRED: "For a reviewed project probe, run its baseline again instead of rewriting the measurement.",
          };
          ctx.ui.notify("REM: " + (messages[error.message] ?? error.message), "warning");
        } else {
          ctx.ui.notify("REM could not complete this operation. Check Python and the project memory directory.", "warning");
        }
      } finally {
        if (commandTurn) {
          const { runtime: active, id } = commandTurn;
          await active.client.call("close", {
            token: active.token, turn_id: id, stop: "finished", usage: {},
          }, active.sessionId).catch(() => undefined);
        }
      }
    },
  });
}

export default function rem(pi: ExtensionAPI) {
  registerRem(pi, {
    dataDirectory: process.env.REM_DATA_DIR,
    python: process.env.REM_PYTHON,
  });
}
