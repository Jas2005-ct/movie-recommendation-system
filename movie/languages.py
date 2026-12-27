"""Language groups shared by views, TMDB discover and the sync commands.

One source of truth: the South Indian category page once hard-coded
``['ta','ml','kn']`` (no Telugu) while the home row used
``['ta','te','ml','kn']``, so Telugu films showed on the homepage but
vanished from the category listing. Import from here instead of repeating
the literals.

Keep the membership in sync with the language CLI flags of
``sync_watchmode``/``sync_movies`` (``--hindi --tamil …``).
"""

# Hindi-language titles (Bollywood).
BOLLYWOOD_LANGUAGES = ('hi',)

# South Indian languages — matches the "South Indian" home row, the
# category page and TMDB discover's `with_original_language`.
SOUTH_LANGUAGES = ('ta', 'te', 'ml', 'kn')

# Every Indian language group we track (Bollywood + South).
ALL_INDIAN_LANGUAGES = BOLLYWOOD_LANGUAGES + SOUTH_LANGUAGES


def tmdb_param(languages=BOLLYWOOD_LANGUAGES + SOUTH_LANGUAGES) -> str:
    """``('hi','ta')`` → ``'hi|ta'`` for TMDB's ``with_original_language``."""
    return '|'.join(languages)


def as_csv(languages) -> str:
    """``('ta','te')`` → ``'ta,te'`` for the sync commands' language lists."""
    return ','.join(languages)
