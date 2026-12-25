import type { ProbeScope } from "./probes.ts";
import { memoryFeatures, numberSetting } from "./settings.ts";

export type VerificationState = {
  attempted: ReadonlySet<string>;
  intervened: ReadonlySet<string>;
  offered: Set<string>;
};

type Question = {
  current: ProbeScope;
  reason: string;
  decision: boolean;
  methodAvailable: boolean;
};

/** Fraction of hypothesis pairs distinguished by the declared predictions. No inferred probabilities. */
function separation(values: readonly unknown[]) {
  if (!values.length) return undefined;
  let different = 0;
  for (let i = 0; i < values.length; i++) {
    for (let j = 0; j < i; j++) if (values[i] !== values[j]) different++;
  }
  return different / (values.length * (values.length - 1) / 2);
}

export function planChecks(questions: Question[], state: VerificationState, env = process.env) {
  if (!memoryFeatures(env).has("verify")) return [];
  const budget = numberSetting(env, "REM_VERIFY_BUDGET", 1, 0, 2);
  const allowed = new Set((env.REM_VERIFY_ALLOW ?? "").split(",").map((item) => item.trim()));
  const choices = questions.flatMap(({ current, reason, decision, methodAvailable }) => {
    const { probe } = current;
    const rule = probe.verification;
    if (!rule) return [];
    const key = probe.id + ":" + current.scope;
    const distinct = separation(rule.predictions);
    let blocked = "";
    if (state.intervened.has(probe.id)) blocked = "measurement window closed";
    else if (state.attempted.has(key)) blocked = "already attempted";
    else if (!rule.readOnly || !allowed.has(probe.id)) blocked = "no authorized check";
    else if (!methodAvailable) blocked = "review changed verifier";
    else if (distinct === 0) blocked = "predictions are indistinguishable";
    const priority = ((decision ? 4 : 1) + (rule.beforeOverride ? 2 : 0)) * (distinct ?? 0.5) / rule.cost;
    return [{ id: probe.id, key, reason, decision, cost: rule.cost, separation: distinct,
      priority, blocked, command: probe.baseline, beforeOverride: rule.beforeOverride }];
  });
  choices.sort((a, b) => b.priority - a.priority || a.id.localeCompare(b.id));
  const used = new Set(state.offered);
  return choices.map(({ command, ...item }) => {
    if (!item.blocked && !used.has(item.key) && used.size >= budget) item.blocked = "check budget exhausted";
    if (item.blocked) return item;
    used.add(item.key);
    return { ...item, command };
  });
}
