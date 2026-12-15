"""Assemble a frozen, source-evidence-labeled corpus from public itch pages.
No model output is used to assign reference labels. Labels remain provisional.
Never reads/writes production SQLite or authenticates to Bluesky.
"""
import csv
import hashlib
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import bot
import storage
from bs4 import BeautifulSoup

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"expanded-output"
FREEZE=ROOT/"evaluation/expanded"
SEED=20261215
MAX_FETCHES=800
BROWSE=[
    ("gbjam","tag-gbjam",7),
    ("gba","tag-gameboy-advance",6),
    ("mixed","tag-gameboy/tag-gbjam",4),
    ("gb","tag-gameboy-rom",4),
    ("gbc","tag-gameboy-color",3),
    ("browser","html5/made-with-gb-studio",3),
    ("inspired","tag-gameboy",4),
]
ENGINE=r"\b(?:Godot|Unity|RPG Maker|GameMaker|Game Maker|GDevelop|Construct|PICO-8|LÖVE|Love2D|Unreal Engine)\b"
GB=r"\b(?:game\s*boy(?:\s+colou?r)?(?!\s+advance)|DMG|GBC|CGB)\b"
GBA=r"\b(?:game\s*boy\s+advance|GBA)\b"
GB_TARGET=r"\b(?:for|on|to|compatible with|playable on|works on|runs on|made for|designed for|port for|port to)\s+(?:the\s+)?(?:original\s+|Nintendo\s+)?"+GB
GBA_TARGET=r"\b(?:for|on|to|compatible with|playable on|works on|runs on|made for|designed for|port for|port to)\s+(?:the\s+)?(?:Nintendo\s+)?"+GBA
STYLE=r"\b(?:inspired by|inspired|style[d]?|aesthetic|look and feel|homage|tribute)\b"
HARDWARE=r"\b(?:flash\s*cart(?:ridge)?|real hardware|original hardware|SameBoy|Gambatte|binjgb|wasmboy|DMG|CGB|EverDrive|cartridge|Analogue Pocket)\b"
GB_TOOL=r"\b(?:GB Studio|GBDK|hUGEDriver|CrossZGB)\b"
PATCH=r"\b(?:ROM hack|fan translation|IPS patch|BPS patch|patch for|colorization|colourisation)\b"
def match(pattern,text):
    return re.search(pattern,text,re.I)
def clip(text,m):
    start=max(0,m.start()-60); end=min(len(text),m.end()+95)
    return " ".join(text[start:end].split())[:190]
def write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    tmp.replace(path)
def rank(url):
    return hashlib.sha256((str(SEED)+url).encode()).hexdigest()
def host(url):
    return urlsplit(url).hostname
def label(page):
    # Source claims only: tags and archive membership are not proof. Production
    # rules are used later for stratification, not to infer this label.
    desc=page["content"].split("\nDescription:\n",1)[-1]
    metadata=page["meta"]; engine=metadata.get("made with","")
    filenames=" ".join(page["files"])
    gbfile=match(r"\.gbc?(?![\w.])",filenames)
    gbafile=match(r"\.gba(?![\w.])",filenames)
    native=match(GB_TARGET,desc)
    advance=match(GBA_TARGET,desc)
    hard=match(HARDWARE,desc)
    gbref=match(GB,desc)
    style=match(STYLE,desc)
    native_tool=match(GB_TOOL,engine)
    nonnative=match(ENGINE,engine)
    patch=match(PATCH,desc)
    # Don't label conflicting claims: send to manual adjudication instead.
    if (native_tool and nonnative) or (gbfile and nonnative) or (gbafile and (native or native_tool) and not gbfile):
        return None
    if gbafile and not gbfile:
        return False,"gba-only","Download listing: "+clip(filenames,gbafile)
    if advance and not (native or gbfile or native_tool or match(r"\b(?:GBC|DMG|CGB|Game Boy Color)\b",desc)):
        return False,"gba-explicit","Creator description: "+clip(desc,advance)
    if nonnative and not (gbfile or native_tool):
        return False,"style-engine","Made with: "+engine[:160]
    engine_claim=match(r"\b(?:made|built|created|developed|programmed)\s+(?:with|in|using)\s+(?:the\s+)?"+ENGINE,desc)
    if engine_claim and not (gbfile or native or native_tool):
        return False,"style-engine-description","Creator description: "+clip(desc,engine_claim)
    # Explicit inspiration plus incompatible standalone distribution; no label
    # if the page merely says HTML5 or has no ROM download.
    desktop=match(r"\b(?:Windows|macOS|Linux|PC)\b",metadata.get("platforms",""))
    if style and gbref and desktop and not (native or hard or gbfile or native_tool):
        return False,"style-desktop","Description: "+clip(desc,style)+"; Platforms: "+metadata["platforms"][:100]
    if gbfile:
        return True,"native-rom","Download listing: "+clip(filenames,gbfile)
    if native_tool and not advance:
        return True,"browser-or-native-tool","Made with: "+engine[:160]
    if patch and gbref and not advance:
        return True,"patch-hack","Creator description: "+clip(desc,patch)+"; "+clip(desc,gbref)
    if native and not style and not advance:
        return True,"explicit-hardware","Creator description: "+clip(desc,native)
    if hard and gbref and not advance and not style:
        return True,"hardware-emulator","Creator description: "+clip(desc,hard)+"; "+clip(desc,gbref)
    if native and hard and not advance:
        return True,"hardware-emulator","Creator description: "+clip(desc,native)+"; "+clip(desc,hard)
    return None

def candidates(original):
    seen=set(original)
    pool=defaultdict(list)
    for family,tag,pages in BROWSE:
        for index in range(1,pages+1):
            url="https://itch.io/games/"+tag+"?page="+str(index)
            try:
                _,_,raw=bot.get(url,8_000_000)
                soup=BeautifulSoup(raw,"html.parser")
                found=0
                for a in soup.select(".game_cell a.title, .game_cell a.game_link, .game_cell a.thumb_link"):
                    try: game=storage.canonical(a.get("href",""))
                    except ValueError: continue
                    if game in seen: continue
                    seen.add(game)
                    pool[family].append(game)
                    found+=1
                print("Browse",family,index,"new",found,flush=True)
                if not found: break
            except Exception as e:
                print("Browse error",family,index,str(e)[:150],flush=True)
                if "HTTP 429" in str(e): raise RuntimeError("Rate limit; stop rather than retry aggressively")
                break
            time.sleep(.5)
    for line in (ROOT/"config/posted-archive.txt").read_text().splitlines():
        try: game=storage.canonical(line)
        except ValueError: continue
        if game not in seen:
            seen.add(game);pool["archive"].append(game)
    # Include the production feeds but no database access or mutation.
    for line in (ROOT/"config/feeds.txt").read_text().splitlines():
        if not line.strip(): continue
        try:
            _,_,raw=bot.get(line,8_000_000)
            for item in bot.rss_items(raw):
                game=item["url"]
                if game not in seen:
                    seen.add(game);pool["rss"].append(game)
        except Exception as e:
            print("Feed error",line,str(e)[:150],flush=True)
            if "HTTP 429" in str(e): raise
        time.sleep(.5)
    for items in pool.values(): items.sort(key=rank,reverse=True)
    # Round-robin across independent discovery sources.
    while any(pool.values()):
        for family in list(pool):
            if pool[family]: yield family,pool[family].pop()

def snapshot(case,page):
    page["content"]=page["content"][:14000]
    result=bot.rules(page)
    return dict(case,page=page,rules=None if result is None else result[0],
                rules_reason=None if result is None else result[1],
                input_sha256=hashlib.sha256(page["content"].encode()).hexdigest())

def select(rows,original):
    # Creator-disjoint holdout. Prioritize actual ambiguous cases and spread
    # categories; cap repeated authors to avoid one franchise dominating.
    old_hosts={host(r["url"]) for r in original}
    picked=[]
    hold_hosts=set()
    for expected in (True,False):
        per_host=Counter()
        options=[r for r in rows if r["expected"]==expected and host(r["url"]) not in old_hosts]
        options.sort(key=lambda r:(r["rules"] is not None,rank(r["url"])))
        for row in options:
            h=host(row["url"])
            if per_host[h]>=1 or h in hold_hosts: continue
            picked.append(dict(row,split="holdout"))
            hold_hosts.add(h);per_host[h]+=1
            if sum(r["expected"]==expected for r in picked)==25: break
    if len(picked)!=50: return None
    dev=[]
    for expected in (True,False):
        per_host=Counter()
        per_cat=Counter()
        options=[r for r in rows if r["expected"]==expected and host(r["url"]) not in hold_hosts]
        while options and sum(r["expected"]==expected for r in dev)<50:
            options.sort(key=lambda r:(r["rules"] is not None,per_cat[r["category"]],rank(r["url"])))
            row=options.pop(0)
            h=host(row["url"])
            if per_host[h]>=2: continue
            per_host[h]+=1;per_cat[row["category"]]+=1
            dev.append(dict(row,split="development"))
    if len(dev)!=100:return None
    return dev,picked

def fetch(case):
    try:
        return snapshot(case,bot.page_data(case["url"]))
    except Exception as e:
        if "HTTP 429" in str(e): raise
        return dict(case,fetch_error=str(e)[:300])

def main():
    original=json.loads((ROOT/"benchmarks/cases.json").read_text())
    assert len(original)==50
    original=[dict(r,split="development",label_status="original-reference") for r in original]
    rows=[]
    unresolved=[]
    seen_counts=Counter()
    for n,(family,url) in enumerate(candidates({r["url"] for r in original}),1):
        if n>MAX_FETCHES: break
        try:
            page=bot.page_data(url)
            result=label(page)
            if result is not None:
                expected,category,reason=result
                case=dict(id="expanded-"+hashlib.sha256(url.encode()).hexdigest()[:16],url=url,expected=expected,
                          category=category,reference_reason=reason,label_status="provisional-source-evidence",source=family)
                rows.append(snapshot(case,page))
            else:
                unresolved.append(dict(url=url,source=family,reason="Insufficient or conflicting source evidence"))
        except Exception as e:
            if "HTTP 429" in str(e): raise
            unresolved.append(dict(url=url,source=family,reason=str(e)[:200]))
        if n%25==0:
            counts=Counter((r["expected"],r["rules"] is None) for r in rows)
            print("Examined",n,"labeled",len(rows),"eligible",sum(r["expected"] for r in rows),
                  "ambiguous",sum(r["rules"] is None for r in rows),flush=True)
            write(OUT/"candidate-labels.json",[{k:v for k,v in r.items() if k!="page"} for r in rows])
            write(OUT/"unresolved.json",unresolved)
            # Continue gathering difficult cases until target or bounded cap.
            picked=select(rows,original)
            if picked and sum(r["rules"] is None for group in picked for r in group)>=80:
                break
        time.sleep(.4)
    write(OUT/"candidate-labels.json",[{k:v for k,v in r.items() if k!="page"} for r in rows])
    write(OUT/"unresolved.json",unresolved)
    selection=select(rows,original)
    if selection is None: raise RuntimeError("Not enough evidence-labeled, author-disjoint cases. Candidate files preserved; no fake labels.")
    dev,holdout=selection
    base=[fetch(r) for r in original]
    inputs=base+dev
    assert len(inputs)==150 and len(holdout)==50 and sum(r["expected"] for r in inputs)==75 and sum(r["expected"] for r in holdout)==25
    assert not ({host(r["url"]) for r in inputs}&{host(r["url"]) for r in holdout})
    def manifest(rows):
        return [{k:v for k,v in row.items() if k not in ("page","rules","rules_reason","fetch_error")} for row in rows]
    write(FREEZE/"development.json",manifest(inputs))
    write(FREEZE/"holdout.json",manifest(holdout))
    write(OUT/"development.json",manifest(inputs))
    write(OUT/"inputs.json",inputs)
    # Holdout snapshots/labels are not in the development model input artifact.
    write(OUT/"holdout-review.json",manifest(holdout))
    feeds=[]
    for url in (ROOT/"config/feeds.txt").read_text().splitlines():
        if not url.strip():continue
        try:
            status,_,raw=bot.get(url,8_000_000)
            feeds.append(dict(url=url,status=status,entries=len(list(bot.rss_items(raw)))))
        except Exception as e: feeds.append(dict(url=url,error=str(e)[:200]))
    write(OUT/"feed-check.json",feeds)
    categories=Counter(r["category"] for r in inputs+holdout)
    summary=dict(development=len(inputs),holdout=len(holdout),new_cases=150,
                 development_ambiguous=sum("fetch_error" not in r and r["rules"] is None for r in inputs),
                 holdout_ambiguous=sum(r["rules"] is None for r in holdout),
                 development_fetch_errors=sum("fetch_error" in r for r in inputs),
                 categories=dict(categories),candidate_pages_labeled=len(rows),
                 unresolved=len(unresolved),label_status="provisional source-evidence labels; independent human review still required",
                 seed=SEED)
    write(FREEZE/"summary.json",summary)
    write(OUT/"corpus-summary.json",summary)
    msg="## Expanded corpus\n\n"+ "\n".join("- "+k+": "+str(v) for k,v in summary.items())+"\n\nNo holdout inference performed. No production state or posts modified."
    print(msg,flush=True)
    import os
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:f.write(msg+"\n")

if __name__=="__main__":
    main()
