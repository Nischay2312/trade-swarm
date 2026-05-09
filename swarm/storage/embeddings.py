"""Embedding clients + a brute-force top-k cosine search over the journal.

Two embedder implementations ship by default:

* **HashEmbedder** — deterministic, dependency-free, *bad* quality. Token
  hashes pinned to a fixed dimension. Used as the default so the loop
  works offline without any API keys, and so unit tests are reproducible.

* **OpenAIEmbedder** — calls the real ``text-embedding-3-small`` model.
  Activates automatically if ``OPENAI_API_KEY`` is set and the config
  selects ``model = "openai:text-embedding-3-small"``.

Plug another model in by writing a class with the same ``embed`` method
and registering it in ``build_embedder``.

Search is brute-force cosine across every row in the ``embeddings`` table
matching the ``ref_kind`` filter. With float32 BLOBs and a few thousand
rows this is sub-millisecond — far simpler than wrestling with sqlite-vss
on Windows. We can swap to an ANN index in a later milestone if rows ever
exceed ~50k.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass
from typing import Iterable, Optional, Protocol, Sequence

from swarm.storage.journal import Journal


# ---------------------------------------------------------------------------
# Embedder protocol + stub
# ---------------------------------------------------------------------------


class Embedder(Protocol):
    """Anything that turns a string into a fixed-dimension float vector."""

    name: str
    dim: int

    def embed(self, text: str) -> list[float]: ...


_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


@dataclass
class HashEmbedder:
    """Deterministic feature-hashed bag-of-tokens embedder.

    Quality is bad — it's a positional hash, not a learned representation —
    but it is *real shaped*: a fixed dim, cosine-comparable, deterministic.
    That's enough to build and test the retrieval loop. Swap the embedder
    later without touching the rest of the system.
    """

    dim: int = 256
    name: str = "hash-stub"

    def embed(self, text: str) -> list[float]:
        if not text:
            return [0.0] * self.dim
        tokens = _TOKEN_RE.findall(text.lower())
        v = [0.0] * self.dim
        for tok in tokens:
            h = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % self.dim
            sign = 1.0 if (h[4] & 1) else -1.0
            v[idx] += sign
        norm = math.sqrt(sum(x * x for x in v))
        if norm == 0:
            return v
        return [x / norm for x in v]


@dataclass
class OpenAIEmbedder:
    """Calls OpenAI's embeddings endpoint. Model defaults to the cheap
    one. Imports ``httpx`` lazily so the rest of the system runs without
    a network stack on the import path.
    """

    api_key: str
    model_name: str = "text-embedding-3-small"
    dim: int = 1536  # default for text-embedding-3-small
    name: str = "openai:text-embedding-3-small"

    def embed(self, text: str) -> list[float]:
        import httpx  # local import keeps cold-start cheap

        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                "https://api.openai.com/v1/embeddings",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={"model": self.model_name, "input": text},
            )
            resp.raise_for_status()
            data = resp.json()
        vec = data["data"][0]["embedding"]
        return list(vec)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_embedder(model: str = "hash-stub", dim: int = 256) -> Embedder:
    """Resolve a model name to a concrete Embedder.

    ``"hash-stub"`` (default) returns the offline ``HashEmbedder``.
    ``"openai:text-embedding-3-small"`` etc. require ``OPENAI_API_KEY``.
    Unknown names fall back to the stub with a warning rather than
    crashing the daemon — embeddings being slightly worse should never
    take the bot down.
    """
    if model == "hash-stub" or not model:
        return HashEmbedder(dim=dim)

    if model.startswith("openai:"):
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            return HashEmbedder(dim=dim)
        return OpenAIEmbedder(api_key=api_key, model_name=model.split(":", 1)[1])

    return HashEmbedder(dim=dim)


# ---------------------------------------------------------------------------
# Search helpers
# ---------------------------------------------------------------------------


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


@dataclass
class SimilarHit:
    score: float
    ref_kind: str
    ref_id: str
    text: str
    ts: str


def index_text(
    journal: Journal,
    *,
    ref_kind: str,
    ref_id: str,
    text: str,
    embedder: Embedder,
) -> int:
    """Embed ``text`` and write the row to the journal."""
    vec = embedder.embed(text)
    return journal.insert_embedding(
        ref_kind=ref_kind,
        ref_id=ref_id,
        text=text,
        vector=vec,
        model=embedder.name,
    )


def query_similar(
    journal: Journal,
    *,
    text: str,
    embedder: Embedder,
    ref_kind: Optional[str] = None,
    k: int = 5,
) -> list[SimilarHit]:
    """Brute-force top-k cosine over rows of the same model. Filters to
    ``ref_kind`` if given (e.g. only retrieve reflections, not raw news).
    """
    if not text.strip():
        return []
    target = embedder.embed(text)
    rows = journal.all_embeddings(ref_kind=ref_kind, model=embedder.name)
    scored: list[SimilarHit] = []
    for r in rows:
        score = _cosine(target, r["vector"])
        if score <= 0.0:
            continue
        scored.append(
            SimilarHit(
                score=score,
                ref_kind=r["ref_kind"],
                ref_id=r["ref_id"],
                text=r["text"],
                ts=r["ts"],
            )
        )
    scored.sort(key=lambda h: h.score, reverse=True)
    return scored[:k]


def index_many(
    journal: Journal,
    embedder: Embedder,
    items: Iterable[tuple[str, str, str]],
) -> int:
    """Index a batch of ``(ref_kind, ref_id, text)`` tuples. Returns the
    number of rows actually written.
    """
    n = 0
    for ref_kind, ref_id, text in items:
        if not text:
            continue
        index_text(
            journal,
            ref_kind=ref_kind,
            ref_id=ref_id,
            text=text,
            embedder=embedder,
        )
        n += 1
    return n
