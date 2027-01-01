"""
views.py — Template-only views. Zero live TMDB API calls.
All data comes from local PostgreSQL via Django ORM.
Context variables are serialized to dicts matching the existing template format.
"""
import logging

from movie.models import MovieCrew
from django.conf import settings
from django.views.generic import TemplateView
from django.db import models, connection
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, render
from django.http import HttpResponse, JsonResponse, Http404
from django.views import View
from textblob import TextBlob
import json
from django.core.paginator import Paginator
from django.contrib.postgres.search import SearchVector, SearchQuery, SearchRank
from django.db import models
from django.db.models import Prefetch

from .models import Movie, Genre, MovieGenre, Review, WatchHistory, EmotionLog
from .languages import BOLLYWOOD_LANGUAGES, SOUTH_LANGUAGES
from .services import search as search_service
from .services.search import CANDIDATE_LIMIT
from .services.review_ai import current_insight, insight_for_view

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

# Helper: convert a Movie queryset to the dict format templates expect
# ---------------------------------------------------------------------------

def _movie_to_dict(m: Movie) -> dict:
    """Map a Movie model instance → template-compatible dict."""
    return {
        'id':     m.tmdb_id,
        'name':   m.title,
        'rate':   round(m.vote_average, 1),
        'year':   str(m.release_date.year) if m.release_date else '',
        'year_f': str(m.release_date.year) if m.release_date else '',   # TV shows use year_f
        'poster': m.poster_url,
    }


def _format_queryset(qs, limit: int = 20) -> list:
    """Convert a queryset to a list of template dicts, skip any with no tmdb_id."""
    result = []
    for m in qs:
        if m.tmdb_id and m.poster_url:
            result.append(_movie_to_dict(m))
        if len(result) >= limit:
            break
    return result


# Language groups for the home rows and the category pages come from
# movie/languages.py — one source of truth shared with TMDB discover and
# the sync commands (the category page once hard-coded a Telugu-less list).


def _get_paginated_movies(request, qs, per_page: int = 24):
    """
    Paginates a queryset. Ensures valid records are filtered at the database level.
    Returns: (list_of_dicts, page_obj)
    """
    # Ensure we only paginate records that have both a TMDB ID and a poster URL
    qs = qs.filter(tmdb_id__isnull=False).exclude(poster_path='')
    
    paginator = Paginator(qs, per_page)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)
    
    # Map objects to dicts for template
    result = [_movie_to_dict(m) for m in page_obj.object_list]
            
    return result, page_obj


def _keyword_queryset(query: str):
    """Keyword retrieval: Postgres full-text search with safe fallbacks.

    Kept in views.py (not in services/search.py) because the SQLite path and
    the malformed-tsquery path read the module-level ``connection`` and
    ``SearchQuery`` names, which tests patch in place.

    Returns a queryset ordered by relevance — the first list fed to the
    hybrid rank fusion.
    """
    use_fts = connection.vendor == 'postgresql'
    if use_fts:
        # PostgreSQL Full-Text Search: title (A) weighted above overview (B).
        vector = SearchVector('title', weight='A') + \
                 SearchVector('overview', weight='B')
        try:
            search_query = SearchQuery(query)
        except ValidationError:
            # The user entered characters the TS query parser rejects.
            use_fts = False

    # TV titles stay out of search while the feature is hidden.
    movies = Movie.objects
    if not settings.TV_SHOWS_ENABLED:
        movies = movies.filter(content_type='movie')

    if use_fts:
        return (
            movies.annotate(rank=SearchRank(vector, search_query))
            .filter(rank__gte=0.1, adult=False, tmdb_id__isnull=False)
            .exclude(poster_path='')
            .order_by('-rank', '-popularity')
        )

    # Fallback for SQLite (where FTS helpers are unsupported) and for
    # malformed search queries that PostgreSQL cannot parse.
    return (
        movies.filter(
            models.Q(title__icontains=query) |
            models.Q(overview__icontains=query),
            adult=False,
        )
        .exclude(poster_path='')
        .order_by('-popularity', '-vote_average')
    )


def _paginate_ids(request, ordered_ids, per_page: int = 24):
    """Paginate an already-ranked list of tmdb_ids (the fused result set).

    ``Paginator`` accepts any ordered sequence, so RRF order survives paging
    — unlike re-querying, which would silently fall back to SQL ordering.
    Only the current page's rows are fetched from the database.
    """
    if not ordered_ids:
        return [], Paginator([], per_page).get_page(request.GET.get('page', 1))

    paginator = Paginator(ordered_ids, per_page)
    page_obj = paginator.get_page(request.GET.get('page', 1))
    page_ids = list(page_obj.object_list)

    preserved = {m.tmdb_id: m for m in Movie.objects.filter(tmdb_id__in=page_ids)}
    # Re-order in Python: ``WHERE tmdb_id IN (...)`` returns no useful order.
    ordered = [preserved[i] for i in page_ids if i in preserved]
    return [_movie_to_dict(m) for m in ordered], page_obj


# =============================================================================
#  HOME PAGE
# =============================================================================

class HomeView(TemplateView):
    template_name = 'home_page.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        bollywood_qs = (
            Movie.objects
            .filter(content_type='movie', language__in=BOLLYWOOD_LANGUAGES, adult=False)
            .order_by('-popularity', '-vote_average')[:20]
        )
        south_qs = (
            Movie.objects
            .filter(content_type='movie', language__in=SOUTH_LANGUAGES, adult=False)
            .order_by('-popularity', '-vote_average')[:20]
        )

        bollywood    = _format_queryset(bollywood_qs, limit=20)
        south_indian = _format_queryset(south_qs,    limit=20)

        # Hero — deduplicated, top 30
        seen, hero = set(), []
        for m in bollywood + south_indian:
            if m['id'] not in seen:
                seen.add(m['id'])
                hero.append(m)
            if len(hero) >= 30:
                break

        context['tit']          = hero
        context['bollywood']    = bollywood
        context['south_indian'] = south_indian
        return context


# =============================================================================
#  MOVIE DETAIL PAGE
# =============================================================================

class MovieDetailHTMLView(TemplateView):
    template_name = 'details.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tmdb_id = self.kwargs.get('tmdb_id')
        movie   = get_object_or_404(
            Movie.objects.prefetch_related('genres'), tmdb_id=tmdb_id
        )
        # TV rows are hidden while TV_SHOWS_ENABLED is off — /movie/<tv-id>/
        # must not become a back door into the hidden surface.
        if movie.content_type == 'tv' and not settings.TV_SHOWS_ENABLED:
            raise Http404

        # Load the whole crew in a single query and group it by role. The
        # Movie model helper properties issue one query per role, so avoid
        # calling them here. The template accesses director/main_actor via
        # `.name`, so those stay as Person objects; other roles are strings.
        crew_by_role = {}
        for crew in movie.crew.select_related('person'):
            crew_by_role.setdefault(crew.role, []).append(crew.person)

        def names(role):
            return ", ".join(person.name for person in crew_by_role.get(role, []))

        directors   = crew_by_role.get('Director', [])
        main_actors = crew_by_role.get('Main Actor', [])

        context['det'] = {
            'id':            movie.tmdb_id,
            'name':          movie.title,
            'release_date':  movie.release_date,
            'director':      directors[0] if directors else None,
            'main_actor':    main_actors[0] if main_actors else None,
            'main_actress':  names('Main Actress'),
            'music_director': names('Music Director'),
            'villain':       names('Villain'),
            'comedian':      names('Comedian'),
            'actor':         names('Main Actor') or 'Various',
            'rate':          round(movie.vote_average, 1),
            'tagline':       movie.tagline,
            'description':   movie.overview,
            'watch_trailer': movie.trailer_url,
            'img':           {'url': movie.poster_url},
            'backdrop':      movie.backdrop_url,
        }
        context['genres'] = [
            {'genre': g.name, 'id': g.tmdb_id}
            for g in movie.genres.all()
        ]
        
        # Force evaluation inside the try so database errors are caught here;
        # a lazy queryset would only fail later during template rendering.
        try:
            reviews = movie.reviews.all().order_by('-created_at')
            len(reviews)
            context['reviews'] = reviews
        except Exception:
            logger.exception("Could not load reviews for movie %s", movie.tmdb_id)
            context['reviews'] = []

        # "Should I watch this?" — aspect sentiment + one-line summary.
        # insight_for_view() never raises and returns None when there is
        # nothing to analyse, so a failure here can never 500 the page.
        context['review_insight'] = insight_for_view(movie)

        return context


class ReviewInsightPartialView(View):
    """Read-only review-insight card fragment for detail-page polling.

    The detail page serves the offline analysis instantly while a
    background thread upgrades it with the LLM; this endpoint lets the
    browser swap the card in place once that upgrade lands. It only reads
    the cached row (via ``current_insight``) — never analyses, stores or
    spawns anything — so polling cannot burn LLM quota.
    """

    def get(self, request, tmdb_id):
        movie = get_object_or_404(Movie, tmdb_id=tmdb_id)
        if movie.content_type == 'tv' and not settings.TV_SHOWS_ENABLED:
            raise Http404
        insight = current_insight(movie)
        if insight is None:
            return HttpResponse(status=204)
        return render(request, 'review_insight_card.html',
                      {'review_insight': insight})


# =============================================================================
#  REVIEW SUBMISSION API
# =============================================================================

class ReviewCreateView(View):
    """
    Handles AJAX POST requests from details.html to save a new review.
    Calculates sentiment score on the fly.
    """
    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
            tmdb_id     = data.get('tmdb_id')
            rating      = data.get('rating')
            review_text = data.get('review_text', '')

            if not isinstance(review_text, str):
                return JsonResponse(
                    {'error': 'Review text must be a string.'}, status=400
                )
            review_text = review_text.strip()
            if len(review_text) > 5000:
                return JsonResponse(
                    {'error': 'Review text must be 5000 characters or fewer.'},
                    status=400,
                )

            # Django model field validators are not run by Model.objects.create(),
            # so validate the rating explicitly before writing to the database.
            try:
                rating = int(rating)
            except (TypeError, ValueError):
                return JsonResponse(
                    {'error': 'Rating must be an integer between 1 and 5.'},
                    status=400,
                )
            if not 1 <= rating <= 5:
                return JsonResponse(
                    {'error': 'Rating must be between 1 and 5.'},
                    status=400,
                )

            movie = get_object_or_404(Movie, tmdb_id=tmdb_id)
            # Hidden TV rows must not accept writes either.
            if movie.content_type == 'tv' and not settings.TV_SHOWS_ENABLED:
                raise Http404

            # Sentiment Analysis
            sentiment = 0.0
            if review_text:
                blob = TextBlob(review_text)
                sentiment = blob.sentiment.polarity

            review = Review.objects.create(
                user=request.user if request.user.is_authenticated else None,
                movie=movie,
                rating=rating,
                review_text=review_text,
                sentiment_score=sentiment
            )

            return JsonResponse({
                'id': review.id,
                'status': 'success',
                'message': 'Review published successfully!'
            })
        except Http404:
            return JsonResponse({'error': 'Movie not found.'}, status=404)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
        except Exception:
            # Do not expose internal exception details to API clients.
            return JsonResponse(
                {'error': 'Could not save review. Please try again.'},
                status=400,
            )


# =============================================================================
#  GENRE LIST PAGE
# =============================================================================

class GenreHTMLView(TemplateView):
    template_name = 'genre.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        genres = Genre.objects.filter(movies__isnull=False)
        if not settings.TV_SHOWS_ENABLED:
            # Hide genres whose only titles are TV shows — they would open
            # an empty detail page (which already filters to movies).
            genres = genres.filter(movies__content_type='movie')
        genres = genres.distinct().order_by('name')
        context['cat'] = [
            {
                'genre_id': g.id, 
                'genre': g.name, 
                'image_url': g.image.url if g.image else None
            } 
            for g in genres
        ]
        return context


# =============================================================================
#  GENRE DETAIL PAGE
# =============================================================================

class GenreDetailView(TemplateView):
    template_name = 'genre_detail.html'

    def get_context_data(self, **kwargs):
        context  = super().get_context_data(**kwargs)
        genre_id = self.kwargs.get('genre_id')
        genre    = get_object_or_404(Genre, id=genre_id)

        sort_by = self.request.GET.get('sort', 'popularity')
        
        movies_qs = (
            Movie.objects
            .filter(genres__id=genre_id, content_type='movie', tmdb_id__isnull=False, adult=False)
        )
        
        if sort_by == 'year':
            movies_qs = movies_qs.order_by('-release_date', '-popularity')
        elif sort_by == 'az':
            movies_qs = movies_qs.order_by('-vote_average', '-popularity')
        else:
            movies_qs = movies_qs.order_by('-popularity', '-vote_average')

        movies_list, page_obj = _get_paginated_movies(self.request, movies_qs, per_page=24)
        
        context['movies']      = movies_list
        context['page_obj']    = page_obj
        context['genre_name']  = genre.name
        return context


# =============================================================================
#  TV SHOWS PAGE
# =============================================================================

class TVShowHTMLView(TemplateView):
    template_name = 'Tvshow.html'

    def get_context_data(self, **kwargs):
        # Whole TV surface is gated behind TV_SHOWS_ENABLED (hidden "for now").
        if not settings.TV_SHOWS_ENABLED:
            raise Http404
        context = super().get_context_data(**kwargs)
        sort_by = self.request.GET.get('sort', 'popularity')
        
        shows_qs = (
            Movie.objects
            .filter(content_type='tv', tmdb_id__isnull=False,adult=False)
        )
        
        if sort_by == 'year':
            shows_qs = shows_qs.order_by('-release_date', '-popularity')
        elif sort_by == 'az':
            shows_qs = shows_qs.order_by('-vote_average', '-popularity')
        else:
            shows_qs = shows_qs.order_by('-popularity', '-vote_average')

        shows_list, page_obj = _get_paginated_movies(self.request, shows_qs, per_page=24)
        
        context['sh']       = shows_list
        context['page_obj'] = page_obj
        return context

class TVShowDetailView(TemplateView):
    template_name = 'show_details.html'

    def get_context_data(self, **kwargs):
        if not settings.TV_SHOWS_ENABLED:
            raise Http404
        context = super().get_context_data(**kwargs)
        tmdb_id = self.kwargs.get('tmdb_id')
        # This is a TV detail route: movie ids belong on /movie/<id>/ and
        # must not render through show_details.html.
        movie = get_object_or_404(
            Movie.objects.filter(content_type='tv').prefetch_related('genres'),
            tmdb_id=tmdb_id,
        )
        # Group the crew in a single query instead of calling the Movie helper
        # properties, each of which issues its own query per role.
        crew_by_role = {}
        for crew in movie.crew.select_related('person'):
            crew_by_role.setdefault(crew.role, []).append(crew.person)

        def names(role):
            return ", ".join(person.name for person in crew_by_role.get(role, []))

        context['det'] = {
            'id':            movie.tmdb_id,
            'name':          movie.title,
            'release_date':  movie.release_date,
            'director':      names('Director'),
            'music_director': names('Music Director'),
            'main_actor':    names('Main Actor'),
            'main_actress':  names('Main Actress'),
            'villain':       names('Villain'),
            'comedian':      names('Comedian'),
            'actor':         names('Main Actor') or 'Various',
            'rate':          round(movie.vote_average, 1),
            'tagline':       movie.tagline,
            'description':   movie.overview,
            'watch_trailer': movie.trailer_url,
            'img':           {'url': movie.poster_url},
            'backdrop':      movie.backdrop_url,
        }
        context['genres'] = [
            {'genre': g.name, 'id': g.tmdb_id}
            for g in movie.genres.all()
        ]
        return context

# =============================================================================
#  CATEGORY PAGE  (static)
# =============================================================================

class CategoryHTMLView(TemplateView):
    template_name = 'category.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['ca'] = [
            {'category_id': 'bollywood',    'title': 'Bollywood',     'desc': 'Popular Hindi movies', 'poster':'images/category/bollywood.webp'},
            {'category_id': 'south_indian', 'title': 'South Indian',  'desc': 'Tamil, Telugu, Malayalam & Kannada', 'poster':'images/category/south_indian.webp'},
            {'category_id': 'top_rated',    'title': 'Top Rated',     'desc': 'Highest rated movies in DB', 'poster':'images/category/top_rated.webp'},
        ]
        # TV category card only while the feature is enabled (hidden "for now").
        if settings.TV_SHOWS_ENABLED:
            context['ca'].append(
                {'category_id': 'tv_shows', 'title': 'TV Shows',
                 'desc': 'Popular Indian web series & shows',
                 'poster': 'images/category/tv_shows.webp'},
            )
        return context


# =============================================================================
#  MOVIE LIST PAGE (Paginated)
# =============================================================================

class MovieListView(TemplateView):
    template_name = 'movie_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        category = self.kwargs.get('category', 'all')
        sort_by  = self.request.GET.get('sort', 'popularity')

        # The TV category is part of the hidden TV surface: 404 while off,
        # a real TV listing once re-enabled (it used to fall through and
        # render every movie under "All Movies").
        if category == 'tv_shows' and not settings.TV_SHOWS_ENABLED:
            raise Http404

        qs = Movie.objects.filter(tmdb_id__isnull=False, adult=False)
        if category != 'tv_shows':
            qs = qs.filter(content_type='movie')

        title = "All Movies"
        if category == 'bollywood':
            qs = qs.filter(language__in=BOLLYWOOD_LANGUAGES)
            title = "Bollywood Hits"
        elif category == 'south_indian':
            qs = qs.filter(language__in=SOUTH_LANGUAGES)
            title = "South Indian Blockbusters"
        elif category == 'top_rated':
            # Skip popularity default if specifically asking for top rated
            qs = qs.order_by('-vote_average', '-popularity')
            title = "Top Rated Movies"
        elif category == 'tv_shows':
            qs = qs.filter(content_type='tv')
            title = "TV Shows"

        # Apply sorting if not already handled by top_rated logic
        if category != 'top_rated':
            if sort_by == 'year':
                qs = qs.order_by('-release_date', '-popularity')
            elif sort_by == 'az':
                qs = qs.order_by('-vote_average', '-popularity')
            else:
                qs = qs.order_by('-popularity', '-vote_average')

        movies_list, page_obj = _get_paginated_movies(self.request, qs, per_page=24)
        
        context['movies']    = movies_list
        context['page_obj']  = page_obj
        context['title']     = title
        context['category']  = category
        return context



# =============================================================================
#  SEARCH RESULTS PAGE
# =============================================================================

class MovieSearchView(TemplateView):
    template_name = 'search_results.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = self.request.GET.get('query', '').strip()

        if query:
            # Signal 1 — keyword retrieval (Postgres FTS + safe fallbacks).
            keyword_ids = list(
                _keyword_queryset(query)
                .values_list('tmdb_id', flat=True)[:CANDIDATE_LIMIT]
            )
            # Signal 2 — semantic retrieval (local embedding model). Returns
            # [] when disabled, unloaded or not yet backfilled.
            semantic_ids = search_service.semantic_ids(query)

            ordered_ids, mode = search_service.fuse(keyword_ids, semantic_ids)
            movies_list, page_obj = _paginate_ids(self.request, ordered_ids, per_page=24)
            context['search_mode'] = mode
        else:
            movies_list, page_obj = _paginate_ids(self.request, [], per_page=24)
            context['search_mode'] = None

        context['movies']    = movies_list
        context['page_obj']  = page_obj
        context['query']     = query
        context['count']     = page_obj.paginator.count
        return context


class SearchResultsAjaxView(View):
    """
    Search suggestions for AJAX autocomplete.
    Returns a small JSON list of top matches.
    """
    def get(self, request, *args, **kwargs):
        query = request.GET.get('query', '').strip()
        if not query or len(query) < 2:
            return JsonResponse({'results': []})

        # Simple but fast search for autocomplete
        # (FTS might be overkill here, icontains is fine for small top-N suggestion)
        results = Movie.objects.filter(title__icontains=query)
        if not settings.TV_SHOWS_ENABLED:
            results = results.filter(content_type='movie')
        results = results.order_by('-popularity')[:8]
        
        data = [
            {
                'id': m.tmdb_id,
                'title': m.title,
                'year': m.release_date.year if m.release_date else '',
                'poster': m.poster_url,
                'url': f"/movie/{m.tmdb_id}/"
            }
            for m in results
        ]
        
        return JsonResponse({'results': data})


# =============================================================================
#  EMOTION CAPTURE PAGE
# =============================================================================

class EmotionCaptureHTMLView(TemplateView):
    template_name = 'emotion_cap.html'


# =============================================================================
#  USER INTERACTION APIs
# =============================================================================

class WatchHistoryCreateView(View):
    """Record that a movie was opened (used by future recommendations)."""

    def post(self, request, *args, **kwargs):
        try:
            if not request.user.is_authenticated:
                # Without a user (or session key) all anonymous visitors would
                # collapse into a single shared history row per movie.
                return JsonResponse({'status': 'skipped', 'reason': 'anonymous'})

            data = json.loads(request.body)
            movie = get_object_or_404(Movie, tmdb_id=data.get('tmdb_id'))
            # Hidden TV rows must not accept writes either.
            if movie.content_type == 'tv' and not settings.TV_SHOWS_ENABLED:
                raise Http404
            WatchHistory.objects.get_or_create(
                user=request.user,
                movie=movie,
            )
            return JsonResponse({'status': 'success'})
        except Http404:
            return JsonResponse({'error': 'Movie not found.'}, status=404)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)


class EmotionLogCreateView(View):
    """Log a detected/selected emotion for mood-based recommendations."""

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
            emotion = str(data.get('emotion', '')).strip().lower()
            valid = {choice[0] for choice in EmotionLog.EMOTION_CHOICES}
            if emotion not in valid:
                return JsonResponse(
                    {'error': 'Invalid emotion value.'}, status=400
                )
            EmotionLog.objects.create(
                user=request.user if request.user.is_authenticated else None,
                emotion=emotion,
            )
            return JsonResponse({'status': 'success', 'emotion': emotion})
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)