import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from PIL import Image
import xml.etree.ElementTree as ET

import feed
import storage

NOW=1_800_000_000

def add(db,name,status,verdict,published=None,title=None,ai=0,rom=0,listing="",excerpt="",image=None,raw=None):
    url=f"https://a.itch.io/{name}"
    with db:
        db.execute("INSERT INTO releases(url,title,first_seen,last_seen,published,ai_assisted,rom,listing,status,excerpt,rss_image,raw_item) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (url,title or name,NOW,NOW,published,ai,rom,listing,status,excerpt,image,raw))
    if verdict is not None:
        storage.decision(db,url,verdict,"GB/GBC file in download listing" if verdict else "no","rules",ai=bool(ai),rom=bool(rom))
        with db: db.execute("UPDATE releases SET status=? WHERE url=?",(status,url))
    return url

def titles(rows): return [r["title"] for r in rows]

class ValidGamesTests(unittest.TestCase):
    def test_includes_classifier_yes_and_override_true_only(self):
        db=storage.connect(":memory:")
        add(db,"yes","posted",True)
        add(db,"no","rejected",False)
        add(db,"pending","pending",None)
        add(db,"archived","archived",None)
        forced=add(db,"forced","rejected",False)
        self.assertEqual(titles(feed.valid_games(db,{forced:True})),["forced","yes"])
    def test_override_false_removes_a_game(self):
        db=storage.connect(":memory:")
        url=add(db,"gone","posted",True)
        self.assertEqual(feed.valid_games(db,{url:False}),[])
    def test_deleted_post_removes_a_game(self):
        db=storage.connect(":memory:")
        url=add(db,"deleted","posted",True)
        with db: db.execute("INSERT INTO deleted_posts VALUES ('at://x',?,?,?)",(url,NOW,"deleted"))
        self.assertEqual(feed.valid_games(db,{}),[])
    def test_newest_publish_time_first_and_cap(self):
        db=storage.connect(":memory:")
        for i in range(5): add(db,f"g{i}","posted",True,published=NOW-i*100)
        self.assertEqual(titles(feed.valid_games(db,{},3)),["g0","g1","g2"])

class BuildTests(unittest.TestCase):
    def rows(self,*specs):
        db=storage.connect(":memory:")
        for i,kw in enumerate(specs): add(db,f"g{i}","posted",True,published=NOW-i,**kw)
        return feed.valid_games(db,{})
    def test_output_parses_and_escapes_titles(self):
        text=feed.build(self.rows(dict(title="Cats & <Dogs>")))
        item=ET.fromstring(text.encode()).find("channel/item")
        self.assertEqual(item.find("title").text,"Cats & <Dogs>")
        self.assertEqual(item.find("guid").text,item.find("link").text)
    def test_same_games_give_identical_bytes_and_build_date_is_newest_item(self):
        rows=self.rows(dict(),dict(ai=1,rom=1))
        self.assertEqual(feed.build(rows),feed.build(list(rows)))
        root=ET.fromstring(feed.build(rows).encode())
        self.assertEqual(root.find("channel/lastBuildDate").text,root.find("channel/item/pubDate").text)
    def test_stored_itch_item_is_written_unchanged(self):
        raw='<item><guid>https://a.itch.io/g0</guid><title>g0 [Free]</title><link>https://a.itch.io/g0</link><description><![CDATA[Hi & <b>\n<img src="x"/>]]></description><pubDate>Wed, 16 Dec 2026 16:05:38 GMT</pubDate><platforms><html>yes</html></platforms></item>'
        text=feed.build(self.rows(dict(raw=raw)))
        self.assertIn(raw,text)
        self.assertEqual(ET.fromstring(text.encode()).find("channel/item/description").text,'Hi & <b>\n<img src="x"/>')
    def test_rebuilt_item_uses_itch_element_names_and_leaves_out_bot_labels(self):
        text=feed.build(self.rows(dict(listing="[Free]",ai=1,rom=1,excerpt="A <b> game & more ]]> end",image="https://img.itch.zone/a.png")))
        item=ET.fromstring(text.encode()).find("channel/item")
        self.assertEqual([c.tag for c in item],["guid","title","plainTitle","imageurl","link","description","pubDate"])
        self.assertEqual(item.find("title").text,"g0 [Free]")
        self.assertEqual(item.find("plainTitle").text,"g0")
        self.assertEqual(item.find("description").text,'A <b> game & more ]]> end\n<img alt="g0" src="https://img.itch.zone/a.png"/>')
    def test_rebuilt_item_without_image_or_summary_is_valid(self):
        item=ET.fromstring(feed.build(self.rows(dict())).encode()).find("channel/item")
        self.assertFalse(item.find("description").text)
        self.assertIsNone(item.find("imageurl"))
    def test_empty_feed_is_valid(self):
        root=ET.fromstring(feed.build([]).encode())
        self.assertEqual(root.findall("channel/item"),[])


class DisclosureTests(unittest.TestCase):
    def test_filter_before_independent_limit_and_tie_break(self):
        db=storage.connect(":memory:")
        for i in reversed(range(202)):
            add(db,f"g{i:03}","posted",True,published=NOW-i//2,ai=int(i==0))
        self.assertEqual(titles(feed.valid_games(db,{})),[f"g{i:03}" for i in range(200)])
        self.assertEqual(titles(feed.valid_games(db,{},no_ai=True)),[f"g{i:03}" for i in range(1,201)])

    def test_overrides_observations_and_deleted_defaults(self):
        db=storage.connect(":memory:")
        forced=add(db,"forced","rejected",False)
        disclosed=add(db,"disclosed","rejected",False,ai=1)
        blocked=add(db,"blocked","posted",True)
        unknown=add(db,"unknown","archived",None)
        archived=add(db,"archived","archived",None)
        storage.observe(db,archived,True,"yes","rules","hash",False)
        checked=add(db,"checked","pending",None)
        storage.decision(db,checked,True,"Manual override","override","hash")
        deleted=add(db,"deleted","posted",True)
        reset=add(db,"reset","posted",True,ai=1)
        for url in (deleted,reset):
            storage.record_deletion(db,url,"at://post/"+url,"deleted")
        overrides={forced:True,disclosed:True,blocked:False,unknown:True,checked:True,reset:True}
        self.assertEqual(titles(feed.valid_games(db,overrides)),
                         ["archived","checked","disclosed","forced","reset","unknown"])
        self.assertEqual(titles(feed.valid_games(db,overrides,no_ai=True)),["archived","checked","forced"])

    def test_channel_identity_and_icon(self):
        with Image.open(feed.ROOT/"feed-icon.png") as icon:
            self.assertEqual((icon.format,icon.size),("PNG",(144,144)))
            icon.verify()
        for filtered,name in ((False,"feed.xml"),(True,"feed-no-ai.xml")):
            channel=ET.fromstring(feed.build([],no_ai=filtered)).find("channel")
            self.assertEqual(channel.find("{"+feed.ATOM+"}link").get("href"),feed.RAW+name)
            self.assertEqual(channel.findtext("ttl"),"60")
            self.assertEqual(channel.findtext("image/url"),feed.RAW+"feed-icon.png")
            for field in ("title","link"):
                self.assertEqual(channel.findtext("image/"+field),channel.findtext(field))
            for field in ("width","height"):
                self.assertEqual(channel.findtext("image/"+field),"144")
            self.assertEqual("AI" in channel.findtext("title"),filtered)
            self.assertEqual("AI" in channel.findtext("description"),filtered)

class RefreshTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        (self.root/"state").mkdir()
        (self.root/"config").mkdir()
        (self.root/"config/overrides.json").write_text("{}")
        self.db=storage.connect(self.root/"state/releases.sqlite3")
        self.addCleanup(self.db.close)
        self.full=self.root/"feed.xml"
        self.filtered=self.root/"feed-no-ai.xml"
        self.enterContext(patch.object(feed,"ROOT",self.root))
        self.enterContext(patch.dict("os.environ",CHECKPOINT_GIT="true"))
        self.commit=self.enterContext(patch.object(storage,"commit_files"))

    def test_refresh_both_once_then_only_changed_feed(self):
        raw="<item><title>A &amp; B</title></item>"
        add(self.db,"raw","posted",True,raw=raw)
        url=add(self.db,"fallback","posted",True,title="X & Y")
        feed.main()
        self.commit.assert_called_once_with([self.full,self.filtered],"Refresh release feeds")
        for path in (self.full,self.filtered):
            self.assertIn(raw,path.read_text())
            self.assertEqual([item.findtext("title") for item in ET.parse(path).findall("channel/item")],
                             ["X & Y","A & B"])
        self.commit.reset_mock()
        with patch.object(Path,"replace",side_effect=AssertionError("unexpected rewrite")):
            feed.main()
        self.commit.assert_not_called()
        with self.db:
            self.db.execute("UPDATE releases SET ai_assisted=1 WHERE url=?",(url,))
        feed.main()
        self.commit.assert_called_once_with([self.filtered],"Refresh release feeds")
        self.assertEqual(len(ET.parse(self.filtered).findall("channel/item")),1)
        self.commit.reset_mock()
        add(self.db,"disclosed","posted",True,ai=1)
        feed.main()
        self.commit.assert_called_once_with([self.full],"Refresh release feeds")

    def test_invalid_older_filtered_item_preserves_both_files(self):
        for path in (self.full,self.filtered):
            path.write_text("original")
        for i in range(200):
            add(self.db,str(i),"posted",True,ai=1)
        add(self.db,"older","posted",True,published=NOW-1,raw="<item>")
        with self.assertRaises(ET.ParseError):
            feed.main()
        self.commit.assert_not_called()
        for path in (self.full,self.filtered):
            self.assertEqual(path.read_text(),"original")

    def test_missing_state_and_checkpoint_errors_propagate(self):
        self.commit.side_effect=RuntimeError("push failed")
        with self.assertRaisesRegex(RuntimeError,"push failed"):
            feed.main()
        self.db.close()
        (self.root/"state/releases.sqlite3").unlink()
        with self.assertRaises(sqlite3.OperationalError):
            feed.main()
        self.commit.assert_called_once()

if __name__=="__main__": unittest.main()
