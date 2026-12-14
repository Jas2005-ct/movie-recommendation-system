from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.contrib.auth.models import User


# =============================================================================
# REFERENCE / LOOKUP TABLES
# =============================================================================

class Genre(models.Model):
    """
    TMDB genre reference table. Populated once by sync_movies command.
    e.g. id=28 → 'Action', id=18 → 'Drama'
    """
    # We use our own auto-increment ID as PK, but keep tmdb_id
    id = models.AutoField(primary_key=True)
    tmdb_id = models.IntegerField(unique=True, null=True, blank=True)
    name     = models.CharField(max_length=100, unique=True)
    image = models.ImageField(upload_to='genre_images', blank=True, null=True)

    class Meta:
        db_table         = 'genre'
        verbose_name     = 'Genre'
        verbose_name_plural = 'Genres'
        ordering         = ['name']

    def __str__(self):
        return self.name


# =============================================================================
# CORE CONTENT TABLES
# =============================================================================

class Movie(models.Model):
    """
    Full local mirror of TMDB movie/TV-show data.
    Populated and refreshed exclusively by the `sync_movies` management command.
    Views NEVER call the TMDB API — they only query this table.
    """

    LANGUAGE_CHOICES = [
        ('hi', 'Hindi'),
        ('ta', 'Tamil'),
        ('te', 'Telugu'),
        ('ml', 'Malayalam'),
        ('kn', 'Kannada'),
        ('en', 'English'),
        ('other', 'Other'),
    ]

    CONTENT_TYPE_CHOICES = [
        ('movie', 'Movie'),
        ('tv',    'TV Show'),
    ]

    # ------------------------------------------------------------------
    # Primary key — TMDB ID is our canonical identifier
    # ------------------------------------------------------------------
    tmdb_id      = models.IntegerField(primary_key=True)

    # ------------------------------------------------------------------
    # Core fields (always populated)
    # ------------------------------------------------------------------
    title        = models.CharField(max_length=512)
    original_title = models.CharField(max_length=512, blank=True, default='')
    content_type = models.CharField(max_length=10, choices=CONTENT_TYPE_CHOICES, default='movie', db_index=True)
    language     = models.CharField(max_length=10, choices=LANGUAGE_CHOICES, default='other', db_index=True)
    adult        = models.BooleanField(default=False)

    # ------------------------------------------------------------------
    # Media
    # ------------------------------------------------------------------
    poster_path   = models.CharField(max_length=255, blank=True, default='')
    backdrop_path = models.CharField(max_length=255, blank=True, default='')

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------
    overview      = models.TextField(blank=True, default='')
    tagline       = models.CharField(max_length=512, blank=True, default='')
    release_date  = models.DateField(null=True, blank=True)
    vote_average  = models.FloatField(default=0.0, db_index=True)
    vote_count    = models.IntegerField(default=0)
    popularity    = models.FloatField(default=0.0, db_index=True)

    # ------------------------------------------------------------------
    # Credits (Normalized through MovieCrew)
    # ------------------------------------------------------------------
    trailer_url = models.URLField(max_length=512, blank=True, default='')

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    genres = models.ManyToManyField(
        Genre,
        through='MovieGenre',
        related_name='movies',
        blank=True,
    )

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------
    synced_at = models.DateTimeField(auto_now=True)

    # ------------------------------------------------------------------
    # Semantic search (see movie/services/embeddings.py)
    # ------------------------------------------------------------------
    # Stored as a JSON float array rather than a pgvector `vector(384)` so the
    # schema runs identically on local PostgreSQL, on SQLite in dev/tests and
    # on Supabase. 384 dims = sentence-transformers/all-MiniLM-L6-v2.
    embedding = models.TextField(null=True, blank=True, default="")
    # SHA-256 of the embedded text. Lets `sync_embeddings` detect a synopsis
    # refreshed by `sync_movies` and re-embed just that row.
    embedding_key = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering  = ['-popularity']
        indexes   = [
            models.Index(fields=['content_type', 'language']),
            models.Index(fields=['content_type', 'popularity']),
            models.Index(fields=['release_date']),
        ]

    def __str__(self):
        return f"{self.title} ({self.content_type.upper()}, TMDB:{self.tmdb_id})"

    # ------------------------------------------------------------------
    # Helpers used by templates
    # ------------------------------------------------------------------
    @property
    def poster_url(self):
        if not self.poster_path:
            return ''
        # TMDB stores a path; other providers (e.g. Watchmode) return full URLs.
        if self.poster_path.startswith(('http://', 'https://')):
            return self.poster_path
        return f"https://image.tmdb.org/t/p/w500{self.poster_path}"

    @property
    def backdrop_url(self):
        if not self.backdrop_path:
            return ''
        if self.backdrop_path.startswith(('http://', 'https://')):
            return self.backdrop_path
        return f"https://image.tmdb.org/t/p/original{self.backdrop_path}"

    @property
    def year(self):
        return self.release_date.year if self.release_date else None

    def _get_crew_names(self, role):
        return ", ".join(self.crew.filter(role=role).values_list('person__name', flat=True))

    @property
    def director(self):
        return self._get_crew_names('Director')

    @property
    def music_director(self):
        return self._get_crew_names('Music Director')

    @property
    def main_actor(self):
        return self._get_crew_names('Main Actor')

    @property
    def main_actress(self):
        return self._get_crew_names('Main Actress')

    @property
    def villain(self):
        return self._get_crew_names('Villain')

    @property
    def comedian(self):
        return self._get_crew_names('Comedian')

    @property
    def cast(self):
        # Concatenate main actor, actress, villain, comedian for a simple cast string
        roles = filter(None, [self.main_actor, self.main_actress, self.villain, self.comedian])
        return ", ".join(roles)


class Person(models.Model):
    """
    Normalized person model to represent cast and crew.
    """
    tmdb_id        = models.IntegerField(unique=True, null=True, blank=True)
    name           = models.CharField(max_length=255)
    gender         = models.IntegerField(null=True, blank=True)   # 1=Female, 2=Male, 3=Non-binary
    profile_path   = models.CharField(max_length=255, blank=True, default='')
    biography      = models.TextField(blank=True, default='')
    birthday       = models.DateField(null=True, blank=True)
    deathday       = models.DateField(null=True, blank=True)
    place_of_birth = models.CharField(max_length=255, blank=True, default='')
    popularity     = models.FloatField(default=0.0)

    class Meta:
        db_table = 'person'
        verbose_name = 'Person'
        verbose_name_plural = 'People'
        ordering = ['-popularity', 'name']

    def __str__(self):
        return self.name

    @property
    def profile_url(self):
        if self.profile_path:
            return f"https://image.tmdb.org/t/p/w185{self.profile_path}"
        return ''

class MovieCrew(models.Model):
    """
    Through-table for normalized crew relationships.
    """
    ROLE_CHOICES = [
        ('Director', 'Director'),
        ('Music Director', 'Music Director'),
        ('Main Actor', 'Main Actor'),
        ('Main Actress', 'Main Actress'),
        ('Villain', 'Villain'),
        ('Comedian', 'Comedian'),
    ]

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name='crew')
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name='movie_roles')
    role = models.CharField(max_length=50, choices=ROLE_CHOICES)

    class Meta:
        db_table = 'movie_crew'
        verbose_name = 'Movie Crew Member'
        verbose_name_plural = 'Movie Crew Members'
        unique_together = ('movie', 'person', 'role')
        ordering = ['movie__title', 'role', 'person__name']

    def __str__(self):
        return f"{self.person.name} as {self.role} in {self.movie.title}"

class MovieGenre(models.Model):
    """
    Explicit through-table for Movie ↔ Genre M2M.
    Allows us to add extra fields (e.g. primary_genre flag) later.
    """
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, db_index=True)
    genre = models.ForeignKey(Genre, on_delete=models.CASCADE, db_index=True)

    class Meta:
        db_table         = 'movie_genre'
        verbose_name     = 'Movie Genre'
        verbose_name_plural = 'Movie Genres'
        unique_together  = ('movie', 'genre')
        ordering         = ['movie__title', 'genre__name']

    def __str__(self):
        return f"{self.movie.title} → {self.genre.name}"


# =============================================================================
# USER INTERACTION TABLES
# =============================================================================

class Review(models.Model):
    """
    User ratings and text reviews.
    Sentiment score is calculated via TextBlob when the review is created.
    """
    user         = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='reviews')
    movie        = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name='reviews')
    rating       = models.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    review_text  = models.TextField(blank=True, default='')
    sentiment_score = models.FloatField(null=True, blank=True)   # -1.0 to +1.0 (TextBlob)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['movie', '-created_at']),
        ]

    def __str__(self):
        return f"Review {self.rating}★ — {self.movie.title}"


class WatchHistory(models.Model):
    """
    Tracks which movies a user has opened/watched.
    Used for collaborative-filtering recommendations.
    """
    user       = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='watch_history')
    movie      = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name='watch_history')
    watched_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-watched_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'movie'],
                name='unique_watch_history_per_user_movie',
            ),
        ]

    def __str__(self):
        return f"{self.user} watched {self.movie.title}"


class EmotionLog(models.Model):
    """
    Logs DeepFace-detected emotions to improve dynamic recommendations.
    """
    EMOTION_CHOICES = [
        ('happy',    'Happy'),
        ('sad',      'Sad'),
        ('angry',    'Angry'),
        ('fearful',  'Fearful'),
        ('disgusted','Disgusted'),
        ('surprised','Surprised'),
        ('neutral',  'Neutral'),
    ]

    user        = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='emotion_logs')
    emotion     = models.CharField(max_length=50, choices=EMOTION_CHOICES, db_index=True)
    captured_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-captured_at']

    def __str__(self):
        return f"Emotion: {self.emotion} ({self.captured_at:%Y-%m-%d})"


# =============================================================================
# AI-GENERATED CONTENT
# =============================================================================

class ReviewAnalysis(models.Model):
    """
    Cached per-movie analysis of user reviews ("should I watch this?").

    Produced on demand by movie/services/review_ai.py and stored so the detail
    page never waits on an LLM call on a warm load. `reviews_fingerprint` is
    the cache key: it folds in the review count, newest id, rating total and
    newest timestamp, so adds, deletes and rating changes all rebuild the row.
    Rows written before the field existed carry an empty fingerprint and fall
    back to the old count-only rule until they rebuild.

    `source` records how it was produced, which is what makes the feature
    trustworthy rather than a black box:
        * 'llm'     — OpenRouter free-tier model, aspect-level analysis
        * 'lexicon' — offline fallback: aspect lexicons + TextBlob polarity
    """

    SOURCE_LLM     = 'llm'
    SOURCE_LEXICON = 'lexicon'
    SOURCE_CHOICES = [
        (SOURCE_LLM,     'AI model'),
        (SOURCE_LEXICON, 'Local sentiment model'),
    ]

    SENTIMENT_CHOICES = [
        ('positive', 'Positive'),
        ('mixed',    'Mixed'),
        ('negative', 'Negative'),
    ]

    movie          = models.OneToOneField(Movie, on_delete=models.CASCADE, related_name='review_analysis')
    aspects        = models.JSONField(default=list, blank=True)
    summary        = models.TextField(blank=True, default='')
    sentiment      = models.CharField(max_length=10, choices=SENTIMENT_CHOICES, default='mixed')
    positive_pct   = models.IntegerField(default=0)
    average_rating = models.FloatField(default=0.0)
    source         = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_LEXICON)
    review_count   = models.IntegerField(default=0)
    reviews_fingerprint = models.CharField(max_length=64, blank=True, default='')
    model_used     = models.CharField(max_length=120, blank=True, default='')
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'movie_review_analysis'
        verbose_name = 'Review Analysis'
        verbose_name_plural = 'Review Analyses'

    def __str__(self):
        return f"Analysis for {self.movie.title} ({self.review_count} reviews, {self.source})"
