# New itch GB releases

A bot that finds new Game Boy and Game Boy Color releases on itch.io and posts them to Bluesky. It runs in GitHub Actions, keeps its state in a SQLite database committed to this repository (`state/releases.sqlite3`), and classifies unclear pages with a local model through Ollama. It needs no hosted database or paid API.

## At a glance

<!-- stats:start -->
As of 2027-01-02, over the last 90 days:

- **374 Game Boy games** found out of 544 itch releases checked, 197 of them posted by the bot.
- **51% AI-assisted** by the developers' own itch disclosure.
- Rules decided 88% of releases; the local model decided the rest.
- 11 decisions changed by hand.
- Most productive feed: `tag-gameboy`, with 131 games.

Archived games from before the bot started count once a feed lists them and the classifier has looked at them. The rest are left out.

| Feed tag | Class | Decided | Yes | Yes share | Proof share | Corrections |
|---|---|---|---|---|---|---|
| tag-gbjam | strict | 37 | 9 | 24% | 22% | 3 |
| tag-gameboy | neutral | 253 | 131 | 52% | 48% | 3 |
| tag-gameboy-rom | trusted | 128 | 93 | 73% | 68% | 1 |
| tag-gb | neutral | 10 | 8 | 80% | 80% | 0 |
| tag-gameboycolor | trusted | 20 | 17 | 85% | 85% | 1 |
| tag-gbstudio | trusted | 55 | 51 | 93% | 95% | 3 |
| tag-game-boy-color | trusted | 52 | 49 | 94% | 92% | 2 |
| made-with-gb-studio | trusted | 53 | 50 | 94% | 91% | 1 |
| tag-gbc | trusted | 56 | 54 | 96% | 95% | 0 |
| tag-gameboy-color | trusted | 59 | 57 | 97% | 93% | 1 |
| tag-gbdk | trusted | 38 | 37 | 97% | 97% | 1 |
| tag-dmg | neutral | 10 | 10 | 100% | 80% | 0 |
| tag-gameboy-homebrew | neutral | 1 | 1 | few | few | 0 |
| tag-gb-jam | strict | 2 | 2 | few | few | 0 |
| tag-gbc-rom | trusted | 1 | 1 | few | few | 0 |
| tag-gbdev | neutral | 2 | 2 | few | few | 0 |
| tag-sgb | neutral | 1 | 1 | few | few | 0 |
| tag-zgb | trusted | 1 | 1 | few | few | 0 |

No decided games from `tag-gameboy-jam`, `tag-gb-rom`, `tag-gbcjam`, `tag-rgbds`, `tag-super-game-boy`.

Yes share is the share of decided releases that are Game Boy games after hand changes, not accuracy. Proof share is the share decided by a rule that found a Game Boy file, emulator or hardware. A share on fewer than 10 releases shows as few.
<!-- stats:end -->

The block above is rewritten from the database about once a day. The tables on this page cover the last 90 days and move with the calendar.

## How it works

The **Scan releases** workflow runs every hour. An external cron service (cron-job.org) starts each run by sending a `workflow_dispatch` request with `mode=publish` to the GitHub API, using a token limited to this repository's Actions permission. The `schedule` trigger in `scan.yml` stays as well, because GitHub's own scheduler has been unreliable for this repository. The first step of every run logs the trigger event, the cron expression that fired it (empty for other triggers) and the start time, and copies them to the run summary. The workflow's concurrency group queues overlapping runs. A merge to `main` also starts a full run, with the same limits and the same `BOT_ENABLED` and `PUBLISH_ENABLED` gates as a scheduled run, so a merged override or classifier change takes effect without waiting for the next hour. A change that touches only `state/`, `README.md`, `feed.xml` or `feed-no-ai.xml` does not start one, and neither do the bot's own checkpoint commits, which are pushed with the workflow token. Put `[skip ci]` in the merge commit message to skip a run for a merge that should not scan.

1. **Discover.** The bot reads each feed in `config/feeds.txt` and stores every item in the database. A game that appears in several feeds is stored and classified once.
2. **Apply rules.** Rules in `classifier.py` decide pages with a definitive signal, without a model. A page is a yes when it has any of these:
   - a `.gb` or `.gbc` file in the download list
   - a browser build that loads a Game Boy emulator such as binjgb
   - a Game Boy emulator named in the install instructions or description
   - Game Boy hardware named in the install instructions
   - a download of 8 MB or less named as a ROM or for Game Boy, when no download is for the GBA or another console
   - a Game Boy tool such as GB Studio or GBDK in the "Made with" field
   - a description paragraph that says the game was made, built or created with or in a Game Boy tool ("Made in GBstudio"), as long as the paragraph names no general engine and gives no sign of a change of tools ("started in GB Studio, then moved to Godot"); a bare mention of the tool does not count
   - a description paragraph that names the Game Boy together with original hardware, a flash cart or a Game Boy emulator

   A page is a no when it has any of these:
   - a title naming the Game Boy Advance
   - a title naming a Playdate edition, unless the title also names the Game Boy or a `.gb` or `.gbc` file is listed
   - Playdate packages alone (`.pdx` or `.pdx.zip`), or a Playdate tag or platform paired with Game Boy inspiration, unless there is evidence of a separate Game Boy build, source release or browser emulator
   - a GBA-only download list, or downloads named for the GBA on a page whose text never names the Game Boy itself
   - a download list made only of patch files (`.bps`, `.ips`, `.ups`, `.xdelta` or `.ppf`, or a file whose name contains the word patch), because a patch needs the player's own ROM; a page that also lists a ROM or another download, or that runs a browser emulator, is not caught
   - a description or install note that tells the player to supply their own ROM or original game ("You must supply your own original game"), when no `.gb` or `.gbc` file is listed and no browser emulator runs
   - a general engine such as Godot or Unity in the "Made with" field
   - a browser-only build that loads no Game Boy emulator
   - a release for Windows, macOS, Linux or Android only whose downloads are all over 16 MB and whose page never mentions a ROM, cartridge, emulator or hardware
   - a strict page tag, such as GBJam, on a page whose text and file names never name the Game Boy (the Game Boy Advance does not count), because such tags mark the Game Boy look as often as a Game Boy release. A trusted tag on the same page lifts the strictness.
   - downloads on a page where only a tag suggests the Game Boy: nothing in the title, text or file names mentions the Game Boy, GB, a ROM, a cartridge, an emulator or hardware, and no trusted tag is present. A page with no downloads yet, or whose browser build could not be read, still goes to the model.

   File names inside an archive (`game.gb.zip`) do not count, and a Game Boy file listed alongside a general engine goes to the model. When "Made with" lists a general engine and a Game Boy tool together, the page is a no only if nothing else on it names the Game Boy; otherwise the remaining rules and then the model decide.
3. **Ask the model.** Pages the rules cannot decide go to the local model, which only starts when such pages are queued. The model reads numbered excerpts from the page (title, distribution subtitle, metadata, downloads, install instructions and description) and returns a verdict with the numbers of up to four excerpts that support it. The recorded reason is those excerpts quoted from the page, so the model cannot write its own explanation.
4. **Post.** Accepted releases are posted oldest first, up to `MAX_POSTS` per run.

The bot commits the database to `main` after discovery and after each processed item. Before signing in to Bluesky, a live Actions run checks that the local checkpoint matches `main`. A failed database write, integrity check or checkpoint blocks publishing.

## What a post looks like

```
Sanctuary DX
[$6.99] [Adventure] [Windows] [macOS] [Linux] [Android]

Definitive remaster of The Mayor of Sanctuary

By @creator.bsky.social
Published: Oct 19, 2026 at 10:01 AM UTC

https://naramakesgames.itch.io/sanctuary-dx

#GameBoy #GameBoyROM
```

- The first line is itch's plain title. The second holds itch's listing tags (price, genre and platforms), taken from the RSS title.
- The `By` line tags the creator's Bluesky account. It appears only when the creator's itch profile links a Bluesky account marked `rel="me"` (itch's own verified-link attribute) and Bluesky confirms the account exists. A profile that links two different Bluesky accounts is ambiguous and gets no tag. Any failure in the lookup posts without the line instead of blocking the post.
- The publish time is shown in UTC. It comes from the feed's date. When a game reaches the bot without a feed date, as with an override for a game no feed lists, it comes from the page's Release date, then its Published date. A Release date still in the future is ignored.
- `#GameBoyROM` marks a `.gb` or `.gbc` file in the download list. A ZIP, 7z or RAR download counts too when the game is in the Game Boy ROM tag feed, since an archive's name does not show what it holds. A game in that feed with no ROM file or archive does not get it.
- `#AIAssisted` reflects the developer's AI disclosure on itch. It says nothing about the bot's own classification.
- Text is limited to 300 graphemes and 3000 bytes. The description is shortened first, with an ellipsis, then the tags line and then the title.
- Only the release URL, the bot's hashtags and the creator tag become links. Links and hashtags in the game's own text stay plain, and bidirectional control characters are removed.
- The bot tries the page's Open Graph image, other page artwork and the RSS crop in that order. It accepts PNG, JPEG, GIF and WebP from itch's image server, strips metadata and re-encodes the image within Bluesky's size limit. A release can post as text after three attempts that fail because of artwork. Rate limits delay the attempt without using up that allowance.

## RSS feeds

Subscribe to either feed in your reader. Each lists up to 200 games, newest first.

- [All releases](https://raw.githubusercontent.com/thisjustin816/new-itch-gb-releases/main/feed.xml)
- [No AI assistance disclosed](https://raw.githubusercontent.com/thisjustin816/new-itch-gb-releases/main/feed-no-ai.xml)

The second feed uses the most recently recorded itch.io disclosure for each game. It excludes games marked AI-assisted and does not check pages live or certify how a game was made. It also skips games without a recorded page check, even if an override allows them. The bot stores a flag and cannot distinguish a missing disclosure from a missing panel. Absence of a disclosure does not prove a game was made without AI. The filter runs before the 200-game limit.

Both feeds suggest a 60-minute refresh interval. The [bot’s avatar](https://bsky.app/profile/gameboy-release.bsky.social) and feed icon are cropped from [*Classic Game Boy pixel art* by @manoart](https://imgur.com/gallery/classic-game-boy-pixel-art-isIqAZZ). The [artist’s original post](https://www.reddit.com/r/PixelArt/comments/mk1sf4/this_classic_game_boy_was_my_first_handheld/) credits u/RachelsHam’s controller series as inspiration.

Each item is the game's itch feed item, stored when the scan last saw it and written unchanged. A game that has dropped out of every itch feed before its item was stored gets an item rebuilt in the same shape from the stored title, image and summary. The bot's post text and labels are not included. A game appears when the classifier said yes or an override says true. Overrides marked false and games whose post was deleted drop out. Bluesky also publishes an RSS feed of the posts themselves at `https://bsky.app/profile/gameboy-release.bsky.social/rss`.

## Correcting the bot

New releases follow the automatic classifier. A rechecked rejection needs new concrete Game Boy evidence to qualify automatically. Review suggestions remain rejected until approved in `config/overrides.json`.

To change a decision, edit `config/overrides.json`. The next run applies the change:

- `false` on a posted or archived game deletes its Bluesky posts, up to `MAX_DELETES` per run. Each deletion is recorded in the `deleted_posts` table until the game is posted again, only posts from this account are touched, and the decision history stays.
- `true` on a rejected, deleted or unknown game posts it. A game no feed has shown takes its title and publish date from the itch page.
- Removing a `false` override on a release that was never posted queues it for ordinary classification. A release with a recorded deletion still needs an explicit `true` override to post again.

Each entry maps a release URL to `true`, `false`, or `{"verdict": false, "note": "reason"}` (note up to 200 characters). A bad entry is skipped and listed in the review summary.

The **Review classifications** workflow summary, also included in each scan summary, supports the decision:

- **Needs a look** lists model decisions whose evidence is weak or contradictory, posted releases first. A model yes is flagged when the page has no `.gb` or `.gbc` download and no Game Boy ROM tag, so it rests on page text alone. A model yes is also flagged when its markers show no Game Boy mention in the description and no trusted tag. A model no is flagged when the release carries the Game Boy ROM tag or lists a ROM file. Confirm a decision in `config/overrides.json` with its current answer and an optional note to remove it from the review list.
- **Rechecks awaiting approval** lists suggested approvals for releases still marked rejected. Verify the game and set its override to `true` to approve it or `false` to keep it excluded.
- **Rule decisions to spot-check** shows a sample that rotates each UTC week of up to two unreviewed yes and two unreviewed no rule decisions from the last 30 days. It covers approvals based on indirect evidence and rejections involving ROM signals, missing downloads, or tag-only evidence. The CSV keeps the audit flags with the observations.
- **Corrections** lists every override with its note and state (queued, delete pending, deleted, posted).
- **Feeds** gives one row per feed over the last 90 days. Yes share is the share of decided releases that are Game Boy games after hand changes, and it is not accuracy, because a decision left alone counts as correct. Proof share is the share decided by a rule that found a Game Boy file, emulator or hardware, which is the strongest evidence a decision can have. A share on fewer than 10 releases shows as few, and pending releases and archived releases the classifier has not looked at are left out. A low proof share marks a feed that mostly yields pages without Game Boy evidence.
- The lists of rule and model decisions show the reasons and the page metadata and download evidence they relied on. The attached CSV has the full decision history, and `feeds.csv` repeats the feed table. Decisions recorded before metadata was captured show none.

Checking whether the evidence is right still means reading the page, since full descriptions are not stored.

### Tag tiers

`config/tag_trust.txt` sets how much a page tag counts when the page names no Game Boy file or text. It holds two tiers, `strict` and `trusted`, one `tier tag` pair per line. Case, spaces and hyphens are ignored. A page is strict when it has a strict tag and no trusted tag, and a strict page without Game Boy text, files, or a browser build hint is a no. Every other tag is neutral, and a neutral tag that is the only sign of the Game Boy on a page with downloads is also a no. Strict tags are the jam tags. Trusted tags are the Game Boy ROM, Game Boy Color, GBC, GB Studio, GBDK, RGBDS and ZGB tags. A trusted tag never approves a game: it only stops these automatic noes, so the model still decides.

Tiers change only by editing this file. The Feeds table shows each feed's class next to its yes share and proof share, which is the evidence for a change. Each change is a classifier change: run the development set, then ask for a holdout decision.

## Setup

1. Add the repository secrets `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD`. Create the app password in the Bluesky settings.
2. Set the repository variable `ARCHIVE_READY=true`. The bot checks that the database records a completed historical import (see below) before it posts.
3. Run **Scan releases** in preview mode and read the job summary. A preview stores discovered games and classifications but never posts, and never receives the Bluesky credentials.
4. Set `PUBLISH_ENABLED=true` to allow publishing, and `BOT_ENABLED=true` to let scheduled runs from GitHub's scheduler and merges to `main` start the job. Runs started through the API do not need it.

Publishing requires all of the following: `PUBLISH_ENABLED=true`, `ARCHIVE_READY=true`, a completed historical import recorded in the database, and credentials that sign in to the expected account. A manual run posts only when started in publish mode.

## Configuration

| Setting | Purpose |
| --- | --- |
| `config/feeds.txt` | The itch RSS feeds to read. List each feed by the URL it serves from, since itch redirects some tag names (for example `tag-game-boy` to `tag-gameboy`). Keep the default tie order largest first by items in the last 90 days. Scans prioritize the oldest successful read, using the last attempt and configuration order to break ties. A feed that throttles before any successful read moves to the back for one scan. Partial scans keep the oldest-success order. Each feed shows only its newest 36 items. |
| `config/tag_trust.txt` | Page tag tiers. See Tag tiers above. |
| `config/overrides.json` | Hand changes to decisions. See Correcting the bot above. |
| `config/prompt.md` | Instructions for the local model. |
| `CLASSIFIER_MODE` | `local` (default) sends unclear pages to the local model. `rules` decides only definitive pages and leaves the rest queued. |
| `OLLAMA_MODEL` | The model to use. Defaults to `qwen2.5:7b-instruct-q4_K_M`. A different model also needs `OLLAMA_MODEL_DIGEST`. |
| `BOOTSTRAP_DAYS` | Default 90. Applies only to the first read of each feed: older items are recorded as skipped and never posted. After that first read, every new URL is treated as new whatever its date, because itch dates a game from page creation and a page can stay private for months. |
| `MAX_CLASSIFICATIONS` | Default 15, maximum 200. Applies separately to the rules and model phases of a run. |
| `MAX_POSTS` | Default 5, maximum 25 per run. |
| `MAX_DELETES` | Default 3, maximum 10 post deletions per run. Extra deletions wait for the next run. |

The settings in capitals are repository variables. A value above its maximum or not a whole number stops the run before any work. A manual run can override `MAX_CLASSIFICATIONS` and `MAX_POSTS` from the run form.

Each processing loop also stops taking new items after `TIME_BUDGET_SECONDS` (default 1200, maximum 2400), so checkpoints land before the job timeout. The scan workflow sets it per step, 600 for discovery, 1200 for classification and 300 for publishing, so the three steps together stay inside the 45-minute job timeout.

## Data and reliability

The database uses SQLite's rollback journal, so there are no sidecar files to commit. It is at schema version 11. Migrations run in a single transaction when the bot opens the database, and a database that fails `PRAGMA quick_check` stops the run. To recover, restore the last good checkpoint from Git history. Do not edit the database while a workflow is running.

To roll back after a migration, pause both schedules and wait for any active scan to finish. Keep the latest database and its Git checkpoint. Prefer reverting the application behavior while retaining code that can read the migrated schema. If the old code requires a pre-migration checkpoint, keep publishing disabled while reconciling all intervening posts, deletions, archive records and overrides from the latest database into the rollback state. Validate a disposable copy with SQLite integrity and foreign-key checks and a preview before enabling publishing. Preserve the deletion ledger because record-key lookup only finds posts that still exist.

- Each release has a record key derived from its URL. Before posting, the bot checks whether that record already exists, so a post that succeeded just before a crash is recorded rather than repeated. If the check itself fails, the post waits for a later run.
- A creator who renames their itch account gives every game a new address. Before posting, the bot looks for an earlier post of a game with the same page name and asks itch whether that address now redirects to the new one. If it does, the new address is stored as `archived`, linked to the existing post, and not posted. A `true` override skips this check.
- A creator can also change a game's page name, which gives it a new address on the same account. itch keeps the page's original date, so before posting, the bot looks for an earlier post by the same creator whose feed date matches to the second. A match is handled like a renamed account, whatever the new title or image, and needs no request to itch. The same `true` override skips it.
- Conditional requests keep unchanged feeds cheap, and a `304 Not Modified` response is not an error. URLs are normalized, and items stay queued after they leave every feed.
- The discovery summary shows successful, failed and skipped feeds, last successful reads, and the classification and publishing queues. The database keeps each feed's latest result and the latest discovery totals in `scan_health`. With classifications enabled, discovery reserves half its phase budget for the queue. Partial coverage appears in the summary. A scan with no successful feeds, or a feed without a successful read for three hours, makes the workflow fail after safe publishing has had a chance to finish.
- A failed item waits before its next attempt, starting at 5 minutes and doubling up to 24 hours. An HTTP 429 from itch.io gets one retry after the wait in its `Retry-After` header, or 30 seconds without one; a second 429, or a requested wait over 60 seconds, ends the current loop and logs the requested wait. An HTTP 429 from Bluesky ends the loop at once.
- A rate limit delays an item but does not count as a failed attempt. Artwork failures have a separate retry count and appear in the posting summary. After 10 other failed publish attempts, a release is marked rejected with the error as its reason and listed in the run summary. Setting it to `true` in `config/overrides.json` requeues it.
- When the regular classification queue leaves room, the bot can recheck up to two recent automated rejections per phase, within `MAX_CLASSIFICATIONS`. It prioritizes previously unexamined rejections and, among equally checked releases, pages without downloads. Each eligible page can complete up to three probes in its first 30 days, at least a day apart. A positive recheck can qualify the release on a newly listed `.gb` or `.gbc` download, a recognized emulator runtime in the embedded browser build, or a new itch **Made with: GB Studio** field supported by the rules and consistent with the rest of the page. A zip listing, installation instructions, description, tag, or model answer alone goes to review. Browser builds with a ROM reference and no recognized runtime go to the model. A positive model result on such a recheck remains a review suggestion. If the page returns to its rejected snapshot, the suggestion leaves the review queue and remains in the audit history. The original observation stays in the history. Manual overrides, publish failures and games with post history are excluded. A 404 or 410 ends the recheck for that page. Temporary fetch, parser and inference failures are logged separately and deferred. Throttling stops further classification for that scan.
- The statistics block in this file is the only part of the README the bot edits. A scan step rewrites it between the `stats:start` and `stats:end` markers at most once a day. The workflow ignores README changes, so that commit does not start another run.
- Each scan refreshes `feed.xml` and `feed-no-ai.xml` together, writing only changed files. The workflow ignores pushes that change only these generated feeds.
- Each classifier observation stores decision markers in its evidence: booleans and short labels such as `description_mentions_gba`, `apk_only`, `desktop_only`, `tag_tier`, `made_with_field` (gb_tool, engine, mixed or none), `made_with_phrase` (the description says it was made with a Game Boy tool) and `made_with_phrase_qualified` (that paragraph also names another engine or a change of tools) and, for model decisions, the page sections it cited. They hold no page text. The review uses them to flag decisions, and rechecks use saved evidence to detect when an embedded build gains a recognized Game Boy runtime. Observations from before markers existed are filled in by a scan step that reads each page again, up to `MAX_CLASSIFICATIONS` per run, so those markers describe the page as of that read (`source` is `refetch`). The same step reads model decisions again when their markers came from an older marker definition. The step does nothing once every observation has current markers.

[docs/security.md](docs/security.md) covers the security controls, accepted risks and recommended repository settings. The repository is public, including the database, its classification reasons and its errors. Credentials, access tokens and full page HTML are never written to it.

### Historical import

Before the bot went live, a one-time import recorded every game the account had already posted: the iOS Shortcut's URL archive plus the URLs found in the account's existing Bluesky posts. The database holds those 1,300 URLs as `archived` releases, which are never posted, and records the import in the `archive_backfill` table that publishing checks for. The import script and workflow are not kept in the repository; recover them from Git history to rebuild a database from scratch. The bot never posts or changes them. When a feed lists one, the scan classifies it and records only the observation, so the statistics count it. Archived games that no feed lists stay unclassified and are left out.

## The classifier

### Local model in Actions

The model is set up only when a run has pages for it to classify. The workflow restores the model from the Actions cache, installs Ollama v0.40.21 after checking its SHA-256 digest, and verifies the model's digest (`845dbda0ea48` for the default). Cache keys include the OS, architecture, model and digest. Model weights are never committed, and the database is never cached.

Ollama runs with cloud features disabled, one loaded model, one request at a time, four threads, an 8K context and a 100-token response limit. Responses must match a JSON schema and cite only excerpt numbers that exist, and the bot logs the time of each request. The model receives page text only, with no tools or credentials. If model setup or inference fails, the run reports deferred classification. Already accepted releases can still publish after a verified checkpoint, and releases awaiting a verdict stay queued.

GitHub gives each repository 10 GB of cache and evicts caches unused for seven days, so cache misses are expected.

References: [GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners), [dependency caching](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching), [qwen2.5:7b-instruct-q4_K_M](https://ollama.com/library/qwen2.5:7b-instruct-q4_K_M), [Ollama v0.40.21](https://github.com/ollama/ollama/releases/tag/v0.40.21), [Ollama structured outputs](https://github.com/ollama/ollama/blob/main/docs/capabilities/structured-outputs.mdx).

### Accuracy

The classifier was chosen by a paired evaluation on the same fetched pages. On 50 held-out itch pages with hand-reviewed labels, it scored 96% accuracy with no false positives and 2 false negatives. The previous classifier scored 84%, with 3 false positives (all Game Boy Advance games) and 5 false negatives. The evaluation corpus, scripts and workflows are not kept in the repository; they are in Git history before the commit that adopted this classifier.

### Measuring changes

`evaluation/labels.json` holds 380 itch pages with yes/no labels: 320 for development and 60 held out. The holdout pages come from the live feeds and were labeled from the page alone, without the classifier's decision. Once a holdout has been run for a finished change, move it into development and label fresh feed pages to replace it. The **Evaluate classifier** workflow fetches them, runs the production rules and model, and reports accuracy, precision, recall and each miss in its summary, with the full results as an artifact. Score a change on the development pages while working on it, and run the holdout pages once when the change is finished; tuning against the holdout makes its numbers meaningless. Pages that no longer load, or that redirect anywhere but the same game on a renamed creator's itch.io subdomain, are listed as not scored. The workflow reads no secrets and never opens the production database.

## Local development

Use Python 3.12 or later.

```
pip install --require-hashes -r requirements.txt
python -m unittest discover -s tests -v
python bot.py
```

`python bot.py` runs a preview against the local database. It pushes no checkpoints unless `CHECKPOINT_GIT=true`.

`requirements.in` holds the allowed version ranges. `requirements.txt` is generated from it with exact versions and hashes, which the workflows install with `--require-hashes` and Dependabot reads. After changing `requirements.in`, regenerate the file:

```
pip-compile --generate-hashes --strip-extras --no-emit-index-url --output-file requirements.txt requirements.in
```
