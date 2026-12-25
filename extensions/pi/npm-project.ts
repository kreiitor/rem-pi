import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { closeSync, fstatSync, openSync, readSync, statSync } from "node:fs";
import { isBuiltin } from "node:module";
import { join } from "node:path";
import { runtimeEnvironment } from "./settings.ts";

const maxFileBytes = 8 * 1024 * 1024;

function projectFile(cwd: string, name: string): Buffer | null {
  let fd: number;
  try {
    const path = join(cwd, name);
    if (!statSync(path).isFile()) throw new Error(name + " is not a regular file");
    fd = openSync(path, "r");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw error;
  }
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile() || stat.size > maxFileBytes) throw new Error(name + " is not a supported project file");
    const bytes = Buffer.allocUnsafe(stat.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const count = readSync(fd, bytes, offset, bytes.length - offset, null);
      if (!count) return bytes.subarray(0, offset);
      offset += count;
    }
    throw new Error(name + " changed while REM was reading it");
  } finally {
    closeSync(fd);
  }
}

export function readNpmProject(cwd: string) {
  const config = projectFile(cwd, ".rem.json");
  if (!config) return null;
  const name: unknown = JSON.parse(config.toString("utf8"))?.npmDependency;
  if (typeof name !== "string" || name.length > 214 ||
      !/^(?:@[a-z0-9][a-z0-9._-]*\/)?[a-z0-9][a-z0-9._-]*$/.test(name) || isBuiltin(name)) {
    throw new Error(".rem.json must name one npm package in npmDependency");
  }
  const manifest = projectFile(cwd, "package.json");
  if (!manifest) throw new Error("A project package.json is required");
  const declarations = JSON.parse(manifest.toString("utf8"));
  if (!["dependencies", "devDependencies", "optionalDependencies", "peerDependencies"]
      .some((key) => Object.hasOwn(declarations?.[key] ?? {}, name))) {
    throw new Error("npmDependency must be declared in package.json");
  }
  const fingerprint = createHash("sha256")
    .update(JSON.stringify([name, process.version, process.platform, process.arch]));
  for (const filename of ["package.json", "npm-shrinkwrap.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"]) {
    const bytes = filename === "package.json" ? manifest : projectFile(cwd, filename);
    fingerprint.update(JSON.stringify([filename, bytes && createHash("sha256").update(bytes).digest("hex")]));
  }
  return { name, scope: { module: "npm" as const, deps: fingerprint.digest("hex") } };
}

export function checkNpmResolution(cwd: string, name: string): string {
  // A fresh process avoids inheriting Pi's module resolution cache between checks.
  const script = `
    const { createRequire } = require("node:module");
    try {
      createRequire(process.argv[1]).resolve(process.argv[2]);
    } catch (error) {
      process.exitCode = error.code === "MODULE_NOT_FOUND" ? 10 : 11;
    }
  `;
  const result = spawnSync(process.execPath, ["-e", script, "--", join(cwd, "package.json"), name], {
    cwd, env: runtimeEnvironment(),
    timeout: 3000, stdio: "ignore", windowsHide: true,
  });
  if (result.error) return (result.error as NodeJS.ErrnoException).code === "ETIMEDOUT" ? "timeout" : "environment_error";
  if (result.status === 0) return "passes";
  return result.status === 10 ? "fails" : "environment_error";
}
