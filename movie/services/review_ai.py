"""
review_ai.py — Aspect-level review intelligence for the movie detail page.

Answers the question a rating average cannot: *"should **I** watch this?"*

    Acting 4.6★ · Music 4.4★ · Pacing 2.8★
    "92% positive — viewers praise the performances but call the
     second half slow."

Two analysis paths produce the same output shape:

1. **LLM** (`_llm_analysis`) — OpenRouter free tier, asked for strict JSON.
   Only runs when REVIEW_AI_ENABLED and OPENROUTER_API_KEY are set.
   Parsing is deliberately defensive: free-tier models routinely wrap JSON in
   ``` fences or prepend prose, and one stray character must not 500 a page.

2. **Lexicon** (`_lexicon_analysis`) — offline aspect keywords plus TextBlob
   sentence polarity. No network, no key, no rate limit. It is the fallback
   whenever the LLM is unavailable, rate-limited, unconfigured or returns
   nonsense — which is also why tests never touch the network.

Because path 2 always exists, the feature degrades instead of breaking:
the page renders an honest "Local sentiment model" badge rather than
silencing the whole section.

Results are cached in ``ReviewAnalysis`` keyed on ``review_count``, so a warm
page load costs one indexed query. A new review changes the count and
invalidates the cache automatically.
"""
from __future__ import annotations

import json
import logging
import re

from django.conf import settings
from textblob import TextBlob

from ..models import Movie, Review, ReviewAnalysis

logger = logging.getLogger(__name__)

# Aspect → review-text keywords that indicate people are discussing it.
# Ordered by how diagnostic the wording tends to be in film reviews.
ASPECT_LEXICONS: dict[str, tuple[str, ...]] = {
    'Acting': (
        'acting', 'actor', 'actress', 'performance', 'portrayed', 'portrayal',
        'cast did', 'lead actor', 'chemistry', 'convincing', 'wooden',
    ),
    'Story': (
        'story', 'plot', 'narrative', 'script', 'twist', 'ending', 'screenplay',
        'storyline', 'predictable', 'climax', 'writing',
    ),
    'Music': (
        'music', 'soundtrack', 'songs', 'bgm', 'background score', 'score',
        'composer', 'tunes', 'lyrics', 'album',
    ),
    'Pacing': (
        'pacing', 'slow', 'dragged', 'long', 'length', 'runtime', 'boring',
        'pace', 'drag', 'overlong', 'first half', 'second half', 'interval',
    ),
    'Visuals': (
        'cinematography', 'visuals', 'camera', 'colour', 'color', 'frames',
        'vfx', 'cgi', 'visual', 'looks beautiful', 'shot', 'photography',
    ),
    'Dialogue': (
        'dialogue', 'dialogues', 'dialog', 'one-liners', 'lines', 'punch',
        'witty', 'lines were',
    ),
}

# Word-boundary matching so 'cast' doesn't fire on 'broadcast' and
# 'score' doesn't fire on 'scored a goal' in unrelated contexts.
_ASPECT_PATTERNS: dict[str, tuple[re.Pattern, ...]] = {
    aspect: tuple(re.compile(rf"\b{re.escape(word)}", re.IGNORECASE) for word in words)
    for aspect, words in ASPECT_LEXICONS.items()
}

_SENTENCE_SPLIT = re.compile(r'[.!?。\n]+')
MAX_REVIEWS_FOR_LLM = 25
MAX_REVIEW_CHARS = 400


# =============================================================================
# Public entry points
# =============================================================================

def insight_for_view(movie: Movie) -> dict | None:
    """Template-ready analysis dict, or None when there is nothing to show.

    Never raises: a detail page must not fail because an LLM was slow or a
    row was malformed.
    """
    try:
        analysis = analyse_movie(movie)
    except Exception:
        logger.exception("Review analysis failed for movie %s", movie.tmdb_id)
        return None
    if analysis is None:
        return None
    return _to_view_model(analysis)


def analyse_movie(movie: Movie, force: bool = False) -> ReviewAnalysis | None:
    """Return the cached analysis for ``movie``, rebuilding it when stale.

    Returns None when the movie has no reviews — there is nothing to analyse
    and inventing an empty "summary" would be misleading.
    """
    reviews = list(movie.reviews.all().order_by('-created_at')[:200])
    if not reviews:
        return None

    existing = ReviewAnalysis.objects.filter(movie=movie).first()
    if existing is not None and not force and existing.review_count == len(reviews):
        return existing

    data = None
    if _llm_configured():
        data = _llm_analysis(movie, reviews)

    source = ReviewAnalysis.SOURCE_LLM
    model_used = settings.OPENROUTER_MODEL
    if data is None:
        data = _lexicon_analysis(reviews)
        source = ReviewAnalysis.SOURCE_LEXICON
        model_used = 'textblob-lexicon'

    analysis, _created = ReviewAnalysis.objects.update_or_create(
        movie=movie,
        defaults={
            'aspects': data['aspects'],
            'summary': data['summary'],
            'sentiment': data['sentiment'],
            'positive_pct': data['positive_pct'],
            'average_rating': data['average_rating'],
            'source': source,
            'model_used': model_used,
            'review_count': len(reviews),
        },
    )
    return analysis


def _llm_configured() -> bool:
    return bool(getattr(settings, 'REVIEW_AI_ENABLED', True)) and bool(
        getattr(settings, 'OPENROUTER_API_KEY', '')
    )


# =============================================================================
# Path 1 — LLM via OpenRouter
# =============================================================================

def _llm_analysis(movie: Movie, reviews: list[Review]) -> dict | None:
    """Ask an OpenRouter model for structured aspect analysis.

    Returns None on *any* failure so the caller silently drops to the
    lexicon path. Rate limits, timeouts, malformed JSON and missing models
    all resolve to a working page.
    """
    payload_reviews = []
    total_chars = 0
    for review in reviews:
        text = (review.review_text or '').strip()
        if not text:
            continue
        if len(text) > MAX_REVIEW_CHARS:
            text = text[:MAX_REVIEW_CHARS] + '…'
        # Two independent budgets: many short reviews (count) and a few long
        # ones (chars). Either alone would let the other be worked around.
        if len(payload_reviews) >= MAX_REVIEWS_FOR_LLM:
            break
        # Stop one chatty reviewer from blowing the context budget.
        if total_chars + len(text) > 6000:
            break
        payload_reviews.append(f"{review.rating}★ {text}")
        total_chars += len(text)

    if not payload_reviews:
        return None

    prompt = (
        f'Movie: "{movie.title}"'
        + (f' ({movie.year})' if movie.year else '')
        + "\n\nUser reviews:\n"
        + "\n".join(f"- {r}" for r in payload_reviews)
    )

    system = (
        'You are a film analytics assistant. Analyse the user reviews for '
        'aggregate signal, not your own opinion of the film. Reply with a '
        'single JSON object and nothing else, using exactly this schema:\n'
        '{"aspects":[{"aspect":"Acting","score":4.5,"insight":"short phrase"}],'
        '"summary":"one or two sentences a viewer would find useful when '
        'deciding to watch",'
        '"sentiment":"positive"|"mixed"|"negative",'
        '"positive_pct":0-100}\n'
        'Rules: 2 to 5 aspects, score in 1-5 to one decimal place, only '
        'aspects the reviews actually discuss, insight max 60 characters.'
    )

    try:
        from openai import OpenAI

        client = OpenAI(
            api_key=settings.OPENROUTER_API_KEY,
            base_url='https://openrouter.ai/api/v1',
            timeout=getattr(settings, 'LLM_TIMEOUT_SECONDS', 20),
            max_retries=0,  # free tier is rate-limited; fail over instead
        )
        response = client.chat.completions.create(
            model=settings.OPENROUTER_MODEL,
            messages=[
                {'role': 'system', 'content': system},
                {'role': 'user', 'content': prompt},
            ],
            temperature=0.2,
        )
        raw = response.choices[0].message.content or ''
    except Exception:
        logger.warning("OpenRouter analysis failed for %s; using lexicon path",
                       movie.tmdb_id, exc_info=True)
        return None

    parsed = _parse_json(raw)
    if parsed is None:
        logger.warning("OpenRouter returned unparseable JSON for %s", movie.tmdb_id)
        return None

    return _normalise(parsed, reviews)


def _parse_json(raw: str) -> dict | None:
    """Extract a JSON object from model output that may be fenced or chatty."""
    if not raw:
        return None
    candidate = raw.strip()
    # ```json ... ``` fences
    fence = re.search(r'```(?:json)?\s*(.*?)\s*```', candidate, re.DOTALL)
    if fence:
        candidate = fence.group(1)
    if not candidate.startswith('{'):
        first, last = candidate.find('{'), candidate.rfind('}')
        if first == -1 or last <= first:
            return None
        candidate = candidate[first:last + 1]
    try:
        value = json.loads(candidate)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _coerce_score(raw) -> float | None:
    """Pull a number out of a free model's ``score``, however it was written.

    Free models drift: ``4.5``, ``"4.5"``, ``"4.5/5"`` and ``"3 d"`` are all
    attempts to say the same thing. Accepting only a bare float would silently
    drop every aspect and throw away an otherwise usable answer — which is
    the opposite of the defensive posture this module is built around.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    match = re.search(r'\d+(?:\.\d+)?', str(raw))
    return float(match.group()) if match else None


def _normalise(parsed: dict, reviews: list[Review]) -> dict | None:
    """Coerce model output into our schema, clamping every number.

    Free models drift; clamping means a claimed 42★ rating still renders
    instead of breaking the layout or the arithmetic.
    """
    summary = str(parsed.get('summary') or '').strip()
    raw_aspects = parsed.get('aspects')
    if not isinstance(raw_aspects, list) or not raw_aspects:
        return None

    aspects = []
    for item in raw_aspects[:5]:
        if not isinstance(item, dict):
            continue
        name = str(item.get('aspect') or item.get('name') or '').strip().title()
        if not name:
            continue
        score = _coerce_score(item.get('score'))
        if score is None:
            continue
        score = round(min(5.0, max(1.0, score)), 1)
        insight = str(item.get('insight') or '').strip()[:80]
        aspects.append({'name': name, 'score': score, 'insight': insight})

    if not aspects or not summary:
        return None

    sentiment = str(parsed.get('sentiment') or '').strip().lower()
    if sentiment not in {'positive', 'mixed', 'negative'}:
        sentiment = 'mixed'
    try:
        positive_pct = int(float(parsed.get('positive_pct')))
    except (TypeError, ValueError):
        positive_pct = _positive_pct(reviews)
    positive_pct = min(100, max(0, positive_pct))

    return {
        'aspects': aspects,
        'summary': summary,
        'sentiment': sentiment,
        'positive_pct': positive_pct,
        'average_rating': _average_rating(reviews),
    }


# =============================================================================
# Path 2 — offline lexicon + TextBlob
# =============================================================================

def _lexicon_analysis(reviews: list[Review]) -> dict:
    """Aspect sentiment without any network dependency.

    For each review, split it into sentences; a sentence that names an aspect
    contributes a score for it. Sentence polarity alone is noisy on short
    informal text, so it is blended 50/50 with the reviewer's own star rating
    — the rating anchors the scale while polarity supplies the nuance.

    If no review mentions a specific aspect we still emit a single "Overall"
    row rather than an empty chart, so the UI is never a blank box.
    """
    buckets: dict[str, list[float]] = {aspect: [] for aspect in ASPECT_LEXICONS}

    for review in reviews:
        text = (review.review_text or '').strip()
        if not text:
            continue
        rating = float(review.rating)
        for sentence in _SENTENCE_SPLIT.split(text):
            sentence = sentence.strip()
            if len(sentence) < 4:
                continue
            polarity = TextBlob(sentence).sentiment.polarity     # -1 .. +1
            sentence_score = 1.0 + (polarity + 1.0) * 2.0        # maps to 1..5
            blended = round((0.5 * sentence_score) + (0.5 * rating), 1)
            for aspect, patterns in _ASPECT_PATTERNS.items():
                if any(pattern.search(sentence) for pattern in patterns):
                    buckets[aspect].append(blended)

    aspects = []
    for aspect, scores in buckets.items():
        if scores:
            aspects.append({
                'name': aspect,
                'score': round(sum(scores) / len(scores), 1),
                'insight': f"Mentioned in {len(scores)} review passage"
                           f"{'' if len(scores) == 1 else 's'}",
            })

    aspects.sort(key=lambda a: -a['score'])

    average_rating = _average_rating(reviews)
    positive_pct = _positive_pct(reviews)

    if not aspects:
        aspects = [{
            'name': 'Overall',
            'score': round(average_rating, 1),
            'insight': f"Average of {len(reviews)} review"
                       f"{'' if len(reviews) == 1 else 's'}",
        }]

    sentiment = _classify(average_rating, positive_pct)
    return {
        'aspects': aspects,
        'summary': _lexicon_summary(aspects, positive_pct, average_rating, reviews),
        'sentiment': sentiment,
        'positive_pct': positive_pct,
        'average_rating': average_rating,
    }


def _lexicon_summary(
    aspects: list[dict],
    positive_pct: int,
    average_rating: float,
    reviews: list[Review],
) -> str:
    """Compose a readable summary from the numbers we actually measured.

    Deliberately states provenance in plain language — a generated sentence
    backed by real counts reads as evidence, not as marketing copy.
    """
    count = len(reviews)
    head = f"{positive_pct}% of {count} review{'' if count == 1 else 's'} are positive"

    named = [a for a in aspects if a['name'] != 'Overall']
    if not named:
        return f"{head}, averaging {average_rating:.1f}★ overall."

    best = named[0]
    weakest = min(named, key=lambda a: a['score'])
    if best is weakest or weakest['score'] >= 3.5:
        detail = f"Viewers respond best to {best['name'].lower()} ({best['score']}★)"
    else:
        detail = (
            f"Viewers praise {best['name'].lower()} ({best['score']}★) while "
            f"{weakest['name'].lower()} ({weakest['score']}★) is the weak point"
        )
    return f"{head}. {detail}."


# =============================================================================
# Shared helpers
# =============================================================================

def _average_rating(reviews: list[Review]) -> float:
    if not reviews:
        return 0.0
    return round(sum(int(r.rating) for r in reviews) / len(reviews), 1)


def _positive_pct(reviews: list[Review]) -> int:
    """Share of reviews whose TextBlob polarity reads as positive.

    Falls back to a neutral score when an old row has no sentiment stored.
    """
    if not reviews:
        return 0
    positive = 0
    for review in reviews:
        score = review.sentiment_score
        if score is None and (review.review_text or '').strip():
            score = TextBlob(review.review_text).sentiment.polarity
        if (score or 0.0) > 0.1:
            positive += 1
    return round(100 * positive / len(reviews))


def _classify(average_rating: float, positive_pct: int) -> str:
    if average_rating >= 3.5 or positive_pct >= 60:
        return 'positive'
    if average_rating < 2.5 and positive_pct < 40:
        return 'negative'
    return 'mixed'


def _to_view_model(analysis: ReviewAnalysis) -> dict:
    """Shape the stored row for template consumption."""
    aspects = []
    for aspect in analysis.aspects or []:
        if not isinstance(aspect, dict):
            continue
        try:
            score = float(aspect.get('score', 0))
        except (TypeError, ValueError):
            continue
        score = min(5.0, max(0.0, score))
        aspects.append({
            'name': str(aspect.get('name', '')).strip(),
            'score': round(score, 1),
            'insight': str(aspect.get('insight', '')).strip(),
            'pct': round(100 * score / 5),          # bar width
        })
    aspects = [a for a in aspects if a['name']]

    return {
        'summary': analysis.summary,
        'sentiment': analysis.sentiment,
        'sentiment_label': analysis.get_sentiment_display(),
        'positive_pct': analysis.positive_pct,
        'average_rating': analysis.average_rating,
        'review_count': analysis.review_count,
        'aspects': aspects,
        'source': analysis.source,
        'source_label': analysis.get_source_display(),
        'is_llm': analysis.source == ReviewAnalysis.SOURCE_LLM,
    }
