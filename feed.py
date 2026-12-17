"""Write feed.xml: every Game Boy game the bot judged valid, newest first, as an RSS 2.0 feed.

Each item carries what itch's own feed gave for the game (title with its price and genre tags, link, date,
image and summary), not the bot's post text or classification."""
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

import metrics
import storage

ROOT = Path(__file__).resolve().parent
SELF_URL = "https://raw.githubusercontent.com/thisjustin816/new-itch-gb-releases/main/feed.xml"
LIMIT = 200
ATOM = "http://www.w3.org/2005/Atom"

def valid_games(db, verdicts, limit=LIMIT):
    """Newest-first rows for games the owner or the classifier marked yes, with their itch publish time."""
    known = metrics.release_answers(db, verdicts, 0)
    rows = []
    for url, k in known.items():
        if not k["answer"]:
            continue
        r = db.execute("SELECT title,listing,published,first_seen,excerpt,rss_image FROM releases WHERE url=?", (url,)).fetchone()
        rows.append(dict(url=url, title=" ".join(x for x in (r["title"], r["listing"]) if x),
                         when=r["published"] or r["first_seen"], excerpt=r["excerpt"], image=r["rss_image"]))
    rows.sort(key=lambda x: (-x["when"], x["url"]))
    return rows[:limit]

def build(rows):
    """Deterministic feed text: the same games always produce the same bytes, so an unchanged feed makes no commit."""
    ET.register_namespace("atom", ATOM)
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = "New itch GB releases"
    ET.SubElement(ch, "link").text = "https://github.com/thisjustin816/new-itch-gb-releases"
    ET.SubElement(ch, "description").text = "Game Boy and Game Boy Color games on itch.io that the bot judged valid, newest first."
    ET.SubElement(ch, "language").text = "en-us"
    ET.SubElement(ch, "{%s}link" % ATOM, href=SELF_URL, rel="self", type="application/rss+xml")
    if rows:
        ET.SubElement(ch, "lastBuildDate").text = date(rows[0]["when"])
    for g in rows:
        item = ET.SubElement(ch, "item")
        ET.SubElement(item, "title").text = g["title"]
        ET.SubElement(item, "link").text = g["url"]
        ET.SubElement(item, "guid", isPermaLink="true").text = g["url"]
        ET.SubElement(item, "pubDate").text = date(g["when"])
        body = ""
        if g["image"]:
            body += '<img src="%s" />' % escape(g["image"], {'"': "&quot;"})
        if g["excerpt"]:
            body += escape(g["excerpt"])
        if body:
            ET.SubElement(item, "description").text = body
    ET.indent(rss)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode") + "\n"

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
