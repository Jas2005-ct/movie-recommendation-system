# Use an official Python runtime as a parent image
FROM python:3.12-slim

# Install uv for reproducible, lockfile-based dependency installs
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /uvx /bin/

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    UV_LINK_MODE=copy \
    FASTEMBED_CACHE_PATH=/app/.model-cache

# Set work directory
WORKDIR /app

# Install only necessary system dependencies for now
# libpq-dev is required for PostgreSQL
# libgomp1 provides OpenMP, required by onnxruntime (semantic search embeddings)
RUN apt-get update && apt-get install -y \
    libpq-dev \
    libgomp1 \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies from the uv lockfile (cached separately from source)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# Copy project files
COPY . /app/

# Bake the embedding model into the image.
#
# Without this the first search in production triggers a ~90MB download from
# HuggingFace inside the running container: a slow first request, extra
# ephemeral disk use, and a hard failure if the hub is unreachable. Baking it
# in makes that a build-time concern instead of a runtime one.
#
# The model name is imported rather than hardcoded so this line cannot drift
# from movie/services/embeddings.py.
RUN python -c "from movie.services.embeddings import EMBEDDING_MODEL as m; \
    from fastembed import TextEmbedding; \
    TextEmbedding(model_name=m); print('baked embedding model:', m)"

# Collect static files. Render does not inject runtime env vars into the
# Docker build, so provide a dummy SECRET_KEY here or settings.py refuses
# to load with DEBUG=False. The real key is supplied at runtime by Render.
RUN SECRET_KEY=docker-build-placeholder python manage.py collectstatic --noinput

# Expose the port (Render defaults to 10000)
EXPOSE 10000

# Start Gunicorn (Using $PORT from Render)
CMD gunicorn movies.wsgi:application --bind 0.0.0.0:$PORT
