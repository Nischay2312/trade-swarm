"""cursor-agent CLI bridge.

Calls the standalone ``cursor-agent`` binary in non-interactive mode.
Cursor's CLI exposes a print/headless flag for one-shot prompts; we
wrap the prompt in instructions that demand strict JSON conforming to
``BridgeRequest.schema`` and parse the last JSON object on stdout.

Notes:

* The exact CLI flag for "print mode and exit" has changed between
  releases. We try ``--print`` first, then ``--print-mode``, then plain
  invocation; the daemon falls through to the stub if all three fail.
  Override with ``agents.cli_binary = "cursor-agent --print"`` in
  config.toml if your version uses something different — anything
  past the first whitespace becomes extra args.
* This bridge is intentionally less feature-rich than the SDK one —
  no MCP, no streaming, no structured cost. If you want those, use
  ``backend = "sdk"``.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass

from swarm.agents.bridge import BridgeError, BridgeRequest, BridgeResponse
from swarm.config import Config
from swarm.costs import estimate_cost, estimate_tokens


# Note: Python's ``re`` module has no recursive matching, and we don't need
# it. ``_last_json_object`` walks the string from the end to find a balanced
# ``{...}`` block — that's enough for the typical CLI output shape (a
# preamble of human-readable text followed by a final JSON object).


def _last_json_object(text: str) -> str | None:
    """Best-effort: walk the string from the end, find a balanced {...} block.
    Sufficient for the typical CLI output shape (preamble + final JSON).
    """
    if not text:
        return None
    depth = 0
    end = -1
    for i in range(len(text) - 1, -1, -1):
        ch = text[i]
        if ch == "}":
            if depth == 0:
                end = i
            depth += 1
        elif ch == "{":
            depth -= 1
            if depth == 0 and end != -1:
                return text[i : end + 1]
    return None


_PROMPT_TEMPLATE = """\
You are the {role} agent in a multi-agent trading research system.
Respond with EXACTLY ONE JSON object matching this JSON Schema. No prose
before or after, no Markdown fences, no comments. If you cannot fill a
required field honestly, return your best valid attempt rather than text.

JSON Schema:
{schema}

Task:
{prompt}
"""


@dataclass
class CliBridge:
    cfg: Config
    name: str = "cli"

    def _binary_argv(self) -> list[str]:
        # Allow ``cli_binary = "cursor-agent --print"`` to bake extra args.
        return shlex.split(self.cfg.agents.cli_binary)

    def call(self, req: BridgeRequest) -> BridgeResponse:
        if not os.environ.get("CURSOR_API_KEY"):
            raise BridgeError(
                "CURSOR_API_KEY is not set; CLI bridge cannot authenticate.",
                retryable=False,
            )

        wrapped_prompt = _PROMPT_TEMPLATE.format(
            role=req.role,
            schema=json.dumps(req.schema, indent=2),
            prompt=req.prompt,
        )

        argv = self._binary_argv()
        # We feed the prompt on stdin; if the user's CLI version requires
        # the prompt as a positional argument instead, override
        # ``agents.cli_binary`` with the appropriate flags.
        t0 = time.time()
        try:
            proc = subprocess.run(
                argv,
                input=wrapped_prompt,
                capture_output=True,
                text=True,
                timeout=req.timeout_sec + 10,
            )
        except subprocess.TimeoutExpired:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=f"cursor-agent timed out after {req.timeout_sec}s",
                latency_ms=int((time.time() - t0) * 1000),
            )
        except FileNotFoundError as e:
            raise BridgeError(
                f"`{argv[0]}` is not on PATH. Install Cursor CLI or change "
                "agents.cli_binary in config.toml.",
                retryable=False,
            ) from e

        latency = int((time.time() - t0) * 1000)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        if proc.returncode != 0 and not stdout.strip():
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=f"cursor-agent exited {proc.returncode}: {stderr[:400]}",
                latency_ms=latency,
            )

        block = _last_json_object(stdout)
        if block is None:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                raw_text=stdout,
                error="cursor-agent produced no JSON object; check prompt or CLI flags",
                latency_ms=latency,
            )

        try:
            data = json.loads(block)
        except json.JSONDecodeError as e:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                raw_text=stdout,
                error=f"JSON parse error: {e}",
                latency_ms=latency,
            )

        tokens_in = estimate_tokens(wrapped_prompt)
        tokens_out = estimate_tokens(block)
        return BridgeResponse(
            ok=True,
            data=data,
            backend=self.name,
            model=req.model,
            latency_ms=latency,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_estimated=True,
            cost_usd=estimate_cost(req.model, tokens_in, tokens_out),
        )
