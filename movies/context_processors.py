"""Project-wide template context processors."""

from django.conf import settings


def site_settings(request):
    """Expose a few safe settings to templates.

    Used by the footer to show the attribution required by whichever data
    provider (Watchmode or TMDB) is currently active, and by the header to
    hide the TV Shows nav item while TV_SHOWS_ENABLED is off.
    """
    return {
        'movie_data_provider': settings.MOVIE_DATA_PROVIDER,
        'tv_shows_enabled': settings.TV_SHOWS_ENABLED,
    }
