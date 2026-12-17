"""Hit rates: how often a feed or page tag leads to a release that is really a Game Boy game."""
import json
import time

import storage

WINDOW_DAYS = 90

def answers(db, verdicts, since):
    """{url: (answer, first_seen, tags)} for releases first seen since the cutoff that have a known answer.

    The owner's override wins, then a deleted post (no), then the classifier's decision for posted,
    accepted and rejected releases. Pending releases and archived releases without an override have
    no answer and are left out.
    """
    out = {}
    for r in db.execute("""SELECT r.url,r.status,r.first_seen,d.verdict,
            (SELECT 1 FROM deleted_posts p WHERE p.release_url=r.url LIMIT 1) AS deleted,
            (SELECT evidence FROM classification_observations o WHERE o.release_url=r.url ORDER BY o.id DESC LIMIT 1) AS evidence
            FROM releases r LEFT JOIN decisions d ON d.release_url=r.url WHERE r.first_seen>=?""", (since,)):
        if r["url"] in verdicts:
            answer = verdicts[r["url"]]
        elif r["deleted"]:
            answer = False
        elif r["status"] in ("posted", "accepted", "rejected") and r["verdict"] is not None:
            answer = bool(r["verdict"])
        else:
            continue
        out[r["url"]] = (answer, r["first_seen"], page_tags(r["evidence"]))
    return out

def page_tags(evidence):
    if not evidence:
        return []
    tags = json.loads(evidence).get("metadata", {}).get("tags", "")
    return sorted({t.strip().lower() for t in tags.split(",") if t.strip()})

def feed_rates(db, verdicts, now=None, days=WINDOW_DAYS):
    """One row per feed, lowest hit rate first: feed, since, decided, yes, rate, labeled, pending."""
    now = int(time.time()) if now is None else now
    since = now - days * 86400
    known = answers(db, verdicts, since)
    rows = []
    for feed in [r[0] for r in db.execute("SELECT url FROM feeds ORDER BY url")]:
        urls = [r[0] for r in db.execute(
            "SELECT f.release_url FROM release_feeds f JOIN releases r ON r.url=f.release_url WHERE f.feed_url=? AND r.first_seen>=?", (feed, since))]
        yes = sum(known[u][0] for u in urls if u in known)
        decided = sum(u in known for u in urls)
        pending = sum(db.execute("SELECT status FROM releases WHERE url=?", (u,)).fetchone()[0] == "pending" for u in urls)
        rows.append(dict(feed=feed, decided=decided, yes=yes, rate=yes / decided if decided else None,
                         labeled=sum(u in verdicts for u in urls), pending=pending, items=len(urls)))
    return sorted(rows, key=lambda r: (r["rate"] is None, r["rate"] if r["rate"] is not None else 0, r["feed"]))

def tag_rates(db, verdicts, now=None, days=WINDOW_DAYS, minimum=3):
    """Per page tag, lowest hit rate first, for tags on at least `minimum` answered releases."""
    now = int(time.time()) if now is None else now
    stats = {}
    for answer, _, tags in answers(db, verdicts, now - days * 86400).values():
        for tag in tags:
            n, y = stats.get(tag, (0, 0))
            stats[tag] = (n + 1, y + answer)
    rows = [dict(tag=t, decided=n, yes=y, rate=y / n) for t, (n, y) in stats.items() if n >= minimum]
    return sorted(rows, key=lambda r: (r["rate"], -r["decided"], r["tag"]))

def wilson(successes, n, z=1.645):
    """Wilson score interval, 90% by default, as (lower, upper)."""
    if not n:
        return 0.0, 1.0
    p = successes / n
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return max(0.0, mid - half), min(1.0, mid + half)

def tag_precision(db, verdicts, strict, trusted, now=None, days=WINDOW_DAYS, minimum=10):
    """Per tag, over the rolling window: how often a classifier yes you labeled was right.

    Only releases first seen in the window with a label and a model yes count. A tag with fewer than
    `minimum` such releases is "not enough labels" and is never proposed for a tier. The result is advice;
    config/tag_trust.txt changes only by commit.
    """
    now = int(time.time()) if now is None else now
    stats = {}
    for url, (answer, _, tags) in answers(db, verdicts, now - days * 86400).items():
        if url not in verdicts:
            continue
        o = db.execute("SELECT provider,verdict FROM classification_observations WHERE release_url=? ORDER BY id DESC LIMIT 1", (url,)).fetchone()
        if not o or o["provider"] in ("rules", "override") or not o["verdict"]:
            continue
        for tag in tags:
            n, y = stats.get(tag, (0, 0))
            stats[tag] = (n + 1, y + answer)
    rows = []
    for tag, (n, y) in stats.items():
        key = "".join(ch for ch in tag if ch.isalnum())
        lo, hi = wilson(y, n)
        tier = "strict" if key in strict else "trusted" if key in trusted else "neutral"
        if n < minimum:
            proposal = "not enough labels"
        elif tier == "neutral" and lo < 0.80:
            proposal = "add to strict"
        elif tier == "neutral" and lo > 0.95:
            proposal = "add to trusted"
        elif tier == "strict" and hi > 0.90:
            proposal = "remove from strict"
        else:
            proposal = ""
        rows.append(dict(tag=tag, tier=tier, labeled=n, correct=y, low=lo, high=hi, proposal=proposal))
    return sorted(rows, key=lambda r: (r["proposal"] in ("", "not enough labels"), -r["labeled"], r["tag"]))
