"""Discover and process itch releases, using the durable queue."""
import calendar
import email.utils
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import time
import warnings
from collections import Counter
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import feedparser
import regex
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps

import classifier
import markers
import storage
from verify_credentials import EXPECTED_DID

ROOT = Path(__file__).resolve().parent
DB = ROOT / "state/releases.sqlite3"
CONFIG = ROOT / "config"
COLLECTION = "app.bsky.feed.post"
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "GB-release-bot/1.0 (+https://github.com/thisjustin816/new-itch-gb-releases)"
Image.MAX_IMAGE_PIXELS = 30_000_000
IMAGE_FORMATS = ("PNG","JPEG","GIF","WEBP")
PAGE_ARTWORK_LIMIT = 4
ARTWORK_ATTEMPTS = 3
MAX_POSTS_LIMIT = 25
PUBLISH_ATTEMPTS = 10
MAX_CLASSIFICATIONS_LIMIT = 200
RECHECKS_PER_PHASE = 2
FETCH_SECONDS = 120
FEED_STALE_SECONDS = 3 * 3600
# One wait per request; a longer Retry-After ends the run's fetching instead of stalling it.
RATE_LIMIT_WAIT = 60
RATE_LIMIT_DEFAULT_WAIT = 30
# Bidirectional overrides can make a post read differently from its stored text.
BIDI_CONTROLS = dict.fromkeys(map(ord,"\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))

class RateLimited(RuntimeError):
    pass

class FetchBudgetExpired(RuntimeError):
    pass

class ItchHTTPError(RuntimeError):
    def __init__(self,status):
        super().__init__(f"HTTP {status}")
        self.status=status

class ArtworkRateLimited(RateLimited):
    pass

class ArtworkUnavailable(RuntimeError):
    pass

class ClassificationInputError(RuntimeError):
    pass

class InferenceFailed(RuntimeError):
    pass

def flag(name, default=False):
    return os.getenv(name, str(default)).lower() == "true"

def env_limit(name, default, maximum):
    raw=os.getenv(name) or str(default)
    if not raw.isdecimal(): raise ValueError(name+" must be a non-negative integer")
    value=int(raw)
    if value>maximum: raise ValueError(name+" exceeds the safety cap of "+str(maximum))
    return value

def clean(html):
    return BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)

def cdn(url):
    if not isinstance(url,str):
        return False
    try:
        p=urlsplit(url)
        return (p.scheme=="https" and p.hostname=="img.itch.zone" and p.username is None
                and p.password is None and p.port in (None,443))
    except ValueError:
        return False

def safe_redirect(original, target):
    src,dst=urlsplit(original),urlsplit(target)
    if dst.scheme!="https" or dst.username or dst.password or dst.port not in (None,443) or dst.fragment:
        return False
    if dst.hostname!=src.hostname:
        # A renamed itch.io account redirects the same game path to its new subdomain.
        try:
            storage.canonical(original)
            storage.canonical(target)
        except ValueError:
            return False
        return dst.path.rstrip("/")==src.path.rstrip("/")
    if src.hostname=="itch.io":
        return dst.path.startswith("/games/") and dst.path.endswith(".xml")
    if src.hostname=="img.itch.zone":
        return cdn(target)
    if src.hostname==WEB_BUILD_HOST:
        return web_build_url(target) is not None
    try:
        storage.canonical(target)
        return True
    except ValueError:
        return False

def retry_after(headers):
    # Retry-After is either a number of seconds or an HTTP date.
    value=(headers.get("Retry-After") or "").strip()
    if value.isdecimal(): return int(value)
    try:
        return max(0,round(email.utils.parsedate_to_datetime(value).timestamp()-time.time()))
    except (TypeError,ValueError):
        return None

def get(url, limit, headers=None, *, stop_at=None):
    # Bound redirects to the original HTTPS host, and total time as well as each socket read.
    current=url
    deadline=time.monotonic()+FETCH_SECONDS
    retried=False
    for _ in range(6):
        remaining=float("inf") if stop_at is None else stop_at-time.monotonic()
        if remaining<=0:
            raise FetchBudgetExpired("Feed time budget reached")
        with HTTP.get(current,headers=headers,stream=True,timeout=(min(10,remaining),min(35,remaining)),allow_redirects=False) as r:
            if r.status_code==429:
                wait=retry_after(r.headers)
                note="HTTP 429 from "+urlsplit(current).hostname+("" if wait is None else ", Retry-After "+str(wait)+"s")
                if retried or (wait or 0)>RATE_LIMIT_WAIT: raise RateLimited(note)
                retried=True
                wait=RATE_LIMIT_DEFAULT_WAIT if wait is None else wait
                if stop_at is not None and time.monotonic()+wait>=stop_at:
                    raise RateLimited(note)
                print(note+"; retrying in",str(wait)+"s",flush=True)
                time.sleep(wait)
                deadline=time.monotonic()+FETCH_SECONDS
                continue
            if r.status_code in (301,302,303,307,308):
                location=r.headers.get("Location")
                if not location: raise RuntimeError("Redirect missing location")
                target=urljoin(current,location)
                if not safe_redirect(url,target): raise RuntimeError("Unsafe redirect")
                current=target
                headers=None
                continue
            if r.status_code==304: return r.status_code,r.headers,b""
            if r.status_code!=200: raise ItchHTTPError(r.status_code)
            data=bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                if len(data)>limit: raise RuntimeError("Response exceeds size limit")
                if stop_at is not None and time.monotonic()>=stop_at:
                    raise FetchBudgetExpired("Feed time budget reached")
                if time.monotonic()>deadline: raise RuntimeError("Response exceeded time limit")
            return r.status_code,r.headers,bytes(data)
    raise RuntimeError("Too many redirects")

def redirects_to(old,new):
    """True when itch redirects one game address to another, as it does after a creator renames their account."""
    with HTTP.get(old,stream=True,timeout=(10,35),allow_redirects=False) as r:
        if r.status_code==429: raise RateLimited("HTTP 429 from "+urlsplit(old).hostname)
        if r.status_code>=500: raise RuntimeError("HTTP "+str(r.status_code)+" from "+urlsplit(old).hostname)
        if r.status_code not in (301,302,303,307,308): return False
        try:
            return storage.canonical(urljoin(old,r.headers.get("Location") or ""))==new
        except ValueError:
            return False

def rss_items(body):
    feed=feedparser.parse(body)
    if not feed.version or feed.bozo:
        raise RuntimeError("Invalid or incomplete RSS response")
    raws={}
    for raw in re.findall(r"<item>.*?</item>",body.decode("utf-8","replace") if isinstance(body,bytes) else body,re.S):
        link=re.search(r"<link>(.*?)</link>",raw,re.S)
        if link:
            try: raws[storage.canonical(html.unescape(link.group(1)).strip())]=raw
            except ValueError: pass
    for entry in feed.entries:
        try:
            url=storage.canonical(entry.get("link",""))
        except ValueError:
            continue
        stamp=entry.get("published_parsed")
        summary=entry.get("summary","")
        soup=BeautifulSoup(summary,"html.parser")
        candidates=[x.get("url","") for x in entry.get("media_thumbnail",[])]
        candidates += [x.get("url","") for x in entry.get("media_content",[])]
        candidates += [x.get("href","") for x in entry.get("enclosures",[]) if x.get("type","").startswith("image/")]
        candidates += [x.get("src","") for x in soup.select("img")]
        full,plain=clean(entry.get("title","")),clean(entry.get("plaintitle",""))
        # itch appends "[price] [genre] [platforms]" to <title>; <plainTitle> is the bare name.
        listing=full[len(plain):].strip() if plain and full.startswith(plain) else ""
        yield dict(url=url,title=plain or full or url,listing=listing,
                   published=calendar.timegm(stamp) if stamp else None,
                   excerpt=clean(summary),image=next((u for u in candidates if cdn(u)),None),raw=raws.get(url))

def scan(db,deadline):
    bootstrap_days=int(os.getenv("BOOTSTRAP_DAYS","90"))
    feeds=list(dict.fromkeys(url for line in CONFIG.joinpath("feeds.txt").read_text().splitlines()
                            if (url:=line.strip()) and not url.startswith("#")))
    with db:
        db.executemany("""INSERT INTO feeds(url,tracked_at) VALUES (?,?)
            ON CONFLICT(url) DO UPDATE SET tracked_at=COALESCE(feeds.tracked_at,excluded.tracked_at)
            WHERE feeds.tracked_at IS NULL""",((url,int(time.time())) for url in feeds))
    old={row["url"]:row for row in db.execute("SELECT * FROM feeds")}
    # Only cool down a feed that throttled before any feed succeeded.
    # Cooling down the last feed after a partial scan can starve it indefinitely.
    feeds.sort(key=lambda url:(old[url]["last_result"]=="rate_limited_first",
                              old[url]["last_success"] or -1,old[url]["last_attempt"] or -1))
    skipped=None
    succeeded=False
    for url in feeds:
        if skipped is None and time.monotonic()>deadline:
            skipped="skipped_budget"
        if skipped:
            with db:
                db.execute("UPDATE feeds SET last_result=? WHERE url=?",(skipped,url))
            continue
        prior=old[url]
        headers={key:prior[column] for key,column in (("If-None-Match","etag"),("If-Modified-Since","modified"))
                 if prior[column]}
        with db:
            db.execute("UPDATE feeds SET last_attempt=? WHERE url=?",(int(time.time()),url))
        try:
            status,h,body=get(url,8_000_000,headers,stop_at=deadline)
            if status==304:
                if not headers or not prior["baselined"] or prior["last_success"] is None:
                    raise RuntimeError("Unexpected 304 on initial scan")
            else:
                items=list(rss_items(body))
        except sqlite3.Error:
            raise
        except Exception as e:
            limited=isinstance(e,RateLimited)
            if limited:
                skipped="skipped_rate_limit"
            elif isinstance(e,FetchBudgetExpired):
                skipped="skipped_budget"
            if limited:
                result="rate_limited" if succeeded else "rate_limited_first"
            else:
                result=skipped or "error"
            with db:
                db.execute("UPDATE feeds SET last_error=?,last_result=? WHERE url=?",
                           (f"{type(e).__name__}: {e}"[:500],result,url))
            print("Feed error",url,str(e)[:500],flush=True)
            continue
        if status!=304:
            count=storage.discover(db,url,items,h.get("ETag"),h.get("Last-Modified"),
                                   bootstrap_days)
            print("Feed",url,"new",count,flush=True)
        else:
            with db:
                db.execute("UPDATE feeds SET last_success=?,last_error=NULL,last_result='ok' WHERE url=?",
                           (int(time.time()),url))
        succeeded=True
    return feeds

def discovery_health(db,feeds,rules_errors,recheck_deferrals=0):
    now=int(time.time())
    tracked={row["url"]:row for row in db.execute("SELECT * FROM feeds")}
    rows=[tracked[url] for url in feeds]
    counts=Counter(row["last_result"] for row in rows)
    ok=counts["ok"]
    throttled=counts["rate_limited"]+counts["rate_limited_first"]
    failed=counts["error"]+throttled
    skipped=counts["skipped_rate_limit"]+counts["skipped_budget"]
    stale=[row for row in rows if now-(row["last_success"] or row["tracked_at"])>=FEED_STALE_SECONDS]
    unseen=sum(row["last_success"] is None for row in rows)
    status="failed" if not ok else "partial" if failed or skipped else "healthy"
    pending_rules,pending_model,oldest=db.execute("""SELECT count(*) FILTER (WHERE needs_model=0),
        count(*) FILTER (WHERE needs_model=1), min(first_seen) FROM releases WHERE status='pending'
        OR (status='rejected' AND needs_model=1 AND first_seen>=?)""",
        (now-storage.RECHECK_WINDOW_SECONDS,)).fetchone()
    accepted=db.execute("SELECT count(*) FROM releases WHERE status='accepted'").fetchone()[0]
    oldest_age=None if oldest is None else max(0,now-oldest)
    with db:
        db.execute("INSERT OR REPLACE INTO scan_health VALUES (1,?,?,?,?,?,?,?,?,?,?,?)",
                   (now,status,ok,failed,skipped,len(stale),unseen,pending_rules,pending_model,accepted,oldest_age))
    report=["## Discovery health","",f"**{status.title()}** · {ok}/{len(rows)} feeds read or unchanged",
            "",f"- Failed: {failed} ({throttled} throttled). Skipped: {skipped} "
            f"({counts['skipped_rate_limit']} after throttling, {counts['skipped_budget']} after the time budget).",
            f"- Stale: {len(stale)} (3 hours without a successful read). Never read successfully: {unseen}.",
            f"- Queue: {pending_rules} for rules, {pending_model} for the model, {accepted} accepted.",
            f"- Rules attempts deferred: {rules_errors}.",
            f"- Optional rechecks deferred during discovery: {recheck_deferrals}."]
    if oldest_age is not None:
        report.append(f"- Oldest pending release first seen {oldest_age//60} minutes ago.")
    problems=[row for row in rows if row["last_result"]!="ok"]
    for row in problems[:10]:
        label=urlsplit(row["url"]).path.rsplit("/",1)[-1]
        result=row["last_result"].replace("_"," ")
        last=row["last_success"]
        success="never" if last is None else datetime.fromtimestamp(last,timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        report.append(f"- `{label}` · {result} · last success {success}.")
    write_summary("\n".join(report))
    return status, status=="failed" or bool(stale)

WEB_BUILD_HOST="html-classic.itch.zone"
WEB_BUILD_PATH=re.compile(r"/html/[0-9]+/[\w./-]*")
WEB_BUILD=re.compile(r"""https://html-classic\.itch\.zone/html/[^"'<>\s#\\]+""")

def web_build_url(url):
    if any(ord(char)<=32 or char=="\\" for char in url):
        return None
    try:
        parsed=urlsplit(url)
        if (parsed.scheme!="https" or parsed.hostname!=WEB_BUILD_HOST
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None,443) or not WEB_BUILD_PATH.fullmatch(parsed.path)
                or any(part in (".","..") for part in parsed.path.split("/"))):
            return None
    except ValueError:
        return None
    return parsed._replace(fragment="").geturl()

def web_build(raw,soup):
    # Confirm that the entry page is embedded outside the creator's description.
    frames=soup.select("iframe[src]")
    for holder in soup.select(".iframe_placeholder[data-iframe]"):
        if not holder.find_parent(class_="formatted_description"):
            frames.extend(BeautifulSoup(holder["data-iframe"],"html.parser").select("iframe[src]"))
    embedded=next((url for frame in frames if not frame.find_parent(class_="formatted_description")
                   if (url:=web_build_url(frame["src"]))),None)
    page=html.unescape(raw.decode("utf-8","replace")).replace("\\/","/")
    match=WEB_BUILD.search(page)
    url=embedded or (web_build_url(match.group(0)) if match else None)
    if url is None:
        return None,False
    try:
        _,_,body=get(url,1_000_000)
    except RateLimited:
        raise
    except Exception:
        return None,False
    hint,runtime=classifier.web_emulator_evidence(body.decode("utf-8","replace") if isinstance(body,bytes) else body)
    return hint, bool(embedded and runtime)

def parse_itch_date(text):
    # itch shows the exact time in the title of the info panel's <abbr>, such as "01 December 2026 @ 15:27 UTC".
    try:
        return calendar.timegm(datetime.strptime((text or "").strip(),"%d %B %Y @ %H:%M UTC").timetuple())
    except ValueError:
        return None

def page_data(url):
    _,_,body=get(storage.canonical(url),5_000_000)
    soup=BeautifulSoup(body,"html.parser")
    description=soup.select_one(".formatted_description")
    panel=soup.select_one(".game_info_panel_widget")
    uploads=soup.select(".upload_list_widget .upload, .upload_list_widget .name, .upload_list_widget .upload_name")
    # Missing core game markup could be a challenge page or changed layout.
    if not description and not panel and not uploads:
        raise RuntimeError("Game metadata missing; will retry")
    meta={}
    published_at=released_at=None
    if panel:
        for row in panel.select("tr"):
            cols=row.find_all(["td","th"],recursive=False)
            if len(cols)>=2:
                label=cols[0].get_text(" ",strip=True).rstrip(":").lower()
                meta[label]=cols[1].get_text(" ",strip=True)
                if label in ("published","release date"):
                    stamp=parse_itch_date((cols[1].find("abbr") or {}).get("title"))
                    if label=="published": published_at=stamp
                    else: released_at=stamp
    # The release date is the date the game came out. A date still in the future is a scheduled launch, so the published date stands in.
    if released_at and released_at<=time.time(): published_at=released_at
    files=[n.get_text(" ",strip=True) for n in uploads]
    panel_text=panel.get_text("\n",strip=True) if panel else ""
    images=page_artwork(soup)
    # Only explicit itch metadata disclosure, not a mention in a game description.
    ai=bool(re.search(r"\bAI[- ]Assisted\b",panel_text,re.I))
    # The classifier adds the title, install notes, exact file flags and numbered evidence.
    emulator_hint,verified_emulator=web_build(body,soup)
    weak_hint=bool(emulator_hint and not verified_emulator)
    return classifier.extract(body,dict(meta=meta,image=images[0] if images else None,images=images,ai=ai,
                                        files=files,web_emulator=None if weak_hint else emulator_hint,
                                        verified_emulator=verified_emulator,weak_web_emulator_hint=weak_hint,
                                        published_at=published_at))

def page_artwork(soup):
    candidates=[]
    for selector in ('meta[property="og:image"]','meta[name="twitter:image"]'):
        node=soup.select_one(selector)
        if node: candidates.append(node.get("content",""))
    for node in soup.select(".screenshot_list img, .screenshot_list a, .formatted_description img"):
        candidates.extend([node.get("data-lazy_src",""),node.get("src",""),node.get("href","")])
    return list(dict.fromkeys(url for url in candidates if cdn(url)))[:PAGE_ARTWORK_LIMIT]


def fit(text,n,bytes_limit=3000):
    result=[]
    size=0
    for cluster in regex.findall(r"\X",text)[:max(0,n)]:
        length=len(cluster.encode())
        if size+length>bytes_limit: break
        size+=length
        result.append(cluster)
    return "".join(result)

def shorten(text,n,bytes_limit=3000):
    text=" ".join(text.translate(BIDI_CONTROLS).split())
    if fit(text,n,bytes_limit)==text: return text
    return fit(text,n-1,bytes_limit-3).rstrip()+"…" if n>1 and bytes_limit>3 else ""

def published_text(timestamp):
    if not timestamp: return "Unknown"
    d=datetime.fromtimestamp(timestamp,timezone.utc)
    return f"{d:%b} {d.day}, {d.year} at {d.hour%12 or 12}:{d:%M} {'AM' if d.hour<12 else 'PM'} UTC"

def post_text(row,mention=None):
    """mention is (handle, did) for the creator's Bluesky account, or None."""
    tags="#GameBoy"+(" #GameBoyROM" if row["rom"] else "")+(" #AIAssisted" if row["ai_assisted"] else "")
    by=f"By @{mention[0]}\n" if mention else ""
    tail="\n\n"+by+"Published: "+published_text(row["published"])+"\n\n"+row["url"]+"\n\n"+tags
    budget=300-len(regex.findall(r"\X",tail))
    bytes_budget=3000-len(tail.encode())
    if budget<1: raise ValueError("URL too long for post")
    title=shorten(row["title"],budget,bytes_budget) or row["url"]
    listing=shorten(row["listing"],budget-len(regex.findall(r"\X",title))-1,bytes_budget-len(title.encode())-1)
    if listing: title+="\n"+listing
    left=budget-len(regex.findall(r"\X",title))-2
    excerpt=shorten(row["excerpt"],left,bytes_budget-len(title.encode())-2)
    text=title+("\n\n"+excerpt if excerpt else "")+tail
    # Only create facets for the known URL, tags and creator mention in the fixed suffix.
    facets=[]
    for m in re.finditer(r"https://[^\s]+|#[A-Za-z0-9_]+|@[A-Za-z0-9.-]+",tail):
        start=len((text[:-len(tail)]+tail[:m.start()]).encode())
        end=start+len(m[0].encode())
        if m[0].startswith("https://"): feature={"$type":"app.bsky.richtext.facet#link","uri":m[0]}
        elif m[0].startswith("@"): feature={"$type":"app.bsky.richtext.facet#mention","did":mention[1]}
        else: feature={"$type":"app.bsky.richtext.facet#tag","tag":m[0][1:]}
        facets.append({"index":{"byteStart":start,"byteEnd":end},"features":[feature]})
    return text,facets

BLUESKY_LINK=re.compile(r"https://bsky\.app/profile/([A-Za-z0-9.:-]{1,253})/?")
BLUESKY_API="https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile"

def creator_mention(url):
    """The creator's Bluesky (handle, did), or None when their itch profile does not link one.

    Only a link the profile marks rel="me" counts, and Bluesky has to confirm the account exists.
    Several different accounts on one profile are ambiguous, so none is tagged."""
    _,_,body=get("https://"+urlsplit(storage.canonical(url)).hostname+"/",2_000_000)
    found={m[1] for a in BeautifulSoup(body,"html.parser").select('a[rel~="me"][href]')
           if (m:=BLUESKY_LINK.fullmatch(a["href"].strip()))}
    if len(found)!=1: return None
    r=requests.get(BLUESKY_API,params={"actor":found.pop()},timeout=30,allow_redirects=False)
    if r.status_code!=200: return None
    profile=r.json()
    handle,did=profile.get("handle",""),profile.get("did","")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?",handle) or not did.startswith("did:"): return None
    return handle,did

def artwork_candidates(row):
    # Prefer the uncropped page image, then other page artwork, then the RSS crop.
    alternates=json.loads(row["artwork_urls"] or "[]") if "artwork_urls" in row.keys() else []
    return list(dict.fromkeys(url for url in [row["image_url"],*alternates[:PAGE_ARTWORK_LIMIT],row["rss_image"]] if cdn(url)))

def image_data(url):
    if not cdn(url): raise ValueError("Unexpected image host")
    _,_,raw=get(url,15_000_000)
    # Only formats itch serves are decoded; a bomb warning is fatal rather than advisory.
    with warnings.catch_warnings():
        warnings.simplefilter("error",Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw),formats=IMAGE_FORMATS) as source:
            im=ImageOps.exif_transpose(source).convert("RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB")
    im.thumbnail((1600,1600),Image.Resampling.LANCZOS)
    # Keep lossless pixel art where possible; remove metadata.
    im.info.clear()
    out=io.BytesIO()
    im.save(out,"PNG",optimize=True)
    if out.tell()<=900_000: return out.getvalue(),"image/png",im.size
    if im.mode=="RGBA":
        bg=Image.new("RGB",im.size,"white")
        bg.paste(im,mask=im.getchannel("A"))
        im=bg
    for _ in range(6):
        for quality in (90,80,65):
            out=io.BytesIO()
            im.save(out,"JPEG",quality=quality,optimize=True)
            if out.tell()<=900_000: return out.getvalue(),"image/jpeg",im.size
        im.thumbnail((max(1,int(im.width*.75)),max(1,int(im.height*.75))),Image.Resampling.LANCZOS)
    raise RuntimeError("Cannot fit image")

def read_artwork(url):
    try:
        return image_data(url)
    except RateLimited as e:
        raise ArtworkRateLimited(str(e)) from e
    except (requests.RequestException,OSError,ValueError,RuntimeError,SyntaxError,
            Image.DecompressionBombError,Image.DecompressionBombWarning) as e:
        raise ArtworkUnavailable(type(e).__name__) from e

def legacy_artwork(row,known):
    # Previously queued releases kept only one page URL. Refresh just the artwork
    # once per attempt when those candidates fail.
    if "artwork_urls" not in row.keys() or row["artwork_urls"] is not None:
        return
    try:
        _,_,body=get(row["url"],5_000_000)
        yield from (url for url in page_artwork(BeautifulSoup(body,"html.parser")) if url not in known)
    except RateLimited as e:
        raise ArtworkRateLimited(str(e)) from e
    except (requests.RequestException,RuntimeError,ValueError) as e:
        raise ArtworkUnavailable("page artwork lookup: "+type(e).__name__) from e

def prepare_artwork(row,upload=None):
    """Return a validated candidate and prepared image, or raise after all candidates fail."""
    candidates=artwork_candidates(row)
    if not candidates:
        return None,None
    failures=[]
    for url in chain(candidates,legacy_artwork(row,set(candidates))):
        try:
            data,mime,size=read_artwork(url)
            return url,(upload(data,mime) if upload else data,size)
        except ArtworkUnavailable as e:
            failures.append(str(e))
    raise ArtworkUnavailable(f"Artwork unavailable ({', '.join(failures)})")

def can_omit_artwork(row):
    return "artwork_retries" in row.keys() and row["artwork_retries"]>=ARTWORK_ATTEMPTS-1

class Bluesky:
    def __init__(self):
        self.base=os.getenv("BLUESKY_SERVICE","https://bsky.social").rstrip("/")
        self.http=requests.Session()
        r=self.http.post(self.base+"/xrpc/com.atproto.server.createSession",
            json={"identifier":os.environ["BLUESKY_HANDLE"],"password":os.environ["BLUESKY_APP_PASSWORD"]},
            timeout=30,allow_redirects=False)
        check(r)
        session=r.json()
        self.did=session["did"]
        if self.did!=EXPECTED_DID:
            raise RuntimeError("Credentials authenticated an unexpected Bluesky account")
        self.http.headers["Authorization"]="Bearer "+session["accessJwt"]
        # Use actual hosting PDS where supplied by the authenticated service.
        for svc in (session.get("didDoc") or {}).get("service",[]):
            if svc.get("id","").endswith("#atproto_pds"):
                p=urlsplit(svc.get("serviceEndpoint",""))
                if (p.scheme=="https" and p.hostname and p.hostname.endswith(".bsky.network") and not p.username
                        and not p.password and p.port in (None,443) and p.path in ("","/") and not p.query and not p.fragment):
                    self.base="https://"+p.hostname
                break
    def get_record(self,rkey):
        r=self.http.get(self.base+"/xrpc/com.atproto.repo.getRecord",
            params={"repo":self.did,"collection":COLLECTION,"rkey":rkey},timeout=30,allow_redirects=False)
        if r.status_code in (400,404) and r.json().get("error")=="RecordNotFound":
            return None
        check(r)
        return r.json()
    def find(self,url):
        return self.get_record(storage.record_key(url))
    def delete(self,uri):
        """Remove one of this account's posts; returns "deleted" or "already_gone"."""
        m=re.fullmatch(r"at://([^/]+)/([^/]+)/([A-Za-z0-9._~:-]{1,512})",uri)
        if not m or m[1]!=self.did or m[2]!=COLLECTION:
            raise ValueError("Refusing to delete a record that is not a post by this account")
        if self.get_record(m[3]) is None:
            return "already_gone"
        r=self.http.post(self.base+"/xrpc/com.atproto.repo.deleteRecord",
            json={"repo":self.did,"collection":COLLECTION,"rkey":m[3]},timeout=30,allow_redirects=False)
        check(r)
        return "deleted"
    def upload_artwork(self,data,mime):
        r=self.http.post(self.base+"/xrpc/com.atproto.repo.uploadBlob",data=data,
                         headers={"Content-Type":mime},timeout=60,allow_redirects=False)
        if r.status_code in (413,415):
            raise ArtworkUnavailable("upload HTTP "+str(r.status_code))
        if r.status_code==429:
            raise ArtworkRateLimited("Bluesky rate limit reached during artwork upload")
        check(r)
        return r.json()["blob"]

    def publish(self,row):
        existing=self.find(row["url"])
        if existing: return existing
        omitted=False
        try:
            _,image=prepare_artwork(row,self.upload_artwork)
        except ArtworkUnavailable:
            if not can_omit_artwork(row):
                raise
            omitted=True
            image=None
        try:
            mention=creator_mention(row["url"])
        except Exception as error:
            # A missing tag never blocks a post.
            print("No creator mention for",row["url"],"-",type(error).__name__,flush=True)
            mention=None
        text,facets=post_text(row,mention)
        record={"$type":COLLECTION,"text":text,"facets":facets,
                "createdAt":datetime.now(timezone.utc).isoformat().replace("+00:00","Z")}
        if image:
            blob,size=image
            record["embed"]={"$type":"app.bsky.embed.images","images":[
                {"image":blob,"alt":"Release artwork for "+shorten(row["title"],160),
                 "aspectRatio":{"width":size[0],"height":size[1]}}]}
        r=self.http.post(self.base+"/xrpc/com.atproto.repo.createRecord",json={
            "repo":self.did,"collection":COLLECTION,"rkey":storage.record_key(row["url"]),"record":record},
            timeout=60,allow_redirects=False)
        check(r)
        result=r.json()
        if omitted:
            result["artwork_omitted"]=True
        return result

def check(r):
    if r.status_code==429: raise RateLimited("Bluesky rate limit reached")
    r.raise_for_status()

def output(key,value):
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"],"a") as f:
            f.write(key+"="+str(value).lower()+"\n")

def write_summary(report):
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a",encoding="utf-8") as f:
            f.write(report+"\n")
    print(report,flush=True)

def classify_release(db,row,page,overrides,model):
    url=row["url"]
    try:
        digest=hashlib.sha256(page["content"].encode()).hexdigest()
    except (KeyError,AttributeError,UnicodeError) as e:
        raise ClassificationInputError(f"{type(e).__name__}: {e}") from e
    recheck=row["status"]=="rejected"
    previous=json.loads(row["previous_evidence"] or "{}") if recheck else {}
    try:
        found=markers.compute(page,"decision")
        concrete=markers.concrete_evidence(page)
    except (KeyError,TypeError,ValueError) as e:
        raise ClassificationInputError(f"{type(e).__name__}: {e}") from e
    new_evidence=markers.new_recheck_evidence(concrete,previous) if recheck else set()
    if recheck and digest==row["previous_hash"] and not new_evidence:
        storage.finish_unchanged_recheck(db,url)
        return
    rom_feed=bool(db.execute("SELECT 1 FROM release_feeds WHERE release_url=? AND feed_url LIKE '%/tag-gameboy-rom.xml'",(url,)).fetchone())
    # An archive in the ROM tag feed counts toward the hashtag; an arbitrary archive does not.
    try:
        rom=page["gb"] or (rom_feed and any(re.search(r"\.(?:zip|7z|rar)(?![\w.])",f,re.I) for f in page["files"]))
        title,published=page["title"],page.get("published_at")
        if url in overrides:
            result,provider=(overrides[url],"Manual override"),"override"
        else:
            result,provider=classifier.rule(page),"rules"
    except sqlite3.Error:
        raise
    except Exception as e:
        raise ClassificationInputError(f"{type(e).__name__}: {e}") from e
    if result is None and model is not None:
        try:
            result=model.classify(page)
        except Exception as e:
            raise InferenceFailed(type(e).__name__) from e
        provider=model.identity
    if result is not None:
        verdict,reason=result
        from_model=provider not in ("rules","override")
        cited=[e["section"] for e in model.last_evidence] if from_model else None
        review_required=recheck and verdict and provider!="override" and not markers.can_reopen(page,provider,reason,new_evidence)
        if cited is not None:
            found["cited_sections"]=sorted(set(cited))
        try:
            evidence=json.dumps({"metadata":{k:v[:500] for k,v in page["meta"].items()},
                                 "download_listing":[x[:300] for x in page["files"][:20]],
                                 "gb_extension_detected":page["gb"], "gba_extension_detected":page["gba"],
                                 "rom_feed_or_file":rom or rom_feed, "markers":found,
                                 "concrete_evidence":concrete,"recheck":recheck,"review_required":review_required},ensure_ascii=False)
            image,ai=page["image"],page["ai"]
        except (KeyError,TypeError,ValueError,OverflowError) as e:
            raise ClassificationInputError(f"{type(e).__name__}: {e}") from e
        prompt_hash=hashlib.sha256(CONFIG.joinpath("prompt.md").read_bytes()).hexdigest() if from_model else None
    if row["title"]==url or row["published"] is None:
        with db:
            db.execute("""UPDATE releases SET title=CASE WHEN title=url AND ?<>'' THEN ? ELSE title END,
                published=COALESCE(published,?) WHERE url=?""",
                       (title,title,published,url))
    if result is None:
        with db:
            db.execute("UPDATE releases SET needs_model=1 WHERE url=?",(url,))
        print("Queued for model",url,flush=True)
        return
    if review_required:
        storage.observe_recheck_candidate(db,url,reason,provider,digest,evidence,prompt_hash)
        print("Recheck awaiting approval",url,flush=True)
        return
    if row["status"]=="archived":
        storage.observe(db,url,verdict,reason,provider,digest,ai,evidence,prompt_hash)
    else:
        storage.decision(db,url,verdict,reason,provider,digest,image,ai,rom,evidence,prompt_hash,
                         artwork=page.get("images"))
    print("Decision",url,verdict,reason,flush=True)

def main():
    phase=os.getenv("BOT_PHASE","all")
    if phase not in ("all","discover","classify","publish"): raise ValueError("Unknown phase")
    preview=not flag("PUBLISH")
    if phase in ("all","publish") and not preview and not (flag("ARCHIVE_READY") and flag("PUBLISH_ENABLED")):
        raise RuntimeError("Publishing is locked until archive is verified and enabled")
    budget=env_limit("MAX_CLASSIFICATIONS",15,MAX_CLASSIFICATIONS_LIMIT)
    max_posts=env_limit("MAX_POSTS",5,MAX_POSTS_LIMIT)
    # Stop taking new items after this many seconds so checkpoints land before the job timeout.
    seconds=env_limit("TIME_BUDGET_SECONDS",1200,2400)
    db=storage.connect(DB)
    if phase in ("all","publish") and not preview and not storage.archive_verified(db):
        raise RuntimeError("Publishing is locked until the historical post import has completed")
    push=flag("CHECKPOINT_GIT")
    def save(): storage.checkpoint(db,DB,push)
    overrides,notes,problems=storage.load_overrides(CONFIG.joinpath("overrides.json").read_text())
    for problem in problems: print("Override problem:",problem,flush=True)
    max_deletes=env_limit("MAX_DELETES",3,10)
    mode=os.getenv("CLASSIFIER_MODE","local")
    if mode not in ("local","rules"): raise ValueError("Unknown classifier mode")
    errors=0
    recheck_deferrals=0
    classification_throttled=False
    if phase in ("all","discover"):
        started=time.monotonic()
        discovery_deadline=started+seconds
        feed_seconds=seconds//2 if budget else seconds
        feeds=scan(db,started+feed_seconds)
        with db:
            for url,verdict in overrides.items():
                row=db.execute("SELECT r.status,d.provider,d.verdict FROM releases r LEFT JOIN decisions d ON r.url=d.release_url WHERE r.url=?",(url,)).fetchone()
                if row and row["status"] not in ("posted","archived") and (row["provider"]!="override" or row["verdict"]!=int(verdict)):
                    db.execute("UPDATE releases SET status='pending',needs_model=0,next_retry=0,retries=0 WHERE url=?",(url,))
            for row in db.execute("""SELECT release_url FROM decisions WHERE provider='override'
                    AND release_url NOT IN (SELECT release_url FROM deleted_posts)""").fetchall():
                if row[0] not in overrides:
                    db.execute("UPDATE releases SET status='pending',needs_model=0,next_retry=0,retries=0 WHERE url=? AND status IN ('accepted','rejected')",(row[0],))
        # A game the owner marked true that no feed has listed yet joins the queue; its page supplies the title and date.
        for url,verdict in overrides.items():
            if verdict and storage.add_requested(db,url):
                print("Queued from overrides",url,flush=True)
        save()
    def process(model=None,deadline=None):
        nonlocal errors,recheck_deferrals,classification_throttled
        if deadline is None:
            deadline=time.monotonic()+seconds
        # Pending releases first. Then archived games that a feed lists and that were never classified: they
        # get an observation for the statistics and stay archived.
        skip=list(overrides)
        rows=db.execute("""SELECT * FROM releases WHERE needs_model=? AND next_retry<=? AND (status='pending' OR (status='archived'
                AND url IN (SELECT release_url FROM release_feeds)
                AND url NOT IN (SELECT release_url FROM classification_observations WHERE provider<>'override')
                AND url NOT IN (SELECT release_url FROM deleted_posts) AND url NOT IN (%s)))
                ORDER BY status<>'pending',COALESCE(published,first_seen),url LIMIT ?"""%",".join("?"*len(skip)),
                (int(model is not None),int(time.time()),*skip,budget)).fetchall()
        rows+=storage.recheck_candidates(db,overrides,model is not None,min(RECHECKS_PER_PHASE,budget-len(rows)))
        for row in rows:
            url=row["url"]
            if time.monotonic()>deadline:
                print("Time budget reached; remaining items stay queued",flush=True)
                break
            recheck=row["status"]=="rejected"
            try:
                page=page_data(url)
            except sqlite3.Error:
                raise
            except Exception as e:
                limited=isinstance(e,RateLimited)
                if recheck and isinstance(e,ItchHTTPError) and e.status in (404,410):
                    storage.finish_removed_recheck(db,url,e)
                    print("Optional recheck finished",url,e,flush=True)
                else:
                    storage.fail(db,url,"recheck" if recheck else "classify",f"{type(e).__name__}: {e}",not limited)
                    errors+=not recheck
                    recheck_deferrals+=recheck
                    print("Optional recheck deferred" if recheck else "Classification deferred",url,str(e)[:300],flush=True)
                save()
                if limited:
                    classification_throttled=True
                    break
                continue
            try:
                classify_release(db,row,page,overrides,model)
            except (ClassificationInputError,InferenceFailed) as e:
                stage="model" if isinstance(e,InferenceFailed) else "classify"
                storage.fail(db,url,"recheck" if recheck else stage,str(e))
                errors+=not recheck
                recheck_deferrals+=recheck
                print("Optional recheck deferred" if recheck else "Classification deferred",url,e,flush=True)
            else:
                if recheck and model is None:
                    storage.record_recheck(db,url)
            save()
    def model_needed():
        return not classification_throttled and budget>0 and bool(db.execute("SELECT 1 FROM releases WHERE status IN ('pending','archived') AND needs_model=1 AND next_retry<=?",(int(time.time()),)).fetchone()
                                 or storage.recheck_candidates(db,overrides,True,1))
    def phase_complete():
        save()
        output("phase_degraded",errors>0)
        output("checkpoint_ok",True)

    if phase in ("all","discover"):
        process(deadline=discovery_deadline)
        status,alert=discovery_health(db,feeds,errors,recheck_deferrals)
        output("discovery_status",status)
        output("discovery_alert",alert)
        if phase=="all" and alert:
            errors+=1
        output("needs_model",mode=="local" and model_needed())
        print("Discovery/rules errors",errors,flush=True)
    if phase in ("all","classify"):
        previous_errors=errors
        previous_recheck_deferrals=recheck_deferrals
        model_problem=None
        if mode=="local" and model_needed():
            classification_deadline=time.monotonic()+seconds
            model=None
            try:
                try:
                    model=classifier.Classifier()
                    model.ensure()
                except Exception as e:
                    errors+=1
                    model_problem="Model setup deferred ("+type(e).__name__+")."
                    print(model_problem,flush=True)
                else:
                    output("model_ready",True)
                    process(model,deadline=classification_deadline)
            finally:
                if model is not None:
                    try:
                        model.close()
                    except Exception as e:
                        errors+=1
                        print("Model cleanup deferred",type(e).__name__,flush=True)
        if errors>previous_errors:
            write_summary("## Local classification\n\n"+(model_problem or
                f"{errors-previous_errors} classification attempts deferred. See the classification log."))
        if recheck_deferrals>previous_recheck_deferrals:
            write_summary(f"Optional model rechecks deferred: {recheck_deferrals-previous_recheck_deferrals}.")
    if phase not in ("all","publish"):
        phase_complete()
        return 0
    # A game whose post was deleted stays unposted unless the owner now marks it true.
    reposts=[u for u,v in overrides.items() if v]
    excluded_urls=[u for u,v in overrides.items() if not v]
    rows=db.execute("""SELECT * FROM releases WHERE status='accepted' AND next_retry<=?
        AND (url NOT IN (SELECT release_url FROM deleted_posts) OR url IN (%s))
        AND url NOT IN (%s)
        ORDER BY COALESCE(published,first_seen),url LIMIT ?"""%(",".join("?"*len(reposts)),",".join("?"*len(excluded_urls))),
        (int(time.time()),*reposts,*excluded_urls,max_posts)).fetchall()
    due=storage.pending_deletions(db,overrides)
    todo=due[:max_deletes]
    if not preview:
        save()
        if push:
            storage.verify_checkpoint()
    bsky=Bluesky() if (rows or todo) and not preview else None
    summary=[]
    corrections=[]
    deadline=time.monotonic()+seconds
    limited=False
    for url,uri in todo:
        if time.monotonic()>deadline:
            print("Time budget reached; remaining deletions stay queued",flush=True)
            break
        note=notes.get(url)
        try:
            if preview:
                corrections.append("Would delete "+uri+" for "+url+(" ("+note+")" if note else ""))
            else:
                outcome=bsky.delete(uri)
                storage.record_deletion(db,url,uri,outcome)
                corrections.append(("Deleted " if outcome=="deleted" else "Already gone: ")+uri+" for "+url+(" ("+note+")" if note else ""))
        except sqlite3.Error:
            raise
        except Exception as e:
            if not preview: storage.fail(db,url,"delete",str(e),not isinstance(e,RateLimited))
            errors+=1
            print("Delete deferred",url,str(e)[:300],flush=True)
            if isinstance(e,RateLimited):
                limited=True
                save()
                break
        save()
    if len(due)>len(todo):
        corrections.append(str(len(due)-len(todo))+" more deletions are waiting for the next run (MAX_DELETES is "+str(max_deletes)+")")
    corrections+=["Skipped override entry: "+x for x in problems]
    if limited: rows=[]
    for row in rows:
        if time.monotonic()>deadline:
            print("Time budget reached; remaining posts stay queued",flush=True)
            break
        try:
            # The owner's true posts a game whatever its history.
            earlier=excluded=None
            if row["url"] not in reposts:
                earlier=next((u for u in storage.posted_same_page(db,row["url"]) if overrides.get(u) is not False),None) or next(
                    (u for u in storage.posted_with_same_slug(db,row["url"])
                     if overrides.get(u) is not False and redirects_to(u,row["url"])),None)
                if earlier is None:
                    excluded=next((url for url,same_page in storage.excluded_rename_candidates(db,row["url"],overrides)
                                   if same_page or redirects_to(url,row["url"])),None)
            if excluded:
                if not preview:
                    storage.mark_excluded_move(db,row["url"],excluded)
                summary.append("Earlier address is excluded: "+excluded+" → "+row["url"])
            elif earlier:
                if not preview: storage.mark_moved(db,row["url"],earlier)
                summary.append("Not posted, already posted at its earlier address "+earlier+": "+row["url"])
            elif preview:
                text,_=post_text(row)
                try:
                    image,_=prepare_artwork(row)
                except ArtworkUnavailable:
                    if not can_omit_artwork(row):
                        raise
                    summary.append(text+"\nText only after repeated artwork failures")
                else:
                    summary.append(text+("\nImage: "+image if image else "\nNo image"))
            else:
                result=bsky.publish(row)
                storage.posted(db,row["url"],result["uri"],result.get("cid"))
                suffix=" (text only after repeated artwork failures)" if result.get("artwork_omitted") else ""
                summary.append(row["title"]+": "+result["uri"]+suffix)
        except sqlite3.Error:
            raise
        except Exception as e:
            artwork_error=isinstance(e,(ArtworkUnavailable,ArtworkRateLimited))
            rate_limited=isinstance(e,RateLimited)
            if not preview:
                retries=storage.fail(db,row["url"],"artwork" if artwork_error else "publish",str(e),not rate_limited)
                if retries>=PUBLISH_ATTEMPTS and not artwork_error and not rate_limited:
                    storage.hold(db,row["url"],e)
                    summary.append("Held after "+str(retries)+" failed attempts; mark it true in config/overrides.json to retry: "+row["url"])
            errors+=1
            if artwork_error:
                summary.append("Artwork deferred: "+row["url"])
            print("Artwork deferred" if artwork_error else "Post deferred",row["url"],str(e)[:300],flush=True)
            if rate_limited:
                save()
                break
        save()
    counts=db.execute("SELECT status,count(*) FROM releases GROUP BY status").fetchall()
    report="## Release bot\n\n"+("Preview only" if preview else "Live publishing")+"\n\n"+"\n".join("- "+x[0]+": "+str(x[1]) for x in counts)+"\n- Errors/deferred: "+str(errors)+"\n\n"
    if corrections: report+="### Corrections\n\n"+"\n".join("- "+c for c in corrections)+"\n\n"
    report+="\n\n".join("\n".join("    "+line for line in s.splitlines()) for s in summary)
    write_summary(report)
    phase_complete()
    return 1 if errors else 0

if __name__=="__main__":
    raise SystemExit(main())
