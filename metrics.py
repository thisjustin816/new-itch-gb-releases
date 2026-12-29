"""Rolling 90-day figures for the review report and the README: what each feed finds and how the bot decided."""
import time

import classifier

WINDOW_DAYS = 90
FEW = 10

def release_answers(db, verdicts, since):
    """{url: row} for releases first seen since the cutoff that have an answer.

    The answer is the owner's override if there is one, then a deleted post (no), then the classifier's
    decision for posted, accepted and rejected releases, or for an archived release its classifier
    observation. Pending releases and archived releases with neither an override nor an observation have
    no answer and are left out. `proof` marks a yes from a rule that found a
    Game Boy file, emulator or hardware; a yes from the "Made with" field is not proof.
    """
    out = {}
    for r in db.execute("""SELECT r.url,r.status,r.first_seen,r.ai_assisted,d.verdict,
            (SELECT 1 FROM deleted_posts p WHERE p.release_url=r.url LIMIT 1) AS deleted,
            (SELECT provider||'|'||verdict||'|'||reason FROM classification_observations o
               WHERE o.release_url=r.url AND o.provider<>'override'
               AND CASE WHEN json_valid(o.evidence)
                        THEN COALESCE(json_extract(o.evidence,'$.review_required'),0)=0 ELSE 1 END ORDER BY o.id DESC LIMIT 1) AS observed
            FROM releases r LEFT JOIN decisions d ON d.release_url=r.url WHERE r.first_seen>=?""", (since,)):
        url = r["url"]
        if url in verdicts:
            answer = verdicts[url]
        elif r["deleted"]:
            answer = False
        elif r["status"] in ("posted", "accepted", "rejected") and r["verdict"] is not None:
            answer = bool(r["verdict"])
        elif r["status"] == "archived" and r["observed"]:
            answer = r["observed"].split("|", 2)[1] == "1"
        else:
            continue
        provider, classified, reason = (r["observed"] or "||").split("|", 2)
        out[url] = dict(answer=answer, status=r["status"], ai=bool(r["ai_assisted"]), provider=provider,
                        corrected=bool(provider) and answer != (classified == "1"),
                        proof=provider == "rules" and classified == "1" and not reason.startswith("Made with"))
    return out

def feed_class(feed):
    """Tier of the page tag a feed searches for: strict, trusted or neutral."""
    slug = feed.rsplit("/", 1)[-1].removesuffix(".xml")
    key = classifier.tag_key(slug.removeprefix("tag-").removeprefix("made-with-"))
    return "strict" if key in classifier.STRICT_TAGS else "trusted" if key in classifier.TRUSTED_TAGS else "neutral"

def feed_rows(db, verdicts, now=None, days=WINDOW_DAYS):
    """One row per feed over the rolling window, lowest yes share first, feeds with no answers last."""
    now = int(time.time()) if now is None else now
    known = release_answers(db, verdicts, now - days * 86400)
    rows = []
    for (feed,) in db.execute("SELECT url FROM feeds ORDER BY url").fetchall():
        mine = [known[r[0]] for r in db.execute("SELECT release_url FROM release_feeds WHERE feed_url=?", (feed,)) if r[0] in known]
        decided = len(mine)
        rows.append(dict(feed=feed, tag=feed.rsplit("/", 1)[-1].removesuffix(".xml"), cls=feed_class(feed), decided=decided,
                         yes=sum(m["answer"] for m in mine), proof=sum(m["proof"] for m in mine),
                         corrections=sum(m["corrected"] for m in mine)))
    return sorted(rows, key=lambda r: (r["decided"] == 0, r["yes"] / r["decided"] if r["decided"] else 0, r["tag"]))

def share(part, whole):
    """A percentage, "few" when too few games to mean anything, "none" when there are none."""
    if not whole:
        return "none"
    return "few" if whole < FEW else f"{part / whole:.0%}"

def feed_table(rows):
    """Markdown table lines for feed_rows."""
    lines = ["| Feed tag | Class | Decided | Yes | Yes share | Proof share | Corrections |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f'| {r["tag"]} | {r["cls"]} | {r["decided"]} | {r["yes"]} | {share(r["yes"], r["decided"])} | '
                     f'{share(r["proof"], r["decided"])} | {r["corrections"]} |')
    return lines

def summary(db, verdicts, now=None, days=WINDOW_DAYS):
    """Headline figures for games the bot classified over the rolling window.

    Archived games were never classified and carry no answer, so they are not counted. AI-assisted is
    the developer's disclosure on the itch page.
    """
    now = int(time.time()) if now is None else now
    known = release_answers(db, verdicts, now - days * 86400)
    yes = [k for k in known.values() if k["answer"]]
    return dict(decided=len(known), yes=len(yes), no=len(known) - len(yes),
                posted=sum(k["status"] == "posted" for k in yes), ai=sum(k["ai"] for k in yes),
                by_rules=sum(k["provider"] == "rules" for k in known.values()),
                corrections=sum(k["corrected"] for k in known.values()))

def top_feed(rows):
    """The feed with the most Game Boy games, or None."""
    best = max(rows, key=lambda r: r["yes"], default=None)
    return best if best and best["yes"] else None
