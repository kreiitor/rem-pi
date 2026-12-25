import { randomUUID } from "node:crypto";
import { RemClient, repositoryIdFor, type ClientOptions } from "./client.ts";
import { Type } from "typebox";
import { collectLatestEpisode } from "./episode.ts";
import {
  configuredSemanticRecall, distillEpisode, episodeSources, formatGeneralRecall, generalObservations, previewRecallCard, recallGeneral,
  type GeneralRecallRanker, type RecallCard, type SemanticRecall,
} from "./general-memory.ts";
import { configuredMemoryModel, memoryEndpoint, type MemoryModel } from "./memory-model.ts";
import { checkNpmResolution, readNpmProject } from "./npm-project.ts";
import { ProjectMemoryTurn, recallProjectMemory } from "./project-memory.ts";
import { probeScopes, reviewScopes } from "./probes.ts";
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
  enabled: boolean;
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

  function taskEnabled() {
    return process.env.REM_TASK_CHECKPOINTS === "1";
  }

  let semantic: SemanticRecall | undefined = options.semanticRecall;
  let semanticError: string | undefined;
  try {
    semantic ??= configuredSemanticRecall();
  } catch (error) {
    semanticError = error instanceof Error ? error.message : "Invalid semantic recall configuration.";
  }
  const scoreSetting = (value: string | undefined) => {
    if (!value?.trim()) return undefined;
    const score = Number(value);
    return Number.isFinite(score) && score >= 0 && score <= 1 ? score : undefined;
  };
  const semanticGate = {
    threshold: scoreSetting(process.env.REM_SEMANTIC_MIN_SCORE),
    margin: scoreSetting(process.env.REM_SEMANTIC_MIN_MARGIN),
  };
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

  async function saveLatestEpisode(ctx: ExtensionContext, active: Runtime) {
    const episode = collectLatestEpisode(ctx);
    const saved = await active.client.call("save_episode", {
      token: active.token, ...episode,
    }, active.sessionId);
    return { episode, saved };
  }

  function memoryCall(active: Runtime) {
    return (operation: string, payload: JsonObject) => active.client.call(operation, {
      token: active.token, ...(operation === "get_episode" ? {} : { turn_id: active.turnId }), ...payload,
    }, active.sessionId);
  }

  async function startSession(ctx: ExtensionContext, reason: string): Promise<Runtime> {
    if (runtime) {
      const previous = runtime;
      runtime = null;
      try {
        await previous.client.call("close", {
          token: previous.token,
          turn_id: previous.turnId,
          stop: "shutdown",
          usage: {},
        }, previous.sessionId);
      } catch {
        // Starting another session must not depend on the old engine still being available.
      }
      previous.client.close();
    }
    const client = new RemClient(ctx.cwd, options);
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
        enabled: true,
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
      if (runtime) {
        const previous = runtime;
        runtime = null;
        previous.client.close();
      }
      return;
    }
    try {
      await startSession(ctx, event.reason);
    } catch {
      runtime = null;
    }
  });

  if (taskEnabled()) {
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
        if (!active?.enabled || !ctx.sessionManager.getSessionFile() || ctx.sessionManager.getSessionId() !== active.sessionId) {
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
      description: "List citable entries from the current run with no arguments, or propose one reviewable memory draft using those entry IDs. If fresh evidence changes an approved note, cite the observation and set replaces to that note's ID. Describe the conditions of the new measurement in scope. Keep still-valid verification prerequisites, action order and search cues for the same subject. Leave the note alone when the evidence does not support a change.",
      parameters: Type.Object({
        candidate: Type.Optional(Type.Object({
          kind: Type.Union([Type.Literal("belief"), Type.Literal("skill"), Type.Literal("intention"), Type.Literal("uncertainty")]),
          statement: Type.String({ minLength: 1, maxLength: 280 }),
          scope: Type.String({ minLength: 1, maxLength: 160 }),
          verify: Type.String({ minLength: 1, maxLength: 500 }),
          terms: Type.Array(Type.String({ minLength: 1, maxLength: 40 }), { minItems: 1, maxItems: 6 }),
          entries: Type.Array(Type.String({ minLength: 1, maxLength: 80 }), { minItems: 1, maxItems: 6 }),
        }, { additionalProperties: false })),
        replaces: Type.Optional(Type.String({ pattern: "^gm[1-9][0-9]*$" })),
      }, { additionalProperties: false }),
      execute: async (id, { candidate, replaces }, _signal, _update, ctx) => {
        const active = runtime;
        if (!active?.enabled || !active.projectMemory || !generalEnabled() || !ctx.sessionManager.getSessionFile()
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
        if (!candidate.entries.every((entry) => allowed.has(entry))) throw new Error("Cite eligible entries from the current run.");
        active.projectMemory.queueProposal(id, candidate, replaces);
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
    if (!runtime?.enabled) return;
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
    if (!active?.enabled) return withoutMemory;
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
            "REM withheld prior beliefs after a result from their named verifier. Check the result, scope and operation order. If rem_propose_memory is enabled, calling it without arguments shows the prior statements for comparison and citable entries.",
            ...notices,
          ].join("\n") : "";
          generalHint = [formatGeneralRecall(remaining).content, review].filter(Boolean).join("\n\n");
        }
      }
      if (runtime !== active || active.projectMemory !== projectMemory) return withoutMemory;
      const content = [probeHint, generalHint].filter(Boolean).join("\n\n");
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
    if (runtime?.projectMemory && event.toolName === "bash") {
      try {
        runtime.projectMemory.start(ctx.cwd, event.toolCallId, asObject(event.args).command);
      } catch {
        // Misconfigured memory must not block Pi's tools.
      }
    }
    if (runtime?.enabled) runtime.toolActions += 1;
  });

  pi.on("tool_execution_end", async (event: ToolExecutionEndEvent, ctx) => {
    if (!runtime?.enabled || !runtime.turnId) return;
    if (event.toolName === "bash") {
      runtime.projectMemory?.finish(ctx.cwd, event.toolCallId, event.isError, event.result.content);
    }
  });

  pi.on("agent_settled", async (event, ctx) => {
    const active = runtime;
    if (!active?.enabled) return;
    if (!event.aborted && active.projectMemory) {
      try {
        await active.projectMemory.settle(ctx, (operation, payload) => active.client.call(operation, {
          token: active.token, ...payload,
        }, active.sessionId), active.turnId);
        for (const draft of active.projectMemory.reviewDrafts) {
          ctx.ui.notify(`REM recorded a measurement for review. Inspect /rem draft ${draft} before publishing.`);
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

  pi.on("session_shutdown", async () => {
    const previous = runtime;
    runtime = null;
    if (!previous) return;
    try {
      await previous.client.call("close", {
        token: previous.token,
        turn_id: previous.turnId,
        stop: "shutdown",
        usage: { tool_actions: previous.toolActions },
      }, previous.sessionId);
    } catch {
      // Shutting down Pi must not wait for a failed engine.
    }
    previous.client.close();
  });

  pi.registerCommand("rem", {
    description: "Inspect, check, or toggle REM project memory",
    handler: async (args, ctx) => {
      const [command, value] = args.trim().split(/\s+/, 2);
      let commandTurn: { runtime: Runtime; id: string } | undefined;
      try {
        if (command === "setup") {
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
          ctx.ui.notify([runtime?.enabled ? "REM is on." : "REM is off. Use /rem on.", episodeStatus, probeStatus,
            recallStatus, relevanceStatus, modelStatus, process.env.REM_REVIEW_TOOLS?.trim()
              ? "Local reading comparisons enabled for configured tools. Publication requires approval."
              : "Local reading comparisons off. Configure REM_REVIEW_TOOLS for trusted read-only tools.",
            semanticError, startFailure].filter(Boolean).join("\n"));
          return;
        }
        if (command === "off" || command === "disable") {
          activation = "disabled";
          const previous = runtime;
          runtime = null;
          if (previous) {
            try {
              await previous.client.call("close", {
                token: previous.token, turn_id: previous.turnId, stop: "disabled", usage: {},
              }, previous.sessionId);
            } finally {
              previous.client.close();
            }
          }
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
        if (!runtime || !runtime.enabled) {
          ctx.ui.notify("REM is off. Use /rem on to enable memory for this session.");
          return;
        }
        if (command === "probes" && !value) {
          const scopes = probeScopes(ctx.cwd);
          if (!scopes.length) {
            ctx.ui.notify("No active probes. Check .rem-probes.json and its scopeFiles in this project.");
            return;
          }
          const call = memoryCall(runtime);
          const results = [];
          for (const { probe, scope } of scopes) {
            const detail = { id: probe.id, terms: probe.terms, scope: scope.slice(0, 12), baseline: probe.baseline };
            if (!probe.review) {
              results.push({ ...detail, mode: "automatic" });
              continue;
            }
            const result = await call("recall_memory", { probes: [{ id: probe.id, scope, review: true }] });
            const [group] = result.groups as JsonObject[];
            results.push({ ...detail, mode: "review", review: group.review });
          }
          ctx.ui.notify(JSON.stringify(results, null, 2));
          return;
        }
        if (command === "task") {
          if (!taskEnabled() || !ctx.sessionManager.getSessionFile() || !ctx.isIdle()) {
            throw new Error("Enable REM_TASK_CHECKPOINTS and use an idle persisted project session.");
          }
          const [, action, task, worker, ...extra] = args.trim().split(/\s+/);
          if (action === "session" && !task) {
            ctx.ui.notify(runtime.sessionId);
            return;
          }
          if (!task || extra.length || !["read", "grant", "revoke", "completed", "cancelled"].includes(action)
            || (["grant", "revoke"].includes(action) ? !worker : Boolean(worker))) {
            throw new Error("Use /rem task session, /rem task read|completed|cancelled <task>, or /rem task grant|revoke <task> <session>.");
          }
          const result = await memoryCall(runtime)("task_checkpoint", { action, task, worker });
          ctx.ui.notify(JSON.stringify(result, null, 2));
          return;
        }
        if (command === "capture") {
          if (ctx.isIdle() === false) throw new Error("Wait for the current run to settle before capturing it.");
          const { episode, saved } = await saveLatestEpisode(ctx, runtime);
          ctx.ui.notify(`REM episode ${saved.id} ${saved.created ? "saved" : "already captured"} (${episode.entries.length} entries, ${episode.tool_steps.length} tool steps). Use /rem episode ${saved.id} to inspect it.`);
          return;
        }
        if (command === "episode" && value) {
          const episode = await runtime.client.call("get_episode", {
            token: runtime.token, id: value,
          }, runtime.sessionId);
          ctx.ui.notify(JSON.stringify(episode, null, 2));
          return;
        }
        if (command === "sources" && value) {
          const episode = await memoryCall(runtime)("get_episode", { id: value });
          ctx.ui.notify(JSON.stringify(episodeSources(ctx, episode), null, 2));
          return;
        }
        if (command === "distill" || command === "rewrite") {
          if (ctx.isIdle() === false) throw new Error("Use an idle project session.");
          const [, first, second, extra] = args.trim().split(/\s+/);
          let id = command === "distill" ? first : second;
          const replaces = command === "rewrite" ? first : undefined;
          if ((id !== undefined && !/^ep[1-9]\d*$/.test(id)) || extra || (command === "distill" && second)
            || (command === "rewrite" && !/^gm[1-9]\d*$/.test(replaces ?? ""))) {
            throw new Error("Use /rem distill [epN] or /rem rewrite gmN [epN].");
          }
          const model = options.memoryModel ?? configuredMemoryModel();
          if (!id) id = String((await saveLatestEpisode(ctx, runtime)).saved.id);
          ctx.ui.notify("REM is asking the configured memory model for reviewable candidates.");
          const result = await distillEpisode(ctx, memoryCall(runtime), model, id, replaces);
          ctx.ui.notify(JSON.stringify(result, null, 2));
          return;
        }
        if (command === "drafts" && !value) {
          const result = await memoryCall(runtime)("review_general_draft", { decision: "list" });
          ctx.ui.notify(JSON.stringify(result, null, 2));
          return;
        }
        if (["draft", "approve", "reject"].includes(command) && /^draft[1-9]\d*$/.test(value ?? "")) {
          const result = await memoryCall(runtime)("review_general_draft", {
            id: value, decision: command === "draft" ? "inspect" : command,
            ...(command === "approve" ? { review_scopes: reviewScopes(ctx.cwd) } : {}),
          });
          const budget = command === "draft" && !result.probe ? previewRecallCard({
            id: String(result.published ?? "gm9999999999999999999"), kind: String(result.kind),
            statement: String(result.statement), scope: String(result.scope), verify: String(result.verify),
          }) : undefined;
          ctx.ui.notify(JSON.stringify({ ...result, ...(budget ? { recall_budget: budget } : {}) }, null, 2));
          return;
        }
        if (command === "restore") {
          const [, id, head, extra] = args.trim().split(/\s+/);
          if (!ctx.isIdle() || extra || ![id, head].every((ref) => /^gm[1-9]\d*$/.test(ref ?? ""))) {
            throw new Error("Use /rem restore <historical gmN> <current gmN> in an idle project session.");
          }
          const result = await memoryCall(runtime)("restore_general", { id, expected_head: head });
          ctx.ui.notify(JSON.stringify(result, null, 2));
          return;
        }
        if ((command === "why" || command === "forget") && /^gm[1-9]\d*$/.test(value ?? "")) {
          const result = await memoryCall(runtime)("inspect_general", { id: value, withdraw: command === "forget" });
          ctx.ui.notify(JSON.stringify(result, null, 2));
          return;
        }
        if (command === "recall" && value) {
          const prompt = args.trim().replace(/^recall\s+/, "");
          const call = memoryCall(runtime);
          const hint = await recallProjectMemory(probeScopes(ctx.cwd), prompt, call);
          const general = await retrieveGeneral(prompt, call, true);
          const matched = general?.matches.join("\n");
          const skipped = general?.skipped.map(({ id, bytes, reason }) => `${id} skipped (${reason}, ${bytes} bytes)`).join("\n");
          const rejected = general?.rejected.length ? "Candidates below relevance requirements: " + general.rejected.join(", ") : "";
          const content = [hint.content, general?.content].filter(Boolean).join("\n\n");
          ctx.ui.notify([content || "No relevant REM memory for the current scope.", matched, skipped, rejected]
            .filter(Boolean).join("\n\n"));
          return;
        }
        if (command === "why" && value && /^(mem|obs|ep)\d+$/.test(value)) {
          const receipt = await memoryCall(runtime)("inspect_memory", { id: value });
          ctx.ui.notify(JSON.stringify(receipt, null, 2));
          return;
        }
        if (command === "forget" && value && /^mem\d+$/.test(value)) {
          const receipt = await memoryCall(runtime)("withdraw_memory", { id: value });
          ctx.ui.notify(JSON.stringify(receipt, null, 2));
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
        if (command === "why" && value) {
          const explanation = await runtime.client.call("explain", {
            token: runtime.token, turn_id: runtime.turnId, id: value,
          }, runtime.sessionId);
          ctx.ui.notify(JSON.stringify(explanation));
          return;
        }
        if (command === "forget" && value) {
          const receipt = await runtime.client.call("withdraw", {
            token: runtime.token, turn_id: runtime.turnId, id: value, delete: false,
          }, runtime.sessionId);
          ctx.ui.notify(JSON.stringify(receipt));
          return;
        }
        ctx.ui.notify("Usage: /rem setup | /rem on | /rem off | /rem probes | /rem capture | /rem episode <id> | /rem recall <task> | /rem why <id> | /rem forget <id> | /rem sources epN | /rem distill [epN] | /rem drafts | /rem draft draftN | /rem approve draftN | /rem reject draftN | /rem rewrite gmN [epN] | /rem restore <historical gmN> <current gmN> | /rem status | /rem check");
      } catch (error) {
        if (startFailure && ["on", "enable"].includes(command)) {
          ctx.ui.notify(startFailure, "warning");
        } else if (error instanceof Error && ["status", "check", "probes", "capture", "episode", "recall", "why", "forget",
          "sources", "distill", "rewrite", "drafts", "draft", "approve", "reject", "restore", "task"].includes(command)) {
          const messages: Record<string, string> = {
            REVISION_REUSES_EPISODE: "This episode already appears in the card's version history. Use fresh evidence or explicitly restore a historical version.",
            REVISION_REQUIRES_NEW_SOURCE: "The candidate needs a new cited tool result or user observation. Copied evidence does not count.",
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
