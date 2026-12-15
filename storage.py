"""Durable SQLite queue; no external storage service."""
import hashlib
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

def canonical(url):
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower()
    path = p.path.rstrip("/")
    if p.scheme not in ("https", "http") or p.username or p.password or p.port not in (None, 443, 80):
        raise ValueError("Invalid game URL")
    if not host.endswith(".itch.io") or host == "www.itch.io" or not path or "/" in path[1:]:
        raise ValueError("Not an itch game URL")
    return "https://" + host + path

def record_key(url):
    return "itch-" + hashlib.sha256(canonical(url).encode()).hexdigest()

def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=DELETE")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > 3:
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
    return db

def discover(db, feed, items, etag=None, modified=None, bootstrap_days=90, now=None):
    now = int(time.time()) if now is None else now
    with db:
        db.execute("INSERT OR IGNORE INTO feeds(url) VALUES (?)", (feed,))
        first = db.execute("SELECT last_success FROM feeds WHERE url=?", (feed,)).fetchone()[0] is None
        count = 0
        for item in items:
            url = canonical(item["url"])
            existing = db.execute("SELECT 1 FROM releases WHERE url=?", (url,)).fetchone()
            if first and not existing and item.get("published") and item["published"] < now-bootstrap_days*86400:
                continue
            db.execute("""INSERT INTO releases(url,title,published,first_seen,last_seen,excerpt,rss_image)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
            last_seen=excluded.last_seen,
            title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE releases.title END,
            published=COALESCE(releases.published,excluded.published),
            excerpt=CASE WHEN excluded.excerpt<>'' THEN excluded.excerpt ELSE releases.excerpt END,
            rss_image=COALESCE(excluded.rss_image,releases.rss_image)""",
            (url,item["title"],item.get("published"),now,now,item.get("excerpt",""),item.get("image")))
            db.execute("INSERT OR IGNORE INTO release_feeds VALUES (?,?)", (url,feed))
            count += int(not existing)
        db.execute("UPDATE feeds SET etag=?,modified=?,last_success=?,last_error=NULL WHERE url=?",
                   (etag,modified,now,feed))
    return count

def archive(db, urls):
    now = int(time.time())
    with db:
        for raw in urls:
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            url = canonical(raw)
            db.execute("""INSERT INTO releases(url,title,first_seen,last_seen,status)
                VALUES(?,?,?,?,'archived') ON CONFLICT(url) DO UPDATE SET status='archived'
                WHERE releases.status NOT IN ('posted','archived')""",(url,url,now,now))

def decision(db,url,verdict,reason,provider,content_hash=None,image=None,ai=False,rom=False,evidence=None,prompt_hash=None):
    with db:
        if provider != "override":
            db.execute("""INSERT INTO classification_observations(release_url,verdict,reason,provider,content_hash,prompt_hash,evidence,decided_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (url,int(verdict),reason[:1000],provider,content_hash,prompt_hash,evidence,int(time.time())))
        db.execute("""INSERT INTO decisions VALUES (?,?,?,?,?,?)
            ON CONFLICT(release_url) DO UPDATE SET verdict=excluded.verdict,reason=excluded.reason,
            provider=excluded.provider,content_hash=excluded.content_hash,decided_at=excluded.decided_at""",
            (url,int(verdict),reason[:1000],provider,content_hash,int(time.time())))
        db.execute("""UPDATE releases SET status=?,retries=0,next_retry=0,
            image_url=COALESCE(?,image_url),ai_assisted=?,rom=?,needs_model=0 WHERE url=?""",
            ("accepted" if verdict else "rejected",image,int(ai),int(rom),url))

def fail(db,url,stage,error):
    with db:
        retries=db.execute("SELECT retries FROM releases WHERE url=?",(url,)).fetchone()[0]+1
        now=int(time.time())
        db.execute("UPDATE releases SET retries=?,next_retry=? WHERE url=?",
                   (retries,now+min(86400,300*2**min(retries-1,10)),url))
        db.execute("INSERT INTO attempts(release_url,stage,error,attempted_at) VALUES (?,?,?,?)",
                   (url,stage,str(error)[:500],now))

def posted(db,url,uri,cid):
    with db:
        db.execute("INSERT OR REPLACE INTO posts VALUES (?,?,?,?)",(url,uri,cid,int(time.time())))
        db.execute("UPDATE releases SET status='posted',retries=0,next_retry=0 WHERE url=?",(url,))

def checkpoint(db,path,push=False):
    db.commit()
    if not push:
        return
    subprocess.run(["git","add","--",str(path)],check=True)
    rc=subprocess.run(["git","diff","--cached","--quiet"]).returncode
    if rc==0:
        return
    if rc!=1:
        raise RuntimeError("git diff failed")
    subprocess.run(["git","commit","-m","Checkpoint release database"],check=True)
    subprocess.run(["git","push","origin","HEAD:main"],check=True)
