/**
 * trading-swarm Cursor SDK bridge.
 *
 * Reads a single JSON request on stdin, calls the Cursor SDK with
 * `Agent.create` + `agent.send` + `run.wait`, and writes a single JSON
 * response on stdout. We use the explicit lifecycle (instead of the
 * convenience `Agent.prompt`) so we can capture both `agent.agentId`
 * and `run.id` — those round-trip into our SQLite `agent_runs` table
 * and let the user reconcile a journal entry with what shows up in
 * Cursor's own dashboard.
 *
 * Wire format
 * -----------
 * stdin:
 *   {
 *     "role": "scout" | "analyst" | "critic" | "risk" | "reflector",
 *     "prompt": "...full user prompt...",
 *     "schema": { ...JSON Schema... },
 *     "model": "auto" | "composer-2" | ...,
 *     "timeoutMs": 90000
 *   }
 * stdout (success):
 *   {
 *     "ok": true,
 *     "data": { ... },
 *     "model": "...",
 *     "latencyMs": 1234,
 *     "agentId": "bc-...",          // when SDK exposes it
 *     "runId":   "run_...",         // when SDK exposes it
 *     "promptChars": 1234,
 *     "outputChars": 1234
 *   }
 * stdout (failure):
 *   {"ok": false, "error": "...", "retryable": true|false, "latencyMs": 1234}
 *
 * Non-zero exit code is reserved for catastrophic failures (couldn't
 * read stdin, couldn't import SDK). Logical failures (auth, validation,
 * timeout) return ok=false with exit code 0 so the Python side can log
 * the structured error rather than relying on shell semantics.
 */
import { Agent, CursorAgentError } from "@cursor/sdk";
async function readStdin() {
    const chunks = [];
    for await (const chunk of process.stdin) {
        chunks.push(typeof chunk === "string" ? Buffer.from(chunk) : chunk);
    }
    return Buffer.concat(chunks).toString("utf-8");
}
function emit(resp) {
    process.stdout.write(JSON.stringify(resp) + "\n");
}
/**
 * Pull the first JSON object out of the agent's freeform reply. The SDK
 * does not currently enforce structured output; `result.result` is a
 * string. We instruct the agent to reply with JSON only, but stay robust
 * to a stray prefix/suffix.
 */
function extractJson(text) {
    if (!text)
        return null;
    const trimmed = text.trim();
    try {
        return JSON.parse(trimmed);
    }
    catch {
        /* fall through */
    }
    let depth = 0;
    let end = -1;
    for (let i = trimmed.length - 1; i >= 0; i--) {
        const ch = trimmed[i];
        if (ch === "}") {
            if (depth === 0)
                end = i;
            depth += 1;
        }
        else if (ch === "{") {
            depth -= 1;
            if (depth === 0 && end !== -1) {
                try {
                    return JSON.parse(trimmed.slice(i, end + 1));
                }
                catch {
                    end = -1;
                    depth = 0;
                }
            }
        }
    }
    return null;
}
async function main() {
    const t0 = Date.now();
    let req;
    try {
        const raw = await readStdin();
        if (!raw.trim()) {
            emit({ ok: false, error: "no stdin payload", latencyMs: Date.now() - t0 });
            return;
        }
        req = JSON.parse(raw);
    }
    catch (e) {
        emit({
            ok: false,
            error: `failed to parse stdin: ${e.message}`,
            latencyMs: Date.now() - t0,
        });
        return;
    }
    if (!process.env.CURSOR_API_KEY) {
        emit({
            ok: false,
            error: "CURSOR_API_KEY not set in environment",
            latencyMs: Date.now() - t0,
        });
        return;
    }
    const fullPrompt = [
        `You are the ${req.role} agent in a multi-agent trading research system.`,
        "Respond with EXACTLY ONE JSON object matching this JSON Schema. No prose,",
        "no Markdown fences, no comments.",
        "",
        "JSON Schema:",
        JSON.stringify(req.schema, null, 2),
        "",
        "Task:",
        req.prompt,
    ].join("\n");
    // SDK's local runtime rejects "auto" — it wants an actual model id. The
    // user-facing config can still say "auto" to mean "let the bridge pick";
    // we map it to "default" here.
    const modelId = !req.model || req.model === "auto" ? "default" : req.model;
    const promptChars = fullPrompt.length;
    let agentId;
    let runId;
    let outputChars;
    // Explicit Agent.create so we can read agent.agentId / run.id. Wrapped
    // in a try/finally that disposes the agent — the SDK leaks resources if
    // we forget. ``Symbol.asyncDispose`` is the SDK's documented disposal
    // hook; we call it defensively (some SDK versions also accept an
    // explicit ``dispose()``).
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    let agent = null;
    try {
        // Agent.create() is async — it returns Promise<SDKAgent>.
        agent = await Agent.create({
            apiKey: process.env.CURSOR_API_KEY,
            model: { id: modelId },
            local: { cwd: process.cwd() },
        });
        agentId = agent?.agentId ?? agent?.id ?? undefined;
        const run = await agent.send(fullPrompt);
        runId = run?.id ?? agentId;
        // SDK's `run.wait()` resolves with the final result. The SDK also
        // exposes streaming via `run.stream()`, but we don't need it here —
        // the orchestrator wants the final JSON, not partial tokens.
        const result = await run.wait();
        const latencyMs = Date.now() - t0;
        if (result.status !== "finished") {
            emit({
                ok: false,
                error: `agent run terminated with status=${result.status}`,
                retryable: result.status === "error",
                latencyMs,
                model: modelId,
                agentId,
                runId,
                promptChars,
            });
            return;
        }
        const text = typeof result.result === "string" ? result.result : "";
        outputChars = text.length;
        const parsed = extractJson(text);
        if (parsed === null) {
            emit({
                ok: false,
                error: "agent returned no parseable JSON",
                latencyMs,
                model: modelId,
                agentId,
                runId,
                promptChars,
                outputChars,
            });
            return;
        }
        emit({
            ok: true,
            data: parsed,
            latencyMs,
            model: modelId,
            agentId,
            runId,
            promptChars,
            outputChars,
        });
    }
    catch (e) {
        const latencyMs = Date.now() - t0;
        if (e instanceof CursorAgentError) {
            emit({
                ok: false,
                error: `cursor-agent-error: ${e.message}`,
                retryable: e.isRetryable,
                latencyMs,
                model: modelId,
                agentId,
                runId,
                promptChars,
                outputChars,
            });
            return;
        }
        emit({
            ok: false,
            error: `unexpected: ${e.message}`,
            latencyMs,
            model: modelId,
            agentId,
            runId,
            promptChars,
            outputChars,
        });
    }
    finally {
        if (agent) {
            try {
                // SDKAgent exposes both ``close()`` (sync) and an async-dispose
                // symbol — call whichever is present.
                // eslint-disable-next-line @typescript-eslint/no-explicit-any
                const asyncDispose = agent[Symbol.asyncDispose];
                if (typeof asyncDispose === "function") {
                    await asyncDispose.call(agent);
                }
                else if (typeof agent.close === "function") {
                    agent.close();
                }
                else if (typeof agent.dispose === "function") {
                    await agent.dispose();
                }
            }
            catch {
                /* best-effort */
            }
        }
    }
}
main().catch((e) => {
    process.stderr.write(`bridge crashed: ${e.stack || e}\n`);
    process.exit(1);
});
