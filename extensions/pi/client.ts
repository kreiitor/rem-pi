import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { engineTimeouts, runtimeEnvironment } from "./settings.ts";

type JsonObject = Record<string, unknown>;
export type ClientOptions = {
  repositoryId?: string;
  dataDirectory?: string;
  python?: string;
};
type EngineResponse = {
  v: number;
  request_id: string;
  ok: boolean;
  data?: JsonObject;
  error?: { code: string; retryable: boolean };
};

const FRAME_LIMIT = 64 * 1024;
const PROTOCOL_VERSION = 1;
const ENGINE_SOURCE = fileURLToPath(new URL("../../src/", import.meta.url));

export function repositoryIdFor(cwd: string): string {
  return createHash("sha256").update(resolve(cwd)).digest("hex");
}

export class RemClient {
  private readonly timeouts = engineTimeouts();
  private readonly child: ChildProcessWithoutNullStreams;
  private readonly responses = new Map<string, (response: EngineResponse) => void>();
  private closed = false;
  private readonly repositoryId: string;
  private closeTimer: NodeJS.Timeout | undefined;

  constructor(cwd: string, options: ClientOptions, engineModule = "rem") {
    const database = resolve(cwd, options.dataDirectory ?? ".rem");
    this.repositoryId = options.repositoryId ?? repositoryIdFor(cwd);
    const pythonPath = process.env.REM_PYTHONPATH ?? ENGINE_SOURCE;
    const engineEnv = { ...runtimeEnvironment(), PYTHONPATH: pythonPath };
    this.child = spawn(options.python ?? process.env.REM_PYTHON ?? (process.platform === "win32" ? "python" : "python3"), [
      "-B", "-P", "-m", engineModule, "--data-dir", database,
    ], {
      cwd,
      env: engineEnv,
      shell: false,
      windowsHide: true,
      stdio: ["pipe", "pipe", "pipe"],
    });

    let output = "";
    this.child.stdout.setEncoding("utf8");
    this.child.stdout.on("data", (chunk: string) => {
      try {
        output += chunk;
        let newline = output.indexOf("\n");
        while (newline >= 0) {
          const line = output.slice(0, newline + 1);
          if (Buffer.byteLength(line, "utf8") > FRAME_LIMIT) throw new Error("REM frame limit");
          const response = JSON.parse(line) as EngineResponse;
          if (!response || response.v !== PROTOCOL_VERSION || typeof response.request_id !== "string" || typeof response.ok !== "boolean") {
            throw new Error("Invalid REM response");
          }
          const resolve = this.responses.get(response.request_id);
          if (resolve) {
            this.responses.delete(response.request_id);
            resolve(response);
          }
          output = output.slice(newline + 1);
          newline = output.indexOf("\n");
        }
        if (Buffer.byteLength(output, "utf8") > FRAME_LIMIT) throw new Error("REM frame limit");
      } catch {
        output = "";
        this.close();
        this.failPending();
      }
    });
    this.child.stderr.on("data", () => undefined);
    this.child.stdin.on("error", () => {
      this.close();
      this.failPending();
    });
    this.child.once("error", () => {
      this.close();
      this.failPending();
    });
    this.child.once("close", () => {
      if (this.closeTimer) clearTimeout(this.closeTimer);
      this.closeTimer = undefined;
      this.failPending();
    });
  }

  get available() {
    return !this.closed;
  }

  call(operation: string, payload: JsonObject, sessionId: string): Promise<JsonObject> {
    if (this.closed || !this.child.stdin.writable) {
      return Promise.reject(new Error("REM unavailable"));
    }
    const requestId = randomUUID();
    const request = {
      v: PROTOCOL_VERSION,
      request_id: requestId,
      repo_id: this.repositoryId,
      session_id: sessionId,
      op: operation,
      payload,
    };
    const frame = JSON.stringify(request) + "\n";
    if (Buffer.byteLength(frame, "utf8") > FRAME_LIMIT) {
      return Promise.reject(new Error("REM request exceeds the engine frame limit"));
    }
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this.responses.delete(requestId);
        reject(new Error("REM timeout"));
      }, operation === "open" ? this.timeouts.startup
        : operation === "capture_memory" || operation === "save_episode" ? this.timeouts.capture : this.timeouts.request);
      this.responses.set(requestId, (response) => {
        clearTimeout(timeout);
        if (!response.ok) {
          reject(new Error(response.error?.code ?? "REM error"));
          return;
        }
        resolve(response.data ?? {});
      });
      this.child.stdin.write(frame, (error) => {
        if (error) {
          clearTimeout(timeout);
          this.responses.delete(requestId);
          reject(error);
        }
      });
    });
  }

  close() {
    if (!this.closed) {
      this.closed = true;
      this.child.stdin.end();
      this.closeTimer = setTimeout(() => this.child.kill(), 500);
      this.closeTimer.unref();
    }
  }

  private failPending() {
    this.closed = true;
    for (const [id, resolve] of this.responses) {
      this.responses.delete(id);
      resolve({ v: PROTOCOL_VERSION, request_id: id, ok: false, error: { code: "STORE_UNAVAILABLE", retryable: true } });
    }
  }
}
