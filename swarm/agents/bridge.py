"""LLM bridge: one Python interface, three swappable backends.

The orchestrator only ever talks to ``Bridge``. Concrete backends live
in sibling modules (``bridge_stub``, ``bridge_sdk``, ``bridge_cli``) and
are selected by config. ``build_bridge(cfg)`` is the only public factory.

Backend selection rules for ``backend = "auto"``:

1. Try the SDK backend if ``CURSOR_API_KEY`` is set and a built bridge
   directory (``agents-bridge/dist/run.js``) exists.
2. Otherwise try the CLI backend if ``cursor-agent`` is on PATH and
   ``CURSOR_API_KEY`` is set.
3. Otherwise fall back to the deterministic stub.

This means a fresh checkout works without API keys, and the moment the
user sets ``CURSOR_API_KEY`` and builds the Node bridge, the daemon
silently upgrades to a real LLM. No code change.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol

from swarm.config import Config


# ---------------------------------------------------------------------------
# Errors + transport types
# ---------------------------------------------------------------------------


class BridgeError(Exception):
    """Raised when the backend itself failed (subprocess, auth, transport).
    Validation failures of the agent's *output* are NOT BridgeError —
    those are returned as ``BridgeResponse(ok=False, ...)`` so the
    orchestrator can decide whether to retry or skip.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class BridgeRequest:
    role: str
    prompt: str
    schema: dict[str, Any]              # JSON Schema the response must satisfy
    model: str = "auto"
    timeout_sec: int = 90
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class BridgeResponse:
    ok: bool
    data: Optional[dict[str, Any]] = None
    raw_text: Optional[str] = None
    error: Optional[str] = None
    backend: str = "unknown"
    model: Optional[str] = None
    latency_ms: Optional[int] = None
    cost_usd: Optional[float] = None
    # Token accounting — populated by every backend (estimated for SDK/CLI/stub
    # since none of them currently report real per-call usage). The
    # orchestrator persists these to ``agent_runs`` for cost dashboards.
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    tokens_estimated: bool = True
    # Provider-side identifiers, when available — useful for replay/debug.
    # Cursor SDK populates ``run_id`` and (sometimes) ``agent_id``; CLI / stub
    # leave them None.
    agent_id: Optional[str] = None
    run_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Bridge interface
# ---------------------------------------------------------------------------


class Bridge(Protocol):
    """Anything that can answer an LLM-shaped request and return JSON."""

    name: str

    def call(self, req: BridgeRequest) -> BridgeResponse: ...


# ---------------------------------------------------------------------------
# Auto-detect helpers
# ---------------------------------------------------------------------------


def _sdk_available(cfg: Config) -> bool:
    if not os.environ.get("CURSOR_API_KEY"):
        return False
    bridge_dir = Path(cfg.agents.sdk_bridge_dir)
    if not bridge_dir.is_absolute():
        bridge_dir = (Path(cfg.app.data_dir).parent / bridge_dir).resolve()
    entry = bridge_dir / "dist" / "run.js"
    return entry.exists()


def _cli_available(cfg: Config) -> bool:
    if not os.environ.get("CURSOR_API_KEY"):
        return False
    return shutil.which(cfg.agents.cli_binary) is not None


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_bridge(cfg: Config) -> Bridge:
    """Resolve config + environment to a concrete Bridge."""
    backend = cfg.agents.backend.lower()

    # Lazy imports so a missing optional dependency never breaks "stub" mode.
    if backend == "stub":
        from swarm.agents.bridge_stub import StubBridge

        return StubBridge()

    if backend == "sdk":
        from swarm.agents.bridge_sdk import SdkBridge

        return SdkBridge(cfg)

    if backend == "cli":
        from swarm.agents.bridge_cli import CliBridge

        return CliBridge(cfg)

    if backend == "auto":
        if _sdk_available(cfg):
            from swarm.agents.bridge_sdk import SdkBridge

            return SdkBridge(cfg)
        if _cli_available(cfg):
            from swarm.agents.bridge_cli import CliBridge

            return CliBridge(cfg)
        from swarm.agents.bridge_stub import StubBridge

        return StubBridge()

    raise BridgeError(f"Unknown agents.backend = {backend!r}")
