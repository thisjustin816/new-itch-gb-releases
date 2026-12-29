import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import classifier
import storage
import bot
from PIL import Image

class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=storage.connect(Path(self.tmp.name)/"db.sqlite3")
        self.url="https://test.itch.io/game"
        self.feed="https://itch.io/games/newest/tag-gameboy.xml"
        self.item=dict(url=self.url,title="Game",published=100,excerpt="Text")
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def test_dedup_membership_and_queue(self):
        self.assertEqual(storage.discover(self.db,self.feed,[self.item],now=200),1)
        self.assertEqual(storage.discover(self.db,self.feed,[self.item],now=300),0)
        self.assertEqual(storage.discover(self.db,self.feed+"2",[self.item],now=300),0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM release_feeds").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT status FROM releases").fetchone()[0],"pending")
    def test_bootstrap_only(self):
        self.assertEqual(storage.discover(self.db,self.feed,[self.item],bootstrap_days=1,now=100000),0)
        # The item skipped by the first read stays skipped on later reads.
        self.assertEqual(storage.discover(self.db,self.feed,[self.item],bootstrap_days=1,now=100001),0)
        # A URL first seen after the baseline is new even when itch dates it long ago.
        late=dict(self.item,url="https://test.itch.io/late")
        self.assertEqual(storage.discover(self.db,self.feed,[self.item,late],bootstrap_days=1,now=200000),1)
    def test_retry_and_post(self):
        storage.discover(self.db,self.feed,[self.item],now=200)
        storage.fail(self.db,self.url,"classify","timeout")
        row=self.db.execute("SELECT * FROM releases").fetchone()
        self.assertEqual(row["retries"],1)
        self.assertGreater(row["next_retry"],0)
        storage.decision(self.db,self.url,True,"ROM","rules")
        row=self.db.execute("SELECT * FROM releases").fetchone()
        self.assertEqual(row["status"],"accepted")
        self.assertEqual(row["retries"],0)
        storage.posted(self.db,self.url,"at://did:plc:test/app.bsky.feed.post/key","cid")
        self.assertEqual(self.db.execute("SELECT status FROM releases").fetchone()[0],"posted")
    def test_archive_and_key(self):
        with self.db:
            self.db.execute("INSERT INTO releases(url,title,first_seen,last_seen,status) VALUES (?,?,0,0,'archived')",
                            (storage.canonical(self.url+"?foo=1"),"Archived"))
        storage.discover(self.db,self.feed,[self.item],now=200)
        self.assertEqual(self.db.execute("SELECT status FROM releases").fetchone()[0],"archived")
        self.assertEqual(storage.record_key(self.url),storage.record_key(self.url+"/#fragment"))
    def test_schema_and_ambiguous_queue(self):
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0],storage.SCHEMA_VERSION)
        storage.discover(self.db,self.feed,[self.item],now=200)
        with self.db:
            self.db.execute("UPDATE releases SET needs_model=1")
        storage.decision(self.db,self.url,True,"ROM","rules")
        self.assertEqual(self.db.execute("SELECT needs_model FROM releases").fetchone()[0],0)

    def test_original_verdict_survives_override(self):
        storage.discover(self.db,self.feed,[self.item],now=200)
        storage.decision(self.db,self.url,False,"Model verdict","model@digest","hash",evidence='{"metadata":{}}')
        storage.decision(self.db,self.url,True,"Manual override","override")
        self.assertEqual(self.db.execute("SELECT verdict FROM decisions").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT verdict FROM classification_observations").fetchone()[0],0)

class BotTests(unittest.TestCase):
    def test_redirect_policy(self):
        src="https://itch.io/games/newest/tag-game-boy.xml"
        self.assertTrue(bot.safe_redirect(src,"https://itch.io/games/newest/tag-gameboy.xml"))
        self.assertFalse(bot.safe_redirect(src,"https://example.org/games/feed.xml"))
        self.assertFalse(bot.safe_redirect(src,"http://itch.io/games/feed.xml"))
        self.assertFalse(bot.safe_redirect(src,"https://itch.io/login"))
        self.assertFalse(bot.safe_redirect(src,"https://creator.itch.io/games/newest/tag-gameboy.xml"))

    def test_renamed_creator_redirect(self):
        src="https://oldname.itch.io/game"
        self.assertTrue(bot.safe_redirect(src,"https://newname.itch.io/game"))
        self.assertFalse(bot.safe_redirect(src,"https://newname.itch.io/other-game"))
        self.assertFalse(bot.safe_redirect(src,"https://itch.io/game"))
        self.assertFalse(bot.safe_redirect(src,"https://newname.itch.io.example.org/game"))
        self.assertFalse(bot.safe_redirect(src,"http://newname.itch.io/game"))

    def test_rules(self):
        base=dict(meta={},title="Game",subtitle="",install=[],files=[],sizes=[],evidence=[],gb=False,gba=False)
        self.assertIsNone(classifier.rule(base))
        self.assertFalse(classifier.rule(dict(base,gba=True))[0])
        self.assertTrue(classifier.rule(dict(base,gb=True))[0])
        self.assertFalse(classifier.rule(dict(base,meta={"made with":"Godot"}))[0])
        self.assertTrue(classifier.rule(dict(base,meta={"made with":"GB Studio"}))[0])
    def test_post_facets_and_budget(self):
        row=dict(title="🎮 Test",listing="[Free] [Puzzle]",excerpt="é"*500,published=100,url="https://test.itch.io/game",rom=1,ai_assisted=0)
        text,facets=bot.post_text(row)
        self.assertLessEqual(len(bot.regex.findall(r"\X",text)),300)
        self.assertIn("#GameBoyROM",text)
        for facet in facets:
            start,end=facet["index"]["byteStart"],facet["index"]["byteEnd"]
            self.assertTrue(text.encode()[start:end].decode().startswith(("https://","#")))
    def test_post_mentions_creator(self):
        row=dict(title="Test",listing="",excerpt="é"*500,published=100,url="https://test.itch.io/game",rom=0,ai_assisted=0)
        text,facets=bot.post_text(row,("maker.bsky.social","did:plc:abc"))
        self.assertLessEqual(len(bot.regex.findall(r"\X",text)),300)
        self.assertIn("By @maker.bsky.social\nPublished:",text)
        mention=[f for f in facets if f["features"][0]["$type"].endswith("#mention")]
        self.assertEqual(len(mention),1)
        self.assertEqual(mention[0]["features"][0]["did"],"did:plc:abc")
        start,end=mention[0]["index"]["byteStart"],mention[0]["index"]["byteEnd"]
        self.assertEqual(text.encode()[start:end].decode(),"@maker.bsky.social")
        self.assertNotIn("By @",bot.post_text(row)[0])

    def mention(self,html,profile=None,status=200):
        reply=Mock(status_code=status)
        reply.json.return_value=profile or {"handle":"maker.bsky.social","did":"did:plc:abc"}
        with patch.object(bot,"get",return_value=(200,{},html.encode())), patch.object(bot.requests,"get",return_value=reply) as api:
            return bot.creator_mention("https://maker.itch.io/game"),api

    def test_creator_mention_lookup(self):
        link=lambda href,rel='rel="me"':f'<a href="{href}" {rel}>x</a>'
        found,api=self.mention(link("https://bsky.app/profile/maker.bsky.social"))
        self.assertEqual(found,("maker.bsky.social","did:plc:abc"))
        self.assertEqual(api.call_args.kwargs["params"],{"actor":"maker.bsky.social"})
        self.assertIsNone(self.mention("<p>no links</p>")[0])
        self.assertIsNone(self.mention(link("https://bsky.app/profile/maker.bsky.social",""))[0])
        self.assertIsNone(self.mention(link("https://example.org/profile/maker.bsky.social"))[0])
        two=link("https://bsky.app/profile/a.bsky.social")+link("https://bsky.app/profile/b.bsky.social")
        found,api=self.mention(two)
        self.assertIsNone(found)
        api.assert_not_called()
        self.assertIsNotNone(self.mention(link("https://bsky.app/profile/a.bsky.social")+link("https://bsky.app/profile/a.bsky.social/"))[0])
        self.assertIsNone(self.mention(link("https://bsky.app/profile/gone.bsky.social"),status=400)[0])
        self.assertIsNone(self.mention(link("https://bsky.app/profile/x.bsky.social"),profile={"handle":"bad handle","did":"did:plc:abc"})[0])

    def test_publish_survives_mention_failure(self):
        b=object.__new__(bot.Bluesky)
        b.http=Mock()
        b.did="did:plc:me"
        b.base="https://pds.example"
        row=dict(title="T",listing="",excerpt="",published=100,url="https://test.itch.io/game",rom=0,ai_assisted=0,image_url=None,rss_image=None)
        with patch.object(b,"find",return_value=None), patch.object(bot,"creator_mention",side_effect=RuntimeError("down")):
            b.http.post.return_value=Mock(status_code=200,json=Mock(return_value={"uri":"u"}))
            self.assertEqual(b.publish(row),{"uri":"u"})
        record=b.http.post.call_args.kwargs["json"]["record"]
        self.assertNotIn("By @",record["text"])

    def test_reconcile_existing(self):
        b=object.__new__(bot.Bluesky)
        with patch.object(b,"find",return_value={"uri":"existing","cid":"cid"}):
            self.assertEqual(b.publish({"url":"https://test.itch.io/game"})["uri"],"existing")
    def test_image(self):
        buf=io.BytesIO()
        Image.new("RGB",(32,32),"red").save(buf,"PNG")
        with patch.object(bot,"get",return_value=(200,{},buf.getvalue())):
            data,mime,size=bot.image_data("https://img.itch.zone/a.png")
        self.assertEqual(mime,"image/png")
        self.assertEqual(size,(32,32))
        self.assertLessEqual(len(data),900000)

if __name__=="__main__":
    unittest.main()
