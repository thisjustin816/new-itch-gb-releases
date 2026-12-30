"""Durable SQLite queue; no external storage service."""
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

# itch RSS <title> appends "[price] [genre] [platform]..."; <plainTitle> does not.
LISTING_SUFFIX = re.compile(r"\s+\[(?:Free|Name your own price|[^\[\]]*\d[^\[\]]*)\](?:\s+\[[^\[\]]*\])*$")
SCHEMA_VERSION = 11
RECHECK_WINDOW_SECONDS = 30 * 86400
RECHECK_INTERVAL_SECONDS = 86400
RECHECK_PROBES = 3

def canonical(url):
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower()
    path = p.path.rstrip("/")
    if p.scheme not in ("https", "http") or p.username or p.password or p.port not in (None, 443, 80):
        raise ValueError("Invalid game URL")
    if not host.endswith(".itch.io") or host == "www.itch.io" or not path or "/" in path[1:]:
        raise ValueError("Not an itch game URL")
    return "https://" + host + path

TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"
TID_EPOCH_US = 1_704_067_200_000_000  # 2024-01-01T00:00:00Z, always in the past

def record_key(url):
    # app.bsky.feed.post declares TID record keys. Derive a valid, past-dated TID from the
    # canonical URL alone, so a post survives a lost database checkpoint and is found again.
    digest = int.from_bytes(hashlib.sha256(canonical(url).encode()).digest()[:8], "big")
    value = (TID_EPOCH_US + (digest >> 20) % (1 << 44)) << 10 | (digest & 0x3FF)
    return "".join(TID_ALPHABET[(value >> shift) & 31] for shift in range(60, -1, -5))

def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=DELETE")
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        db.close()
        raise RuntimeError("Database failed integrity check; restore the last good checkpoint")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        db.close()
        raise RuntimeError("Database schema newer than application")
    if version == 0:
        db.executescript("""
        BEGIN;
        CREATE TABLE IF NOT EXISTS feeds (
            url TEXT PRIMARY KEY, etag TEXT, modified TEXT, last_success INTEGER,
            last_error TEXT
        );
        CREATE TABLE IF NOT EXISTS releases (
            url TEXT PRIMARY KEY, title TEXT NOT NULL, published INTEGER,
            first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
            excerpt TEXT NOT NULL DEFAULT '', rss_image TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
              CHECK(status IN ('pending','accepted','rejected','posted','archived')),
            retries INTEGER NOT NULL DEFAULT 0, next_retry INTEGER NOT NULL DEFAULT 0,
            image_url TEXT, ai_assisted INTEGER NOT NULL DEFAULT 0,
            rom INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS release_feeds (
            release_url TEXT REFERENCES releases(url), feed_url TEXT REFERENCES feeds(url),
            PRIMARY KEY(release_url,feed_url)
        );
        CREATE TABLE IF NOT EXISTS decisions (
            release_url TEXT PRIMARY KEY REFERENCES releases(url),
            verdict INTEGER NOT NULL, reason TEXT NOT NULL,
            provider TEXT NOT NULL, content_hash TEXT, decided_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS posts (
            release_url TEXT PRIMARY KEY REFERENCES releases(url),
            uri TEXT UNIQUE NOT NULL, cid TEXT, posted_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY, release_url TEXT REFERENCES releases(url),
            stage TEXT NOT NULL, error TEXT NOT NULL, attempted_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS release_queue ON releases(status,next_retry,published);
        PRAGMA user_version=1;
        COMMIT;
        """)
    if version < 2:
        db.executescript("BEGIN; ALTER TABLE releases ADD COLUMN needs_model INTEGER NOT NULL DEFAULT 0; PRAGMA user_version=2; COMMIT;")
    if version < 3:
        db.executescript("""
        BEGIN;
        CREATE TABLE IF NOT EXISTS classification_observations (
            id INTEGER PRIMARY KEY,
            release_url TEXT NOT NULL REFERENCES releases(url),
            verdict INTEGER NOT NULL CHECK(verdict IN (0,1)),
            reason TEXT NOT NULL, provider TEXT NOT NULL,
            content_hash TEXT, prompt_hash TEXT, evidence TEXT,
            decided_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS observation_release ON classification_observations(release_url,id);
        INSERT INTO classification_observations(release_url,verdict,reason,provider,content_hash,decided_at)
            SELECT release_url,verdict,reason,provider,content_hash,decided_at FROM decisions WHERE provider<>'override';
        PRAGMA user_version=3;
        COMMIT;
        """)
    if version < 4:
        db.commit()
        db.isolation_level = None
        try:
            db.execute("BEGIN")
            # Feeds read before skipped items were recorded get one more baseline read.
            db.execute("ALTER TABLE feeds ADD COLUMN baselined INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS baseline_skipped (
                url TEXT PRIMARY KEY, feed_url TEXT NOT NULL, published INTEGER, skipped_at INTEGER NOT NULL)""")
            # Titles stored from <title> before <plainTitle> was read lose the listing suffix once.
            for url, title in db.execute("SELECT url,title FROM releases WHERE status NOT IN ('posted','archived')").fetchall():
                plain = LISTING_SUFFIX.sub("", title).strip()
                if plain and plain != title:
                    db.execute("UPDATE releases SET title=? WHERE url=?", (plain, url))
            db.execute("PRAGMA user_version=4")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            db.close()
            raise
        db.isolation_level = ""
    if version < 5:
        # Clearing HTTP validators makes the next scan read every feed in full and fill in listing tags.
        db.executescript("""BEGIN;
        ALTER TABLE releases ADD COLUMN listing TEXT NOT NULL DEFAULT '';
        UPDATE feeds SET etag=NULL,modified=NULL;
        PRAGMA user_version=5;
        COMMIT;""")
    if version < 6:
        db.executescript("""BEGIN;
        CREATE TABLE IF NOT EXISTS deleted_posts (
            uri TEXT PRIMARY KEY, release_url TEXT NOT NULL REFERENCES releases(url),
            deleted_at INTEGER NOT NULL, outcome TEXT NOT NULL CHECK(outcome IN ('deleted','already_gone')));
        PRAGMA user_version=6;
        COMMIT;""")
    if version < 7:
        # The verbatim itch feed item, kept for feed.xml. Clearing HTTP validators makes the next
        # scan read every feed in full and fill it in for games still listed.
        db.executescript("""BEGIN;
        ALTER TABLE releases ADD COLUMN raw_item TEXT;
        UPDATE feeds SET etag=NULL,modified=NULL;
        PRAGMA user_version=7;
        COMMIT;""")
    if version < 8:
        db.executescript("""BEGIN;
        ALTER TABLE feeds ADD COLUMN tracked_at INTEGER;
        ALTER TABLE feeds ADD COLUMN last_result TEXT;
        CREATE TABLE scan_health (
            id INTEGER PRIMARY KEY CHECK(id=1), recorded_at INTEGER NOT NULL,
            status TEXT NOT NULL, feeds_ok INTEGER NOT NULL, feeds_failed INTEGER NOT NULL,
            feeds_skipped INTEGER NOT NULL, feeds_stale INTEGER NOT NULL, feeds_unseen INTEGER NOT NULL,
            pending_rules INTEGER NOT NULL, pending_model INTEGER NOT NULL, accepted INTEGER NOT NULL,
            oldest_pending_seconds INTEGER
        );
        PRAGMA user_version=8;
        COMMIT;""")
    if version < 9:
        db.executescript("""BEGIN;
        ALTER TABLE releases ADD COLUMN recheck_probes INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE releases ADD COLUMN recheck_after INTEGER NOT NULL DEFAULT 0;
        PRAGMA user_version=9;
        COMMIT;""")
    if version < 10:
        db.executescript("""BEGIN;
        ALTER TABLE releases ADD COLUMN artwork_urls TEXT;
        ALTER TABLE releases ADD COLUMN artwork_retries INTEGER NOT NULL DEFAULT 0;
        PRAGMA user_version=10;
        COMMIT;""")
    if version < 11:
        db.executescript("""BEGIN;
        ALTER TABLE feeds ADD COLUMN last_attempt INTEGER;
        PRAGMA user_version=11;
        COMMIT;""")
    return db

def archive_verified(db):
    # The backfill workflow records a completed public-history import; never publish without it.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_backfill'").fetchone():
        return False
    return bool(db.execute("SELECT 1 FROM archive_backfill WHERE total_union>0").fetchone())

def discover(db, feed, items, etag=None, modified=None, bootstrap_days=90, now=None):
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR IGNORE INTO feeds(url) VALUES (?)", (feed,))
        baseline = not db.execute("SELECT baselined FROM feeds WHERE url=?", (feed,)).fetchone()[0]
        cutoff = now - bootstrap_days*86400
        count = 0
        for item in items:
            url = canonical(item["url"])
            existing = db.execute("SELECT 1 FROM releases WHERE url=?", (url,)).fetchone()
            if not existing and db.execute("SELECT 1 FROM baseline_skipped WHERE url=?", (url,)).fetchone():
                continue
            # itch dates a game from page creation, so a game made public today can carry an old
            # date. Age only decides the initial backlog; any URL first seen later is new.
            if baseline and not existing and item.get("published") and item["published"] < cutoff:
                db.execute("INSERT OR IGNORE INTO baseline_skipped VALUES (?,?,?,?)",
                           (url, feed, item["published"], now))
                continue
            db.execute("""INSERT INTO releases(url,title,listing,published,first_seen,last_seen,excerpt,rss_image,raw_item)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
            last_seen=excluded.last_seen,
            title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE releases.title END,
            listing=CASE WHEN excluded.title<>'' THEN excluded.listing ELSE releases.listing END,
            published=COALESCE(releases.published,excluded.published),
            excerpt=CASE WHEN excluded.excerpt<>'' THEN excluded.excerpt ELSE releases.excerpt END,
            rss_image=COALESCE(excluded.rss_image,releases.rss_image),
            raw_item=COALESCE(excluded.raw_item,releases.raw_item)""",
            (url,item["title"],item.get("listing",""),item.get("published"),now,now,item.get("excerpt",""),item.get("image"),item.get("raw")))
            db.execute("INSERT OR IGNORE INTO release_feeds VALUES (?,?)", (url,feed))
            count += int(not existing)
        db.execute("UPDATE feeds SET etag=?,modified=?,last_success=?,baselined=1,last_error=NULL,last_result='ok' WHERE url=?",
                   (etag,modified,now,feed))
    return count

def decision(db,url,verdict,reason,provider,content_hash=None,image=None,ai=False,rom=False,evidence=None,prompt_hash=None,artwork=None):
    with db:
        if provider != "override":
            db.execute("""INSERT INTO classification_observations(release_url,verdict,reason,provider,content_hash,prompt_hash,evidence,decided_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (url,int(verdict),reason[:1000],provider,content_hash,prompt_hash,evidence,int(time.time())))
        db.execute("""INSERT INTO decisions VALUES (?,?,?,?,?,?)
            ON CONFLICT(release_url) DO UPDATE SET verdict=excluded.verdict,reason=excluded.reason,
            provider=excluded.provider,content_hash=excluded.content_hash,decided_at=excluded.decided_at""",
            (url,int(verdict),reason[:1000],provider,content_hash,int(time.time())))
        db.execute("""UPDATE releases SET status=?,retries=0,next_retry=0,artwork_retries=0,
            image_url=COALESCE(?,image_url),artwork_urls=COALESCE(?,artwork_urls),ai_assisted=?,rom=?,needs_model=0 WHERE url=?""",
            ("accepted" if verdict else "rejected",image,None if artwork is None else json.dumps(artwork),int(ai),int(rom),url))

def observe(db,url,verdict,reason,provider,content_hash,ai,evidence=None,prompt_hash=None):
    """Record what the classifier thinks of an archived game. Its status, decision and posts stay as they are."""
    with db:
        db.execute("""INSERT INTO classification_observations(release_url,verdict,reason,provider,content_hash,prompt_hash,evidence,decided_at)
            VALUES (?,?,?,?,?,?,?,?)""",(url,int(verdict),reason[:1000],provider,content_hash,prompt_hash,evidence,int(time.time())))
        db.execute("UPDATE releases SET ai_assisted=?,needs_model=0,retries=0,next_retry=0 WHERE url=?",(int(ai),url))

def observe_recheck_candidate(db,url,reason,provider,content_hash,evidence,prompt_hash):
    """Keep a suggested yes in the audit history while leaving the rejection in force."""
    with db:
        db.execute("""INSERT INTO classification_observations(release_url,verdict,reason,provider,
            content_hash,prompt_hash,evidence,decided_at)
            SELECT ?,1,?,?,?,?,?,? WHERE NOT EXISTS (
                SELECT 1 FROM classification_observations WHERE id=(
                    SELECT max(id) FROM classification_observations WHERE release_url=?)
                AND verdict=1 AND provider=? AND content_hash=? AND evidence=?)""",
            (url,reason[:1000],provider,content_hash,prompt_hash,evidence,int(time.time()),
             url,provider,content_hash,evidence))
        db.execute("UPDATE releases SET needs_model=0,retries=0,next_retry=0 WHERE url=?",(url,))

def finish_unchanged_recheck(db,url):
    """Withdraw a stale suggestion when the page returns to its rejected snapshot."""
    with db:
        db.execute("""INSERT INTO classification_observations(release_url,verdict,reason,provider,
            content_hash,prompt_hash,evidence,decided_at)
            SELECT d.release_url,d.verdict,d.reason,d.provider,d.content_hash,o.prompt_hash,
                   json_set(COALESCE(o.evidence,'{}'),'$.review_withdrawn',json('true')),?
            FROM decisions d
            LEFT JOIN classification_observations o ON o.id=(
                SELECT max(prior.id) FROM classification_observations prior WHERE prior.release_url=d.release_url
                  AND prior.verdict=d.verdict AND prior.provider=d.provider AND prior.content_hash=d.content_hash)
            WHERE d.release_url=? AND d.verdict=0 AND (
                SELECT json_extract(latest.evidence,'$.review_required') FROM classification_observations latest
                WHERE latest.release_url=d.release_url ORDER BY latest.id DESC LIMIT 1)=1""",
            (int(time.time()),url))
        db.execute("UPDATE releases SET needs_model=0,retries=0,next_retry=0 WHERE url=?",(url,))

def fail(db,url,stage,error,count=True):
    """Back off the failure, keeping the artwork retry count independent of publish errors."""
    column="artwork_retries" if stage=="artwork" else "retries"
    with db:
        retries=db.execute(f"SELECT {column} FROM releases WHERE url=?",(url,)).fetchone()[0]+int(count)
        now=int(time.time())
        db.execute(f"UPDATE releases SET {column}=?,next_retry=? WHERE url=?",
                   (retries,now+min(86400,300*2**min(max(retries-1,0),10)),url))
        db.execute("INSERT INTO attempts(release_url,stage,error,attempted_at) VALUES (?,?,?,?)",
                   (url,stage,str(error)[:500],now))
    return retries

def recheck_candidates(db, overrides, needs_model, limit):
    """Find recent automated rejections. A decision stays rejected while being examined."""
    if not limit:
        return []
    now = int(time.time())
    candidates = db.execute("""SELECT r.*,d.content_hash AS previous_hash,o.evidence AS previous_evidence
        FROM releases r JOIN decisions d ON d.release_url=r.url
        LEFT JOIN classification_observations o ON o.id=(
            SELECT max(o2.id) FROM classification_observations o2
            WHERE o2.release_url=r.url AND o2.verdict=d.verdict AND o2.provider=d.provider
            AND o2.content_hash=d.content_hash)
        WHERE r.status='rejected' AND d.verdict=0 AND d.content_hash IS NOT NULL
        AND d.provider NOT IN ('override','publish-failure') AND r.first_seen>=?
        AND r.needs_model=? AND r.next_retry<=?
        AND (? OR (r.recheck_after<=? AND r.recheck_probes<?))
        AND r.url NOT IN (SELECT release_url FROM posts)
        AND r.url NOT IN (SELECT release_url FROM deleted_posts)
        ORDER BY r.recheck_probes,
            CASE WHEN json_valid(o.evidence)
                 THEN COALESCE(json_array_length(o.evidence,'$.download_listing'),1)=0 ELSE 0 END DESC,
            r.first_seen DESC,r.url""",
        (now-RECHECK_WINDOW_SECONDS,int(needs_model),now,int(needs_model),now,RECHECK_PROBES))
    eligible=[]
    for row in candidates:
        if row["url"] not in overrides and not post_uris(db,row["url"]):
            eligible.append(row)
            if len(eligible)==limit:
                break
    return eligible

def record_recheck(db,url):
    with db:
        db.execute("UPDATE releases SET recheck_probes=recheck_probes+1,recheck_after=? WHERE url=?",
                   (int(time.time())+RECHECK_INTERVAL_SECONDS,url))

def finish_removed_recheck(db,url,error):
    """Retire an optional probe when itch confirms that its page is gone."""
    with db:
        db.execute("UPDATE releases SET recheck_probes=?,needs_model=0,retries=0,next_retry=0 WHERE url=?",
                   (RECHECK_PROBES,url))
        db.execute("INSERT INTO attempts(release_url,stage,error,attempted_at) VALUES (?,?,?,?)",
                   (url,"recheck",str(error),int(time.time())))

def hold(db,url,error):
    # A held release is rejected until config/overrides.json marks it true, which requeues it.
    with db:
        db.execute("""UPDATE decisions SET verdict=0,reason=?,provider='publish-failure',decided_at=?
            WHERE release_url=?""",("Held after repeated publish failures: "+str(error)[:400],int(time.time()),url))
        db.execute("UPDATE releases SET status='rejected',next_retry=0 WHERE url=?",(url,))

def posted(db,url,uri,cid):
    with db:
        db.execute("INSERT OR REPLACE INTO posts VALUES (?,?,?,?)",(url,uri,cid,int(time.time())))
        db.execute("UPDATE releases SET status='posted',retries=0,artwork_retries=0,next_retry=0 WHERE url=?",(url,))
        # A repost reuses the record key, so a deletion logged for the same URI would hide the live post from a later override.
        db.execute("DELETE FROM deleted_posts WHERE release_url=? OR uri=?",(url,uri))

def posted_with_same_slug(db,url):
    """Other addresses with this game's page name that already have a post. Different games can share a name."""
    slug="/"+url.rsplit("/",1)[1]
    rows=db.execute("SELECT url FROM releases WHERE status IN ('posted','archived') AND url<>? ORDER BY url",(url,)).fetchall()
    return [r[0] for r in rows if r[0].endswith(slug) and live_post_uris(db,r[0])]

def posted_same_page(db,url):
    """Other addresses of this game's page that already have a post, latest seen first.

    A creator can change a page's name in its address. itch keeps the page's creation time, to the
    second, so one creator's two addresses with the same feed date are one page. Dates filled in from
    a game page can be whole days, so only games with a feed item are compared.
    """
    host=url.rsplit("/",1)[0]+"/"
    rows=db.execute("""SELECT o.url FROM releases o JOIN releases n ON n.published=o.published
        WHERE n.url=? AND o.url<>n.url AND substr(o.url,1,?)=? AND o.status IN ('posted','archived')
        AND o.raw_item IS NOT NULL AND n.raw_item IS NOT NULL ORDER BY o.last_seen DESC,o.url""",(url,len(host),host)).fetchall()
    return [r[0] for r in rows if live_post_uris(db,r[0])]

def excluded_rename_candidates(db,url,overrides):
    """Earlier exclusions and whether the established same-creator/feed-date match applies."""
    host,slug=url.rsplit("/",1)
    excluded={row[0] for row in db.execute("""SELECT release_url FROM deleted_posts UNION
        SELECT release_url FROM decisions WHERE provider='moved-excluded'""")}
    excluded.update(earlier for earlier,allowed in overrides.items() if not allowed)
    candidates={earlier:False for earlier in excluded if earlier!=url and earlier.endswith("/"+slug)}
    rows=db.execute("""SELECT o.url,o.status,
           (substr(o.url,1,length(?))=? AND o.published=n.published
            AND o.raw_item IS NOT NULL AND n.raw_item IS NOT NULL) AS same_page
        FROM releases o JOIN releases n ON n.url=?
        WHERE o.url<>n.url AND (o.published=n.published OR substr(o.url,-length(?))=?)""",
        (host+"/",host+"/",url,"/"+slug,"/"+slug))
    for earlier,status,same_page in rows:
        if not same_page and not earlier.endswith("/"+slug):
            continue
        if earlier in excluded or (status=="archived" and post_uris(db,earlier) and not live_post_uris(db,earlier)):
            candidates[earlier]=bool(same_page)
    return sorted(candidates.items(),key=lambda item:(not item[1],item[0]))

def mark_excluded_move(db,url,earlier):
    with db:
        db.execute("""UPDATE decisions SET verdict=0,reason=?,provider='moved-excluded',
            content_hash=NULL,decided_at=? WHERE release_url=?""",
            ("Earlier address was excluded: "+earlier,int(time.time()),url))
        db.execute("UPDATE releases SET status='rejected',needs_model=0,retries=0,next_retry=0 WHERE url=?",(url,))

def mark_moved(db,url,earlier):
    """Archive a game already posted at an earlier address and link that post, so a false override here deletes it."""
    with db:
        if _has_table(db,"historical_posts"):
            db.executemany("INSERT OR IGNORE INTO historical_posts(release_url,uri) VALUES (?,?)",[(url,u) for u in live_post_uris(db,earlier)])
        db.execute("UPDATE releases SET status='archived',retries=0,next_retry=0 WHERE url=?",(url,))

def commit_file(path,message):
    """Commit one file to main with a plain push; nothing happens when it has no changes."""
    commit_files([path],message)

def commit_files(paths,message):
    """Checkpoint related generated files in one push, excluding unrelated staged changes."""
    files=[str(path) for path in paths]
    if not files:
        return
    subprocess.run(["git","add","--",*files],check=True)
    rc=subprocess.run(["git","diff","--cached","--quiet","--",*files]).returncode
    if rc==0:
        return
    if rc!=1:
        raise RuntimeError("git diff failed")
    subprocess.run(["git","commit","-m",message,"--",*files],check=True)
    subprocess.run(["git","push","origin","HEAD:main"],check=True)

def checkpoint(db,path,push=False):
    db.commit()
    if push:
        commit_file(path,"Checkpoint release database")

def verify_checkpoint():
    """Require the local checkout to match main before external writes."""
    local = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    remote = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"], text=True
    ).split()
    if not remote or local != remote[0]:
        raise RuntimeError("Database checkpoint cannot be verified against origin/main")

NOTE_LIMIT = 200

class _Pairs(list):
    """JSON object as an ordered list of pairs, so duplicate keys stay visible."""

def load_overrides(text):
    """Parse config/overrides.json into (verdicts, notes, problems).

    A value is true, false, or {"verdict": bool, "note": str}. Bad entries are skipped and described
    in problems so one typo cannot stop a scan; text that is not a JSON object raises.
    """
    pairs = json.loads(text, object_pairs_hook=_Pairs)
    if not isinstance(pairs, _Pairs):
        raise ValueError("Overrides must be a JSON object")
    verdicts, notes, problems, conflicts = {}, {}, [], set()
    for key, value in pairs:
        try:
            url = canonical(key)
        except ValueError:
            problems.append("Skipped an entry with an invalid game URL: " + str(key)[:120])
            continue
        note = ""
        if isinstance(value, _Pairs):
            fields = dict(value)
            if set(fields) - {"verdict", "note"} or type(fields.get("verdict")) is not bool:
                problems.append("Skipped " + url + ": use true, false, or {\"verdict\": true or false, \"note\": text}")
                continue
            note = fields.get("note", "")
            if not isinstance(note, str) or len(note) > NOTE_LIMIT:
                problems.append("Skipped " + url + ": the note must be text of at most " + str(NOTE_LIMIT) + " characters")
                continue
            value = fields["verdict"]
        if type(value) is not bool:
            problems.append("Skipped " + url + ": the value must be true, false, or an object with a verdict")
            continue
        if url in verdicts and verdicts[url] != value:
            conflicts.add(url)
        verdicts.setdefault(url, value)
        notes.setdefault(url, note)
    for url in sorted(conflicts):
        del verdicts[url], notes[url]
        problems.append("Skipped " + url + ": it is listed twice with different verdicts")
    return verdicts, notes, problems

def add_requested(db, url, now=None):
    """Queue a game the owner marked true that no feed has shown; the page fills in its title and date."""
    now = int(time.time()) if now is None else now
    with db:
        cur = db.execute("INSERT OR IGNORE INTO releases(url,title,first_seen,last_seen) VALUES (?,?,?,?)",
                         (url, url, now, now))
    return bool(cur.rowcount)

def _has_table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

def post_uris(db, url):
    """Every Bluesky post recorded for a game, by this bot or by the earlier archive import."""
    uris = [r[0] for r in db.execute("SELECT uri FROM posts WHERE release_url=?", (url,))]
    if _has_table(db, "historical_posts"):
        uris += [r[0] for r in db.execute("SELECT uri FROM historical_posts WHERE release_url=? ORDER BY uri", (url,))]
    return list(dict.fromkeys(uris))

def live_post_uris(db,url):
    """A deletion tombstones a URI even when another address links that same post."""
    return [uri for uri in post_uris(db,url) if not db.execute(
        "SELECT 1 FROM deleted_posts WHERE uri=?",(uri,)).fetchone()]

def pending_deletions(db, verdicts, now=None):
    """(game, uri) pairs for posted or archived games marked false whose posts still exist."""
    now = int(time.time()) if now is None else now
    out = []
    for url, verdict in verdicts.items():
        if verdict:
            continue
        row = db.execute("SELECT status,next_retry FROM releases WHERE url=?", (url,)).fetchone()
        if not row or row["status"] not in ("posted", "archived") or row["next_retry"] > now:
            continue
        done = {r[0] for r in db.execute("SELECT uri FROM deleted_posts WHERE release_url=?", (url,))}
        out += [(url, uri) for uri in post_uris(db, url) if uri not in done]
    return out

def record_deletion(db, url, uri, outcome, now=None):
    """Log one removed post; once every post of the game is gone, record the override decision."""
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR REPLACE INTO deleted_posts VALUES (?,?,?,?)", (uri, url, now, outcome))
        done = {r[0] for r in db.execute("SELECT uri FROM deleted_posts WHERE release_url=?", (url,))}
        if all(u in done for u in post_uris(db, url)):
            status = db.execute("SELECT status FROM releases WHERE url=?", (url,)).fetchone()[0]
            decision(db, url, False, "Manual override: post deleted", "override")
            if status == "archived":
                db.execute("UPDATE releases SET status='archived' WHERE url=?", (url,))
