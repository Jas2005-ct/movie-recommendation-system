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

        # Pass 1: decide what needs embedding, keeping only primary keys and
        # fingerprints — document text is rebuilt per batch below, so memory
        # stays bounded by the batch size rather than the whole catalog.
        # Deliberate trade-off: each pending document is built twice, but
        # build_document is pure string work (no model call), so paying that
        # twice beats holding every document in memory at once.
        skipped = 0
        pending: dict[int, str] = {}
        for movie in queryset:
            key = embeddings.document_key(embeddings.build_document(movie))
            if not options['force'] and movie.embedding_key == key and movie.embedding:
                skipped += 1
            else:
                pending[movie.pk] = key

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
        chunk: list[tuple] = []

        def flush():
            nonlocal written, failed, chunk
            if not chunk:
                return
            vectors = embeddings.embed_texts([text for _, text, _ in chunk])
            if vectors is None:
                failed += len(chunk)
            else:
                # `chunk` holds (movie, text, key) tuples; bulk_update needs
                # the model instances themselves.
                movies = []
                for (movie, _text, key), vector in zip(chunk, vectors):
                    movie.embedding = embeddings.dumps(vector)
                    movie.embedding_key = key
                    movies.append(movie)
                Movie.objects.bulk_update(movies, ['embedding', 'embedding_key'])
                written += len(chunk)
            chunk = []

        with tqdm(total=len(pending), unit='movie', disable=not self.stderr.isatty()) as bar:
            for movie in queryset:
                if movie.pk not in pending:
                    continue
                text = embeddings.build_document(movie)
                chunk.append((movie, text, pending[movie.pk]))
                bar.update(1)
                if len(chunk) >= batch_size:
                    flush()
            flush()

        if failed:
            self.stdout.write(self.style.WARNING(
                f'{failed} movie(s) could not be embedded — re-run this command '
                'to retry them.'
            ))
        self.stdout.write(self.style.SUCCESS(
            f'Done. {written} embedded, {skipped} already up to date.'
        ))
