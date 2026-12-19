"""Hybrid retrieval: BM25 (lexical) + dense embeddings, merged with Reciprocal Rank Fusion.

Dense backend: fastembed (ONNX, BAAI/bge-small-en-v1.5, runs locally, no API key). If the model cannot be
loaded (offline machine, CI without cache) we fall back to a hashed character-n-gram vectoriser and say so in
every trace (`dense_backend`). The fallback is *not* semantic; it only keeps the pipeline running.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from .corpus import Chunk

log = logging.getLogger(__name__)

STOPWORDS = frozenset(
    "a an and are as at be been but by can could do does for from had has have how i if in into is it its "
    "me my of on or our should so than that the their them then there these they this to was we were what "
    "when where which who why will with would you your please".split()
)


def _stem(tok: str) -> str:
    """Light suffix stripping that maps singular/plural/past forms to one key (dispute/disputes/disputed ->
    disput, fee/fees -> fee, charge/charges/charged -> charg). Not Porter; good enough for a 12-document corpus."""
    if tok[0].isdigit():
        return tok
    # plurals
    if len(tok) > 4 and tok.endswith("ies"):
        tok = tok[:-3] + "y"
    elif tok.endswith("sses"):
        tok = tok[:-2]
    elif len(tok) > 4 and tok.endswith("es") and tok[:-2].endswith(("s", "x", "z", "ch", "sh")):
        tok = tok[:-2]
    elif len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        tok = tok[:-1]
    # derivational / tense suffixes
    for suffix in ("ations", "ation", "ings", "ing", "ed"):
        if len(tok) > len(suffix) + 3 and tok.endswith(suffix):
            tok = tok[: -len(suffix)]
            break
    if len(tok) > 4 and tok.endswith("e"):
        tok = tok[:-1]
    return tok


def tokenize(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower())
    return [_stem(t) for t in toks if t not in STOPWORDS]


class BM25:
    def __init__(self, corpus_tokens: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(toks) for toks in corpus_tokens]
        self.lens = np.array([len(t) for t in corpus_tokens], dtype=float)
        self.avgdl = float(self.lens.mean()) if len(self.lens) else 0.0
        n = len(corpus_tokens)
        df: Counter[str] = Counter()
        for toks in corpus_tokens:
            df.update(set(toks))
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def scores(self, query_tokens: list[str]) -> np.ndarray:
        out = np.zeros(len(self.tfs))
        for i, tf in enumerate(self.tfs):
            norm = self.k1 * (1 - self.b + self.b * self.lens[i] / (self.avgdl or 1))
            s = 0.0
            for q in query_tokens:
                f = tf.get(q, 0)
                if f:
                    s += self.idf.get(q, 0.0) * f * (self.k1 + 1) / (f + norm)
            out[i] = s
        return out


class HashingEmbedder:
    """Offline fallback: hashed char 3-5 grams + word unigrams, sublinear tf, L2-normalised."""

    name = "hashing-char-ngram (offline fallback, not semantic)"

    def __init__(self, dim: int = 4096):
        self.dim = dim

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        t = " " + " ".join(tokenize(text)) + " "
        feats: Counter[str] = Counter(t[i:i + n] for n in (3, 4, 5) for i in range(len(t) - n + 1))
        feats.update(f"w:{w}" for w in t.split())
        for f, c in feats.items():
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self.dim] += (1.0 if (h >> 63) & 1 else -1.0) * (1 + math.log(c))
        n = np.linalg.norm(v)
        return v / n if n else v

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return np.vstack([self._vec(t) for t in texts])

    def embed_query(self, text: str) -> np.ndarray:
        return self._vec(text)


class FastEmbedEmbedder:
    def __init__(self, model_name: str, cache_dir: Path):
        from fastembed import TextEmbedding  # imported lazily: optional dependency

        self.model = TextEmbedding(model_name=model_name, cache_dir=str(cache_dir))
        self.name = f"fastembed:{model_name}"

    @staticmethod
    def _norm(m: np.ndarray) -> np.ndarray:
        n = np.linalg.norm(m, axis=-1, keepdims=True)
        n[n == 0] = 1
        return m / n

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return self._norm(np.array(list(self.model.passage_embed(texts)), dtype=np.float32))

    def embed_query(self, text: str) -> np.ndarray:
        return self._norm(np.array(list(self.model.query_embed(text)), dtype=np.float32))[0]


def build_embedder(backend: str, model_name: str, cache_dir: Path):
    if backend == "fastembed":
        try:
            return FastEmbedEmbedder(model_name, cache_dir / "fastembed")
        except Exception as exc:  # offline / model download blocked / missing package
            log.warning("fastembed unavailable (%s); using hashing fallback", exc)
    return HashingEmbedder()


@dataclass
class Hit:
    chunk: Chunk
    rrf_score: float
    bm25_score: float
    bm25_rank: int | None
    dense_score: float
    dense_rank: int | None

    def to_trace(self) -> dict:
        return {
            "chunk_id": self.chunk.chunk_id, "doc_id": self.chunk.doc_id, "section": self.chunk.section,
            "authority": self.chunk.authority, "rrf": round(self.rrf_score, 5),
            "bm25": round(self.bm25_score, 3), "bm25_rank": self.bm25_rank,
            "dense": round(self.dense_score, 4), "dense_rank": self.dense_rank,
        }


class HybridRetriever:
    def __init__(self, chunks: list[Chunk], embedder, rrf_k: int = 60, cache_dir: Path | None = None):
        self.chunks = chunks
        self.embedder = embedder
        self.rrf_k = rrf_k
        self.bm25 = BM25([tokenize(c.embed_text) for c in chunks])
        self.matrix = self._load_or_embed(cache_dir)
        self._query_vec = lru_cache(maxsize=1024)(self.embedder.embed_query)

    @property
    def dense_backend(self) -> str:
        return self.embedder.name

    def _load_or_embed(self, cache_dir: Path | None) -> np.ndarray:
        texts = [c.embed_text for c in self.chunks]
        key = hashlib.sha256((self.embedder.name + "\x00".join(texts)).encode()).hexdigest()[:16]
        path = cache_dir / f"emb_{key}.npy" if cache_dir else None
        if path and path.exists():
            return np.load(path)
        matrix = self.embedder.embed_passages(texts)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            np.save(path, matrix)
        return matrix

    def search(self, query: str, top_k: int = 6) -> list[Hit]:
        bm = self.bm25.scores(tokenize(query))
        dense = self.matrix @ self._query_vec(query)
        bm_order = [i for i in np.argsort(-bm) if bm[i] > 0]          # only chunks sharing a term get a lexical rank
        dense_order = list(np.argsort(-dense))
        bm_rank = {int(i): r + 1 for r, i in enumerate(bm_order)}
        dense_rank = {int(i): r + 1 for r, i in enumerate(dense_order)}
        fused = []
        for i in range(len(self.chunks)):
            score = 1 / (self.rrf_k + dense_rank[i])
            if i in bm_rank:
                score += 1 / (self.rrf_k + bm_rank[i])
            fused.append((score, i))
        fused.sort(reverse=True)
        return [
            Hit(chunk=self.chunks[i], rrf_score=s, bm25_score=float(bm[i]), bm25_rank=bm_rank.get(i),
                dense_score=float(dense[i]), dense_rank=dense_rank[i])
            for s, i in fused[:top_k]
        ]
