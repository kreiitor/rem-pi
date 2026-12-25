export type MemoryModelMessage = { role: "system" | "user"; content: string };

export interface MemoryModel {
  complete(messages: readonly MemoryModelMessage[], signal?: AbortSignal): Promise<{ model: string; content: string; usage?: unknown }>;
}

export function memoryEndpoint(env = process.env) {
  return (env.REM_MEMORY_BASE_URL ?? env.REM_LOCAL_MEMORY_URL)?.trim();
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

export function validatedMemoryUrl(endpoint: string, allowRemote: boolean) {
  let url: URL;
  try {
    url = new URL(endpoint);
  } catch {
    throw new Error("Invalid model service URL.");
  }
  if (url.username || url.password || url.search || url.hash) {
    throw new Error("The memory model URL must not contain credentials, a query, or a fragment.");
  }
  const loopback = ["127.0.0.1", "[::1]", "localhost"].includes(url.hostname);
  if (!["http:", "https:"].includes(url.protocol)
    || (!loopback && (url.protocol !== "https:" || !allowRemote))) {
    throw new Error("Use a loopback endpoint, or explicitly allow sending task or memory data to a remote HTTPS service with REM_MEMORY_ALLOW_REMOTE=1.");
  }
  return { url, loopback };
}

export function configuredMemoryModel(env = process.env): MemoryModel {
  const endpoint = memoryEndpoint(env);
  if (!endpoint) {
    throw new Error("Set REM_MEMORY_BASE_URL to your memory model endpoint.");
  }
  const { url } = validatedMemoryUrl(endpoint, env.REM_MEMORY_ALLOW_REMOTE === "1");
  const model = (env.REM_MEMORY_MODEL ?? env.REM_LOCAL_MEMORY_MODEL ?? "").trim();
  if (!model) throw new Error("Set REM_MEMORY_MODEL to the provider's model ID.");
  const apiKey = env.REM_MEMORY_API_KEY;
  const timeout = numberSetting(env, "REM_MEMORY_TIMEOUT_MS", 90000, 1000, 300000);
  const temperature = numberSetting(env, "REM_MEMORY_TEMPERATURE", 0, 0, 2, false);
  const path = url.pathname.replace(/\/+$/, "");
  const api = env.REM_MEMORY_API ?? (path.endsWith("/responses") ? "responses" : "chat");
  if (api !== "responses" && api !== "chat") throw new Error("REM_MEMORY_API must be chat or responses.");
  const responses = api === "responses";
  const maxTokens = numberSetting(env, "REM_MEMORY_MAX_TOKENS", responses ? 4096 : 850, responses ? 16 : 1, 32768);
  const jsonMode = env.REM_MEMORY_JSON_MODE ?? "1";
  if (jsonMode !== "0" && jsonMode !== "1") throw new Error("REM_MEMORY_JSON_MODE must be 0 or 1.");
  url.pathname = path.replace(/\/(?:chat\/completions|responses)$/, "") + (responses ? "/responses" : "/chat/completions");

  return {
    async complete(messages, signal) {
      const timeoutSignal = AbortSignal.timeout(timeout);
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(apiKey ? { Authorization: "Bearer " + apiKey } : {}),
        },
        signal: signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal,
        redirect: "error",
        body: JSON.stringify(responses ? {
          model, input: messages, max_output_tokens: maxTokens, store: false, stream: false,
          ...(env.REM_MEMORY_EFFORT ? { reasoning: { effort: env.REM_MEMORY_EFFORT } } : {}),
          ...(jsonMode === "1" ? { text: { format: { type: "json_object" } } } : {}),
        } : {
          model, temperature, max_tokens: maxTokens, stream: false, messages,
          ...(jsonMode === "1" ? { response_format: { type: "json_object" } } : {}),
        }),
      });
      if (!response.ok) throw new Error("Memory model returned HTTP " + response.status);
      const body = await response.json();
      let content: unknown = body?.choices?.[0]?.message?.content;
      if (responses) {
        if (body?.status !== "completed" || !Array.isArray(body.output)) throw new Error("Incomplete memory response.");
        const parts = body.output.filter((item: { type: string }) => item.type === "message")
          .flatMap((item: { content: unknown[] }) => item.content);
        if (parts.some((part: { type: string }) => part?.type !== "output_text")) throw new Error("Memory response refused.");
        content = parts.map((part: { text: string }) => part.text).join("");
      }
      if (typeof content !== "string" || !content.trim() || content.length > 10000) {
        throw new Error("Invalid memory model response.");
      }
      return { model: typeof body.model === "string" ? body.model : model, content, usage: body.usage };
    },
  };
}
