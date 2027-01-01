release: uv run python manage.py migrate --noinput && uv run python manage.py sync_embeddings
web: uv run gunicorn movies.wsgi --log-file -
