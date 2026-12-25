const featureNames = ["incremental", "support", "events", "verify", "cache", "dream"] as const;
type Feature = typeof featureNames[number];

/** Explicit lists replace the defaults so each mechanism can be evaluated independently. */
export function memoryFeatures(env = process.env): ReadonlySet<Feature> {
  const raw = env.REM_FEATURES?.trim();
  if (raw === undefined || raw === "all") return new Set(featureNames);
  if (raw === "v1") return new Set();
  const names = raw.split(",").map((name) => name.trim());
  if (!names.every((name): name is Feature => featureNames.some((feature) => feature === name))) {
    throw new Error("REM_FEATURES expects all, v1, or a list of " + featureNames.join(", ") + ".");
  }
  return new Set(names);
}

export function numberSetting(env: NodeJS.ProcessEnv, name: string, fallback: number,
  min: number, max: number, integer = true): number {
  const raw = env[name]?.trim();
  if (raw === undefined) return fallback;
  const value = Number(raw);
  if (!raw || !Number.isFinite(value) || (integer && !Number.isInteger(value)) || value < min || value > max) {
    throw new Error(name + " must be " + (integer ? "an integer" : "a number") + " between " + min + " and " + max + ".");
  }
  return value;
}

export function semanticLimits(env = process.env) {
  const limits: { threshold?: number; margin?: number } = {};
  if (env.REM_SEMANTIC_MIN_SCORE !== undefined) {
    limits.threshold = numberSetting(env, "REM_SEMANTIC_MIN_SCORE", 0, 0, 1, false);
  }
  if (env.REM_SEMANTIC_MIN_MARGIN !== undefined) {
    limits.margin = numberSetting(env, "REM_SEMANTIC_MIN_MARGIN", 0, 0, 1, false);
  }
  return limits;
}

export function reviewTools(env = process.env) {
  return (env.REM_REVIEW_TOOLS ?? "").split(",").map((name) => name.trim()).filter(Boolean);
}

export function taskCheckpointsEnabled(env = process.env) {
  return env.REM_TASK_CHECKPOINTS === "1";
}

export function engineTimeouts(env = process.env) {
  return {
    startup: numberSetting(env, "REM_ENGINE_START_TIMEOUT_MS", 4000, 1, 300000),
    capture: numberSetting(env, "REM_ENGINE_CAPTURE_TIMEOUT_MS", 1000, 1, 300000),
    request: numberSetting(env, "REM_ENGINE_TIMEOUT_MS", 300, 1, 300000),
  };
}

// The local engine and dependency checker need the runtime, not the provider environment.
const runtimeVariables = new Set([
  "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
  "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "LC_CTYPE", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONUTF8",
  "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
]);

export function runtimeEnvironment(env = process.env): NodeJS.ProcessEnv {
  return Object.fromEntries(Object.entries(env).filter(([name]) => runtimeVariables.has(name.toUpperCase())));
}
