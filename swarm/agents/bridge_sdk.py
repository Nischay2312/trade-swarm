"""Cursor SDK bridge — calls a tiny Node script that uses ``@cursor/sdk``.

Why a Node subprocess:

* The Cursor SDK is TypeScript only (no first-party Python SDK).
* The bridge uses **`Agent.create`** + **`send`** + **`run.wait`** so each
  invocation can return **`agentId`** / **`runId`** for the SQLite audit trail,
  mirroring Cursor's dashboards. One subprocess per call keeps resource
  lifetime simple.

Wire format (stdin JSON in, stdout JSON out):

    in:  {"role": "...", "prompt": "...", "schema": {...},
          "model": "auto", "timeoutMs": 90000}
    out: {"ok": true, "data": {...}, "model": "...", "latencyMs": ...,
          "agentId": "...", "runId": "...", "promptChars": N, "outputChars": M}
         or
         {"ok": false, "error": "...", "retryable": true|false}
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from swarm.agents.bridge import BridgeError, BridgeRequest, BridgeResponse
from swarm.config import REPO_ROOT, Config
from swarm.costs import estimate_cost, estimate_tokens


@dataclass
class SdkBridge:
    cfg: Config
    name: str = "sdk"

    def _entry_path(self) -> Path:
        bridge_dir = Path(self.cfg.agents.sdk_bridge_dir)
        if not bridge_dir.is_absolute():
            bridge_dir = (REPO_ROOT / bridge_dir).resolve()
        return bridge_dir / "dist" / "run.js"

    def call(self, req: BridgeRequest) -> BridgeResponse:
        entry = self._entry_path()
        if not entry.exists():
            raise BridgeError(
                f"SDK bridge entry not found at {entry}. Run "
                "`cd agents-bridge && npm install && npm run build` first.",
                retryable=False,
            )
        if not os.environ.get("CURSOR_API_KEY"):
            raise BridgeError(
                "CURSOR_API_KEY is not set; SDK bridge cannot authenticate.",
                retryable=False,
            )

        payload = {
            "role": req.role,
            "prompt": req.prompt,
            "schema": req.schema,
            "model": req.model,
            "timeoutMs": int(req.timeout_sec * 1000),
        }

        t0 = time.time()
        try:
            proc = subprocess.run(
                ["node", str(entry)],
                input=json.dumps(payload).encode("utf-8"),
                capture_output=True,
                text=False,  # decode manually as UTF-8 to avoid Windows cp1252 issues
                timeout=req.timeout_sec + 10,
                env={
                    **os.environ,
                    # Force UTF-8 for child process I/O so non-ascii model output
                    # never triggers UnicodeDecodeError on Windows.
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "LANG": os.environ.get("LANG", "C.UTF-8"),
                    "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
                },
            )
        except subprocess.TimeoutExpired as e:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=f"SDK bridge timed out after {req.timeout_sec}s",
                latency_ms=int((time.time() - t0) * 1000),
            )
        except FileNotFoundError as e:
            raise BridgeError(
                "node is not on PATH. Install Node.js (>= 18) to use the SDK bridge.",
                retryable=False,
            ) from e

        latency = int((time.time() - t0) * 1000)
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()

        if not stdout:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=f"SDK bridge produced no stdout. exit={proc.returncode}; stderr={stderr[:400]}",
                latency_ms=latency,
            )

        try:
            parsed = json.loads(stdout.splitlines()[-1])
        except json.JSONDecodeError as e:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                raw_text=stdout,
                error=f"SDK bridge returned non-JSON: {e}",
                latency_ms=latency,
            )

        # The Node bridge returns ``promptChars``/``outputChars`` (when it
        # has them) so we can keep the token estimation logic in one place
        # and avoid having to reach into the prompt object from here.
        model_used = parsed.get("model")
        prompt_chars = parsed.get("promptChars")
        output_chars = parsed.get("outputChars")
        tokens_in = (
            int(prompt_chars // 4) if isinstance(prompt_chars, int)
            else estimate_tokens(req.prompt) + estimate_tokens(json.dumps(req.schema))
        )
        tokens_out_default = estimate_tokens(json.dumps(parsed.get("data") or {}))
        tokens_out = (
            int(output_chars // 4) if isinstance(output_chars, int) else tokens_out_default
        )
        cost = estimate_cost(model_used, tokens_in, tokens_out)
        agent_id = parsed.get("agentId")
        run_id = parsed.get("runId")

        if not parsed.get("ok"):
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=str(parsed.get("error") or "unknown SDK error"),
                latency_ms=latency,
                model=model_used,
                tokens_in=tokens_in,
                tokens_out=0,
                tokens_estimated=True,
                cost_usd=estimate_cost(model_used, tokens_in, 0),
                agent_id=agent_id,
                run_id=run_id,
            )

        return BridgeResponse(
            ok=True,
            data=parsed.get("data"),
            backend=self.name,
            model=model_used,
            latency_ms=latency,
            cost_usd=parsed.get("costUsd") if parsed.get("costUsd") is not None else cost,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_estimated=True,
            agent_id=agent_id,
            run_id=run_id,
        )
