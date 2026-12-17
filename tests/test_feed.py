import unittest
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

if __name__=="__main__": unittest.main()
