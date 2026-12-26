import type { ExtensionContext } from "@earendil-works/pi-coding-agent";
import { collectLatestEpisode } from "./episode.ts";
import { distillEpisode, episodeSources, previewRecallCard, type EngineCall, type recallGeneral } from "./general-memory.ts";
import { configuredMemoryModel, type MemoryModel } from "./memory-model.ts";
import { conditions, probeScopes, reviewEnvironment } from "./probes.ts";
import { recallProjectMemory } from "./project-memory.ts";
import { memoryFeatures, reviewTools, taskCheckpointsEnabled } from "./settings.ts";

type JsonObject = Record<string, unknown>;
type Recall = (prompt: string, call: EngineCall, diagnostics: boolean) => ReturnType<typeof recallGeneral>;

async function saveLatestEpisode(ctx: ExtensionContext, call: EngineCall) {
  const episode = collectLatestEpisode(ctx);
  const saved = await call("save_episode", { ...episode });
  return { episode, saved };
}

export async function memoryCommand(args: string, ctx: ExtensionContext, sessionId: string, call: EngineCall,
  modelOverride: MemoryModel | undefined, retrieveGeneral: Recall) {
  const [command, value] = args.trim().split(/\s+/, 2);
  if (args.trim() === "cache clear" && ctx.isIdle()) {
    const result = await call("vector_cache", { action: "clear" });
    ctx.ui.notify(JSON.stringify(result));
    return;
  }
  if (command === "dream") {
    const [, action, keep, retire, extra] = args.trim().split(/\s+/);
    if (!ctx.isIdle() || (action && (!["merge", "propose"].includes(action) || extra
      || ![keep, retire].every((id) => /^gm[1-9]\d*$/.test(id ?? ""))))) {
      throw new Error("Use /rem dream, /rem dream propose gmN gmN or /rem dream merge <keep gmN> <retire gmN> in an idle session.");
    }
    const result = await call("dream", { action: action || "preview", keep, retire, consolidate: memoryFeatures().has("dream") });
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if (command === "probes" && !value) {
    const scopes = probeScopes(ctx.cwd);
    if (!scopes.length) {
      ctx.ui.notify("No active probes. Check .rem-probes.json and its scopeFiles in this project.");
      return;
    }
    const results = [];
    for (const { probe, scope } of scopes) {
      const detail = { id: probe.id, terms: probe.terms, scope: scope.slice(0, 12), baseline: probe.baseline };
      if (!probe.review) {
        results.push({ ...detail, mode: "automatic" });
        continue;
      }
      const result = await call("recall_memory", { probes: [{ id: probe.id, scope, review: true }], conditions: conditions(scopes) });
      const [group] = result.groups as JsonObject[];
      results.push({ ...detail, mode: "review", review: group.review });
    }
    ctx.ui.notify(JSON.stringify(results, null, 2));
    return;
  }
  if (command === "task") {
    if (!taskCheckpointsEnabled() || !ctx.sessionManager.getSessionFile() || !ctx.isIdle()) {
      throw new Error("Enable REM_TASK_CHECKPOINTS and use an idle persisted project session.");
    }
    const [, action, task, worker, ...extra] = args.trim().split(/\s+/);
    if (action === "session" && !task) {
      ctx.ui.notify(sessionId);
      return;
    }
    if (!task || extra.length || !["read", "grant", "revoke", "completed", "cancelled"].includes(action)
      || (["grant", "revoke"].includes(action) ? !worker : Boolean(worker))) {
      throw new Error("Use /rem task session, /rem task read|completed|cancelled <task>, or /rem task grant|revoke <task> <session>.");
    }
    const result = await call("task_checkpoint", { action, task, worker });
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if (command === "capture") {
    if (ctx.isIdle() === false) throw new Error("Wait for the current run to settle before capturing it.");
    const { episode, saved } = await saveLatestEpisode(ctx, call);
    ctx.ui.notify(`REM episode ${saved.id} ${saved.created ? "saved" : "already captured"} (${episode.entries.length} entries, ${episode.tool_steps.length} tool steps). Use /rem episode ${saved.id} to inspect it.`);
    return;
  }
  if (command === "episode" && value) {
    const episode = await call("get_episode", { id: value });
    ctx.ui.notify(JSON.stringify(episode, null, 2));
    return;
  }
  if (command === "sources" && value) {
    const episode = await call("get_episode", { id: value });
    ctx.ui.notify(JSON.stringify(episodeSources(ctx, episode), null, 2));
    return;
  }
  if (command === "question") {
    const parts = args.trim().slice(command.length).split("|").map((part) => part.trim());
    if (!ctx.isIdle() || parts.length !== 3 || parts.some((part) => !part)) {
      throw new Error("Use /rem question <subject> | <decision> | <check or @tool> after the task settles.");
    }
    const [subject, decision, check] = parts;
    if (check.startsWith("@") && !reviewTools().includes(check.slice(1))) {
      throw new Error("Use a tool listed in REM_REVIEW_TOOLS or write a plain verification step.");
    }
    const { saved } = await saveLatestEpisode(ctx, call);
    const result = await call("open_question", { episode: saved.id, subject, decision, check });
    ctx.ui.notify(JSON.stringify(result, null, 2));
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
    const model = modelOverride ?? configuredMemoryModel();
    if (!id) id = String((await saveLatestEpisode(ctx, call)).saved.id);
    ctx.ui.notify("REM is asking the configured memory model for reviewable candidates.");
    const result = await distillEpisode(ctx, call, model, id, replaces);
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if (command === "drafts" && !value) {
    const result = await call("review_general_draft", { decision: "list" });
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if (["draft", "approve", "reject"].includes(command) && /^draft[1-9]\d*$/.test(value ?? "")) {
    const result = await call("review_general_draft", {
      id: value, decision: command === "draft" ? "inspect" : command,
      ...(command === "approve" ? reviewEnvironment(ctx.cwd) : {}),
    });
    const budget = command === "draft" && !result.probe ? previewRecallCard({
      id: String(result.published ?? "gm9999999999999999999"), kind: String(result.kind),
      statement: String(result.statement), scope: String(result.scope), verify: String(result.verify),
      decision: typeof result.decision === "string" ? result.decision : undefined,
      unknown: typeof result.unknown === "string" ? result.unknown : undefined,
    }) : undefined;
    ctx.ui.notify(JSON.stringify({ ...result, ...(budget ? { recall_budget: budget } : {}) }, null, 2));
    return;
  }
  if (command === "restore") {
    const [, id, head, extra] = args.trim().split(/\s+/);
    if (!ctx.isIdle() || extra || ![id, head].every((ref) => /^gm[1-9]\d*$/.test(ref ?? ""))) {
      throw new Error("Use /rem restore <historical gmN> <current gmN> in an idle project session.");
    }
    const result = await call("restore_general", { id, expected_head: head });
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if ((command === "why" || command === "forget") && /^gm[1-9]\d*$/.test(value ?? "")) {
    const result = await call("inspect_general", { id: value, withdraw: command === "forget" });
    ctx.ui.notify(JSON.stringify(result, null, 2));
    return;
  }
  if (command === "recall" && value) {
    const prompt = args.trim().replace(/^recall\s+/, "");
    const hint = await recallProjectMemory(probeScopes(ctx.cwd), prompt, call);
    const general = await retrieveGeneral(prompt, call, true);
    const matched = general?.matches.join("\n");
    const skipped = general?.skipped.map(({ id, bytes, reason }) => `${id} skipped (${reason}, ${bytes} bytes)`).join("\n");
    const rejected = general?.rejected.length ? "Candidates below relevance requirements: " + general.rejected.join(", ") : "";
    const conflicts = general?.conflicts?.length ? "Excluded by scope or task: " + general.conflicts.join(", ") : "";
    const content = [hint.content, general?.content].filter(Boolean).join("\n\n");
    ctx.ui.notify([content || "No relevant REM memory for the current scope.", matched, skipped, rejected, conflicts]
      .filter(Boolean).join("\n\n"));
    return;
  }
  if (command === "why" && value && /^(mem|obs|ep)\d+$/.test(value)) {
    const receipt = await call("inspect_memory", { id: value });
    ctx.ui.notify(JSON.stringify(receipt, null, 2));
    return;
  }
  if (command === "forget" && value && /^mem\d+$/.test(value)) {
    const receipt = await call("withdraw_memory", { id: value });
    ctx.ui.notify(JSON.stringify(receipt, null, 2));
    return;
  }
  if (command === "why" && value) {
    const explanation = await call("explain", { id: value });
    ctx.ui.notify(JSON.stringify(explanation));
    return;
  }
  if (command === "forget" && value) {
    const receipt = await call("withdraw", { id: value, delete: false });
    ctx.ui.notify(JSON.stringify(receipt));
    return;
  }
  ctx.ui.notify("Usage: /rem setup | /rem on | /rem off | /rem probes | /rem capture | /rem episode <id> | /rem recall <task> | /rem why <id> | /rem forget <id> | /rem sources epN | /rem distill [epN] | /rem dream | /rem drafts | /rem draft draftN | /rem approve draftN | /rem reject draftN | /rem rewrite gmN [epN] | /rem restore <historical gmN> <current gmN> | /rem status | /rem check\n/rem question <subject> | <decision> | <check or @tool>");
}
