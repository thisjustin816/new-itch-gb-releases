# New itch GB releases

Self-contained itch.io -> Bluesky release bot. One GitHub Actions workflow, a committed SQLite database (`state/releases.sqlite3`), and optional local LLM inference via Ollama. No hosted database or paid API required.

## Setup

1. Add repository secrets `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD` (create an app password in Bluesky settings). Never commit credentials.
2. Copy your existing Shortcut archive (one itch game URL per line) to `config/posted-archive.txt`. The bot imports it idempotently before processing. If you have no previous posts, leave it empty. Set repository variable `ARCHIVE_READY=true` only after verifying the archive.
3. Run **Scan releases** manually in preview mode. Inspect the Actions job summary and the committed database. Preview saves discovered games and classification results but never posts or marks them as posted.
4. Set repository variable `BOT_ENABLED=true` to enable scheduled scans. Set `PUBLISH_ENABLED=true` only after reviewing previews and importing the archive. Manual publication also requires both `PUBLISH_ENABLED=true` and `ARCHIVE_READY=true`.

Default schedule: every 30 minutes, offset from the top of the hour. GitHub schedules are best effort and can be disabled after prolonged repository inactivity.

## Configuration

- `config/feeds.txt`: the original 11 feeds; all items returned by each feed are read.
- `config/prompt.md`: classifier instructions.
- `config/overrides.json`: JSON object mapping normalized URLs to true or false. Overrides are checked at processing time; posted items are not automatically reposted.
- `config/posted-archive.txt`: legacy posted URLs, one per line.
- Repository variable `CLASSIFIER_MODE`: `local` (default, Qwen via Ollama for ambiguous pages) or `rules` (only definitive metadata/ROM signals; ambiguous items stay queued). The local model is initialized lazily, and never receives credentials or tools. Model output is untrusted and validated.
- `OLLAMA_MODEL`: optional, defaults to `qwen2.5:7b-instruct-q4_K_M`. Local CPU inference is free on standard public runners; speed and classification quality require validation.
- `BOOTSTRAP_DAYS`: default 90, only applies to first successful fetch of each feed. Subsequent newly discovered items are not age-filtered.
- `MAX_CLASSIFICATIONS`: default 15 per run. `MAX_POSTS`: default 5 per run.

## Persistence and safety

SQLite uses rollback journaling (no WAL sidecars). Schema version 3 includes feeds, releases, feed membership, decisions, posts and attempts. Feed entries are upserted before processing and before their HTTP validators are advanced. A 304 is not a failure. Duplicate URLs are normalized. Queue items remain even after leaving all feeds. Retry backoff is persistent and capped at 24 hours. Permanent rejected games remain recorded; use an override or reset their decision for review. No automatic reposts or periodic rejected-page rechecks yet.

The workflow serializes runs and checks out the latest main branch. It pushes a database checkpoint after discovery and each processing result. It does not publish if a checkpoint fails. A deterministic AT Protocol record key derived from the canonical URL lets the bot reconcile a successful remote post even if the runner died before committing it. Existing records are checked before creation. Git push conflicts stop the run; do not edit the SQLite file while a workflow is running.

Images are taken from RSS artwork first, then game Open Graph metadata and screenshots on itch's image CDN. Images are resized/re-encoded (PNG preferred for pixel art), never byte-truncated. A failed image download defers the post if an image was advertised. Text-only posts are used if no image exists. Links and hashtags get UTF-8 rich-text facets. #AIAssisted describes the developer's itch disclosure, not bot classification.

The repository is public: database metadata, classifications, and release history are public. No credentials, complete game-page HTML, or access tokens are written to it. Archive and decision import beyond URLs are not yet implemented. Apple Reminders is not integrated.

## Local development

Python 3.12+; `pip install -r requirements.txt`, then `python -m unittest discover -s tests -v`. Run `python bot.py` for a preview (local DB, no Git push unless CHECKPOINT_GIT=true). Inspect SQLite with `sqlite3 state/releases.sqlite3` or any SQLite GUI.

## Local inference in CI

Discovery and rules run first and durably queue ambiguous items. Only when eligible ambiguous items exist does Actions restore the model cache, install a checksum-verified Ollama v0.40.21 binary, and start the local server. Exact OS/architecture/model/digest cache keys; model weights are never committed. Cloud disabled, one loaded model, one parallel request, four threads, 8K context, 180 generated tokens and schema-constrained JSON. The default model digest prefix is 845dbda0ea48. Custom models require OLLAMA_MODEL_DIGEST. Credentials are exposed only to publishing. Timing is logged for each request. Cache misses and eviction are expected (10 GB free per repo; unused caches expire after seven days). The database is never cached. Benchmark on real runners before enabling publishing. MAX_CLASSIFICATIONS applies separately to rules and model phases. Model setup failure stops the current run safely; committed queue items survive.

References: https://docs.github.com/en/actions/reference/runners/github-hosted-runners ; https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching ; https://ollama.com/library/qwen2.5:7b-instruct-q4_K_M ; https://github.com/ollama/ollama/releases/tag/v0.40.21 ; https://github.com/ollama/ollama/blob/main/docs/capabilities/structured-outputs.mdx

## Legacy archive backfill

The uploaded Shortcut archive is normalized and deduplicated in `config/posted-archive.txt`. The **Import historical Bluesky posts** workflow imports that file and exhaustively paginates the public account's PDS post records (text URLs, link facets and external embeds; not reposts or quoted posts). The combined suppression set and historical post URIs live in SQLite (`releases`, `historical_posts`, `archive_backfill`). It is read-only against Bluesky, requires no secrets, shares the scan workflow's concurrency group, and can be rerun manually. Check its summary before setting ARCHIVE_READY=true. Deleted historical posts absent from the text archive cannot be recovered. No live publishing is enabled by migration.

## Reviewing classification quality

Open the **Review classifications** workflow summary (or the review section in a scan summary). It lists local model and rule decisions separately, including rejected games, reasons, available source metadata/download evidence, and human labels. The downloadable CSV contains the full observation history. Initial observations were migrated from the previous schema and have no captured metadata. Mark both correct and incorrect decisions in `config/overrides.json` with a URL-to-boolean mapping. These manual labels affect future eligibility, while original model/rule observations remain in SQLite. Reported agreement/precision/recall are measured on labeled examples only; review representative positives and negatives before enabling posting. Evidence correctness still requires reading the original page. No full scraped descriptions are stored.

## Model benchmark

The **Benchmark classifiers** workflow compares the current Qwen2.5 7B Q4_K_M with the 3B Q4_K_M (digest 357c53fb659c) using the same production prompt and independently source-labeled 50 real itch pages (25 eligible, 25 excluded). Both models evaluate all pages; report includes model-only, rules-only, ambiguous-only, and hybrid metrics, coverage, inference timing and approximate RSS. Inputs are fetched once and shared via a one-day artifact; no scraped text is committed. The workflow is read-only for the repository and does not open the production database or authenticate to Bluesky. Reference labels are preliminary until user-reviewed; evidence flags are heuristic, not measured factuality. Inspect the comparison CSV and source pages before selecting a production model. Cache both models only within the existing 10GB cache budget. A read-only feed fetch check also tests the redirect fix.
