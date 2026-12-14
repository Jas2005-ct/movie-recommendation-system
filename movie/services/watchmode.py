"""Watchmode API client used only by management commands.

Base URL: https://api.watchmode.com/v1
Auth: X-API-Key header (preferred over query-string credentials).

No view imports this module — all user-facing data still comes from the local DB.
"""

import logging
import time
from urllib.parse import quote

import requests
from django.conf import settings

BASE_URL = "https://api.watchmode.com/v1"
logger = logging.getLogger(__name__)

# Watchmode's free tier allows ~120 requests/minute. The spacing is enforced
# here, at the request level, so every call path (details, cast, person, list)
# stays under the limit no matter how many requests a single title costs.
# NOTE: the timestamp below is a plain module global — fine for the
# single-threaded management commands that use this client, but callers must
# not share it across threads without a lock.
MIN_REQUEST_INTERVAL = 0.5  # seconds
_last_request_at = 0.0


def _throttle():
    """Sleep just enough to keep the request rate at or below the limit."""
    global _last_request_at
    wait = MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


class WatchmodeError(Exception):
    """Raised when the Watchmode API cannot be used."""


def _get(path, params=None, max_retries=3):
    api_key = settings.WATCHMODE_API_KEY
    if not api_key:
        raise WatchmodeError(
            'WATCHMODE_API_KEY is not set. Add it to .env or use MOVIE_DATA_PROVIDER=tmdb.'
        )

    params = dict(params or {})
    url = f"{BASE_URL}{path}"

    for attempt in range(max_retries):
        try:
            _throttle()
            response = requests.get(
                url,
                params=params,
                headers={'X-API-Key': api_key},
                timeout=15,
            )
            status = response.status_code
            if status == 401:
                raise WatchmodeError('Watchmode rejected the API key (HTTP 401).')
            if 400 <= status < 500 and status != 429:
                # 404/400 are permanent — retrying them wastes credits.
                raise WatchmodeError(f'Watchmode HTTP {status} for {path}.')
            if status == 429 or status >= 500:
                if attempt < max_retries - 1:
                    retry_after = response.headers.get('Retry-After')
                    try:
                        wait = float(retry_after) if retry_after else 2 ** attempt
                    except ValueError:
                        wait = 2 ** attempt
                    # Clamp on both ends: Retry-After can be negative or huge.
                    wait = min(max(wait, 0.0), 15)
                    logger.warning(
                        'Watchmode returned %s for %s; retrying in %ss',
                        status, path, wait,
                    )
                    time.sleep(wait)
                    continue
                raise WatchmodeError(
                    f'Watchmode HTTP {status} for {path} after retries.'
                )
            try:
                return response.json()
            except ValueError:
                raise WatchmodeError(f'Watchmode returned malformed JSON for {path}.')
        except WatchmodeError:
            raise
        except requests.RequestException as exc:
            logger.warning('Watchmode request failed for %s: %s', path, exc)
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                continue

    raise WatchmodeError(f'Watchmode request failed for {path} after retries.')


def status():
    """Account quota status. Costs 0 credits."""
    return _get('/status/')


def genres():
    """Genre directory with Watchmode IDs, names and TMDB IDs (1 credit)."""
    return _get('/genres/')


def list_titles(**params):
    """Paginated lightweight title list (1 credit per page)."""
    return _get('/list-titles/', params)


def title_details(title_id):
    """Full metadata for a Watchmode title ID (1 credit)."""
    return _get(f'/title/{quote(str(title_id), safe="")}/details/')


def title_cast_crew(title_id):
    """Cast and crew for a Watchmode title ID (1 credit)."""
    return _get(f'/title/{quote(str(title_id), safe="")}/cast-crew/')


def person(person_id):
    """Person metadata including gender and TMDB ID (1 credit)."""
    return _get(f'/person/{quote(str(person_id), safe="")}/')
