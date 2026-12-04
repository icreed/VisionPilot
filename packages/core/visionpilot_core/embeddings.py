"""Embedding provider abstraction for semantic search (P6-04).

``EmbeddingProvider`` turns text into a fixed length unit vector. The only provider shipped is
``HashEmbeddingProvider``: a deterministic bag-of-words hashing embedder that needs no network,
key or model. It is what tests run against and a safe default for small installs. A hosted model
plugs in by implementing the same two members and being named in ``EMBEDDING_PROVIDER``.

Vectors are plain ``list[float]`` so they store as JSON on SQLite and cast to pgvector on
Postgres. Callers must treat input text as untrusted: embedding it is harmless, but it is
reduced to one printable line first so nothing odd reaches a hosted provider.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from .fewshot import estimate_tokens, sanitize_text

DIM = 256
MAX_TEXT_CHARS = 500

_WORD = re.compile(r"[a-z0-9]+")


class EmbeddingProvider(Protocol):
    name: str
    model: str
    dim: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def prepare_text(value: str | None) -> str:
    return sanitize_text(value, MAX_TEXT_CHARS)


def text_tokens(texts: list[str]) -> int:
    return sum(estimate_tokens(t) for t in texts)


def _normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0:
        return vector
    return [v / norm for v in vector]


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two vectors. Zero when either is empty, zero, or sizes differ."""
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


class HashEmbeddingProvider:
    """Signed feature hashing of lowercase words. Same text, same vector, on every machine."""

    name = "hash"
    model = "hash-bow-v1"
    dim = DIM

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in _WORD.findall(text.lower()):
            digest = hashlib.sha256(word.encode()).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            vector[index] += 1.0 if digest[4] % 2 == 0 else -1.0
        return _normalise(vector)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class ProviderNotConfigured(RuntimeError):
    pass


def build_provider(name: str) -> EmbeddingProvider:
    """Provider for ``EMBEDDING_PROVIDER``. Unknown names fail loudly instead of falling back,
    so a typo cannot silently mix vectors from two models in one index."""
    if name == "hash":
        return HashEmbeddingProvider()
    raise ProviderNotConfigured(f"Embedding provider {name!r} is not available in this build")
