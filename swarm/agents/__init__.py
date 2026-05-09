"""LLM-driven agent layer.

The orchestrator (``swarm.agents.orchestrator``) drives a small pipeline
of role-specialised agents (scout, analyst, critic, risk, reflector) per
ticker per tick. Each agent is a one-shot LLM call mediated by a
``Bridge`` — the same Python interface backed by Cursor SDK, the
cursor-agent CLI, or a deterministic offline stub.

Public surface:

    from swarm.agents import build_bridge, run_agent, analyze
"""

from swarm.agents.bridge import (  # noqa: F401
    Bridge,
    BridgeError,
    BridgeRequest,
    BridgeResponse,
    build_bridge,
)
from swarm.agents.orchestrator import (  # noqa: F401
    analyze,
    build_context,
    run_agent,
)
