# Security model

The bot reads untrusted itch.io feeds, pages and images, and holds two credentials: the workflow `GITHUB_TOKEN` (write access to `main` for database checkpoints) and the Bluesky app password. The controls below keep untrusted content away from those credentials where practical and bound what a hostile page can cause.

## Controls

| Risk | Control |
| --- | --- |
| SSRF and malicious redirects | Fetches are HTTPS only, to `*.itch.io` game pages, itch RSS feeds, `img.itch.zone`, and the entry page of a game's browser build on `html-classic.itch.zone` (only a `/html/<number>/` URL found on the game page, at most 1 MB, searched as text and never run). Redirects are followed manually and must stay on the original host, except that a game page may move to the same path on another `*.itch.io` subdomain when a creator renames their account; feed redirects must stay under `/games/` and end in `.xml`, and browser-build redirects must stay under `/html/`. No credentials, ports or user info are accepted in URLs. |
| Resource exhaustion | Feeds are capped at 8 MB, pages at 5 MB and images at 15 MB, with a 120-second total time per fetch. Images over 30 million pixels are rejected. Each processing loop has a time budget and per-run item caps. |
| Image decoder vulnerabilities | Pillow 13 or later. Only PNG, JPEG, GIF and WebP are decoded. Images are re-encoded and metadata is removed before upload. |
| Untrusted text in posts | Titles and excerpts are plain text. Only the release URL and the bot's own hashtags become facets. Bidirectional control characters are removed. |
| Accidental publishing | Publishing needs a manual publish dispatch or a scheduled run, plus `PUBLISH_ENABLED=true`, `ARCHIVE_READY=true`, a completed historical post import in the database, and credentials for the expected account DID. Posts per run are capped at 25. Preview runs never receive Bluesky credentials. |
| Duplicate posts | Each release has a deterministic record key. The bot checks for the record before creating it, and a failed check defers the post. Imported historical post URLs are never queued. |
| Credential exposure | Bluesky secrets reach only the publishing step of a publishing run. The PDS endpoint from the session must be an `*.bsky.network` host. Errors are logged without request bodies or tokens. The test, review and credential-check jobs do not keep the checkout token (`persist-credentials: false`). |
| Supply chain | Production workflows pin actions to full commit SHAs and install Python packages from the hash-pinned `requirements.txt`, generated from the ranges in `requirements.in`. The Ollama binary is checked against a SHA-256 digest and the model against a pinned digest prefix. |
| Prompt injection | The local model gets numbered page excerpts only, with no tools or credentials. Its output must be a boolean verdict plus up to four excerpt numbers from the input, and the recorded reason is built from those excerpts, so the model cannot add text of its own. See accepted risks. |

## Accepted risks

- Prompt injection can change a verdict. A page written to persuade the model can be classified as eligible, which posts its RSS title and excerpt. The text is limited to the post length and carries no live links. Review the classification report and use `config/overrides.json` to correct a verdict.
- Untrusted parsing shares a job with write credentials. The scan job parses itch content in the same job that holds a `contents: write` token, which it needs for checkpoints. A parser compromise could push to `main` or read the Bluesky password during a publishing run. The decoder restrictions above reduce this; splitting publishing into a separate job with a protected environment removes it.
- The model digest is checked by a 12-character prefix. A registry compromise that also produced a matching prefix could load a different model.
- The repository and its database are public, including classification reasons and errors.

## Manual settings

Apply these in the repository settings; they are outside the code.

- Keep Dependabot alerts and security updates enabled; they read the exact versions in `requirements.txt`.
- Protect `main` with a ruleset that blocks force pushes and deletion. Do not require pull requests on `main`: database checkpoints push to it directly.
- Optionally move the Bluesky secrets to a GitHub environment that only `main` can use.
