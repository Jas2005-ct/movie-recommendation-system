"""Management command: sync_watchmode.

Fetches movie/TV metadata from Watchmode and upserts it into the same local
PostgreSQL tables used by `sync_movies`. Views still never call an external API.

Usage:
    uv run python manage.py sync_watchmode                    # Tamil (default)
    uv run python manage.py sync_watchmode --telugu          # Telugu
    uv run python manage.py sync_watchmode --tamil --hindi   # multiple
    uv run python manage.py sync_watchmode --all-languages   # all six
    uv run python manage.py sync_watchmode --languages ta,en # explicit codes
    uv run python manage.py sync_watchmode --skip-cast       # save credits

Free Developer plan notes: non-commercial use with attribution, 2,500 credits
per month, and cached data must be refreshed within 30 days. Run this command
monthly to satisfy the refresh rule.
"""

import re
from datetime import datetime

from django.core.exceptions import ValidationError
from django.core.management import CommandError, BaseCommand
from django.db import DataError, IntegrityError, transaction

from movie.models import Genre, Movie, MovieCrew, Person
from movie.services import watchmode

LANGUAGE_FLAGS = {
    'hindi': 'hi',
    'tamil': 'ta',
    'telugu': 'te',
    'malayalam': 'ml',
    'kannada': 'kn',
    'english': 'en',
}
LANGUAGE_CODES = set(LANGUAGE_FLAGS.values())
DEFAULT_LANGUAGE = 'ta'  # Tamil is the default seed language.
DATE_FORMATS = (
    '%Y-%m-%d', '%Y/%m/%d', '%m/%d/%Y',
    '%B %d, %Y', '%b %d, %Y', '%d %B %Y', '%d %b %Y',
)


def parse_watchmode_date(value):
    """Return YYYY-MM-DD, or None if the value lacks a usable year."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r'\d{4}', text):
        year = int(text)
        if not 1900 <= year <= 2100:
            return None
        return f'{year:04d}-01-01'
    for fmt in DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        # Guard full dates too: strptime happily accepts "1500-01-01".
        if not 1900 <= parsed.year <= 2100:
            return None
        return parsed.isoformat()
    return None


def resolve_language_codes(options):
    """Combine --hindi/--tamil/... with --languages; default to Tamil."""
    codes = set(options.get('language_codes') or [])
    if options.get('all_languages'):
        codes.update(LANGUAGE_CODES)
    for code in (options.get('languages') or '').split(','):
        code = code.strip().lower()
        if code:
            codes.add(code)
    if not codes:
        codes = {DEFAULT_LANGUAGE}
    return ','.join(sorted(codes))
CONTENT_TYPE_MAP = {
    'movie': 'movie',
    'tv': 'tv',
    'tv_movie': 'movie',
    'short_film': 'movie',
    'tv_series': 'tv',
    'tv_miniseries': 'tv',
    'tv_special': 'tv',
}


def movie_defaults_from_watchmode(item, details, fallback_language=None):
    """Pure mapping: Watchmode JSON -> Movie model defaults (easy to test).

    `fallback_language` is the single language the sync was requested for; it
    is used when the API omits `original_language` so the title still lands in
    the right HomeView category instead of being dropped as 'other'.
    """
    media_type = details.get('type') or item.get('type') or 'movie'
    content_type = CONTENT_TYPE_MAP.get(media_type, 'movie')

    language = details.get('original_language') or ''
    if language not in LANGUAGE_CODES:
        # Missing OR non-ISO (e.g. "Tamil"): use the requested language so the
        # title still lands in the right HomeView category.
        language = fallback_language or 'other'

    release_date = parse_watchmode_date(details.get('release_date'))
    if not release_date and details.get('year'):
        release_date = parse_watchmode_date(str(details['year'])[:4])

    poster = (
        details.get('posterLarge') or details.get('posterMedium')
        or details.get('poster') or ''
    )
    if poster and not poster.startswith(('http://', 'https://')):
        poster = ''
    backdrop = details.get('backdrop') or ''
    if backdrop and not backdrop.startswith(('http://', 'https://')):
        backdrop = ''

    trailer = details.get('trailer') or ''
    if trailer and not trailer.startswith(('http://', 'https://')):
        # Reject javascript:/data: URLs — trailer_url is rendered in an href.
        trailer = ''

    def as_float(value):
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    return {
        'title': details.get('title') or item.get('title') or 'Unknown',
        'original_title': details.get('original_title') or '',
        'content_type': content_type,
        'language': language,
        'poster_path': poster,
        'backdrop_path': backdrop,
        'overview': details.get('plot_overview') or '',
        'vote_average': min(max(as_float(details.get('user_rating')), 0.0), 10.0),
        'vote_count': 0,
        'popularity': as_float(details.get('popularity_percentile')),
        'release_date': release_date,
        'trailer_url': trailer,
        'adult': False,
    }


class Command(BaseCommand):
    help = 'Bulk-sync movies/TV shows from Watchmode into local PostgreSQL.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--pages', type=int, default=2,
            help='Number of list-titles pages to sync (default: 2).',
        )
        parser.add_argument(
            '--limit', type=int, default=0,
            help='Maximum number of titles to sync (0 = no limit).',
        )
        parser.add_argument(
            '--page-size', type=int, default=50,
            help='Titles per page (default: 50).',
        )
        parser.add_argument(
            '--languages', type=str, default='',
            help='Extra comma-separated ISO 639-1 codes (e.g. ta,en). Default: tamil.',
        )
        parser.add_argument(
            '--all-languages', action='store_true',
            help='Seed all supported languages (Hindi, Tamil, Telugu, Malayalam, Kannada, English).',
        )
        for flag, code in LANGUAGE_FLAGS.items():
            names = [f'--{flag}']
            if flag == 'kannada':
                names.append('--kannadam')
            parser.add_argument(
                *names, action='append_const', const=code, dest='language_codes',
                help=f'Include {flag.title()} titles (repeatable/combinable).',
            )
        parser.add_argument(
            '--skip-cast', action='store_true',
            help='Skip cast/crew enrichment (saves credits).',
        )

    def handle(self, *args, **options):
        pages = options['pages']
        page_size = options['page_size']
        languages = resolve_language_codes(options)
        skip_cast = options['skip_cast']
        limit = options['limit']

        self.stdout.write(self.style.MIGRATE_HEADING('\n=== Watchmode -> PostgreSQL Sync ==='))
        self.stdout.write(f'  Languages: {languages}')

        try:
            quota = watchmode.status()
        except watchmode.WatchmodeError as exc:
            raise CommandError(str(exc))
        try:
            used = int(quota.get('quotaUsed') or 0)
            total = int(quota.get('quota') or 0)
        except (AttributeError, TypeError, ValueError):
            # Unexpected status payload — proceed, but do not crash on it.
            used = total = 0
            self.stdout.write('  Quota: unavailable (unexpected status payload)')
        else:
            remaining = max(total - used, 0)
            self.stdout.write(
                f'  Quota: {used}/{total} credits used this month '
                f'({remaining} remaining)'
            )
            if total and remaining <= 0:
                raise CommandError(
                    'Watchmode monthly quota is exhausted '
                    f'({used}/{total} used). No requests were made.'
                )
            # Minimum cost: 1 genres + 1 per list page + 2 per title (details+cast).
            estimated = 1 + pages + (limit or pages * page_size) * 2
            if estimated > remaining:
                self.stdout.write(self.style.WARNING(
                    f'  Warning: this run may cost ~{estimated} credits but only '
                    f'{remaining} remain; consider --pages/--limit.'
                ))

        try:
            self._sync_genres()
        except watchmode.WatchmodeError as exc:
            raise CommandError(str(exc))

        created = updated = skipped = 0
        processed = 0
        # Fall back to the requested language only when exactly one was asked
        # for; with several, guessing would mis-file the title.
        requested = languages.split(',')
        fallback_language = requested[0] if len(requested) == 1 else None
        self.people_cache = {}
        for page in range(1, pages + 1):
            try:
                data = watchmode.list_titles(
                    types='movie,tv_series,tv_miniseries',
                    languages=languages,
                    sort_by='popularity_desc',
                    page=page,
                    limit=page_size,
                )
            except watchmode.WatchmodeError as exc:
                self.stderr.write(f'  Could not fetch page {page}: {exc}')
                break

            titles = data.get('titles', [])
            self.stdout.write(f'  Page {page}: {len(titles)} titles')
            for item in titles:
                if limit and processed >= limit:
                    break
                processed += 1
                label = str(item.get('title') or '')[:38]
                self.stdout.write(
                    f'  [{processed}] {label:<38}', ending='\r'
                )
                self.stdout.flush()

                try:
                    c, u, s = self._upsert_title(
                        item, skip_cast, fallback_language
                    )
                except (watchmode.WatchmodeError, ValidationError,
                        IntegrityError, DataError, KeyError) as exc:
                    # One malformed title/person must not abort the whole seed.
                    self.stderr.write(f'\n  Skipping {label}: {exc}')
                    c, u, s = 0, 0, 1
                created += c
                updated += u
                skipped += s
            self.stdout.write('')

            if limit and processed >= limit:
                break
            if page >= data.get('total_pages', page):
                break

        self.stdout.write(self.style.SUCCESS(
            f'\nSync complete: {created} created, {updated} updated, {skipped} skipped.'
        ))

    # ------------------------------------------------------------------
    def _sync_genres(self):
        self.genre_map = {}
        for entry in watchmode.genres() or []:
            name = entry.get('name') or 'Unknown'
            tmdb_id = entry.get('tmdb_id') or None
            genre = Genre.objects.filter(name=name).first()
            if genre is None and tmdb_id is not None:
                genre = Genre.objects.filter(tmdb_id=tmdb_id).first()
            if genre is None:
                genre = Genre(name=name, tmdb_id=tmdb_id)
            genre.name = name
            if genre.tmdb_id is None and tmdb_id is not None:
                genre.tmdb_id = tmdb_id
            genre.save()
            watchmode_id = entry.get('id')
            if watchmode_id is not None:
                self.genre_map[watchmode_id] = genre

    # ------------------------------------------------------------------
    def _upsert_title(self, item, skip_cast, fallback_language=None):
        tmdb_id = item.get('tmdb_id')
        watchmode_id = item.get('id')
        if not tmdb_id or watchmode_id is None:
            return 0, 0, 1  # cannot use our integer PK without a TMDB ID

        try:
            details = watchmode.title_details(watchmode_id)
        except watchmode.WatchmodeError as exc:
            self.stderr.write(f'  Details failed for {item.get("title")}: {exc}')
            return 0, 0, 1
        if not details:
            return 0, 0, 1

        defaults = movie_defaults_from_watchmode(
            item, details, fallback_language=fallback_language
        )

        # TMDB movie IDs and TV IDs can collide; never clobber the other type.
        existing = Movie.objects.filter(tmdb_id=tmdb_id).first()
        if existing and existing.content_type != defaults['content_type']:
            return 0, 0, 1

        if existing:
            # Sparse Watchmode responses must not blank richer TMDB data.
            for field in ('poster_path', 'backdrop_path', 'overview', 'trailer_url'):
                if not defaults.get(field) and getattr(existing, field):
                    defaults[field] = getattr(existing, field)
            if not defaults.get('vote_average') and existing.vote_average:
                defaults['vote_average'] = existing.vote_average
            if not defaults.get('popularity') and existing.popularity:
                defaults['popularity'] = existing.popularity
            if not defaults.get('release_date') and existing.release_date:
                defaults['release_date'] = existing.release_date
            if defaults['language'] == 'other' and existing.language in LANGUAGE_CODES:
                defaults['language'] = existing.language

        # No network calls inside this transaction — only ORM work.
        with transaction.atomic():
            movie, is_new = Movie.objects.update_or_create(
                tmdb_id=tmdb_id, defaults=defaults
            )
            self._link_genres(movie, details)

        # Credits run outside the transaction: each lookup is an HTTP call
        # (plus rate-limit sleep), which would otherwise hold the DB
        # connection open for the whole enrichment phase.
        if not skip_cast:
            self._sync_credits(movie, watchmode_id)

        return (1 if is_new else 0), (0 if is_new else 1), 0

    # ------------------------------------------------------------------
    def _link_genres(self, movie, details):
        genre_ids = details.get('genres') or []
        genres = [self.genre_map.get(gid) for gid in genre_ids]
        genres = [g for g in genres if g is not None]
        if not genres and details.get('genre_names'):
            genres = list(Genre.objects.filter(name__in=details['genre_names']))
        if genres:
            # set() replaces stale links from earlier syncs instead of
            # only ever adding. Deliberately NOT called when the response
            # carries no genre info at all: an empty list here means
            # "unknown", not "no genres", and must not wipe TMDB links.
            movie.genres.set(genres)

    # ------------------------------------------------------------------
    def _sync_credits(self, movie, watchmode_id):
        try:
            credits = watchmode.title_cast_crew(watchmode_id) or []
        except watchmode.WatchmodeError:
            return

        for credit in credits:
            if credit.get('type') != 'Crew':
                continue
            role_name = str(credit.get('role') or '')
            lowered = role_name.lower()
            # Match case-insensitively: Watchmode returns 'director' as often
            # as 'Director'.
            if lowered in ('director', 'creator', 'co-director'):
                target = 'Director'
            elif 'music' in lowered or lowered == 'composer':
                target = 'Music Director'
            else:
                continue
            person = self._person(credit, info={})  # name only, saves credits
            MovieCrew.objects.get_or_create(
                movie=movie, person=person, role=target
            )

        cast = [c for c in credits if c.get('type') == 'Cast']

        def order_key(credit):
            order = credit.get('order')
            return order if isinstance(order, int) else 999

        cast.sort(key=order_key)
        has_actor = has_actress = False
        for credit in cast[:2]:
            if has_actor and has_actress:
                break
            person_id = credit.get('person_id')
            if person_id is None:
                continue
            info = self._person_info(person_id)
            gender = str(info.get('gender') or '').lower()
            if gender.startswith('f') and not has_actress:
                role, has_actress = 'Main Actress', True
            elif not has_actor:
                role, has_actor = 'Main Actor', True
            else:
                continue
            person = self._person(credit, info=info)
            MovieCrew.objects.get_or_create(
                movie=movie, person=person, role=role
            )

    # ------------------------------------------------------------------
    def _person_info(self, person_id):
        """Cache person lookups — actors recur across many titles."""
        if person_id is None:
            return {}
        if person_id not in self.people_cache:
            try:
                self.people_cache[person_id] = watchmode.person(person_id) or {}
            except watchmode.WatchmodeError:
                # Do not cache failures: a transient error would otherwise
                # discard this person's metadata for the whole run.
                return {}
        return self.people_cache[person_id]

    def _person(self, credit, info=None):
        if info is None:
            info = self._person_info(credit.get('person_id'))

        name = credit.get('full_name') or info.get('full_name') or 'Unknown'
        tmdb_id = info.get('tmdb_id') or None
        fields = {'name': name}
        gender = str(info.get('gender') or '').lower()
        if gender.startswith('f'):
            fields['gender'] = 1
        elif gender.startswith('m'):
            fields['gender'] = 2
        if info.get('biography'):
            fields['biography'] = info['biography']
        if info.get('place_of_birth'):
            fields['place_of_birth'] = info['place_of_birth']
        for source, target in (('date_of_birth', 'birthday'), ('date_of_death', 'deathday')):
            parsed = parse_watchmode_date(info.get(source))
            if parsed:
                fields[target] = parsed

        if tmdb_id:
            person, _ = Person.objects.update_or_create(tmdb_id=tmdb_id, defaults=fields)
        else:
            # Person.name is not unique — homonyms are legitimate, and the
            # TMDB sync creates people without one — so get_or_create(name=…)
            # raised MultipleObjectsReturned on the second same-named row and
            # killed the whole sync. Pick the most popular existing row with a
            # deterministic id tie-break (Meta orders by name, which is not
            # unique), creating only if there is none at all.
            person = (
                Person.objects.filter(name=name)
                .order_by('-popularity', 'id')
                .first()
            )
            if person is None:
                person = Person.objects.create(**fields)
            else:
                # Reused row: fill in blanks from this credit (gender,
                # biography, …) without ever clobbering data already there.
                for key, value in fields.items():
                    if key == 'name' or not value:
                        continue
                    if getattr(person, key) in ('', None):
                        setattr(person, key, value)
                person.save()
        return person
