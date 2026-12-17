"""Add decision markers to observations recorded before markers existed, and redo older versions of re-read model markers.

Model decisions whose markers were read again under an older marker definition are read again, because the review flag uses them.
Markers recorded at decision time and rule decisions keep what they have.

Each page is read again, so a marker describes the page as it is now, not as it was when the decision was made.
Statuses, decisions and posts are never touched; only the observation's evidence JSON gains a "markers" object.
"""
import os
import re
import time

import bot
import markers
import storage

REMOVED = re.compile(r"HTTP (?:403|404|410)$")

def pending(db, limit):
    return db.execute("""SELECT id,release_url,provider,reason,evidence FROM classification_observations
        WHERE provider<>'override' AND (evidence IS NULL OR json_extract(evidence,'$.markers') IS NULL
            OR (provider<>'rules' AND json_extract(evidence,'$.markers.source')='refetch' AND json_extract(evidence,'$.markers.version')<?))
        ORDER BY id LIMIT ?""", (markers.VERSION, limit)).fetchall()

def run(db, fetch, limit, seconds, save):
    """Fill in markers for up to `limit` observations; returns (done, deferred)."""
    deadline = time.monotonic() + seconds
    pages, done, deferred = {}, 0, 0
    for row in pending(db, limit):
        if time.monotonic() > deadline:
            print("Time budget reached; remaining observations stay queued", flush=True)
            break
        # Older model reasons are free text with no section names; they give no cited_sections rather than an empty list.
        url, cited = row["release_url"], None if row["provider"] == "rules" else markers.cited_sections(row["reason"]) or None
        try:
            if url not in pages:
                pages[url] = fetch(url)
            found = markers.compute(pages[url], "refetch", cited)
        except bot.RateLimited as e:
            print("Rate limited; stopping:", e, flush=True)
            break
        except Exception as e:
            if not REMOVED.search(str(e)):
                deferred += 1
                print("Marker backfill deferred", url, str(e)[:200], flush=True)
                continue
            found = markers.unavailable("refetch", str(e))
        with db:
            db.execute("UPDATE classification_observations SET evidence=? WHERE id=?",
                       (markers.attach(row["evidence"], found), row["id"]))
        done += 1
        save()
    return done, deferred

def main():
    limit = bot.env_limit("MAX_CLASSIFICATIONS", 15, bot.MAX_CLASSIFICATIONS_LIMIT)
    seconds = bot.env_limit("TIME_BUDGET_SECONDS", 600, 2400)
    push = bot.flag("CHECKPOINT_GIT")
    db = storage.connect(bot.DB)
    done, deferred = run(db, bot.page_data, limit, seconds, lambda: storage.checkpoint(db, bot.DB, push))
    left = len(pending(db, -1))
    print(f"Markers added {done}, deferred {deferred}, left {left}", flush=True)
    storage.checkpoint(db, bot.DB, push)

if __name__ == "__main__":
    main()
