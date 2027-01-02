"""Page extraction, definitive rules and the local-model classifier."""
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from bs4 import BeautifulSoup
from local_model import LocalModel

GB_EMU=r"\b(?:SameBoy|Gambatte|binjgb|wasmboy|BGB)\b"
GB_DEV=r"\b(?:GB[\s._-]?Studio|GBDK(?:-2020)?|hUGEDriver|CrossZGB|RGBDS)\b"
# "Made with GB Studio" in the description. A bare mention is not enough: developers also write about starting in GB Studio and moving on.
MADE_WITH_GB_DEV=r"\b(?:made|built|created|developed|coded|programmed|designed|written|produced|powered)\s+(?:entirely\s+|completely\s+|solely\s+|fully\s+)?(?:with|in|using|on)\s+(?:the\s+)?(?:GB[\s._-]?Studio|GBDK(?:-2020)?)\b"
PATCH_NAME=r"\bpatch(?:es)?\b"
PATCH_FILE=r"\.(?:bps|ips|ups|xdelta|ppf)(?![\w.])"
# The page tells the player to supply a ROM or original game of their own.
OWN_ROM=r"\b(?:supply|provide|needs?|requires?|select|bring|use|(?:must|should)\s+(?:have|own))\s+your\s+(?:own\s+(?:original\s+)?|original\s+)(?:(?:(?!(?:to|and|or|with|on|in|for|then|the|a)\s)[\w-]+\s+){0,4}?ROMs?|(?<=original\s)game(?!\s*boy))\b"
MOVED_ON=r"\b(?:not|never|n't|no longer|originally|initially|started|begun|began|prototyp\w*|before|then|switched|moved|migrat\w*|ported|rewrote|rewritten|remak\w*)\b"
GB=r"\b(?:Game\s*Boy\s+Colou?r|Game\s*Boy(?!\s+Advance)|DMG|GBC|CGB|Super\s+Game\s+Boy|SGB)\b"
GBA=r"\b(?:Game\s*Boy\s+Advance|GBA)\b"
ENGINE=r"\b(?:Godot|Unity|RPG Maker|GameMaker|Game Maker|GDevelop|Construct|PICO-8)\b"
HARDWARE=r"\b(?:original|real|actual)\s+(?:Game\s*Boy\s+(?:Colou?r\s+)?)?hardware\b|\bflash\s*carts?\b|\bGame\s*Boy\s+(?:Colou?r\s+)?emulators?\b|\bGBC?\s+emulators?\b"
ROM_TERMS=r"\brom\b|\.gbc?\b|flash\s*cart|cartridge|hardware|emulat"
DESKTOP={"windows","macos","linux","android"}
# A GB/GBC ROM is at most 8 MB, so a ROM download, even zipped with extras, stays well under this.
LARGE_UPLOAD_MB=16
SIZE=r"(\d+(?:\.\d+)?)\s*(kB|MB|GB)\b"
ROM_UPLOAD_MB=8
# Recognized GB/GBC runtime scripts and structured EmulatorJS configuration.
GB_RUNTIME=re.compile(r"(?:binjgb|wasmboy|gameboy|gbc|gameboycore|gambatte|sameboy)"
                      r"(?:[._-](?:min|wasm|umd|esm|[0-9]+))*\.js$",re.I)
MODULE_IMPORT=re.compile(r"""(?:^|[;\n])\s*import\s+(?:[\w\s{},*]+\s+from\s*)?(['"])([^'"\s]+)\1""")
EJS_CORE=re.compile(r"""\bEJS_core\s*=\s*(['"])(?:gb|gbc|gambatte|sameboy)\1""",re.I)
ROM_PATH=r"""[\w./% -]+\.gbc?(?:\?[^'"`\s]*)?"""
QUOTED_ROM=re.compile(r"""(['"`])("""+ROM_PATH+r""")\1""",re.I)
OTHER_SYSTEM=r"\b(?:NES|SNES|Famicom|Genesis|Mega\s*Drive|Master\s*System|PC\s*Engine|Atari|MSX|ZX|Spectrum|C64|Amstrad|N64|Neo\s*Geo|Game\s*Gear|Pok[eé]mon\s*Mini|Mega\s*Duck|Dreamcast)\b"
# An edition for the Playdate, which can list a Game Boy tool it was first made with. "Playdate" alone is also an ordinary title word.
PLAYDATE_EDITION=r"\bPlaydate\s+(?:edition|version|port)\b|\bfor\s+(?:the\s+)?Playdate\b"
# Itch lists both the filename and the filename with a size. A duplicate
# download can carry a numeric suffix between .pdx and .zip.
PLAYDATE_FILE=r"\.pdx(?:\s*\(\d+\))?(?:\.zip)?(?:\s+"+SIZE+r")?\s*$"
GB_INSPIRED=r"(?:"+GB+r")[\s-]+inspired\b|\binspired by (?:the )?(?:"+GB+r")"
GB_DISTRIBUTION=(r"\b(?:Game\s*Boy(?: Colou?r)?|GBC?|GB[\s._-]?Studio|GBDK(?:-2020)?)[ -]+(?:ROM|build|version|port|source|download|edition)\b"
                 r"|\b(?:source(?: code)?|ROM|build|download) for (?:the )?(?:Game\s*Boy|GBC?)\b")
# Any wording that hints at a Game Boy build, wider than GB: "GB" alone unless it is a storage size, and common non-English names.
GB_HINT=r"(?<![A-Za-z])(?<!\d)(?<!\d )GB(?![A-Za-z])|ゲームボーイ|게임\s*보이|гейм\s*бой"
INSTALL_COMPATIBILITY=r"\b(?:flash\s*cart(?:ridge)?|real hardware|emulator|cartridge|play|run|requires?|requirements?)\b"
def match(p,s):return re.search(p,s,re.I)

def tag_key(tag):return re.sub(r"[^a-z0-9]","",tag.lower())
def load_tag_trust(text):
    """({strict tags}, {trusted tags}) from config/tag_trust.txt; unknown lines raise so a typo cannot loosen the rule."""
    tiers={"strict":set(),"trusted":set()}
    for line in text.splitlines():
        line=line.split("#",1)[0].strip()
        if not line:continue
        tier,_,tag=line.partition(" ")
        if tier not in tiers or not tag_key(tag):raise ValueError("Bad line in tag_trust.txt: "+line)
        tiers[tier].add(tag_key(tag))
    return tiers["strict"],tiers["trusted"]
STRICT_TAGS,TRUSTED_TAGS=load_tag_trust(Path(__file__).with_name("config").joinpath("tag_trust.txt").read_text())
def strict_page(tags,strict=None,trusted=None):
    """True when a page has a strict tag and no trusted tag; a missing tags row is never strict."""
    keys={tag_key(t) for t in tags.split(",")}-{""}
    strict=STRICT_TAGS if strict is None else strict
    trusted=TRUSTED_TAGS if trusted is None else trusted
    return bool(keys&strict) and not keys&trusted
# File names join words with "_", "-" or ".", which regex word boundaries treat as part of a word.
def words(name):return re.sub(r"[_\-.]+"," ",name)

def text(n):
    if not n:return ""
    return n.get_text(" ",strip=True)

def unique(items):
    return list(dict.fromkeys(x for x in items if x))

def web_emulator_evidence(entry_page):
    """Return a classifier hint and stronger evidence of a declared runtime."""
    soup=BeautifulSoup(entry_page,"html.parser")
    scripts=[script for script in soup.find_all("script")
             if script.get("type","").lower() in ("","module","text/javascript","application/javascript")]
    script_urls=[script.get("src","") for script in scripts]
    for script in scripts:
        if script.get("type","").lower()=="module":
            script_urls.extend(path for _,path in MODULE_IMPORT.findall(script.get_text()))
    sources=[]
    for url in script_urls:
        try:
            source=urlsplit(url)
            if source.scheme in ("","https"):
                sources.append(source.path.rsplit("/",1)[-1])
        except ValueError:
            continue
    inline="\n".join(script.get_text() for script in scripts)
    if not scripts and soup.find() is None:
        inline=entry_page  # Some entry responses contain standalone JavaScript.
    core=bool(EJS_CORE.search(inline))
    rom_hint=bool(QUOTED_ROM.search(inline) and (scripts or match(r"\b(?:loadRom|fetch)\s*\(",inline)))
    gambatte=False
    for frame in soup.select("iframe[src]"):
        try:
            source=urlsplit(frame["src"])
            if source.scheme in ("","https") and "gambatte" in source.path.lower().split("/"):
                gambatte=any(match(r"^"+ROM_PATH+r"$",rom) for rom in parse_qs(source.query).get("rom",[]))
                if gambatte:
                    break
        except ValueError:
            continue
    data_rom=any(match(r"^"+ROM_PATH+r"$",node["data-rom"]) for node in soup.select("[data-rom]"))
    runtime=gambatte or any(GB_RUNTIME.fullmatch(src) for src in sources)
    verified=runtime or (core and any(src.lower()=="loader.js" for src in sources))
    return verified or core or data_rom or rom_hint,verified

def web_emulator(entry_page):
    return web_emulator_evidence(entry_page)[0]

def extract(raw,base):
    soup=BeautifulSoup(raw,"html.parser")
    title=text(soup.select_one("h1.game_title, .game_title, h1"))
    subtitle=text(soup.select_one(".game_info .game_type, .game_header .game_type, .game_info_panel_widget .game_type, .game_type"))
    install=unique(text(n) for n in soup.select(".install_instructions, .install_instructions_widget"))
    # Heading fallback for layouts without the usual class. Never include comments.
    if not install:
        for heading in soup.select("h2,h3,h4"):
            if text(heading).casefold()=="install instructions":
                for sibling in heading.next_siblings:
                    if getattr(sibling,"name",None) in ("h1","h2","h3","h4"):break
                    if getattr(sibling,"name",None):
                        val=text(sibling)
                        if val:install.append(val)
    # Prefer exact upload display names, including donation/pay-what-you-want lists.
    names=unique(text(n) for n in soup.select(".upload_list_widget .upload_name, .upload_list_widget .name, .uploads .upload_name, .upload_list .upload_name"))
    if not names:names=unique(base["files"])
    # Include creator description blocks rather than flattening every child node.
    desc=soup.select_one(".formatted_description")
    blocks=[]
    if desc:
        for n in desc.select("p,li,h2,h3,h4,tr,pre"):
            if n.find_parent(["li","tr","pre"]) is not None:continue
            v=text(n)
            if v:blocks.append(v)
        if not blocks:blocks=[text(desc)]
    blocks=unique(blocks)
    # Keep relevant technical paragraphs even if they occur deep in a long description.
    signal=r"game\s*boy|gbc|dmg|cgb|gba|sameboy|gambatte|gbdk|gb studio|bgb|rom\b|flash.?cart|cartridge|emulat|hardware|\.gb[ac]?\b|ips\b|bps\b|patch|unity|godot|windows|pico-8|control|button|start|select|engine"
    chosen=unique([*blocks[:4],*[b for b in blocks if match(signal,b)],*blocks[4:]])
    records=[]
    def add(section,value):
        value=" ".join(value.split())
        if not value:return
        # Each bounded line is quoted exactly from this extracted snapshot.
        for i in range(0,min(len(value),1600),400):
            records.append((section,value[i:i+400]))
    add("Title",title)
    add("Distribution",subtitle)
    for k in ("made with","platforms","category","tags","genre","content"):
        if base["meta"].get(k):add("Metadata "+k,base["meta"][k])
    for item in names[:25]:add("Download",item)
    for item in install[:8]:add("Install",item)
    if base.get("weak_web_emulator_hint"):
        add("Browser build","GB/GBC ROM or emulator reference in the entry page. The runtime is unverified.")
    for item in chosen[:45]:add("Description",item)
    evidence=[]
    total=0
    for section,value in records:
        if total+len(value)>12000:break
        evidence.append({"id":len(evidence)+1,"section":section,"text":value})
        total+=len(value)+len(section)+12
    data=dict(base,title=title,subtitle=subtitle,install=install,files=names,evidence=evidence,
              description_blocks=blocks)
    # Exact visible file extension only. ZIP names are not proof of contained files.
    data["gb"]=bool(match(r"\.gbc?(?![\w.])"," ".join(names)))
    data["gba"]=bool(match(r"\.gba(?![\w.])"," ".join(names)))
    data["uploads"]=[(n,float(m[1])*{"kb":1/1024,"mb":1,"gb":1024}[m[2].lower()]) for n in names for m in [match(SIZE,n)] if m]
    data["sizes"]=[size for _,size in data["uploads"]]
    data["content"]="\n".join(f'{e["section"]}: {e["text"]}' for e in evidence)
    return data

def mentions_gb_distribution(blocks):
    # A separate purchase in another sentence may refer to a soundtrack or other extras.
    for block in blocks:
        for sentence in re.split(r"(?<=[.!?])\s+",block):
            if match(GB_DISTRIBUTION,sentence) and not match(r"\b(?:separate(?:ly)?|elsewhere)\b",sentence):
                return True
    return False

def rule(page):
    engine=page["meta"].get("made with","")
    title=page["title"]
    install=" ".join(page["install"])
    description=[e["text"] for e in page["evidence"] if e["section"]=="Description"]
    platforms={p.strip().lower() for p in page["meta"].get("platforms","").split(",") if p.strip()}
    # Explicit title identifies the target edition; tags and references to
    # another project do not establish compatibility for this release.
    gba_title=bool(match(GBA,title) and not match(GB,title))
    if gba_title and not page["gb"] and not match(GB,install):
        return False,"Title explicitly identifies Game Boy Advance edition"
    if match(PLAYDATE_EDITION,title) and not page["gb"] and not page.get("verified_emulator") and not match(GB,title):
        return False,"Title explicitly identifies Playdate edition"
    # A patch needs the player's own ROM, so a page whose downloads are all patches releases no game. A browser build that runs an emulator means the page offers something playable.
    if page["files"] and all(match(PATCH_FILE,f) or match(PATCH_NAME,words(f)) for f in page["files"]) and not page.get("web_emulator"):
        return False,"Patch only, needs the player's own ROM"
    if not page["gb"] and not page.get("web_emulator") and any(match(OWN_ROM,b) for b in [*page["install"],*description]):
        return False,"Needs the player's own ROM"
    names=words(" ".join(page["files"]))
    prose=" ".join([title,page["subtitle"],install,*description])
    gb_prose=match(GB,prose)
    gb_text=gb_prose or match(GB,names)
    # A general engine listed with a GB tool (a wrapper around a GB ROM, say) is
    # rejected only when nothing else on the page names the Game Boy.
    mixed_engine=bool(match(ENGINE,engine) and match(GB_DEV,engine))
    if page["gb"] and match(ENGINE,engine):
        return None
    if match(ENGINE,engine) and not (mixed_engine and gb_text):return False,"Made with: "+engine
    if page["gba"] and not page["gb"]:return False,"GBA-only download listing"
    # Downloads named for the GBA, none named for the Game Boy, on a page whose text names only the GBA.
    if not page["gb"] and match(GBA,names) and not gb_text:
        return False,"Downloads are named for the GBA only"
    if page["gb"]:return True,"GB/GBC file in download listing"
    if page.get("web_emulator") and not gba_title:
        return True,"Browser build runs a GB/GBC emulator"
    tags={tag_key(t) for t in page["meta"].get("tags","").split(",")}-{""}
    unread_build=page.get("web_emulator") is None and "html5" in platforms
    # A Playdate package can embed an emulator or link to a different GB
    # release. Look for a separate distribution here, not an emulator name.
    files=page["files"]
    pdx_only=files and all(match(PLAYDATE_FILE,f) for f in files)
    playdate_style=("playdate" in tags or platforms=={"playdate"}) and match(GB_INSPIRED,prose)
    if (pdx_only or playdate_style) and not unread_build and not page.get("weak_web_emulator_hint"):
        other=words(" ".join(f for f in files if not match(PLAYDATE_FILE,f)))
        gb_archive=match(GB,other) or match(GB_HINT,other) or match(GB_DEV,other)
        blocks=[title,page["subtitle"],*page["install"],*page.get("description_blocks",description)]
        if not gb_archive and not mentions_gb_distribution(blocks):
            return False,"Playdate-only release"
    # Strong installation evidence is scoped to the actual release.
    if match(GB_EMU,install) and not gba_title:
        return True,"Installation instructions name a GB/GBC emulator"
    if match(GB,install) and match(INSTALL_COMPATIBILITY,install):
        if not gba_title:return True,"Installation instructions specify GB/GBC hardware or emulator"
    if match(GB_DEV,engine) and not mixed_engine and not gba_title:
        return True,"Made with: "+engine
    # The page says it was made with a Game Boy tool, with no other engine and no change of tools in the same paragraph.
    if not gba_title and any(match(MADE_WITH_GB_DEV,b) and not match(ENGINE,b) and not match(MOVED_ON,b) for b in description):
        return True,"Description says it was made with a Game Boy development tool"
    # One description paragraph naming GB/GBC together with hardware, a flash cart or a GB emulator.
    if not gba_title and any(match(GB,b) and match(HARDWARE,b) and not match(GBA,b) for b in description):
        return True,"Description says it runs on GB/GBC hardware or emulators"
    if not gba_title and any(match(GB_EMU,b) for b in description):
        return True,"Description names a GB/GBC emulator"
    # A small download labeled as a ROM or for Game Boy, on a page that names the Game Boy,
    # when no download is for the GBA or another system.
    if (not gba_title and not match(GBA,names) and not match(OTHER_SYSTEM,names) and gb_text
            and any(size<=ROM_UPLOAD_MB and (match(r"\brom\b",n) or match(GB,n)) for n,size in ((words(n),size) for n,size in page["uploads"]))):
        return True,"Small ROM or Game Boy download"
    # Desktop builds this large are not a ROM, and nothing on the page offers one.
    if (platforms and platforms<=DESKTOP and page["sizes"] and min(page["sizes"])>LARGE_UPLOAD_MB
            and not match(GB," ".join([title,page["subtitle"],install]))
            and not any(match(ROM_TERMS,b) or match(GB_DEV,b) for b in description)):
        return False,"Desktop-only downloads, all over "+str(LARGE_UPLOAD_MB)+" MB, with no ROM"
    # A browser-only release whose build loads no GB/GBC emulator. A failed build fetch is None, not False.
    if page.get("web_emulator") is False and platforms=={"html5"} and not page["files"]:
        return False,"Browser-only build without a GB/GBC emulator"
    # A jam tag alone is insufficient. A ROM or emulator reference in the build warrants model review.
    if strict_page(page["meta"].get("tags","")) and not gb_text and not page.get("weak_web_emulator_hint"):
        return False,"Jam tag only, with no Game Boy evidence"
    # Downloads are listed, but only a page tag suggests the Game Boy. A page with no downloads may still get its ROM, and a browser build that could not be read may be one, so those stay with the model.
    if (page["files"] and any(t.startswith(("gameboy","gb","dmg","sgb")) for t in tags) and not tags&TRUSTED_TAGS and not unread_build and not match(GB_DEV,engine)
            and not match(r"(?<![A-Za-z])GB(?![A-Za-z])",title)):
        files=[re.sub(SIZE+r"\s*$","",f,flags=re.I) for f in page["files"]]
        said=words(" ".join([title,page["subtitle"],install,*description,*files]))
        if not any(match(p,said) for p in (GB,GB_HINT,GB_DEV,GB_EMU,ROM_TERMS)):
            return False,"Game Boy tag only, with no other Game Boy evidence"
    # Deliberately leave patch, archive, and title-only GB cases for model review.
    return None

SCHEMA={"type":"object","properties":{"verdict":{"type":"boolean"},"evidence_ids":{"type":"array","items":{"type":"integer"},"minItems":1,"maxItems":4}},"required":["verdict","evidence_ids"],"additionalProperties":False}
class Classifier(LocalModel):
    def classify(self,page):
        if not self.ready:raise RuntimeError("Model not initialized")
        instructions=Path(__file__).with_name("config").joinpath("prompt.md").read_text()
        evidence=page["evidence"]
        if not evidence:raise RuntimeError("No extracted evidence")
        payload=json.dumps(evidence,ensure_ascii=False)
        r=self.http.post(self.base+"/api/generate",json={"model":self.model,"system":instructions,"prompt":payload,"stream":False,
            "format":SCHEMA,"keep_alive":"10m","options":{"temperature":0,"seed":42,"num_ctx":8192,"num_predict":100,"num_thread":4}},timeout=(10,240))
        r.raise_for_status()
        data=r.json()
        self.last_metrics={k:data.get(k) for k in ("total_duration","load_duration","prompt_eval_duration","eval_duration","prompt_eval_count","eval_count")}
        if data.get("done_reason")=="length":raise RuntimeError("Model response truncated")
        obj=json.loads(data["response"])
        ids=obj.get("evidence_ids")
        if set(obj)!={"verdict","evidence_ids"} or type(obj["verdict"]) is not bool or not isinstance(ids,list) or not 1<=len(ids)<=4 or any(type(i) is not int or not 1<=i<=len(evidence) for i in ids):
            raise RuntimeError("Invalid evidence references")
        self.last_evidence=[evidence[i-1] for i in dict.fromkeys(ids)]
        # Render verified source excerpts, not invented free-text rationale.
        reason="; ".join(e["section"]+": "+e["text"] for e in self.last_evidence)
        return obj["verdict"],reason
