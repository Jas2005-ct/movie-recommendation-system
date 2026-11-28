# 🎬 CineMatch: Movie Recommendation & Discovery System

A powerful, full-stack Django-based movie discovery platform that leverages the **TMDB (The Movie Database)** API to provide a comprehensive and interactive cinematic experience. 

CineMatch features a deep database of Bollywood, South Indian, and International cinema, complete with automated data synchronization, user reviews with sentiment analysis, and a modern, responsive user interface.

---

## 🌟 Key Features

### 🚀 Data & Integration
- **TMDB Smart Sync**: Automated management commands to fetch and update movies, TV shows, and artist (cast/crew) metadata directly from TMDB.
- **Deep Metadata**: Comprehensive tracking of directors, main actors, music directors, and even specific roles like villains and comedians.
- **Genre Taxonomy**: Full support for movie and TV show genres with distinct landing pages for each.

### 🎭 User Experience
- **Emotion-Aware Discovery**: Moods can be logged through a small JSON API and mapped to genre-based recommendations. Webcam/facial emotion detection is not part of this build.
- **Dynamic Categorization**: Dedicated sections for Bollywood hits, South Indian blockbusters, and Top Rated global cinema.
- **Intelligent Search**: Real-time search functionality covering movie titles and cast/crew names.
- **Sentiment-Aware Reviews**: User rating and review system that automatically calculates review sentiment (Positive/Negative/Neutral) using Natural Language Processing (NLP) via `TextBlob`.
- **Responsive Design**: A sleek, card-based UI that works seamlessly across desktops, tablets, and mobile devices.

### 🤖 AI Features (Phase 1)
- **Hybrid Semantic Search**: Search understands *meaning*, not just keywords. A query like *"a ghost story in an abandoned village house"* finds films whose synopses never contain those literal words, by fusing keyword (PostgreSQL FTS) and embedding results with **Reciprocal Rank Fusion**.
- **Local Embeddings**: Vectors are generated on your own CPU with `fastembed` (ONNX Runtime) — no embedding API key, no per-request cost, no rate limits.
- **Review Intelligence**: Each movie's review section answers *"should I watch this?"* with aspect-level sentiment bars (Acting · Story · Music · Pacing…) and a one-line AI summary. A provenance badge always shows whether it came from the AI model or the offline local fallback.

---

## 🛠️ Technology Stack

- **Backend**: Python 3.12+, Django 6.0
- **Package Manager**: [uv](https://docs.astral.sh/uv/) — dependencies declared in `pyproject.toml` and resolved in the committed `uv.lock`
- **Database**: PostgreSQL (with Full-Text Search integration)
- **Natural Language Processing**: TextBlob (Sentiment Analysis).
- **Embeddings / Semantic Search**: [fastembed](https://github.com/qdrant/fastembed) (`sentence-transformers/all-MiniLM-L6-v2`, 384-dim, ONNX Runtime) — runs locally on CPU (~157MB resident, ~11.6ms per query), no embedding API key or per-request cost
- **Generative AI (optional)**: [OpenRouter](https://openrouter.ai/) free-tier LLM for aspect-level review analysis, with an offline lexicon/TextBlob fallback when no API key is configured
- **Note**: Heavy CV/ML packages (TensorFlow, OpenCV, MTCNN, RetinaFace) are not used by this application and are intentionally not installed.
- **External API**: TMDB (v3)
- **Storage & Media**: Cloudinary (Media hosting) & WhiteNoise (Static files)
- **Frontend**: HTML5, Vanilla CSS3 (Custom Design System), JavaScript

---

## 🚦 Getting Started

### Prerequisites
- Python 3.12+
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- PostgreSQL
- TMDB API Key

### Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/Jas2005-ct/movie-recommendation.git
   cd movie-recommendation
   ```

2. **Install uv** (if you don't have it already):
   ```bash
   # Windows
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   # Linux/macOS
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

3. **Create the virtual environment and install dependencies:**
   ```bash
   uv sync --frozen
   ```
   This reads `pyproject.toml` and the committed `uv.lock`, creating a `.venv`
   with the exact pinned dependency versions. No manual virtual environment
   setup or activation is needed — prefix commands with `uv run` instead.

4. **Configure Environment Variables:**
   Create a `.env` file in the root directory based on `.env.example`:
   ```env
   SECRET_KEY=your_secret_key
   DEBUG=True
   TMDB_API_KEY=your_tmdb_api_key
   DATABASE_URL=postgresql://user:password@localhost:5432/movies
   ```

5. **Run Migrations:**
   ```bash
   uv run python manage.py migrate
   ```

6. **Initialize Data:**
   Use the custom sync scripts to populate your local database:
   ```bash
   # Sync movies from TMDB
   uv run python manage.py sync_movies
   
   # Sync artist/crew metadata
   uv run python manage.py sync_artists
   ```

7. **Start the Development Server:**
   ```bash
   uv run python manage.py runserver
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

8. **Run Tests:**
   ```bash
   uv run python manage.py test
   ```

### Using Watchmode instead of TMDB (optional)

Watchmode is supported as an alternative catalog source. It is useful if TMDB is
unreachable. The free Developer plan is **non-commercial use with attribution**
(the attribution is shown in the site footer).

1. Request a free key at <https://api.watchmode.com/requestApiKey/> (no credit card).
2. Add the key to `.env`:
   ```env
   WATCHMODE_API_KEY=your_watchmode_key
   MOVIE_DATA_PROVIDER=watchmode
   ```
3. Sync the catalog (Tamil by default):
   ```bash
   uv run python manage.py sync_watchmode --pages 2
   uv run python manage.py sync_watchmode --telugu          # Telugu only
   uv run python manage.py sync_watchmode --tamil --hindi   # combine languages
   uv run python manage.py sync_watchmode --all-languages   # all six
   uv run python manage.py sync_watchmode --languages ta,en # explicit codes
   ```
   Available flags: `--hindi`, `--tamil`, `--telugu`, `--malayalam`, `--kannada`
   (alias `--kannadam`), `--english`. They are additive; with no flag the command
   seeds Tamil titles only.
   `python manage.py sync_movies` also honours `MOVIE_DATA_PROVIDER` and delegates
   to Watchmode when it is set, so TMDB remains available as a fallback — just
   unset the variable to use TMDB again.

Notes:
- Free tier = 2,500 credits/month. A page of 50 titles costs roughly 1 (list) +
  50 (details) + 50 (cast) + a few person lookups. Use `--skip-cast` to save credits.
- Watchmode requires cached data to be refreshed within 30 days — run the sync
  monthly.
- Titles without a TMDB ID are skipped because `Movie.tmdb_id` is the primary key.
- Selected languages are requested server-side (to save credits) and then verified
  assigned locally so the existing HomeView categories keep working.
- Malformed titles/people are skipped with a warning instead of aborting the sync.

---

## 📁 Project Structure

```text
movie_recommondation/
├── movie/               # Core application logic
│   ├── management/      # Custom sync commands (sync_movies, sync_artists)
│   ├── services/        # TMDB client + recommendation engine
│   ├── templatetags/    # Custom template filters
│   ├── models.py        # Database schema for Movies, Persons, Reviews, etc.
│   ├── views.py         # Template-based discovery and search views
│   ├── urls.py          # App-specific routing
│   └── tests.py         # Regression tests
├── movies/              # Main project configuration (settings, asgi, wsgi)
├── static/              # CSS, JS, and global assets
├── Template/            # HTML templates
├── pyproject.toml       # Project metadata and pinned dependencies
├── uv.lock              # Reproducible dependency resolution (commit this)
├── .env.example         # Environment template
└── manage.py            # Django entry point
```

---

## 📝 Custom Management Commands

- `uv run python manage.py sync_movies`: Fetches popular and trending movies across various categories (Bollywood, South, etc.) and saves them to the local PostgreSQL database.
- `uv run python manage.py sync_artists`: Enriches the database by fetching detailed cast and crew information for existing movies.
- `uv run python manage.py sync_embeddings`: Builds/refreshes the vectors behind semantic search. Idempotent — re-embeds only rows whose text **or embedding model** changed. `--all` forces a full rebuild, `--limit N` for a smoke test. Runs automatically in the release phase on deploy.
- `uv run python manage.py get_tmdb`: Utility for manual TMDB API interaction.

---

## 🧠 AI Features — Design Decisions

### Why hybrid search instead of pure vector search

Neither signal is sufficient alone. Keyword FTS is exact about literals (titles, actor names, years) but cannot understand intent; vector search understands intent but goes fuzzy on exact strings. So both run and are merged with **Reciprocal Rank Fusion** (RRF, Cormack et al. 2009):

```
score(doc) = Σ  weight_i / (60 + rank_i)
```

The important detail is fusing **ranks**, not raw scores: cosine similarity lives in `[0, 1]` while Postgres `ts_rank` is unbounded, so adding the raw numbers would let whichever scale is larger silently dominate. Ranks are scale-free. A movie that is merely good in *both* lists therefore outranks a movie that is perfect in only one — agreement is rewarded.

### Why local embeddings rather than an API

Search fires on every keystroke-adjacent request. Paying an API for that would be both slow (network round-trip per query) and expensive (and rate-limited on a free tier). `fastembed` runs ONNX Runtime on the CPU with zero marginal cost per query, and the Dockerfile bakes the model into the image so production never downloads it at request time.

The model is `all-MiniLM-L6-v2` (384-dim, ~90MB / ~157MB resident). It was chosen by **benchmarking three candidates against the live catalog**, not by reading spec sheets:

| model | resident RAM | query | nonsense hits | `Shah Rukh Khan` → |
|---|---|---|---|---|
| `paraphrase-multilingual-MiniLM-L12-v2` | 600 MB | 17.7ms | 23 | ❌ *RadhaKrishn* |
| `BAAI/bge-small-en-v1.5` | 199 MB | 23.8ms | 90 (floor broken) | ✅ *My Name Is Khan* |
| **`all-MiniLM-L6-v2` (chosen)** | **157 MB** | **11.6ms** | **1** | ✅ *My Name Is Khan* |

Two findings drove the decision. First, the multilingual model was originally picked to support Hindi/Tamil queries — but titles, cast names and synopses are stored in Latin script, and the English models actually rank actor-name queries *correctly* where it did not. Second, `bge-small-en-v1.5` compresses its score distribution so high that the similarity floor stops working (a nonsense query matched all 90 movies), and its apparent Devanagari support was an artifact of unknown tokens collapsing the query — high scores, no actual understanding.

**The tradeoff, stated plainly:** native-script (Devanagari/Tamil) queries are no longer understood. Revisit if search logs show users typing them.

### Why the vector is stored as JSON text, not pgvector

The schema must run identically on local PostgreSQL (which, on Windows, does not ship the `vector` extension), on SQLite in dev/tests, and on Supabase. A plain `TEXT` column achieves that with no extension, no migration gymnastics, and no vendor lock-in.

Measured on the live catalog: ~17ms per query at 90 rows (about 10ms to JSON-decode the stored vectors, ~7ms to score them), growing linearly at roughly 0.2ms per row — so ~190ms at 1k rows and ~1.9s at 10k. Brute-force is therefore correct for a catalog of this size, but the honest ceiling is a few thousand rows, not "tens of thousands". The upgrade path when it stops being cheap is documented in `movie/services/embeddings.py` — only the field and that module change; every caller keeps using `embed_query()` / `cosine()` and never sees the storage detail.

### Why review intelligence has two paths

An LLM produces far better aspect analysis than keyword lexicons — but it needs an API key, costs money, and is rate-limited. Rather than making the feature conditional on all of that, the service has two paths that produce the same output shape:

1. **LLM** (OpenRouter free tier) — used when `OPENROUTER_API_KEY` is set.
2. **Offline lexicon + TextBlob** — used otherwise, and automatically whenever the LLM times out, rate-limits, or returns unparseable JSON.

Because path 2 always exists, the page **degrades instead of breaking**, and a visible badge always states which path produced the numbers. Results are cached in `ReviewAnalysis` keyed on `review_count`, so a warm page load costs one indexed query and a new review invalidates the cache automatically.

This also means the test suite never touches the network: the LLM path is tested with a mocked client, and the fallback path is tested for real.

### Graceful degradation summary

| Situation | Behaviour |
|---|---|
| Embedding model unavailable/offline | Keyword-only search (`search_mode: keyword` in the results header) |
| `SEMANTIC_SEARCH_ENABLED=False` | Identical to the original keyword-only search |
| No embeddings stored yet | Keyword-only until `sync_embeddings` runs |
| No `OPENROUTER_API_KEY` | Offline lexicon analysis, labelled *"Local sentiment model"* |
| LLM rate-limited / bad JSON / timeout | Silently falls back to the lexicon path |
| Movie has no reviews | No insight block rendered (nothing to analyse) |

---

## 🌐 Deployment

This project is configured for easy deployment on platforms like **Render** or **Heroku**. The included `Dockerfile` installs dependencies with `uv sync --frozen` from the committed `uv.lock`, and the `Procfile` starts Gunicorn via `uv run`. `runtime.txt` pins the Python version for buildpack-based deploys. It utilizes `dj-database-url` for easy database configuration and `cloudinary` for external media storage.

### What happens on a deploy

Three things are wired up so search works on first request rather than after manual steps:

1. **The embedding model is baked into the image.** The `Dockerfile` downloads `all-MiniLM-L6-v2` at build time (into `FASTEMBED_CACHE_PATH`), importing the model name from `movie/services/embeddings.py` so the two can't drift. Without this, the first search in production would trigger a ~90MB download inside a running container.

2. **The release phase runs migrations and backfills vectors:**
   ```bash
   release: uv run python manage.py migrate --noinput && uv run python manage.py sync_embeddings
   ```
   `sync_embeddings` is fingerprint-guarded, so after the first deploy it is a near no-op (it skips every unchanged row). Switching `EMBEDDING_MODEL` invalidates the fingerprints automatically and triggers a full re-embed.

3. **Render + Docker:** the `Procfile` `release:` phase is not honoured by Docker deploys. Set this as the **Pre-Deploy Command** in your Render service instead:
   ```
   uv run python manage.py migrate --noinput && uv run python manage.py sync_embeddings
   ```

### Caching

The cache backend is chosen automatically: Redis if `REDIS_URL` is set **and answers a PING**, otherwise Django's in-process cache. The probe matters because `.env.example` ships a filled-in `REDIS_URL` while Redis is often never installed — keying off the variable alone would make every cache call raise `ConnectionError`.

Note that sharing the cache only removes *duplicate work* across gunicorn workers; the embedding model itself is still one copy per worker, so keep the worker count proportionate to your instance memory.

### Managing dependencies with uv

All dependencies are pinned in `pyproject.toml` (migrated verbatim from the old `requirements.txt`). To change them:

```bash
uv add <package>          # add a dependency and update pyproject.toml + uv.lock
uv remove <package>       # remove a dependency
uv lock --upgrade         # re-resolve the lockfile
uv sync --frozen          # install exactly what uv.lock specifies
uv run <command>          # run a command inside the managed environment
```

`uv.lock` should be committed so every environment (local, CI, Docker) installs identical versions.

---

## 📄 License

This project is licensed under the MIT License - see the LICENSE file for details.
