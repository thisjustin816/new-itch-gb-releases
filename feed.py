"""Write the full and disclosure-filtered RSS 2.0 feeds, newest first.

Each item is the itch feed item stored when the game was last seen, byte for byte. A game whose item was
never stored gets one rebuilt from the stored fields in the same shape. The bot's post text and
classification never appear.
"""
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from defusedxml import ElementTree as ET

import metrics
import storage

ROOT = Path(__file__).resolve().parent
PROJECT = "https://github.com/thisjustin816/new-itch-gb-releases"
RAW = "https://raw.githubusercontent.com/thisjustin816/new-itch-gb-releases/main/"
FULL = "feed.xml"
FILTERED = "feed-no-ai.xml"
LIMIT = 200
ATOM = "http://www.w3.org/2005/Atom"
QUOTE = {'"': "&quot;"}

def valid_games(db, verdicts, limit=LIMIT, *, no_ai=False):
    """Newest-first rows for games the owner or the classifier marked yes, with their itch item."""
    known = metrics.release_answers(db, verdicts, 0)
    rows = []
    for url, answer in known.items():
        if not answer["answer"] or (no_ai and answer["ai"]):
            continue
        r = db.execute("""SELECT r.*, d.provider, d.content_hash FROM releases r
            LEFT JOIN decisions d ON d.release_url=r.url WHERE r.url=?""", (url,)).fetchone()
        # A page-based override stores a hash but no observation. A deletion
        # override resets ai_assisted to zero without reading the page.
        checked = r["content_hash"] if r["provider"] == "override" else answer["provider"]
        if no_ai and not checked:
            continue
        rows.append(dict(url=url, title=r["title"], listing=r["listing"] or "", excerpt=r["excerpt"],
                         image=r["rss_image"], raw=r["raw_item"], when=r["published"] or r["first_seen"]))
    rows.sort(key=lambda x: (-x["when"], x["url"]))
    return rows[:limit]

def item(g):
    """The itch item for a game: the stored one, or a rebuild in itch's element order."""
    if g["raw"]:
        return g["raw"]
    cdata = g["excerpt"].replace("]]>", "]]]]><![CDATA[>")
    if g["image"]:
        cdata += '\n<img alt="%s" src="%s"/>' % (escape(g["title"], QUOTE), escape(g["image"], QUOTE))
    out = ["<item>", "<guid>%s</guid>" % escape(g["url"]),
           "<title>%s</title>" % escape(" ".join(x for x in (g["title"], g["listing"]) if x)),
           "<plainTitle>%s</plainTitle>" % escape(g["title"])]
    if g["image"]:
        out.append("<imageurl>%s</imageurl>" % escape(g["image"]))
    out += ["<link>%s</link>" % escape(g["url"]), "<description><![CDATA[%s]]></description>" % cdata,
            "<pubDate>%s</pubDate>" % date(g["when"]), "</item>"]
    return "".join(out)

def build(rows, *, no_ai=False):
    """Deterministic feed text: the same games always produce the same bytes, so an unchanged feed makes no commit."""
    title = "New itch GB releases"
    description = "Game Boy and Game Boy Color games on itch.io that the bot judged valid, newest first."
    if no_ai:
        title += " (no AI assistance disclosed)"
        description = "Game Boy and Game Boy Color games with no AI assistance disclosed on itch.io when checked, newest first."
    head = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<rss version="2.0" xmlns:atom="%s">' % ATOM, "<channel>",
            f"<title>{title}</title>",
            f"<link>{PROJECT}</link>",
            f"<description>{description}</description>",
            f'<atom:link href="{RAW}{FILTERED if no_ai else FULL}" rel="self" type="application/rss+xml"/>',
            "<ttl>60</ttl>",
            f"<image><url>{RAW}feed-icon.png</url><title>{title}</title><link>{PROJECT}</link>"
            "<width>144</width><height>144</height>"
            "<description>Game Boy pixel art by @manoart, inspired by u/RachelsHam’s controller series. "
            "https://imgur.com/gallery/classic-game-boy-pixel-art-isIqAZZ</description></image>"]
    if rows:
        head.append("<lastBuildDate>%s</lastBuildDate>" % date(rows[0]["when"]))
    text = "\n".join(head + [item(g) for g in rows] + ["</channel>", "</rss>"]) + "\n"
    ET.fromstring(text.encode("utf-8"))
    return text

def date(ts):
    return format_datetime(datetime.fromtimestamp(ts, timezone.utc), usegmt=True)

def main():
    verdicts, _, _ = storage.load_overrides((ROOT / "config/overrides.json").read_text())
    # Read one snapshot. A missing database must never produce two empty feeds.
    uri = (ROOT / "state/releases.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        outputs = {ROOT / name: build(valid_games(db, verdicts, no_ai=filtered), no_ai=filtered).encode()
                   for name, filtered in ((FULL, False), (FILTERED, True))}
    changed = [path for path, data in outputs.items() if not path.exists() or path.read_bytes() != data]
    if not changed:
        return
    # Validate both feeds and finish all writes before replacing either file.
    with TemporaryDirectory(dir=ROOT) as tmp:
        for path in changed:
            (Path(tmp) / path.name).write_bytes(outputs[path])
        for path in changed:
            (Path(tmp) / path.name).replace(path)
            print(f"{path.name} updated")
    if os.getenv("CHECKPOINT_GIT") == "true":
        storage.commit_files(changed, "Refresh release feeds")

if __name__ == "__main__":
    main()
