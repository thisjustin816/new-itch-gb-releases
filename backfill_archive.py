"""Import the supplied Shortcut archive and every surviving public post of the bot."""
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import storage

ROOT=Path(__file__).resolve().parent
DB=ROOT/"state/releases.sqlite3"
ACCOUNT="gameboy-release.bsky.social"
COLLECTION="app.bsky.feed.post"
URL_PATTERN=re.compile(r"https?://[a-zA-Z0-9.-]+\.itch\.io/[^\s<>\"'\]\[()]+",re.I)

def record_urls(value):
    # Do not recursively follow quoted posts, replies, or arbitrary embed contents.
    urls=set()
    candidates=URL_PATTERN.findall(value.get("text",""))
    for facet in value.get("facets",[]):
        for feature in facet.get("features",[]):
            if feature.get("$type")=="app.bsky.richtext.facet#link":
                candidates.append(feature.get("uri",""))
    embed=value.get("embed") or {}
    if embed.get("$type")=="app.bsky.embed.external":
        candidates.append((embed.get("external") or {}).get("uri",""))
    elif embed.get("$type")=="app.bsky.embed.recordWithMedia":
        media=embed.get("media") or {}
        if media.get("$type")=="app.bsky.embed.external":
            candidates.append((media.get("external") or {}).get("uri",""))
    for candidate in candidates:
        try: urls.add(storage.canonical(candidate.rstrip(".,;!?")))
        except (ValueError,TypeError): continue
    return urls

def session():
    s=requests.Session()
    s.headers["User-Agent"]="GB-release-bot/archive-import"
    retry=Retry(total=5,backoff_factor=1,status_forcelist=(429,500,502,503,504),allowed_methods={"GET"})
    s.mount("https://",HTTPAdapter(max_retries=retry))
    return s

def get(s,url,params=None):
    r=s.get(url,params=params,timeout=(10,45),allow_redirects=False)
    if r.status_code!=200:
        raise RuntimeError("Public API returned HTTP "+str(r.status_code))
    return r.json()

def records(s,account):
    profile=get(s,"https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",{"actor":account})
    did=profile["did"]
    if profile["handle"].lower()!=account.lower() or not re.fullmatch(r"did:plc:[a-z2-7]{24}",did):
        raise RuntimeError("Account identity did not match expected Bluesky account")
    doc=get(s,"https://plc.directory/"+did)
    if doc.get("id")!=did or "at://"+account not in doc.get("alsoKnownAs",[]):
        raise RuntimeError("DID document does not confirm handle")
    endpoints=[x["serviceEndpoint"] for x in doc.get("service",[]) if x.get("id")=="#atproto_pds" or x.get("id")==did+"#atproto_pds"]
    if len(endpoints)!=1: raise RuntimeError("Expected exactly one PDS")
    p=urlsplit(endpoints[0])
    if p.scheme!="https" or p.username or p.password or not p.hostname or not p.hostname.endswith(".bsky.network") or p.port not in (None,443) or p.path not in ("","/") or p.query or p.fragment:
        raise RuntimeError("Unexpected Bluesky PDS endpoint")
    base="https://"+p.hostname
    print("Account",account,did,"profile post count",profile.get("postsCount"),"PDS",base,flush=True)
    cursor=None
    seen=set()
    while True:
        params={"repo":did,"collection":COLLECTION,"limit":100}
        if cursor: params["cursor"]=cursor
        page=get(s,base+"/xrpc/com.atproto.repo.listRecords",params)
        for record in page["records"]:
            if not record["uri"].startswith("at://"+did+"/"+COLLECTION+"/"):
                raise RuntimeError("Unexpected record author or collection")
            yield record
        cursor=page.get("cursor")
        if not cursor: return
        if cursor in seen: raise RuntimeError("Repeated pagination cursor")
        seen.add(cursor)

def count(db):
    return db.execute("SELECT count(*) FROM releases WHERE status IN ('archived','posted')").fetchone()[0]

def main():
    db=storage.connect(DB)
    push=os.getenv("CHECKPOINT_GIT","false").lower()=="true"
    uploaded={storage.canonical(x) for x in (ROOT/"config/posted-archive.txt").read_text().splitlines() if x.strip() and not x.startswith("#")}
    storage.archive(db,uploaded)
    # Seed first, even if public API is temporarily unavailable.
    storage.checkpoint(db,DB,push)
    history={}
    scanned=0
    earliest=None
    latest=None
    with session() as s:
        for r in records(s,ACCOUNT):
            scanned+=1
            value=r["value"]
            stamp=value.get("createdAt")
            if stamp:
                dt=datetime.fromisoformat(stamp.replace("Z","+00:00"))
                earliest=dt if earliest is None else min(earliest,dt)
                latest=dt if latest is None else max(latest,dt)
            # All own posts with actual itch game links, including old replies if applicable.
            for url in record_urls(value):
                history[(url,r["uri"])]=(r.get("cid"),stamp)
            if scanned%100==0: print("Scanned",scanned,"posts",flush=True)
    recovered={url for url,_ in history}
    if not scanned or not recovered: raise RuntimeError("Empty public post history; refusing to mark import complete")
    storage.archive(db,recovered)
    # Historical records can contain multiple URLs, so do not overwrite the bot's one-post-per-release table.
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS historical_posts(
          release_url TEXT NOT NULL REFERENCES releases(url),
          uri TEXT NOT NULL,cid TEXT,created_at TEXT,PRIMARY KEY(release_url,uri))""")
        db.executemany("INSERT OR IGNORE INTO historical_posts VALUES (?,?,?,?)",
            [(url,uri,cid,stamp) for (url,uri),(cid,stamp) in history.items()])
        db.execute("""CREATE TABLE IF NOT EXISTS archive_backfill(
          account TEXT PRIMARY KEY,completed_at INTEGER NOT NULL,records_scanned INTEGER NOT NULL,
          uploaded_urls INTEGER NOT NULL,public_urls INTEGER NOT NULL,additional_urls INTEGER NOT NULL,
          total_union INTEGER NOT NULL,earliest_post TEXT,latest_post TEXT)""")
        db.execute("INSERT OR REPLACE INTO archive_backfill VALUES (?,?,?,?,?,?,?,?,?)",
            (ACCOUNT,int(time.time()),scanned,len(uploaded),len(recovered),len(recovered-uploaded),len(uploaded|recovered),
             earliest.isoformat() if earliest else None,latest.isoformat() if latest else None))
    storage.checkpoint(db,DB,push)
    report=f"""## Archive migration complete

- Public posts scanned: {scanned}
- Unique URLs in uploaded archive: {len(uploaded)}
- Unique game URLs in public records: {len(recovered)}
- Recovered additional URLs: {len(recovered-uploaded)}
- Overlap: {len(recovered&uploaded)}
- Uploaded-only URLs preserved: {len(uploaded-recovered)}
- Combined unique archive: {len(uploaded|recovered)}
- Total protected URLs in database: {count(db)}
- Earliest surviving post: {earliest}
- Latest surviving post: {latest}

No posts created. Deleted posts cannot be recovered from public records unless preserved in the uploaded archive.
"""
    print(report,flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f: f.write(report)
    db.close()

if __name__=="__main__":
    main()
