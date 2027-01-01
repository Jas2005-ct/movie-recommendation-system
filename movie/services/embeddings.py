"""
embeddings.py — Local text-embedding service for semantic search.

Runs entirely on the CPU via fastembed (ONNX Runtime): no API key, no
per-request cost, no rate limits. Search fires on every keystroke-adjacent
request, so paying an API for that would be both slow and expensive.

Model: sentence-transformers/all-MiniLM-L6-v2
  * 384 dimensions
  * ~90MB ONNX, ~157MB resident once loaded
  * fastest of the candidates benchmarked (11.6ms per query)

Why this model (measured, not assumed)
--------------------------------------
Benchmarked against the previous choice,
``paraphrase-multilingual-MiniLM-L12-v2``, on the live catalog:

    model                resident RAM   query   nonsense hits
    multilingual-L12-v2      600 MB     17.7ms       23
    bge-small-en-v1.5        199 MB     23.8ms       90  <- floor broken
    all-MiniLM-L6-v2         157 MB     11.6ms        1

The multilingual model's Devanagari/Tamil understanding was the reason it
was picked initially, but the catalog stores titles, cast names and synopses
in Latin script — and the English models actually rank actor-name queries
correctly (*"Shah Rukh Khan" → "My Name Is Khan"*) where the multilingual
model returned an unrelated title. The English models also produce a score
distribution the similarity floor can actually separate: bge-small-en
compressed everything above the floor, so a nonsense query matched all 90
movies.

The tradeoff, stated plainly: native-script (Devanagari/Tamil) queries are
no longer understood. Revisit if user search logs show them.

Storage note
------------
Vectors are persisted as a JSON float array in a plain text column so the
schema works on local PostgreSQL, on SQLite (dev/tests) and on Supabase
without any extension. We deliberately do NOT depend on pgvector here
because the local Windows PostgreSQL build does not ship the extension.

Measured on the live 90-row catalog: ~10ms to JSON-decode the stored vectors
plus ~7ms to score them, i.e. ~17ms of work per query after the single query
embedding. That cost is linear — roughly 0.2ms per row — so brute-force is
correct for a catalog of this size but reaches ~190ms at 1k rows and ~1.9s at
10k. The ANN index is premature *today*, not at "tens of thousands" of rows.
The upgrade path when it stops being cheap is:

    ALTER TABLE movie_movie ALTER COLUMN embedding TYPE vector(384)
        USING embedding::vector;
    CREATE INDEX movie_embedding_hnsw ON movie_movie
        USING hnsw (embedding vector_cosine_ops);

Only this module and the field definition change; every caller keeps using
``embed_query`` / ``cosine`` and never sees the storage detail.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from typing import Iterable, Sequence

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIM = 384

# Query embeddings are cached so the same search phrase never re-runs the
# model. 30 minutes is long enough to absorb repeat searches while staying
# well clear of any vocabulary drift.
QUERY_CACHE_TTL = 60 * 30
QUERY_CACHE_PREFIX = "emb_query"

# Set after a failed load so a missing/broken model does not hammer the
# network (or re-download ~90MB of ONNX weights) once per request.
_model = None
_model_lock = threading.Lock()
_load_failed = False


def _enabled() -> bool:
    """Semantic search can be switched off entirely via settings/env."""
    return bool(getattr(settings, "SEMANTIC_SEARCH_ENABLED", True))


def _get_model():
    """Lazily construct (and download) the ONNX model exactly once."""
    global _model, _load_failed
    if _model is not None or _load_failed:
        return _model
    with _model_lock:
        if _model is not None or _load_failed:
            return _model
        if getattr(settings, "TESTING", False):
            # Never download the model into the test process (~90MB of ONNX
            # weights, ~157MB resident once loaded). Tests that exercise this
            # path install a stub via `reset_for_tests()` + a direct assignment
            # to `_model`.
            _load_failed = True
            return None
        try:
            from fastembed import TextEmbedding

            _model = TextEmbedding(model_name=EMBEDDING_MODEL)
            logger.info("Loaded embedding model %s (%d-dim)", EMBEDDING_MODEL, EMBEDDING_DIM)
        except Exception:
            # Offline, model cache wiped, incompatible arch, ...
            _load_failed = True
            logger.exception(
                "Embedding model unavailable — semantic search will fall back "
                "to keyword search only."
            )
    return _model


def reset_for_tests() -> None:
    """Forget the cached model so tests can substitute their own."""
    global _model, _load_failed
    with _model_lock:
        _model = None
        _load_failed = False


def is_available() -> bool:
    """True when semantic search can actually run right now."""
    return _enabled() and _get_model() is not None


# ---------------------------------------------------------------------------
# Text construction
# ---------------------------------------------------------------------------

# The document a movie is embedded as. Weighted by *order*: models attend to
# what comes first, so title/tagline lead and housekeeping fields trail.
def build_document(movie) -> str:
    """Flatten a Movie into the text the embedding model reads.

    Uses ``movie.genres.all()`` / ``movie.crew.all()`` so a caller that ran
    ``prefetch_related('genres', 'crew__person')`` (``sync_embeddings``) issues
    zero extra queries here; standalone callers still get a single JOIN for
    the crew instead of one query per row.
    """
    genres = ", ".join(g.name for g in movie.genres.all())

    crew = movie.crew.all()
    if 'crew' not in getattr(movie, '_prefetched_objects_cache', {}):
        crew = crew.select_related('person')

    people = []
    for row in crew:
        name = row.person.name if row.person else ''
        if name and name not in people:
            people.append(name)

    parts = [
        movie.title,
        movie.original_title,
        movie.tagline,
        movie.overview,
        f"Genres: {genres}" if genres else "",
        f"Cast and crew: {', '.join(people[:12])}" if people else "",
        f"Language: {movie.get_language_display()}" if movie.language else "",
        f"Year: {movie.year}" if movie.year else "",
        movie.get_content_type_display(),
    ]
    # Collapse whitespace and cap length: long synopses add tokens without
    # adding much signal, and cost inference time.
    text = " ".join(p for p in parts if p)
    return " ".join(text.split())[:2000]


def document_key(text: str) -> str:
    """Cheap fingerprint of a document, used to detect stale embeddings.

    When `sync_movies` refreshes a synopsis the key changes, so
    `sync_embeddings` re-embeds that row without needing a `--all` flag.

    The model name is folded in deliberately: vectors produced by different
    models are not comparable (they live in different spaces), so switching
    EMBEDDING_MODEL must invalidate every stored fingerprint. Without this,
    `sync_embeddings` would skip all rows as "up to date" and silently compare
    new queries against old-model vectors.
    """
    payload = f"{EMBEDDING_MODEL}\x00{text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------

def embed_texts(texts: Sequence[str]) -> list[list[float]] | None:
    """Embed a batch of documents. Returns None if the model is unusable."""
    if not texts:
        return []
    model = _get_model()
    if model is None:
        return None
    try:
        raw = list(model.embed(list(texts)))
        return [[round(float(x), 7) for x in vec] for vec in raw]
    except Exception:
        logger.exception("Embedding batch failed (%d texts)", len(texts))
        return None


def embed_query(text: str) -> list[float] | None:
    """Embed a search query, memoised in the Django cache.

    The cache key folds in ``document_key`` (and therefore EMBEDDING_MODEL),
    so switching models can never serve old-model query vectors against
    newly re-embedded documents. Every cache access is guarded: Redis can
    die after the one-off reachability probe at settings import, and a
    search must degrade to an uncached embed rather than 500.
    """
    text = " ".join((text or "").split())
    if not text or not _enabled():
        return None

    cache_key = f"{QUERY_CACHE_PREFIX}:{document_key(text)}"
    try:
        cached = cache.get(cache_key)
    except Exception:
        logger.warning("Query-vector cache read failed; embedding uncached",
                       exc_info=True)
        cached = None
    if cached is not None:
        return cached

    vectors = embed_texts([text])
    if not vectors:
        return None
    try:
        cache.set(cache_key, vectors[0], QUERY_CACHE_TTL)
    except Exception:
        logger.warning("Query-vector cache write failed", exc_info=True)
    return vectors[0]


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------

def dumps(vector: Sequence[float]) -> str:
    return json.dumps(list(vector))


def loads(payload: str | None) -> list[float] | None:
    if not payload:
        return None
    try:
        value = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or len(value) != EMBEDDING_DIM:
        return None
    try:
        return [float(x) for x in value]
    except (TypeError, ValueError):
        # One malformed element (a string, null) must not 500 /search/.
        return None


# ---------------------------------------------------------------------------
# Similarity
# ---------------------------------------------------------------------------

def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity in [-1, 1]. 1.0 = identical direction."""
    if len(a) != len(b) or not a:
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if not norm_a or not norm_b:
        return -1.0
    return dot / (norm_a * norm_b)
