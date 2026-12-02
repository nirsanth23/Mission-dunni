"""
Lightweight retrieval-augmented generation helpers for the Nextcloud bots.

Design goals:
  * No vector-database service to run. The index is a numpy matrix plus a JSON
    sidecar, persisted on disk so a restart re-embeds only what changed.
  * Cheap to keep in sync. Every document carries a fingerprint (WebDAV etag
    when available, otherwise a content hash); unchanged documents are skipped.
  * Provider-agnostic call sites: the bot passes text in and gets ranked
    chunks back.
"""

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, asdict
from typing import Iterable, Sequence

import numpy as np

# Embeddings are cheap and small; 1536 dims keeps the index compact.
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"

# Characters, not tokens. ~1200 chars lands around 300 tokens, which keeps
# retrieved passages specific enough to cite but large enough to hold a
# complete definition or worked example.
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200

# The embeddings endpoint accepts batches; 64 keeps requests well under the
# payload limit while cutting round-trips on a large knowledge base.
EMBED_BATCH_SIZE = 64


# ================= CHUNKING =================

def normalize_whitespace(text: str) -> str:
    """Collapse runs of blank lines and trailing spaces without losing paragraphs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """
    Split text on paragraph boundaries, packing paragraphs up to chunk_size.

    Paragraphs longer than chunk_size are hard-split with overlap so a single
    wall-of-text page still produces usable passages.
    """
    text = normalize_whitespace(text)
    if not text:
        return []

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    buffer = ""

    def flush():
        nonlocal buffer
        if buffer.strip():
            chunks.append(buffer.strip())
        buffer = ""

    for para in paragraphs:
        if len(para) > chunk_size:
            flush()
            step = max(1, chunk_size - overlap)
            for start in range(0, len(para), step):
                piece = para[start:start + chunk_size].strip()
                if piece:
                    chunks.append(piece)
            continue

        if not buffer:
            buffer = para
        elif len(buffer) + 2 + len(para) <= chunk_size:
            buffer = f"{buffer}\n\n{para}"
        else:
            flush()
            buffer = para

    flush()
    return chunks


def fingerprint_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ================= EMBEDDINGS =================

class Embedder:
    """Thin wrapper around the OpenAI embeddings endpoint with batching + retry."""

    def __init__(self, client, model: str = DEFAULT_EMBEDDING_MODEL, max_retries: int = 3):
        self.client = client
        self.model = model
        self.max_retries = max_retries

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        """Return an L2-normalized (n, dim) float32 matrix, so cosine == dot product."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)

        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = list(texts[start:start + EMBED_BATCH_SIZE])
            vectors.extend(self._embed_batch(batch))

        matrix = np.asarray(vectors, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return matrix / norms

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        last_error = None
        for attempt in range(self.max_retries):
            try:
                response = self.client.embeddings.create(model=self.model, input=batch)
                return [item.embedding for item in response.data]
            except Exception as exc:  # network blips, rate limits
                last_error = exc
                if attempt < self.max_retries - 1:
                    time.sleep(2 ** attempt)
        raise RuntimeError(f"Embedding request failed after {self.max_retries} attempts: {last_error}")

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray:
        return self.embed(texts)


# Runs on this server, for providers with no embeddings API (DeepSeek). bge-small is
# ~130 MB, English, 384 dims and fast on a CPU. The Docker image downloads it at build
# time into LOCAL_MODEL_DIR, so bots never fetch it at runtime.
DEFAULT_LOCAL_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
LOCAL_MODEL_DIR = os.environ.get("LOCAL_MODEL_DIR") or None

_local_models: dict = {}
_local_lock = threading.Lock()
# Embedding is CPU-bound, so running several jobs at once is no faster, but each job holds
# its own working memory (~1 GB at batch 64). Jobs take turns, and batches are small.
_embed_lock = threading.Lock()
LOCAL_BATCH_SIZE = 8


def _local_model(name: str):
    """One shared instance per model: it is read-only, and loading it per user wastes RAM."""
    with _local_lock:
        if name not in _local_models:
            from fastembed import TextEmbedding  # heavy import; only DeepSeek users need it
            _local_models[name] = TextEmbedding(model_name=name, cache_dir=LOCAL_MODEL_DIR)
        return _local_models[name]


class LocalEmbedder:
    """Same interface as Embedder, computed on this machine instead of through an API."""

    def __init__(self, model: str = DEFAULT_LOCAL_EMBEDDING_MODEL):
        self.model = model

    @staticmethod
    def _normalized(vectors) -> np.ndarray:
        matrix = np.asarray(list(vectors), dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return matrix / norms

    def _run(self, fn_name: str, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        try:
            model = _local_model(self.model)
            with _embed_lock:
                vectors = list(getattr(model, fn_name)(list(texts), batch_size=LOCAL_BATCH_SIZE))
            return self._normalized(vectors)
        except Exception as exc:
            raise RuntimeError(f"Local embedding failed: {exc}")

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        return self._run("embed", texts)

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray:
        # bge expects a search prefix on queries (not passages); query_embed adds it.
        return self._run("query_embed", texts)


# ================= VECTOR STORE =================

@dataclass
class Chunk:
    source: str       # path of the source document inside the knowledge folder
    position: int     # ordinal of the chunk within that document
    text: str


@dataclass
class Hit:
    score: float
    chunk: Chunk


class VectorStore:
    """
    Flat cosine-similarity index persisted as <dir>/vectors.npy + <dir>/index.json.

    Flat search is O(n) per query, which is the right trade-off here: a course's
    worth of notes is thousands of chunks, not millions, and a brute-force dot
    product over that is sub-millisecond.
    """

    def __init__(self, directory: str, embedding_model: str = DEFAULT_EMBEDDING_MODEL):
        self.directory = directory
        self.embedding_model = embedding_model
        self.chunks: list[Chunk] = []
        self.vectors: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        # source path -> fingerprint of the indexed revision
        self.fingerprints: dict[str, str] = {}
        self.load()

    # ---- persistence ----

    @property
    def _meta_path(self) -> str:
        return os.path.join(self.directory, "index.json")

    @property
    def _vectors_path(self) -> str:
        return os.path.join(self.directory, "vectors.npy")

    def load(self) -> None:
        try:
            with open(self._meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            vectors = np.load(self._vectors_path)
        except (OSError, ValueError, json.JSONDecodeError):
            return

        # An index built with a different embedding model is not comparable.
        if meta.get("embedding_model") != self.embedding_model:
            print(f"[rag] Index was built with {meta.get('embedding_model')!r}; rebuilding for {self.embedding_model!r}.")
            return

        chunks = [Chunk(**c) for c in meta.get("chunks", [])]
        if len(chunks) != len(vectors):
            print("[rag] Index metadata and vectors disagree; rebuilding.")
            return

        self.chunks = chunks
        self.vectors = vectors.astype(np.float32, copy=False)
        self.fingerprints = meta.get("fingerprints", {})

    def save(self) -> None:
        os.makedirs(self.directory, exist_ok=True)
        meta = {
            "embedding_model": self.embedding_model,
            "fingerprints": self.fingerprints,
            "chunks": [asdict(c) for c in self.chunks],
        }
        # Write to a temp file then rename, so a crash mid-write cannot leave
        # metadata and vectors out of sync on disk.
        tmp_meta, tmp_vectors = self._meta_path + ".tmp", self._vectors_path + ".tmp"
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        np.save(tmp_vectors, self.vectors)
        os.replace(tmp_vectors + ".npy", self._vectors_path)
        os.replace(tmp_meta, self._meta_path)

    # ---- mutation ----

    def is_current(self, source: str, fingerprint: str) -> bool:
        return self.fingerprints.get(source) == fingerprint

    def known_sources(self) -> set[str]:
        return set(self.fingerprints)

    def remove_document(self, source: str) -> None:
        if source not in self.fingerprints:
            return
        keep = [i for i, chunk in enumerate(self.chunks) if chunk.source != source]
        self.chunks = [self.chunks[i] for i in keep]
        self.vectors = self.vectors[keep] if self.vectors.size else self.vectors
        self.fingerprints.pop(source, None)

    def upsert_document(self, source: str, fingerprint: str, texts: Sequence[str], vectors: np.ndarray) -> None:
        self.remove_document(source)
        if len(texts) == 0:
            self.fingerprints[source] = fingerprint
            return

        new_chunks = [Chunk(source=source, position=i, text=t) for i, t in enumerate(texts)]
        self.chunks.extend(new_chunks)
        if self.vectors.size:
            self.vectors = np.vstack([self.vectors, vectors])
        else:
            self.vectors = vectors.astype(np.float32, copy=False)
        self.fingerprints[source] = fingerprint

    # ---- query ----

    def search(self, query_vectors: np.ndarray, top_k: int = 5, min_score: float = 0.0) -> list[Hit]:
        """
        Score every chunk against each query vector and keep its best score.

        Taking the max across queries (rather than the mean) lets a multi-question
        document surface passages that answer any one of its questions.
        """
        if not self.chunks or query_vectors.size == 0:
            return []
        if query_vectors.ndim == 1:
            query_vectors = query_vectors.reshape(1, -1)
        if query_vectors.shape[1] != self.vectors.shape[1]:
            return []

        scores = (self.vectors @ query_vectors.T).max(axis=1)
        order = np.argsort(-scores)[:top_k]
        return [
            Hit(score=float(scores[i]), chunk=self.chunks[i])
            for i in order
            if scores[i] >= min_score
        ]

    def stats(self) -> str:
        return f"{len(self.chunks)} chunks from {len(self.fingerprints)} documents"


# ================= PROMPT ASSEMBLY =================

def format_context(hits: Iterable[Hit], max_chars: int = 12000) -> str:
    """Render retrieved chunks as numbered, source-labelled blocks for the prompt."""
    blocks: list[str] = []
    used = 0
    for i, hit in enumerate(hits, start=1):
        block = f"[{i}] source: {hit.chunk.source} (relevance {hit.score:.2f})\n{hit.chunk.text}"
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n---\n\n".join(blocks)


QUESTION_PATTERN = re.compile(
    r"""^\s*(?:
        (?:\(?\d{1,2}[.)])        # 1.  1)  (1)
        |(?:\(?[a-hA-H][.)])      # a.  b)  (c)
        |(?:Q\s*\d{1,2}[.):]?)    # Q1  Q2.
    )\s+\S""",
    re.VERBOSE,
)


def extract_queries(text: str, max_queries: int = 10) -> list[str]:
    """
    Pull the question-like lines out of a document to use as retrieval queries.

    Retrieving per-question beats embedding the whole document: a 20-page paper
    averaged into one vector matches nothing in particular. Falls back to the
    opening of the document when no questions are detected.
    """
    lines = [ln.strip() for ln in normalize_whitespace(text).split("\n")]
    queries: list[str] = []

    for line in lines:
        if len(line) < 12:
            continue
        if line.endswith("?") or QUESTION_PATTERN.match(line):
            queries.append(line[:500])
        if len(queries) >= max_queries:
            break

    if not queries:
        queries = [text[:1500]]
    return queries
