"""
search.py — Hybrid retrieval: semantic (vector) + keyword (PostgreSQL FTS).

Why hybrid
----------
Neither signal is sufficient alone:

  * Keyword FTS is precise about literals — titles, actor names, years —
    but cannot understand *"a ghost story in an abandoned village house"*
    because those words rarely appear verbatim in a synopsis.
  * Vector search understands intent, but goes fuzzy on exact strings.

So we run both and merge the two ranked lists with Reciprocal Rank Fusion
(RRF, Cormack et al. 2009):

    score(doc) = Σ  weight_i / (60 + rank_i)

Fusing *ranks* rather than raw scores is the important detail: cosine
similarity lives in [0, 1] while Postgres ts_rank is unbounded, so the raw
numbers are not comparable and adding them would let whichever scale is
larger silently dominate. Ranks are scale-free.

The dampening constant 60 keeps rank #1 from overwhelming rank #2, and a
document missing from one list simply earns nothing from that list. Net
effect: a movie that is merely good in *both* lists outranks a movie that
is perfect in only one — agreement is rewarded.

For large catalogs, swap ``semantic_ids`` for a pgvector HNSW query (see
``movie/services/embeddings.py`` for the exact SQL); the RRF layer and every
caller stay identical.
"""
from __future__ import annotations

from django.conf import settings

from . import embeddings

RRF_K = 60

# How many candidates each retriever contributes to the fusion. Generous
# enough that a result ranked 50 by keywords can still surface, small enough
# to keep the merge cheap.
CANDIDATE_LIMIT = 60

# Cosine floor a movie must clear to count as a *semantic* match at all.
#
# Measured against the live 90-movie catalog with all-MiniLM-L6-v2:
#   real queries     ("Baahubali", "a ghost story…", "comedy")  0.376 – 0.679
#   nonsense queries ("zzzznonsensequery", "purple elephant…")  0.149 – 0.305
# 0.35 sits inside that 0.07-wide gap. Midpoint would be 0.34; 0.35 is used
# so nonsense has more headroom (0.045) than real matches lose (0.026), and
# the next-worst real query ("sad ending emotional drama", 0.397) still
# clears comfortably.
#
# Without this floor, queries the catalog cannot answer would return
# unrelated films labelled as semantic matches — confident nonsense is worse
# than an honest empty result.
MIN_SIMILARITY = 0.35


def _enabled() -> bool:
    """Kill-switch: settings.SEMANTIC_SEARCH_ENABLED (env-driven).

    When False the search service behaves exactly like the original
    keyword-only implementation.
    """
    return bool(getattr(settings, "SEMANTIC_SEARCH_ENABLED", True))


def rrf_fuse(
    ranked_lists: list[list[int]],
    weights: list[float] | None = None,
    k: int = RRF_K,
) -> list[int]:
    """Merge ranked id-lists into one ordering via weighted Reciprocal Rank Fusion.

    ``ranked_lists[0]`` is the primary list (keyword search); later lists are
    secondary signals (semantic search). Documents are returned by descending
    fused score. Ties keep the primary list's order because Python's sort is
    stable and primary-only documents are inserted first.
    """
    if not ranked_lists:
        return []
    if weights is None:
        weights = [1.0] * len(ranked_lists)

    scores: dict[int, float] = {}
    for weight, ranked in zip(weights, ranked_lists):
        for position, doc_id in enumerate(ranked, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + weight / (k + position)

    if not scores:
        return []
    # Sort by score desc; stable sort preserves primary-list order on ties.
    return sorted(scores, key=lambda doc_id: -scores[doc_id])


def fuse(
    keyword_ids: list[int],
    semantic_ids: list[int],
    weights: list[float] | None = None,
) -> tuple[list[int], str]:
    """Merge both retrievers, degrading gracefully to whichever one ran.

    Returns ``(ordered_ids, mode)`` where mode is what actually happened:
    'hybrid', 'keyword' (semantic unavailable) or 'semantic' (no keyword
    matches — a vibe query like *"a ghost story in an abandoned village
    house"* legitimately matches no literal words).

    Keyword leads the fusion so exact-title matches keep tie-break priority.
    ``weights`` defaults to equal weighting of the two signals; pass
    ``[keyword_weight, semantic_weight]`` to bias the merge.

    NOTE: keyword retrieval itself stays in movie/views.py rather than here,
    because it must read ``movie.views.connection`` / ``SearchQuery`` for the
    SQLite and malformed-query fallbacks that existing tests patch in place.
    """
    if not semantic_ids:
        return list(keyword_ids), 'keyword'
    if not keyword_ids:
        return list(semantic_ids), 'semantic'
    return rrf_fuse([keyword_ids, semantic_ids], weights=weights), 'hybrid'


def semantic_ids(query: str, limit: int = CANDIDATE_LIMIT) -> list[int]:
    """Semantic retrieval: embed the query, score it against every movie.

    Brute-force cosine over the catalog rather than an ANN index — on the
    current 90-row catalog that is ~17ms of scoring after the single query
    embedding, and it returns *exact* neighbours instead of approximate ones.
    Cost is linear (~0.2ms/row), so see ``embeddings.py`` for the pgvector
    HNSW upgrade path once the catalog reaches a few thousand rows.

    Returns [] whenever semantic search cannot run (disabled, model
    unavailable, no embeddings stored yet), which callers treat as "fall back
    to keyword only".
    """
    from movie.models import Movie

    if not _enabled():
        return []

    query_vector = embeddings.embed_query(query)
    if query_vector is None:
        return []

    # Only rows that actually have an embedding. Poster-less titles are
    # excluded here too, so both retrievers rank the *same* candidate pool
    # and the RRF merge compares like with like (the grid hides them anyway).
    stored = (
        Movie.objects.filter(embedding__isnull=False)
        .exclude(embedding="")
        .exclude(poster_path="")
        .values_list("tmdb_id", "embedding")
    )
    # TV rows stay out of semantic results while the feature is hidden
    # (mirrors the keyword retriever's content_type filter in views.py).
    if not getattr(settings, "TV_SHOWS_ENABLED", False):
        stored = stored.filter(content_type="movie")

    scored: list[tuple[int, float]] = []
    for tmdb_id, payload in stored.iterator():
        vector = embeddings.loads(payload)
        if vector is None:
            continue
        scored.append((tmdb_id, embeddings.cosine(query_vector, vector)))

    if not scored:
        return []

    scored.sort(key=lambda pair: -pair[1])

    # Drop weak matches rather than padding the list with noise — see
    # MIN_SIMILARITY for how the floor was calibrated.
    return [tmdb_id for tmdb_id, score in scored[:limit] if score >= MIN_SIMILARITY]
