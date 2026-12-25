import type { ExtensionContext } from "@earendil-works/pi-coding-agent";
import { collectEpisode, reviewReading } from "./episode.ts";
import { collectGeneralUsage, type GeneralDelivery } from "./general-memory.ts";
import {
  artifactFingerprint,
  concernsBaseline,
  matchAcceptance,
  matchProbe,
  probeScopes,
  readProbeValue,
  relevantProbes,
  reviewScopes,
  type ProbeScope,
  type ProbeStart,
} from "./probes.ts";

type BranchEntry = ReturnType<ExtensionContext["sessionManager"]["getBranch"]>[number];
type ProbeReceipt = {
  start: ProbeStart;
  refs: RecallRef[];
  artifactBefore?: string | null;
  artifactAfter?: string | null;
  rejection?: "tool_error" | "scope_changed" | "intervention_precedes_baseline";
};
type VerifyReceipt = NonNullable<ReturnType<typeof matchAcceptance>> & {
  before?: string | null;
  after?: string | null;
  value?: ReturnType<typeof readProbeValue>;
  scopeValid?: boolean;
};
type RecallRef = { id: string; probe: string; scope: string; action?: "baseline" | "variant"; variant?: string };
type JsonObject = Record<string, unknown>;
type EngineCall = (operation: string, payload: JsonObject) => Promise<JsonObject>;
type ToolStep = ReturnType<typeof collectEpisode>["tool_steps"][number];
export type MemoryProposal = {
  kind: "belief" | "skill" | "intention" | "uncertainty";
  statement: string; scope: string; verify: string; terms: string[]; entries: string[];
};

function bashSource(step: ToolStep, entries: Map<string, BranchEntry>) {
  if (step.tool_name !== "bash" || !step.call || !step.result) return;
  const action = entries.get(step.call.entry_id);
  const result = entries.get(step.result.entry_id);
  const args = action?.type === "message" && action.message.role === "assistant"
    ? action.message.content[step.call.content_index] : undefined;
  if (args?.type !== "toolCall" || args.id !== step.call_id || args.name !== "bash"
    || result?.type !== "message" || result.message.role !== "toolResult"
    || result.message.toolName !== "bash" || result.message.toolCallId !== step.call_id) return;
  return { command: args.arguments.command, result: result.message };
}

export class ProjectMemoryTurn {
  private pending = new Map<string, ProbeReceipt>();
  private receipts = new Map<string, ProbeReceipt>();
  private verifiers = new Map<string, VerifyReceipt>();
  private interventions = new Set<string>();
  private measuredBaselines = new Set<string>();
  private completed = new Set<string>();
  private delivered = new Set<string>();
  private activeRefs: RecallRef[] = [];
  private generalDeliveries: GeneralDelivery[] = [];
  private proposals = new Map<string, { candidate: MemoryProposal; replaces?: string }>();
  readonly proposalErrors: string[] = [];
  readonly reviewDrafts: string[] = [];
  private readonly prompt: string;
  private readonly previousAssistant: string | undefined;

  readonly hasProbes: boolean;

  constructor(prompt: string, previousAssistant: string | undefined, hasProbes = true) {
    this.hasProbes = hasProbes;
    this.prompt = prompt;
    this.previousAssistant = previousAssistant;
  }

  start(cwd: string, callId: string, command: unknown) {
    if (!this.hasProbes) return;
    const scopes = probeScopes(cwd);
    const matched = matchProbe(scopes, command);
    if (!matched) {
      const verifier = matchAcceptance(scopes, command);
      if (verifier) this.verifiers.set(callId, {
        ...verifier, before: artifactFingerprint(cwd, verifier.acceptance.artifact),
      });
      return;
    }
    const acceptance = matched.variant === null ? undefined : matched.probe.variants[matched.variant].acceptance;
    const refs = this.activeRefs.filter((ref) => ref.probe === matched.probe.id && ref.scope === matched.scope
      && (matched.variant === null ? ref.action === "baseline" : ref.action === "variant" && ref.variant === matched.variant));
    this.pending.set(callId, {
      start: matched, refs, artifactBefore: acceptance && artifactFingerprint(cwd, acceptance.artifact),
    });
    if (matched.variant !== null) this.interventions.add(matched.probe.id);
  }

  finish(cwd: string, callId: string, isError: boolean, blocks: readonly { type: string; text?: string }[]) {
    if (!this.hasProbes) return;
    const receipt = this.pending.get(callId);
    this.pending.delete(callId);
    if (!receipt) {
      const verifier = this.verifiers.get(callId);
      if (!verifier) return;
      verifier.after = artifactFingerprint(cwd, verifier.acceptance.artifact);
      verifier.value = !isError ? readProbeValue(blocks) : undefined;
      try {
        const current = matchAcceptance(probeScopes(cwd), verifier.acceptance.command);
        verifier.scopeValid = current?.scope === verifier.scope
          && JSON.stringify(current.acceptance) === JSON.stringify(verifier.acceptance);
      } catch {
        verifier.scopeValid = false;
      }
      return;
    }
    const { start } = receipt;
    let rejection: ProbeReceipt["rejection"];
    if (isError) {
      rejection = "tool_error";
    } else if (start.variant === null && this.interventions.has(start.probe.id)) {
      // An override started before the baseline finished. Even an overlapping call is ambiguous.
      rejection = "intervention_precedes_baseline";
    } else {
      // A tool result is usable only if the declared assumptions match both ends.
      try {
        const current = matchProbe(probeScopes(cwd), start.command);
        if (current?.scope !== start.scope) rejection = "scope_changed";
        if (start.variant !== null) {
          const acceptance = start.probe.variants[start.variant].acceptance;
          if (acceptance && JSON.stringify(current?.probe.variants[start.variant]?.acceptance) === JSON.stringify(acceptance)) {
            receipt.artifactAfter = artifactFingerprint(cwd, acceptance.artifact);
          }
        }
      } catch {
        rejection = "scope_changed";
      }
    }
    this.receipts.set(callId, { ...receipt, rejection });
    if (!rejection && start.variant === null && readProbeValue(blocks) !== undefined) {
      this.measuredBaselines.add(start.probe.id);
    }
  }

  setGeneralDelivery(refs: string[], afterEntry: string) {
    for (const ref of refs) {
      if (!this.generalDeliveries.some((delivery) => delivery.ref === ref && delivery.after_entry === afterEntry)) {
        this.generalDeliveries.push({ ref, after_entry: afterEntry });
      }
    }
  }

  queueProposal(callId: string, candidate: MemoryProposal, replaces?: string) {
    if (this.proposals.size >= 4) throw new Error("At most four memory proposals can be queued per run.");
    this.proposals.set(callId, { candidate, replaces });
  }

  proposalSources(ctx: ExtensionContext) {
    const branch = ctx.sessionManager.getBranch();
    const start = branch.findLastIndex((entry) => entry.type === "message" && entry.message.role === "user");
    const previous = this.previousAssistant ? branch.findIndex((entry) => entry.id === this.previousAssistant) : -1;
    if (start < 0 || start <= previous || (this.previousAssistant && previous < 0)) throw new Error("No current user request.");
    const episode = collectEpisode(branch.slice(start));
    const results = episode.tool_steps.flatMap((step) => (
      step.call && step.result && !step.result.is_error && !["rem_propose_memory", "rem_checkpoint"].includes(step.tool_name)
        ? [{ entry_id: step.result.entry_id, tool: step.tool_name, call_id: step.call_id }]
        : []
    )).slice(-24);
    return { user: episode.entries[0].entry_id, results };
  }

  markGeneralWithheld(ref: string, resultEntry: string) {
    for (const delivery of this.generalDeliveries) {
      if (delivery.ref === ref) delivery.withheld_after_entry = resultEntry;
    }
  }

  async settle(ctx: ExtensionContext, call: EngineCall, turnId: string) {
    if (!ctx.sessionManager.getSessionFile()) return;
    const branch = ctx.sessionManager.getBranch();
    const anchor = this.previousAssistant ? branch.findIndex((entry) => entry.id === this.previousAssistant) : -1;
    if (this.previousAssistant && anchor < 0) return;
    const pending = branch.slice(anchor + 1);
    const userStarts = pending.flatMap((entry, index) => (
      entry.type === "message" && entry.message.role === "user" ? [index] : []
    ));
    for (const [index, start] of userStarts.entries()) {
      const segment = pending.slice(start, userStarts[index + 1]);
      if (this.completed.has(segment[0].id)) continue;
      if (!segment.some((entry) => entry.type === "message" && entry.message.role === "assistant")) continue;
      await this.capture(segment, call, turnId, ctx.cwd);
      this.completed.add(segment[0].id);
    }
  }

  private async capture(segment: BranchEntry[], call: EngineCall, turnId: string, cwd: string) {
    const episode = collectEpisode(segment);
    const entries = new Map(segment.map((entry) => [entry.id, entry]));
    const measurements: JsonObject[] = [];
    const rejections: JsonObject[] = [];
    const order = new Map(segment.map((entry, index) => [entry.id, index]));
    const reviewed = [...this.receipts.values()].some(({ start }) => start.probe.review) ? reviewScopes(cwd) : {};
    const feedback: JsonObject[] = [];
    for (const step of episode.tool_steps) {
      const receipt = this.receipts.get(step.call_id);
      if (!receipt || !step.call || !step.result || measurements.length + rejections.length >= 40) continue;
      const locate = {
        call_id: step.call_id, call_entry_id: step.call.entry_id, result_entry_id: step.result.entry_id,
      };
      const source = bashSource(step, entries);
      const { start } = receipt;
      if (!source || source.command !== start.command) {
        rejections.push({ ...locate, reason: "source_mismatch" });
        continue;
      }
      if (start.probe.review) {
        if (start.variant !== null) continue;
        const sameProbe = episode.tool_steps.filter((item) =>
          this.receipts.get(item.call_id)?.start.probe.id === start.probe.id
          && this.receipts.get(item.call_id)?.start.variant === null);
        const earlierOrParallel = episode.tool_steps.some((item) => item !== step
          && (!item.call || order.get(item.call.entry_id)! <= order.get(step.result!.entry_id)!));
        if (reviewed[start.probe.id] !== start.scope || earlierOrParallel || sameProbe.length !== 1) {
          rejections.push({ ...locate, reason: reviewed[start.probe.id] !== start.scope ? "scope_changed" : "ambiguous_measurement" });
          continue;
        }
      }
      const observed = readProbeValue(source.result.content);
      const rejection = receipt.rejection ?? (source.result.isError ? "tool_error" : observed === undefined ? "invalid_output" : null);
      const acceptance = rejection || !receipt.refs.length ? null
        : this.acceptance(step, receipt, episode.tool_steps, order, entries);
      for (const ref of receipt.refs) {
        if (feedback.length >= 32) break;
        feedback.push({ ref: ref.id, probe: start.probe.id, scope: start.scope, variant: start.variant,
          call_id: step.call_id, acceptance });
      }
      if (rejection) {
        rejections.push({ ...locate, reason: rejection });
        continue;
      }
      measurements.push({
        ...locate, probe: start.probe.id, scope: start.scope, variant: start.variant,
        command: start.command, observed,
        expected: start.variant === null ? null : start.probe.variants[start.variant].expect,
        ...(start.probe.review ? { review: true } : {}),
      });
    }
    const generalUsage = collectGeneralUsage(segment, this.generalDeliveries);
    const saved = !measurements.length && !rejections.length && !feedback.length && !generalUsage.length
      ? await call("save_episode", episode)
      : await call("capture_memory", { ...episode, measurements, rejections, feedback, turn_id: turnId,
        ...(generalUsage.length ? { general_usage: generalUsage } : {}),
      });
    if (Array.isArray(saved.decisions)) {
      for (const item of saved.decisions) {
        if (typeof item.draft === "string") this.reviewDrafts.push(item.draft);
      }
    }
    const reading = reviewReading(segment, episode);
    for (const step of episode.tool_steps) {
      const proposal = this.proposals.get(step.call_id);
      if (!proposal || step.tool_name !== "rem_propose_memory" || !step.call || !step.result || step.result.is_error) continue;
      try {
        await call("save_general_drafts", {
          episode: saved.id, proposal_call: step.call_id, model: "pi-agent", reading,
          candidates: [proposal.candidate], replaces: proposal.replaces,
        });
      } catch (error) {
        // A stale replacement must not roll back the episode or its other drafts.
        this.proposalErrors.push(error instanceof Error ? error.message : "unknown error");
      }
    }
    if (!reading || !generalUsage.some((item) => item.withheld_after_entry === reading.entry)) return;
    try {
      const review = await call("compare_general", { episode: saved.id, reading });
      if (typeof review.draft === "string") this.reviewDrafts.push(review.draft);
    } catch (error) {
      this.proposalErrors.push(error instanceof Error ? error.message : "comparison failed");
    }
  }

  private acceptance(step: ToolStep, receipt: ProbeReceipt, steps: ToolStep[], order: Map<string, number>,
    entries: Map<string, BranchEntry>) {
    const { start, artifactBefore, artifactAfter } = receipt;
    const rule = start.variant === null ? undefined : start.probe.variants[start.variant].acceptance;
    if (!rule || !step.call || !step.result || !artifactAfter || artifactBefore === undefined || artifactBefore === artifactAfter) return null;
    const producerStart = order.get(step.call.entry_id)!;
    const producerEnd = order.get(step.result.entry_id)!;
    for (const check of steps) {
      const verifier = this.verifiers.get(check.call_id);
      if (!verifier?.scopeValid || verifier.scope !== start.scope || verifier.variant !== start.variant
        || verifier.probe.id !== start.probe.id || !check.call || !check.result
        || JSON.stringify(verifier.acceptance) !== JSON.stringify(rule)
        || verifier.before !== artifactAfter || verifier.after !== artifactAfter || verifier.value === undefined) continue;
      const checkStart = order.get(check.call.entry_id)!;
      if (checkStart <= producerEnd) continue;
      const source = bashSource(check, entries);
      if (!source || source.command !== rule.command || source.result.isError
        || readProbeValue(source.result.content) !== verifier.value) continue;
      const checkEnd = order.get(check.result.entry_id)!;
      const otherWriter = steps.some((other) => {
        if (other.call_id === step.call_id || !other.call) return false;
        const otherStart = this.receipts.get(other.call_id)?.start ?? this.pending.get(other.call_id)?.start;
        return otherStart?.variant != null && otherStart.probe.variants[otherStart.variant].acceptance?.artifact === rule.artifact
          && order.get(other.call.entry_id)! <= checkEnd
          && (!other.result || order.get(other.result.entry_id)! > producerStart);
      });
      if (!otherWriter) return { call_id: check.call_id, artifact: rule.artifact, before: artifactBefore,
        after: artifactAfter, status: verifier.value === rule.expect ? "passed" : "failed" };
    }
    return null;
  }

  async recall(cwd: string, call: EngineCall, anchor?: string) {
    if (!this.hasProbes) return "";
    this.activeRefs = [];
    const hint = await recallProjectMemory(probeScopes(cwd), this.prompt, call, this.measuredBaselines);
    const reviewed = hint.refs.filter((ref) => ref.id.startsWith("gm"));
    const newReviews = reviewed.filter((ref) => !this.delivered.has(ref.id));
    if (newReviews.length) {
      if (!anchor) return "";
      const refs = newReviews.map((ref) => ref.id);
      const receipt = await call("deliver_general", { refs, after_entry: anchor, review_scopes: reviewScopes(cwd) });
      if (!receipt.recorded) return "";
      this.setGeneralDelivery(refs, anchor);
      refs.forEach((ref) => this.delivered.add(ref));
    }
    const local = hint.refs.filter((ref) => ref.id.startsWith("mem"));
    const fresh = local.map((ref) => ref.id).filter((ref) => !this.delivered.has(ref));
    if (fresh.length) {
      const acknowledged = await call("record_memory_delivery", { refs: fresh }).catch(() => null);
      if (acknowledged?.recorded) fresh.forEach((ref) => this.delivered.add(ref));
    }
    this.activeRefs = local.filter((ref) => this.delivered.has(ref.id));
    return hint.content;
  }
}

type Card = {
  id: string;
  key: string;
  kind: string;
  status: string;
  generation: string;
  value: unknown;
  evidence: string[];
};
type Group = { probe: string; scope: string; cards: Card[]; historical: string | null;
  review?: { status: string; id?: string; value?: unknown; observation?: string };
  blocked?: { episode: string } };

export async function recallProjectMemory(scopes: ProbeScope[], prompt: string, call: EngineCall,
  measuredBaselines: ReadonlySet<string> = new Set()) {
  const probes = relevantProbes(scopes, prompt).map(({ id, scope }) => ({ id, scope,
    review: scopes.some((item) => item.probe.id === id && item.probe.review),
    decision: scopes.some((item) => item.probe.id === id && concernsBaseline(item.probe, prompt)),
  }));
  if (!probes.length) return { content: "", refs: [] };
  const result = await call("recall_memory", { probes });
  if (!Array.isArray(result.groups)) return { content: "", refs: [] };
  const lines: string[] = [];
  const refs = new Map<string, RecallRef>();
  let bytes = 0;
  function add(line: string, ref?: RecallRef) {
    const size = Buffer.byteLength(line, "utf8") + 1;
    if (bytes + size > 2100) return false;
    lines.push(line);
    if (ref) refs.set(ref.id, ref);
    bytes += size;
    return true;
  }
  for (const group of result.groups as Group[]) {
    const current = scopes.find(({ probe, scope }) => probe.id === group.probe && scope === group.scope);
    if (!current) continue;
    const { probe } = current;
    const prefix = probe.id + " (" + group.scope.slice(0, 8) + ")";
    const measured = measuredBaselines.has(probe.id);
    if (group.review) {
      const { status, id, value, observation } = group.review;
      if (measured || status === "withdrawn") continue;
      if (status === "approved" && id && observation) {
        const check = " Files unchanged. Optional check before overrides: " + JSON.stringify(probe.baseline) + ".";
        add(`${prefix} approved baseline ${JSON.stringify(value)} [${id}, ${observation}].` + check,
          { id, probe: probe.id, scope: group.scope });
      } else {
        add(`${prefix} has no verified current baseline (${status}). Check the current project before relying on this setting.`);
      }
      continue;
    }
    const open = group.cards.some((card) => card.kind === "uncertainty" && card.status === "open");
    if (group.historical && !open && !measured) {
      add(prefix + " has records under a different scope. Current baseline is unknown. "
        + "If the decision depends on it, verify before overrides with " + JSON.stringify(probe.baseline)
        + " [" + group.historical + " historical]", { id: group.historical, probe: probe.id, scope: group.scope });
    }
    for (const card of group.cards) {
      if (measured && card.kind !== "skill") continue;
      const citation = " [" + [card.id, ...card.evidence].join(", ") + "]";
      const ref = { id: card.id, probe: probe.id, scope: group.scope };
      if (card.kind === "belief" && card.status === "supported") {
        if (group.blocked && concernsBaseline(probe, prompt)) {
          add(prefix + " current baseline is unverified. To answer about the default, first run "
            + JSON.stringify(probe.baseline) + " before any override. The latest recheck ["
            + group.blocked.episode + "] followed an override." + citation, { ...ref, action: "baseline" });
        } else {
          add(prefix + " baseline measured " + JSON.stringify(card.value) + " (" + card.generation + ")" + citation,
            { ...ref, action: "baseline" });
        }
      } else if (card.kind === "skill" && card.status === "supported") {
        const variant = probe.variants[card.key.slice(6)];
        if (variant) add(prefix + " explicit variant " + JSON.stringify(variant.command)
          + " measured " + JSON.stringify(card.value) + " (" + card.generation + ")" + citation,
          { ...ref, action: "variant", variant: card.key.slice(6) });
      } else if (card.status === "conflicted") {
        add(prefix + " has conflicting " + (card.kind === "belief" ? "baseline" : card.key)
          + " results. Check missing scope assumptions before relying on it." + citation, ref);
      } else if (card.kind === "uncertainty" && card.status === "open") {
        add(prefix + " baseline is unknown. A variant result measures only its explicit settings." + citation, ref);
      } else if (card.kind === "intention" && card.status === "open") {
        add("If the decision depends on " + prefix + ", verify before overrides with "
          + JSON.stringify(probe.baseline) + citation, { ...ref, action: "baseline" });
      }
    }
  }
  const content = lines.length
    ? "REM project memory. Prior scoped measurements and optional checks. Follow the current user's request.\n"
      + lines.join("\n")
    : "";
  return { content, refs: [...refs.values()] };
}
