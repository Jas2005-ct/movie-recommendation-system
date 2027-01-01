"""
Django settings for movies project.
Local PostgreSQL is always used (set DATABASE_URL in .env).
User-facing pages are rendered from templates; Django REST Framework is
registered so the serializers module remains available.
"""

import sys
from pathlib import Path
import os
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

# True under `manage.py test` (and pytest, via sys.modules) — used to keep the
# ONNX embedding model download (~90MB of weights) out of the test process.
# Tests inject their own stub via `reset_for_tests()` + a direct assignment.
TESTING = 'test' in sys.argv or 'pytest' in sys.modules

SECRET_KEY = os.environ.get('SECRET_KEY', '')
DEBUG      = os.environ.get('DEBUG', 'False').lower() in ('true', '1', 'yes')

if not DEBUG and not SECRET_KEY:
    raise ImproperlyConfigured(
        'SECRET_KEY must be set in the environment when DEBUG is False.'
    )

# TMDB key — only used by management command, never during a user request
TMDB_API_KEY = os.environ.get('TMDB_API_KEY', '')

# Catalog provider: 'tmdb' (default) or 'watchmode'. Views never call either.
MOVIE_DATA_PROVIDER = os.environ.get('MOVIE_DATA_PROVIDER', 'tmdb').strip().lower()

# Watchmode (free Developer plan: non-commercial use with attribution).
WATCHMODE_API_KEY = os.environ.get('WATCHMODE_API_KEY', '')


# =============================================================================
# AI features (Phase 1)
# =============================================================================

def _flag(name: str, default: str = 'True') -> bool:
    return os.environ.get(name, default).strip().lower() in ('true', '1', 'yes', 'on')


# Semantic (embedding) search. Turning this off makes /search/ behave exactly
# like the original keyword-only search — a useful kill switch if the ONNX
# model can't be loaded (offline dev, broken model cache).
SEMANTIC_SEARCH_ENABLED = _flag('SEMANTIC_SEARCH_ENABLED')

# Aspect-level review analysis on the movie detail page.
# Safe to leave on: with no OPENROUTER_API_KEY the service uses the offline
# lexicon/TextBlob path instead, so no network call is ever made.
REVIEW_AI_ENABLED = _flag('REVIEW_AI_ENABLED')

# TV shows surface area (nav item, category card, /tv-shows/ pages, TV rows in
# search and the review/watch-history APIs). Default OFF — the feature is
# hidden "for now"; set TV_SHOWS_ENABLED=true to turn everything back on.
TV_SHOWS_ENABLED = _flag('TV_SHOWS_ENABLED', default='False')

# OpenRouter (OpenAI-compatible). The free tier is enough for this feature —
# results are cached per movie in ReviewAnalysis and only recomputed when a
# new review arrives. Optional: unset key ⇒ lexicon fallback.
#
# Default slug was re-verified on 2026-12-27 with a real POST to
# /api/v1/chat/completions (GET /models/<id> is useless — it 404s for every
# slug). The previous defaults 'google/gemma-4-31b-it:free' and
# 'nvidia/nemotron-3-ultra-550b-a55b:free' stopped having a provider and
# returned 404. Free models churn: if this one 404s too, pick another
# ``:free`` slug from GET /api/v1/models and confirm with a POST. The
# feature degrades to the offline lexicon path either way.
OPENROUTER_API_KEY = os.environ.get('OPENROUTER_API_KEY', '')
OPENROUTER_MODEL = os.environ.get(
    'OPENROUTER_MODEL', 'nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free'
)
# Fail fast rather than holding the detail page open while a free-tier model
# is rate-limited or slow.
LLM_TIMEOUT_SECONDS = float(os.environ.get('LLM_TIMEOUT_SECONDS', '20'))

ALLOWED_HOSTS = [
    host.strip().replace('https://', '').replace('http://', '')
    for host in os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]

if not DEBUG and '*' in ALLOWED_HOSTS:
    raise ImproperlyConfigured(
        'ALLOWED_HOSTS must not contain "*" when DEBUG is False.'
    )

# CSRF Trusted Origins (required for Django 4.0+ with custom domains)
CSRF_TRUSTED_ORIGINS = [
    f"https://{host}" for host in ALLOWED_HOSTS
    if host and host != '*' and '.' in host
]

# =============================================================================
# Application definition
# =============================================================================

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',
    'rest_framework',

    # Cloudinary (for media storage if deploying)
    'cloudinary_storage',
    'cloudinary',

    # Local apps
    'movie.apps.MovieConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'movies.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'Template')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'movies.context_processors.site_settings',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'movies.wsgi.application'

# =============================================================================
# Database — PostgreSQL (required, set DATABASE_URL in .env)
# =============================================================================

import dj_database_url

_DATABASE_URL = os.environ.get('DATABASE_URL')

if _DATABASE_URL and _DATABASE_URL.startswith('postgres'):
    DATABASES = {
        'default': dj_database_url.parse(_DATABASE_URL)
    }
    DATABASES['default']['CONN_MAX_AGE'] = 600
    DATABASES['default']['CONN_HEALTH_CHECKS'] = True
else:
    # Fallback to SQLite only if DATABASE_URL is missing or local
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# =============================================================================
# Caching — simple in-memory cache (data is in DB, no need for file cache)
# =============================================================================

# Cache backend.
#
# Redis when REDIS_URL is set *and reachable*, otherwise Django's in-process
# cache.
#
# Why this matters in production: LocMemCache is a plain dict inside ONE
# process. Gunicorn forks several workers, each with its own dict, so a query
# embedded in worker 1 is invisible to worker 2 — and every deploy/restart
# empties them all. Sharing the cache means only the first worker to see a
# search phrase pays the embedding cost.
#
# The reachability probe exists because .env.example ships with REDIS_URL
# filled in while Redis itself is often never installed. Keying the backend
# off the variable alone would make every cache access raise ConnectionError
# and take the whole site down; we would rather quietly use the local cache.
def _redis_reachable(url: str) -> bool:
    """True only if Redis actually answers a PING within 300ms."""
    try:
        import redis
        client = redis.Redis.from_url(
            url, socket_connect_timeout=0.3, socket_timeout=0.3,
        )
        return bool(client.ping())
    except Exception:
        return False


_redis_url = os.environ.get('REDIS_URL', '').strip()
if _redis_url and _redis_reachable(_redis_url):
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': _redis_url,
        }
    }
else:
    if _redis_url:
        import logging
        logging.getLogger(__name__).warning(
            'REDIS_URL is set but Redis did not answer PING — using the '
            'local in-process cache instead.'
        )
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'movie-cache',
        }
    }

# =============================================================================
# Auth
# =============================================================================

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# =============================================================================
# Internationalisation
# =============================================================================

LANGUAGE_CODE = 'en-us'
TIME_ZONE     = 'Asia/Kolkata'
USE_I18N      = True
USE_L10N      = True
USE_TZ        = True

# =============================================================================
# Static & Media files
# =============================================================================

STATIC_URL      = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT     = os.path.join(BASE_DIR, 'assets')

# WhiteNoise warns on startup if STATIC_ROOT does not exist yet (it is
# gitignored, so a fresh clone never has it). Create it at import time —
# but never let a cosmetic warning become a hard startup failure (read-only
# filesystems, `assets` existing as a file, …).
try:
    os.makedirs(STATIC_ROOT, exist_ok=True)
except OSError as exc:
    import logging
    logging.getLogger(__name__).warning(
        "Could not create STATIC_ROOT %s: %s", STATIC_ROOT, exc,
    )

# Media & Storage settings for Django 4.2+ (Media on Cloudinary, Static on WhiteNoise)
MEDIA_URL  = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

STORAGES = {
    "default": {
        "BACKEND": "cloudinary_storage.storage.MediaCloudinaryStorage" if os.environ.get('CLOUDINARY_URL') else "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        # Manifest storage requires `collectstatic` to have run. Use the plain
        # storage in DEBUG/tests so templates render without a manifest —
        # this is what lets CI run with DEBUG=false like production.
        "BACKEND": (
            "whitenoise.storage.CompressedManifestStaticFilesStorage"
            if not DEBUG and not TESTING
            else "django.contrib.staticfiles.storage.StaticFilesStorage"
        ),
    },
}

# Templates pass directory prefixes (e.g. header.html's {% static "images" %})
# and DB-driven dynamic filenames to {% static %}; those have no manifest
# entry (the manifest only contains real files). Non-strict mode falls back
# to the plain URL for such paths instead of raising ValueError (500) on
# every page in production, while real files still get hashed names.
WHITENOISE_MANIFEST_STRICT = False

# =============================================================================
# Misc
# =============================================================================

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
