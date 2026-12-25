import { createHash } from "node:crypto";
import { closeSync, fstatSync, lstatSync, openSync, readSync, realpathSync } from "node:fs";
import { isAbsolute, relative, resolve, sep } from "node:path";
import { memoryFeatures } from "./settings.ts";

type Scalar = boolean | number | string;
export type Verification = {
  readOnly: boolean;
  fresh: boolean;
  beforeOverride: boolean;
  cost: number;
  predictions: Scalar[];
};
export type Acceptance = { command: string; artifact: string; expect: Scalar };
type Variant = { command: string; expect: Scalar; acceptance?: Acceptance };
type Probe = {
  id: string;
  review: boolean;
  terms: string[];
  decisionTerms: string[];
  goals: string[];
  triggerCommands: string[];
  scopeFiles: string[];
  baseline: string;
  variants: Record<string, Variant>;
  supports: string[][];
  verifierFiles: string[];
  fields: Map<string, string[]>;
  verification?: Verification;
};

type Basis = { file_scope: string; verifier: string; groups: string[][] };
export type ProbeScope = { probe: Probe; scope: string; basis: Basis };
export type ProbeStart = ProbeScope & { variant: string | null; command: string };

function hash(value: string | Buffer) {
  return createHash("sha256").update(value).digest("hex");
}

function readProjectFile(cwd: string, path: string, limit: number) {
  const root = realpathSync(cwd);
  const file = resolve(root, path);
  const local = relative(root, file);
  if (!local || isAbsolute(local) || local === ".." || local.startsWith(".." + sep)) {
    throw new Error("REM probe files must stay inside the project.");
  }
  const actual = realpathSync(file);
  if (relative(root, actual) !== local || !lstatSync(file).isFile()) {
    throw new Error("REM probe files must be regular project files.");
  }
  const handle = openSync(file, "r");
  try {
    if (!fstatSync(handle).isFile()) throw new Error("Invalid REM probe file.");
    const buffer = Buffer.alloc(limit + 1);
    let size = 0;
    while (size < buffer.length) {
      const bytes = readSync(handle, buffer, size, buffer.length - size, null);
      if (!bytes) break;
      size += bytes;
    }
    if (size > limit) throw new Error("REM probe file is too large.");
    return buffer.subarray(0, size);
  } finally {
    closeSync(handle);
  }
}

const namePattern = /^[a-z][a-z0-9_-]{0,39}$/;
const commandPattern = /^[^\u0000-\u001f\u007f]{1,300}$/u;

function isScalar(value: unknown): value is Scalar {
  return typeof value === "boolean"
    || (typeof value === "number" && Number.isSafeInteger(value))
    || (typeof value === "string" && /^[a-zA-Z0-9_.-]{1,48}$/.test(value));
}

export function readProbeValue(blocks: readonly { type: string; text?: string }[]): Scalar | undefined {
  if (blocks.length !== 1 || blocks[0].type !== "text") return;
  const text = blocks[0].text;
  if (typeof text !== "string" || text.length > 160) return;
  try {
    const value: unknown = JSON.parse(text);
    if (isScalar(value)) return value;
  } catch {
    // Other output is useful in Pi's history, but cannot serve as a probe measurement.
  }
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid REM probe manifest.");
  return value as Record<string, unknown>;
}

function validTerms(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 12 && value.every((term) =>
    typeof term === "string" && /^[\p{L}\p{N}_ -]{2,45}$/u.test(term) && term.trim() === term);
}

function projectPath(value: unknown): value is string {
  return typeof value === "string" && /^[a-zA-Z0-9_./ -]{1,160}$/.test(value);
}

function declaredFields(inputs: unknown, files: string[], verifierFiles: string[]) {
  const result = new Map<string, string[]>();
  if (inputs === undefined) return result;
  const spec = record(inputs);
  if (spec.complete !== true) return result; // Fall back to the whole file for partial declarations.
  if (Object.keys(spec).some((key) => !["complete", "fields"].includes(key))) throw new Error("Unknown input option.");
  for (const [path, pointers] of Object.entries(record(spec.fields))) {
    if (!files.includes(path) || verifierFiles.includes(path) || !path.endsWith(".json")
      || !Array.isArray(pointers) || !pointers.length || pointers.length > 16 || new Set(pointers).size !== pointers.length
      || pointers.some((p) => typeof p !== "string" || !/^(?:\/[a-zA-Z0-9_.-]{1,48}){1,8}$/.test(p))) {
      throw new Error("Invalid REM JSON input. Verifier files must be watched in full.");
    }
    result.set(path, [...pointers].sort());
  }
  return result;
}

function verificationRule(value: unknown): Verification | undefined {
  if (value === undefined) return;
  const spec = record(value);
  const { readOnly, fresh = false, beforeOverride = true, cost = 1, predictions = [] } = spec;
  if (Object.keys(spec).some((key) => !["readOnly", "fresh", "beforeOverride", "cost", "predictions"].includes(key))
    || typeof readOnly !== "boolean" || typeof fresh !== "boolean" || typeof beforeOverride !== "boolean"
    || typeof cost !== "number" || !Number.isSafeInteger(cost) || cost < 1 || cost > 100
    || !Array.isArray(predictions) || predictions.length > 8 || predictions.length === 1 || !predictions.every(isScalar)) {
    throw new Error("Invalid REM verification policy.");
  }
  return { readOnly, fresh, beforeOverride, cost, predictions };
}

function jsonFingerprint(bytes: Buffer, pointers: string[]) {
  const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  const root: unknown = JSON.parse(text);
  // Reject ambiguous object keys even when different spellings decode to the same name.
  const objects: Set<string>[] = [];
  for (const token of text.matchAll(/"(?:[^"\\]|\\.)*"\s*:?|[{}]/g)) {
    if (token[0] === "{") objects.push(new Set());
    else if (token[0] === "}") objects.pop();
    else if (token[0].endsWith(":")) {
      const name = JSON.parse(token[0].slice(0, -1));
      if (objects.at(-1)!.has(name)) throw new Error("Duplicate JSON input key.");
      objects.at(-1)!.add(name);
    }
  }
  const values = pointers.map((pointer) => {
    let value = root;
    for (const part of pointer.slice(1).split("/")) {
      if (!value || typeof value !== "object" || Array.isArray(value) || !Object.hasOwn(value, part)) {
        throw new Error("Missing REM input field.");
      }
      value = (value as Record<string, unknown>)[part];
    }
    if (value !== null && typeof value === "object" || typeof value === "number" && !Number.isSafeInteger(value)) {
      throw new Error("REM input fields must be strings, safe integers, booleans or null.");
    }
    return [pointer, typeof value, Object.is(value, -0) ? "-0" : value];
  });
  return hash(JSON.stringify(values));
}

export function artifactFingerprint(cwd: string, path: string): string | null | undefined {
  try {
    return hash(readProjectFile(cwd, path, 256 * 1024));
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "ENOENT" ? null : undefined;
  }
}

export function probeScopes(cwd: string): ProbeScope[] {
  const features = memoryFeatures();
  let content: Buffer;
  try {
    content = readProjectFile(cwd, ".rem-probes.json", 16384);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return [];
    throw error;
  }
  const manifest = record(JSON.parse(content.toString("utf8")));
  if (manifest.version !== 1 || !Array.isArray(manifest.probes) || manifest.probes.length > 12) {
    throw new Error("Invalid REM probe manifest version or size.");
  }

  const seen = new Set<string>();
  const commands = new Set<string>();
  const probes: Probe[] = [];
  for (const item of manifest.probes as unknown[]) {
    const { id, terms, decisionTerms = [], scopeFiles, baseline, variants = {}, review = false } = record(item);
    if (typeof id !== "string" || !namePattern.test(id) || seen.has(id)
      || typeof review !== "boolean"
      || !validTerms(terms) || !terms.length || !validTerms(decisionTerms)
      || !Array.isArray(scopeFiles) || !scopeFiles.length || scopeFiles.length > 8
      || scopeFiles.some((path) => !projectPath(path))
      || typeof baseline !== "string" || !commandPattern.test(baseline)) {
      throw new Error("Invalid REM probe declaration.");
    }
    seen.add(id);
    const rules: Record<string, Variant> = Object.create(null);
    const variantEntries = Object.entries(record(variants));
    if (variantEntries.length > 4) throw new Error("Too many variants in a REM probe.");
    for (const [name, variant] of variantEntries) {
      const { command, expect, acceptance } = record(variant);
      if (!namePattern.test(name) || typeof command !== "string" || !commandPattern.test(command) || !isScalar(expect)) {
        throw new Error("Invalid REM probe variant.");
      }
      rules[name] = { command, expect };
      if (acceptance !== undefined) {
        const verifier = record(acceptance);
        if (typeof verifier.command !== "string" || !commandPattern.test(verifier.command)
          || !projectPath(verifier.artifact) || !isScalar(verifier.expect)) {
          throw new Error("Invalid REM acceptance declaration.");
        }
        rules[name].acceptance = { command: verifier.command, artifact: verifier.artifact, expect: verifier.expect };
      }
    }
    for (const command of [baseline, ...Object.values(rules).flatMap((rule) =>
      rule.acceptance ? [rule.command, rule.acceptance.command] : [rule.command])]) {
      if (commands.has(command)) throw new Error("REM probe commands must be unique.");
      commands.add(command);
    }
    const { supports = [], verifierFiles = [], goals = [], triggerCommands = [] } = record(item);
    if (!validTerms(goals) || !Array.isArray(triggerCommands) || triggerCommands.length > 8
      || triggerCommands.some((command) => typeof command !== "string" || !commandPattern.test(command))) {
      throw new Error("Invalid REM trigger.");
    }
    if (!Array.isArray(supports) || supports.length > 4 || supports.some((group) =>
      !Array.isArray(group) || !group.length || group.length > 4 || new Set(group).size !== group.length
      || group.some((key) => typeof key !== "string" || !namePattern.test(key)))
      || !Array.isArray(verifierFiles) || verifierFiles.length > 8
      || verifierFiles.some((file) => !projectPath(file) || !scopeFiles.includes(file))) {
      throw new Error("Invalid REM probe dependencies.");
    }
    const fields = declaredFields(record(item).inputs, scopeFiles, verifierFiles);
    probes.push({ id, review, terms, decisionTerms, goals, triggerCommands, scopeFiles, baseline, variants: rules,
      supports, verifierFiles, fields, verification: verificationRule(record(item).verification) });
  }
  const validated = new Set<string>();
  function validateGraph(name: string, ancestors: string[]) {
    if (validated.has(name)) return;
    const probe = probes.find((item) => item.id === name);
    if (!probe || ancestors.includes(name)) throw new Error("Missing or cyclic REM probe dependency.");
    for (const parent of probe.supports.flat()) validateGraph(parent, [...ancestors, name]);
    validated.add(name);
  }
  for (const probe of probes) validateGraph(probe.id, []);
  const scopes: ProbeScope[] = [];
  for (const probe of probes) {
    try {
      const files: string[][] = [];
      const inputs: string[][] = [];
      for (const path of [...new Set(probe.scopeFiles)].sort()) {
        const bytes = readProjectFile(cwd, path, 256 * 1024);
        const fingerprint = hash(bytes);
        files.push([path, fingerprint]);
        const pointers = features.has("incremental") && probe.fields.get(path);
        inputs.push(pointers ? [path, "json", jsonFingerprint(bytes, pointers)] : [path, fingerprint]);
      }
      // Query terms affect retrieval only. Commands, expectations, and watched files define the experiment.
      const measurements = Object.entries(probe.variants).sort().map(([name, { command, expect }]) => [name, { command, expect }]);
      const identity = (dependencies: string[][]) => hash(JSON.stringify([probe.id, probe.baseline, measurements,
        dependencies, ...(probe.review ? ["review"] : [])]));
      const fileScope = identity(files);
      const verifier = hash(JSON.stringify([probe.baseline, files.filter(([path]) => probe.verifierFiles.includes(path))]));
      const groups = features.has("support") ? probe.supports : [];
      const fresh = features.has("verify") && probe.verification?.fresh === true;
      const scope = groups.length || fresh ? hash(JSON.stringify([identity(inputs), groups, fresh])) : identity(inputs);
      scopes.push({ probe, scope, basis: { file_scope: fileScope, verifier, groups } });
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      // A missing scope file means we cannot assume this probe still applies.
    }
  }
  return scopes;
}

export function conditions(scopes: ProbeScope[]) {
  const verify = memoryFeatures().has("verify");
  return Object.fromEntries(scopes.map(({ probe, scope }) => [probe.id, { scope, review: probe.review,
    ...(verify && probe.verification?.fresh ? { fresh: true } : {}) }]));
}

export function reviewEnvironment(cwd: string) {
  const scopes = probeScopes(cwd);
  return { review_scopes: Object.fromEntries(scopes.filter(({ probe }) => probe.review).map(({ probe, scope }) => [probe.id, scope])),
    conditions: conditions(scopes) };
}

export function reviewScopes(cwd: string): Record<string, string> {
  try {
    return Object.fromEntries(probeScopes(cwd).filter(({ probe }) => probe.review).map(({ probe, scope }) => [probe.id, scope]));
  } catch {
    // Unreadable manifests must never authorize an old measurement.
    return {};
  }
}

export function matchAcceptance(scopes: ProbeScope[], command: unknown) {
  if (typeof command !== "string") return;
  for (const current of scopes) {
    for (const [variant, rule] of Object.entries(current.probe.variants)) {
      if (rule.acceptance?.command === command) return { ...current, variant, acceptance: rule.acceptance };
    }
  }
}

function matchesTerm(term: string, normalized: string, words: Set<string>) {
  const value = term.normalize("NFKC").toLowerCase();
  return /[^\x00-\x7f]/.test(value) || value.includes(" ") ? normalized.includes(value) : words.has(value);
}

export function concernsBaseline(probe: ProbeScope["probe"], prompt: string) {
  const normalized = prompt.normalize("NFKC").toLowerCase().slice(0, 16000);
  const words = new Set(normalized.match(/[\p{L}\p{N}_-]+/gu) ?? []);
  return probe.decisionTerms.some((term) => matchesTerm(term, normalized, words));
}

export function matchProbe(scopes: ProbeScope[], command: unknown): ProbeStart | undefined {
  if (typeof command !== "string") return;
  for (const current of scopes) {
    if (current.probe.baseline === command) return { ...current, command, variant: null };
    for (const [variant, rule] of Object.entries(current.probe.variants)) {
      if (rule.command === command) return { ...current, command, variant };
    }
  }
}

export function relevantProbes(scopes: ProbeScope[], prompt: string, workingSet: readonly string[] = []) {
  const normalized = prompt.normalize("NFKC").toLowerCase().slice(0, 16000);
  const words = new Set(normalized.match(/[\p{L}\p{N}_-]+/gu) ?? []);
  return scopes.flatMap(({ probe, scope }) => {
    let score = probe.terms.filter((term) => matchesTerm(term, normalized, words)).length;
    if (memoryFeatures().has("events")) {
      const recent = workingSet.indexOf(probe.id);
      if (recent !== -1) score += Math.max(1, 5 - recent);
      if (probe.goals.some((term) => matchesTerm(term, normalized, words))) score += 3;
    }
    return score ? [{ id: probe.id, scope, score }] : [];
  }).sort((a, b) => b.score - a.score || a.id.localeCompare(b.id)).slice(0, 4);
}
