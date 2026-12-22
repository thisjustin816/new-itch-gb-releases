"""Write feed.xml: every Game Boy game the bot judged valid, newest first, as an RSS 2.0 feed.

Each item is the itch feed item stored when the game was last seen, byte for byte. A game whose item was
never stored gets one rebuilt from the stored fields in the same shape. The bot's post text and
classification never appear.
"""
import os
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

from defusedxml import ElementTree as ET

import metrics
import storage

ROOT = Path(__file__).resolve().parent
SELF_URL = "https://raw.githubusercontent.com/thisjustin816/new-itch-gb-releases/main/feed.xml"
LIMIT = 200
ATOM = "http://www.w3.org/2005/Atom"
QUOTE = {'"': "&quot;"}

def valid_games(db, verdicts, limit=LIMIT):
    """Newest-first rows for games the owner or the classifier marked yes, with their itch item."""
    known = metrics.release_answers(db, verdicts, 0)
    rows = []
    for url in known:
        r = db.execute("SELECT * FROM releases WHERE url=?", (url,)).fetchone()
        if known[url]["answer"]:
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

def build(rows):
    """Deterministic feed text: the same games always produce the same bytes, so an unchanged feed makes no commit."""
    head = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<rss version="2.0" xmlns:atom="%s">' % ATOM, "<channel>",
            "<title>New itch GB releases</title>",
            "<link>https://github.com/thisjustin816/new-itch-gb-releases</link>",
            "<description>Game Boy and Game Boy Color games on itch.io that the bot judged valid, newest first.</description>",
            '<atom:link href="%s" rel="self" type="application/rss+xml"/>' % SELF_URL]
    if rows:
        head.append("<lastBuildDate>%s</lastBuildDate>" % date(rows[0]["when"]))
    text = "\n".join(head + [item(g) for g in rows] + ["</channel>", "</rss>"]) + "\n"
    ET.fromstring(text.encode("utf-8"))
    return text

def date(ts):
    return format_datetime(datetime.fromtimestamp(ts, timezone.utc), usegmt=True)

def main():
    db = storage.connect(ROOT / "state/releases.sqlite3")
    verdicts, _, _ = storage.load_overrides((ROOT / "config/overrides.json").read_text())
    text = build(valid_games(db, verdicts))
    path = ROOT / "feed.xml"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8")
    print("feed.xml updated")
    if os.getenv("CHECKPOINT_GIT") == "true":
        storage.commit_file(path, "Refresh release feed")

if __name__ == "__main__":
    main()
