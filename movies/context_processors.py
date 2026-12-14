"""Project-wide template context processors."""

from django.conf import settings


def site_settings(request):
    """Expose a few safe settings to templates.

    Used by the footer to show the attribution required by whichever data
    provider (Watchmode or TMDB) is currently active.
    """
    return {'movie_data_provider': settings.MOVIE_DATA_PROVIDER}
