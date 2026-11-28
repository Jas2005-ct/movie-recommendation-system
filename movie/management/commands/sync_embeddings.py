"""
sync_embeddings — build/refresh the vectors that power semantic search.

    uv run python manage.py sync_embeddings          # only new or changed
    uv run python manage.py sync_embeddings --all    # force full rebuild
    uv run python manage.py sync_embeddings --limit 50

Only movies whose text fingerprint (``embedding_key``) no longer matches are
re-embedded, so after the initial backfill this is close to a no-op — which
matters because the catalog is refreshed by ``sync_movies`` / ``sync_watchmode``.

Embedding is batched: one model call per 32 movies instead of one per row.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from tqdm import tqdm

from movie.models import Movie
from movie.services import embeddings


class Command(BaseCommand):
    help = 'Generate or refresh movie embeddings used by semantic search.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--all', action='store_true', dest='force',
            help='Re-embed every movie, ignoring the cached fingerprint.',
        )
        parser.add_argument(
            '--limit', type=int, default=0,
            help='Stop after N movies (useful for a smoke test).',
        )
        parser.add_argument(
            '--batch-size', type=int, default=32,
            help='Movies embedded per model call (default: 32).',
        )

    def handle(self, *args, **options):
        if not embeddings.is_available():
            raise CommandError(
                'Embedding model is not available. Check your network (the ONNX '
                'model downloads on first use) or set SEMANTIC_SEARCH_ENABLED=False.'
            )

        queryset = Movie.objects.prefetch_related('genres', 'crew__person').order_by('tmdb_id')
        if options['limit']:
            queryset = queryset[:options['limit']]

        pending = []
        skipped = 0
        for movie in queryset:
            text = embeddings.build_document(movie)
            key = embeddings.document_key(text)
            if not options['force'] and movie.embedding_key == key and movie.embedding:
                skipped += 1
                continue
            pending.append((movie, text, key))

        if not pending:
            self.stdout.write(self.style.SUCCESS(
                f'All embeddings are up to date ({skipped} skipped).'
            ))
            return

        self.stdout.write(
            f'Embedding {len(pending)} movie(s) with {embeddings.EMBEDDING_MODEL} '
            f'({embeddings.EMBEDDING_DIM}-dim)…'
        )

        batch_size = max(1, options['batch_size'])
        written = failed = 0

        with tqdm(total=len(pending), unit='movie', disable=not self.stderr.isatty()) as bar:
            for start in range(0, len(pending), batch_size):
                chunk = pending[start:start + batch_size]
                vectors = embeddings.embed_texts([text for _, text, _ in chunk])

                if vectors is None:
                    failed += len(chunk)
                    bar.update(len(chunk))
                    continue

                # `chunk` holds (movie, text, key) tuples; bulk_update needs
                # the model instances themselves.
                movies = []
                for (movie, _text, key), vector in zip(chunk, vectors):
                    movie.embedding = embeddings.dumps(vector)
                    movie.embedding_key = key
                    movies.append(movie)

                Movie.objects.bulk_update(movies, ['embedding', 'embedding_key'])
                written += len(chunk)
                bar.update(len(chunk))

        if failed:
            self.stdout.write(self.style.WARNING(
                f'{failed} movie(s) could not be embedded — re-run this command '
                'to retry them.'
            ))
        self.stdout.write(self.style.SUCCESS(
            f'Done. {written} embedded, {skipped} already up to date.'
        ))
