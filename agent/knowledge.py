"""
KNOWLEDGE BASE (RAG = Retrieval-Augmented Generation): the agent's long-term memory.

The LLM does not know OUR runbooks or OUR past incidents. So before it decides,
it can search them: we RETRIEVE the most relevant text and put it in the
conversation (AUGMENT), and the LLM uses it to reason (GENERATE).

Pipeline:
  1. LOAD   every .md file in knowledge/ (runbooks/ and postmortems/)
  2. CHUNK  each file by its "## " sections, so a search returns a focused piece, not a whole file
  3. INDEX  two ways:
       - BM25 (keyword search): great for exact words like "PoolTimeout" or "TimeoutError"
       - Embeddings (vector search): great for MEANING ("database is blocked" ~ "lock held by a job")
  4. SEARCH both, then merge the two rankings with Reciprocal Rank Fusion (hybrid search)
  5. CITE   every result has an id like runbooks/redis-errors.md#Checks, so answers can cite sources

Embeddings are optional: without a working embedding API it falls back to BM25 only.

Try it:  docker compose exec incident-worker python knowledge.py "orders PoolTimeout but postgres is reachable"
"""
import hashlib
import json
import logging
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path

from llm import KNOWN_PROVIDERS

log = logging.getLogger("incident-agent.knowledge")

KNOWLEDGE_DIR = Path(os.getenv("KNOWLEDGE_DIR", "/knowledge"))
CACHE_FILE = Path(os.getenv("DATA_DIR", "/data")) / "embeddings_cache.json"
EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "gemini")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
RRF_K = 60  # standard constant for Reciprocal Rank Fusion


# ---------------------------------------------------------------- 1+2. load and chunk
def load_chunks() -> list[dict]:
    chunks = []
    for path in sorted(KNOWLEDGE_DIR.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        source = path.relative_to(KNOWLEDGE_DIR).as_posix()
        title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), source)
        # Split at every "## " heading. Each chunk keeps the document title, so it makes sense alone.
        for section in re.split(r"\n(?=## )", text):
            heading = section.splitlines()[0].lstrip("# ").strip() if section.startswith("## ") else "Overview"
            body = section.strip()
            content = " ".join(line for line in body.splitlines() if not line.startswith("#"))
            if len(content) < 40:
                continue  # skip chunks that are only a heading (no real content)
            if heading.lower().startswith("timeline"):
                continue  # timeline tables repeat alert text word for word: noise for search, useful only to humans
            slug = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")  # "Detection and signals" -> detection-and-signals
            chunks.append({"id": f"{source}#{slug}", "source": source, "title": title,
                           "kind": source.split("/")[0], "text": f"{title}\n{body}"})
    return chunks


# ---------------------------------------------------------------- 3a. BM25 keyword search
def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


class BM25:
    """The classic search-engine ranking formula. A chunk scores high when it contains the query's
    words often (term frequency), the words are rare across all chunks (inverse document frequency),
    and the chunk is not very long (length normalization)."""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.avg_len = sum(len(d) for d in docs) / max(1, len(docs))
        df = Counter(term for d in docs for term in set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = [Counter(d) for d in docs]

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for tf, doc in zip(self.tf, self.docs):
            s = 0.0
            for term in set(query):
                if term in tf:
                    f = tf[term]
                    s += self.idf[term] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(doc) / self.avg_len))
            out.append(s)
        return out


# ---------------------------------------------------------------- 3b. embeddings (vector search)
def _embedding_client():
    from openai import OpenAI
    base_url, key_env, _, _ = KNOWN_PROVIDERS[EMBEDDING_PROVIDER]
    key = os.getenv(key_env) or ("ollama" if EMBEDDING_PROVIDER == "ollama" else "")
    if not key:
        raise RuntimeError(f"no API key for embedding provider {EMBEDDING_PROVIDER}")
    return OpenAI(base_url=base_url, api_key=key, timeout=30, max_retries=1)


def embed(texts: list[str]) -> list[list[float]]:
    """Turn texts into vectors (lists of numbers). Similar meaning -> vectors pointing the same way."""
    client = _embedding_client()
    vectors = []
    for i in range(0, len(texts), 20):  # small batches stay under free-tier request limits
        resp = client.embeddings.create(model=EMBEDDING_MODEL, input=texts[i:i + 20])
        vectors += [d.embedding for d in resp.data]
    return vectors


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


# ---------------------------------------------------------------- the index
class KnowledgeBase:
    def __init__(self):
        self.chunks = load_chunks()
        self.bm25 = BM25([tokenize(c["text"]) for c in self.chunks])
        self.vectors = self._load_vectors()
        log.info("knowledge base: %d chunks from %s, vector search %s", len(self.chunks), KNOWLEDGE_DIR,
                 "ON" if self.vectors else "OFF (BM25 only)")

    def _load_vectors(self) -> list[list[float]] | None:
        """Embed every chunk once; cache by content hash so unchanged chunks are never re-embedded."""
        try:
            cache = json.loads(CACHE_FILE.read_text()) if CACHE_FILE.exists() else {}
            keys = [hashlib.sha256(f"{EMBEDDING_MODEL}|{c['text']}".encode()).hexdigest() for c in self.chunks]
            missing = [i for i, k in enumerate(keys) if k not in cache]
            if missing:
                for i, vec in zip(missing, embed([self.chunks[i]["text"] for i in missing])):
                    cache[keys[i]] = vec
                CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                CACHE_FILE.write_text(json.dumps(cache))
            return [cache[k] for k in keys]
        except Exception as e:  # noqa: BLE001  no key, quota, network: degrade gracefully
            log.warning("embeddings unavailable (%s: %s); using BM25 only", type(e).__name__, str(e)[:150])
            return None

    def search(self, query: str, limit: int = 3) -> list[dict]:
        # Rank 1: keywords
        bm25 = self.bm25.scores(tokenize(query))
        rankings = {"bm25": [i for i in sorted(range(len(bm25)), key=lambda i: -bm25[i]) if bm25[i] > 0]}
        # Rank 2: meaning
        if self.vectors:
            try:
                q = embed([query])[0]
                sims = [cosine(q, v) for v in self.vectors]
                rankings["vector"] = sorted(range(len(sims)), key=lambda i: -sims[i])
            except Exception as e:  # noqa: BLE001
                log.warning("query embedding failed (%s); BM25 only for this search", type(e).__name__)
        # Reciprocal Rank Fusion: each list votes 1/(60 + rank). Chunks ranked high in BOTH lists win.
        fused: dict[int, float] = {}
        ranks: dict[int, dict] = {}
        for method, order in rankings.items():
            for rank, i in enumerate(order[:20], start=1):
                fused[i] = fused.get(i, 0.0) + 1 / (RRF_K + rank)
                ranks.setdefault(i, {})[method] = rank
        best = sorted(fused, key=lambda i: -fused[i])[:limit]
        return [{**self.chunks[i], "score": round(fused[i], 4), "ranks": ranks[i]} for i in best]


_kb: KnowledgeBase | None = None
_signature = None


def get_kb() -> KnowledgeBase:
    """Build the index once per process; rebuild automatically when a knowledge file changes."""
    global _kb, _signature
    sig = tuple((str(p), p.stat().st_mtime, p.stat().st_size) for p in sorted(KNOWLEDGE_DIR.rglob("*.md")))
    if _kb is None or sig != _signature:
        _kb, _signature = KnowledgeBase(), sig
    return _kb


def search_text(query: str, limit: int = 3) -> str:
    """What the LLM sees: the top chunks with their source ids (for citations)."""
    results = get_kb().search(query, max(1, min(limit, 5)))
    if not results:
        return "No matching runbooks or past incidents."
    out = [f"Top {len(results)} knowledge results for {query!r} (cite them by id):"]
    for n, r in enumerate(results, 1):
        how = ", ".join(f"{m} #{k}" for m, k in r["ranks"].items())
        out.append(f"\n[{n}] id={r['id']}  ({r['kind']}; matched by {how})\n{r['text'][:900]}")
    return "\n".join(out)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(search_text(" ".join(sys.argv[1:]) or "orders PoolTimeout but postgres is reachable"))
