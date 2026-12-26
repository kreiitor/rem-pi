import type { ExtensionContext } from "@earendil-works/pi-coding-agent";
import { reviewTools } from "./settings.ts";

type EpisodeEntry = {
  entry_id: string;
  parent_id: string | null;
  timestamp: string;
  role: "user" | "assistant" | "toolResult";
};

type ToolStep = {
  call_id: string;
  tool_name: string;
  call: { entry_id: string; content_index: number } | null;
  result: { entry_id: string; is_error: boolean } | null;
};

type BranchEntry = ReturnType<ExtensionContext["sessionManager"]["getBranch"]>[number];

export function quotedIntentScope(entries: BranchEntry[], id: string, statement: unknown, scope: unknown) {
  if (typeof statement !== "string" || !statement.trim() || typeof scope !== "string" || !scope.trim()) return;
  const entry = entries.find((entry) => entry.id === id);
  if (entry?.type !== "message" || entry.message.role !== "user") return;
  const { content } = entry.message;
  const text = typeof content === "string" ? content : content.flatMap((block) => block.type === "text" ? [block.text] : []).join("\n");
  if (!text.includes(statement.trim())) return;
  if (text.includes(scope.trim())) return scope.trim();
  // Never replace an omitted qualification with a model's broader paraphrase.
  if (text.trim() === statement.trim()) return "Only as stated in the complete user request quoted above.";
}

export function reviewReading(branch: BranchEntry[], episode: { tool_steps: ToolStep[] }) {
  const trusted = reviewTools();
  if (!trusted.length) return;
  const step = episode.tool_steps[0];
  if (!step?.call || !step.result || step.result.is_error || !trusted.includes(step.tool_name)
    || step.tool_name.startsWith("rem_")) return;
  const { call, result: receipt } = step;
  const action = branch.find((entry) => entry.id === call.entry_id);
  const result = branch.find((entry) => entry.id === receipt.entry_id);
  if (action?.type !== "message" || action.message.role !== "assistant"
    || result?.type !== "message" || result.message.role !== "toolResult") return;
  const block = action.message.content[step.call.content_index];
  const message = result.message;
  if (block?.type !== "toolCall" || block.id !== step.call_id || block.name !== step.tool_name
    || Object.keys(block.arguments).length || message.toolCallId !== step.call_id
    || message.toolName !== step.tool_name || message.isError || message.content.length !== 1) return;
  const [output] = message.content;
  if (output.type !== "text" || output.text.length > 200) return;
  return { entry: result.id, text: output.text };
}

export function collectLatestEpisode(ctx: ExtensionContext) {
  const session = ctx.sessionManager;
  if (!session.getSessionFile()) {
    throw new Error("This Pi session has no session file to cite.");
  }

  const branch = session.getBranch();
  const start = branch.findLastIndex((entry) => entry.type === "message" && entry.message.role === "user");
  if (start < 0) throw new Error("Send a user message before capturing an episode.");
  return collectEpisode(branch.slice(start));
}

export function collectEpisode(branch: BranchEntry[]) {
  const entries: EpisodeEntry[] = [];
  const steps = new Map<string, ToolStep>();
  for (const entry of branch) {
    if (entry.type !== "message") continue;
    const message = entry.message;
    if (message.role !== "user" && message.role !== "assistant" && message.role !== "toolResult") continue;

    entries.push({
      entry_id: entry.id,
      parent_id: entry.parentId,
      timestamp: entry.timestamp,
      role: message.role,
    });

    if (message.role === "assistant") {
      for (const [index, block] of message.content.entries()) {
        if (block.type !== "toolCall") continue;
        if (steps.has(block.id)) throw new Error("A tool call ID is ambiguous in this episode.");
        steps.set(block.id, {
          call_id: block.id,
          tool_name: block.name,
          call: { entry_id: entry.id, content_index: index },
          result: null,
        });
      }
    }
    if (message.role === "toolResult") {
      const step = steps.get(message.toolCallId) ?? {
        call_id: message.toolCallId,
        tool_name: message.toolName,
        call: null,
        result: null,
      };
      if (step.result || step.tool_name !== message.toolName) {
        throw new Error("A tool result cannot be unambiguously matched in this episode.");
      }
      step.result = { entry_id: entry.id, is_error: message.isError };
      steps.set(message.toolCallId, step);
    }
  }

  if (!entries.some((entry) => entry.role === "assistant")) {
    throw new Error("This turn has no persisted assistant response yet.");
  }
  return { entries, tool_steps: [...steps.values()] };
}
