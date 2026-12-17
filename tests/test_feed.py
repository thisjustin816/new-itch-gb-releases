import unittest
import xml.etree.ElementTree as ET

import feed
import storage

NOW=1_800_000_000

def add(db,name,status,verdict,published=None,title=None,ai=0,rom=0,listing="[Free]"):
    url=f"https://a.itch.io/{name}"
    with db:
        db.execute("INSERT INTO releases(url,title,first_seen,last_seen,published,ai_assisted,rom,listing,status) VALUES (?,?,?,?,?,?,?,?,?)",
                   (url,title or name,NOW,NOW,published,ai,rom,listing,status))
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
    def test_notes_and_categories(self):
        root=ET.fromstring(feed.build(self.rows(dict(ai=1,rom=1))).encode())
        item=root.find("channel/item")
        self.assertEqual(item.find("description").text,"[Free] | Game Boy ROM | AI-assisted")
        self.assertEqual([c.text for c in item.findall("category")],["Game Boy ROM","AI-assisted"])
    def test_empty_feed_is_valid(self):
        root=ET.fromstring(feed.build([]).encode())
        self.assertEqual(root.findall("channel/item"),[])

if __name__=="__main__": unittest.main()
