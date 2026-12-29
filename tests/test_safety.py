import email.utils
import io
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import storage
from PIL import Image

ROOT=Path(__file__).resolve().parent.parent
TID=re.compile(r"^[234567abcdefghij][234567abcdefghijklmnopqrstuvwxyz]{12}$")
FEED="https://itch.io/games/newest/tag-gameboy.xml"
BLUESKY=bot.Bluesky

class Response:
    def __init__(self,status=200,body=b"",headers=None,payload=None):
        self.status_code=status
        self.headers=headers or {}
        self.body=body
        self.payload=payload
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def iter_content(self,size):
        for i in range(0,len(self.body),size): yield self.body[i:i+size]
    def json(self): return self.payload
    def raise_for_status(self):
        if self.status_code>=400: raise RuntimeError("HTTP "+str(self.status_code))

class FakePds:
    """Records createRecord calls and serves getRecord from what was created."""
    def __init__(self):
        self.records={}
        self.creates=0
        self.headers={}
    def get(self,url,params=None,**kwargs):
        if params["rkey"] in self.records:
            return Response(payload=self.records[params["rkey"]])
        return Response(400,payload={"error":"RecordNotFound"})
    def post(self,url,json=None,**kwargs):
        self.creates+=1
        uri="at://"+json["repo"]+"/"+json["collection"]+"/"+json["rkey"]
        self.records[json["rkey"]]={"uri":uri,"cid":"cid"+str(self.creates)}
        return Response(payload=self.records[json["rkey"]])

def client(http):
    b=object.__new__(BLUESKY)
    b.base="https://pds.example.bsky.network"
    b.did=bot.EXPECTED_DID
    b.http=http
    return b

def row(**values):
    base=dict(url="https://test.itch.io/game",title="Game",excerpt="An excerpt",listing="",published=1700000000,
              rom=0,ai_assisted=0,rss_image=None,image_url=None)
    base.update(values)
    return base

class RenamedAddressTests(unittest.TestCase):
    OLD="https://old.itch.io/game"
    NEW="https://new.itch.io/game"
    def check(self,*args,**kwargs):
        with patch.object(bot.HTTP,"get",return_value=Response(*args,**kwargs)):
            return bot.redirects_to(self.OLD,self.NEW)
    def test_redirect_to_the_new_address_matches(self):
        self.assertTrue(self.check(302,headers={"Location":self.NEW}))
    def test_other_answers_do_not_match(self):
        self.assertFalse(self.check(200))
        self.assertFalse(self.check(404))
        for location in ("https://new.itch.io/other","https://itch.io/","https://evil.example/game",""):
            self.assertFalse(self.check(302,headers={"Location":location}),location)
    def test_an_unanswered_check_is_an_error(self):
        with self.assertRaises(bot.RateLimited): self.check(429)
        with self.assertRaises(RuntimeError): self.check(503)

class RecordKeyTests(unittest.TestCase):
    def test_key_is_a_valid_deterministic_tid(self):
        key=storage.record_key("https://test.itch.io/game")
        self.assertRegex(key,TID)
        self.assertEqual(key,storage.record_key("http://TEST.itch.io/game/?ref=feed#top"))
        self.assertNotEqual(key,storage.record_key("https://test.itch.io/other"))

    def test_key_timestamp_is_in_the_past(self):
        value=0
        for c in storage.record_key("https://test.itch.io/game"): value=value*32+storage.TID_ALPHABET.index(c)
        self.assertLess(value>>10,time.time()*1_000_000)
        self.assertGreaterEqual(value>>10,storage.TID_EPOCH_US)

class DuplicatePostTests(unittest.TestCase):
    def setUp(self):
        lookup=patch.object(bot,"creator_mention",return_value=None)
        lookup.start()
        self.addCleanup(lookup.stop)

    def test_crash_after_remote_post_does_not_post_twice(self):
        pds=FakePds()
        first=client(pds).publish(row())
        # The runner died before the posted state reached the database; a later run retries.
        second=client(pds).publish(row())
        self.assertEqual(pds.creates,1)
        self.assertEqual(first["uri"],second["uri"])

    def test_lookup_failure_defers_instead_of_posting(self):
        pds=FakePds()
        pds.get=lambda *a,**k: Response(500,payload={"error":"InternalServerError"})
        with self.assertRaises(RuntimeError):
            client(pds).publish(row())
        self.assertEqual(pds.creates,0)

    def test_rate_limit_is_distinguished(self):
        pds=FakePds()
        pds.post=lambda *a,**k: Response(429,payload={"error":"RateLimitExceeded"})
        with self.assertRaises(bot.RateLimited):
            client(pds).publish(row())

class SessionTests(unittest.TestCase):
    def session(self,did,endpoint):
        payload={"did":did,"accessJwt":"token","didDoc":{"service":[{"id":"#atproto_pds","serviceEndpoint":endpoint}]}}
        env={"BLUESKY_HANDLE":"handle","BLUESKY_APP_PASSWORD":"password"}
        with patch.dict(os.environ,env),patch.object(bot.requests.Session,"post",return_value=Response(payload=payload)):
            return bot.Bluesky()

    def test_wrong_account_is_refused(self):
        with self.assertRaises(RuntimeError):
            self.session("did:plc:aaaaaaaaaaaaaaaaaaaaaaaa","https://pds.example.bsky.network")

    def test_unexpected_pds_host_is_not_trusted(self):
        self.assertEqual(self.session(bot.EXPECTED_DID,"https://attacker.example").base,"https://bsky.social")
        self.assertEqual(self.session(bot.EXPECTED_DID,"https://a.us-east.host.bsky.network/").base,"https://a.us-east.host.bsky.network")

class FetchTests(unittest.TestCase):
    def fetch(self,*responses,limit=1000):
        with patch.object(bot.HTTP,"get",side_effect=list(responses)):
            return bot.get("https://test.itch.io/game",limit)

    def test_cross_host_redirect_is_refused(self):
        with self.assertRaises(RuntimeError):
            self.fetch(Response(302,headers={"Location":"https://169.254.169.254/latest"}))

    def test_size_limit(self):
        with self.assertRaises(RuntimeError):
            self.fetch(Response(body=b"x"*2000))

    def test_rate_limit_waits_once_then_retries(self):
        with patch.object(bot.time,"sleep") as sleep:
            self.assertEqual(self.fetch(Response(429),Response(body=b"ok"))[2],b"ok")
            sleep.assert_called_once_with(bot.RATE_LIMIT_DEFAULT_WAIT)
        with patch.object(bot.time,"sleep") as sleep:
            self.fetch(Response(429,headers={"Retry-After":"5"}),Response(body=b"ok"))
            sleep.assert_called_once_with(5)

    def test_second_rate_limit_is_raised_with_retry_after(self):
        with patch.object(bot.time,"sleep"),self.assertRaisesRegex(bot.RateLimited,"Retry-After 7s"):
            self.fetch(Response(429),Response(429,headers={"Retry-After":"7"}))

    def test_long_retry_after_is_not_waited_out(self):
        with patch.object(bot.time,"sleep") as sleep,self.assertRaisesRegex(bot.RateLimited,"Retry-After 3600s"):
            self.fetch(Response(429,headers={"Retry-After":"3600"}))
        sleep.assert_not_called()

    def test_retry_after_parses_seconds_and_dates(self):
        self.assertEqual(bot.retry_after({"Retry-After":"12"}),12)
        soon=email.utils.formatdate(time.time()+20,usegmt=True)
        self.assertTrue(15<=bot.retry_after({"Retry-After":soon})<=20)
        self.assertEqual(bot.retry_after({"Retry-After":"Wed, 01 Jan 2020 00:00:00 GMT"}),0)
        self.assertIsNone(bot.retry_after({}))
        self.assertIsNone(bot.retry_after({"Retry-After":"soon"}))

    def test_slow_response_hits_total_deadline(self):
        with patch.object(bot,"FETCH_SECONDS",-1),self.assertRaises(RuntimeError):
            self.fetch(Response(body=b"x"*10))

class ImageTests(unittest.TestCase):
    def encode(self,image,fmt):
        buf=io.BytesIO()
        image.save(buf,fmt)
        return buf.getvalue()

    def test_unexpected_formats_are_not_decoded(self):
        for fmt in ("BMP","TIFF"):
            with patch.object(bot,"get",return_value=(200,{},self.encode(Image.new("RGB",(8,8)),fmt))):
                with self.assertRaises(Exception):
                    bot.image_data("https://img.itch.zone/a")

    def test_decompression_bomb_is_rejected(self):
        raw=self.encode(Image.new("RGB",(20,20)),"PNG")
        with patch.object(bot,"get",return_value=(200,{},raw)),patch.object(Image,"MAX_IMAGE_PIXELS",300):
            with self.assertRaises(Exception):
                bot.image_data("https://img.itch.zone/a.png")

    def test_page_image_is_preferred_over_rss_crop(self):
        page="https://img.itch.zone/aW1n/original/a.png"
        crop="https://img.itch.zone/aW1n/315x250%23c/a.png"
        self.assertEqual(bot.artwork_candidates(row(image_url=page,rss_image=crop)),[page,crop])
        self.assertEqual(bot.artwork_candidates(row(image_url=None,rss_image=crop)),[crop])

    def test_invalid_artwork_falls_back_to_validated_rss_image(self):
        page="https://img.itch.zone/broken.png"
        rss="https://img.itch.zone/valid.png"
        png=self.encode(Image.new("RGB",(8,8)),"PNG")
        with patch.object(bot,"get",side_effect=[(200,{},b"not art"),(200,{},png)]) as get:
            selected,(data,size)=bot.prepare_artwork(row(image_url=page,rss_image=rss,
                artwork_urls='["https://not-itch.example/bad","https://img.itch.zone/broken.png"]'))
        self.assertEqual((selected,size),(rss,(8,8)))
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual([call.args[0] for call in get.call_args_list],[page,rss])

    def test_legacy_candidate_refreshes_page_artwork_without_browser_fetch(self):
        page="https://img.itch.zone/broken.png"
        shot="https://img.itch.zone/shot.png"
        png=self.encode(Image.new("RGB",(8,8)),"PNG")
        html=f'<meta property="og:image" content="{page}"><ul class="screenshot_list"><img src="{shot}"></ul>'
        with patch.object(bot,"get",side_effect=[(200,{},b"not art"),(200,{},html.encode()),(200,{},png)]) as get:
            selected,_=bot.prepare_artwork(row(image_url=page,artwork_urls=None))
        self.assertEqual(selected,shot)
        self.assertEqual([call.args[0] for call in get.call_args_list],[page,row()["url"],shot])

    def test_upload_rejecting_oversized_blob_can_try_next_candidate(self):
        pds=Mock()
        pds.post.side_effect=[Response(413),Response(payload={"blob":"second"}),Response(payload={"uri":"u"})]
        game=row(image_url="https://img.itch.zone/one.png",rss_image="https://img.itch.zone/two.png")
        with patch.object(bot,"image_data",return_value=(b"img","image/png",(8,8))), \
                patch.object(bot,"creator_mention",return_value=None),patch.object(BLUESKY,"find",return_value=None):
            self.assertEqual(client(pds).publish(game),{"uri":"u"})
        self.assertEqual(pds.post.call_args.kwargs["json"]["record"]["embed"]["images"][0]["image"],"second")

    def test_upload_auth_and_record_errors_do_not_send_text_only(self):
        game=row(image_url="https://img.itch.zone/one.png",artwork_retries=bot.ARTWORK_ATTEMPTS)
        for responses in ([Response(401)],[Response(payload={"blob":"one"}),Response(503)]):
            with self.subTest(status=responses[-1].status_code):
                pds=Mock()
                pds.post.side_effect=responses
                with patch.object(bot,"image_data",return_value=(b"img","image/png",(8,8))), \
                        patch.object(bot,"creator_mention",return_value=None),patch.object(BLUESKY,"find",return_value=None):
                    with self.assertRaisesRegex(RuntimeError,"HTTP"):
                        client(pds).publish(game)
                self.assertEqual(pds.post.call_count,len(responses))

    def test_non_cdn_host_is_refused(self):
        with self.assertRaises(ValueError):
            bot.image_data("https://img.itch.zone.example.org/a.png")

class TextTests(unittest.TestCase):
    def graphemes(self,text): return len(bot.regex.findall(r"\X",text))

    def test_listing_suffix_pattern(self):
        strip=lambda t: storage.LISTING_SUFFIX.sub("",t)
        self.assertEqual(strip("Sanctuary DX [$6.99] [Adventure] [Windows] [macOS]"),"Sanctuary DX")
        self.assertEqual(strip("The Cookie Kitchen [Free]"),"The Cookie Kitchen")
        self.assertEqual(strip("Game [DX]"),"Game [DX]")

    def test_plain_titles_are_posted_unchanged(self):
        text,_=bot.post_text(row(title="Tetris [1989]"))
        self.assertTrue(text.startswith("Tetris [1989]\n"))

    def test_rss_uses_listing_title(self):
        feed=b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><item>
        <title>Game (v1) [Free] [Platformer]</title><plainTitle>Game (v1)</plainTitle>
        <link>https://test.itch.io/game</link><description>Desc</description></item></channel></rss>"""
        item=next(bot.rss_items(feed))
        self.assertEqual((item["title"],item["listing"]),("Game (v1)","[Free] [Platformer]"))

    def test_rss_keeps_each_item_verbatim_and_discover_stores_it(self):
        raw1='<item><guid>https://test.itch.io/game</guid><title>Game [Free]</title><plainTitle>Game</plainTitle><link>https://test.itch.io/game</link><description><![CDATA[Desc & more]]></description><pubDate>Wed, 16 Dec 2026 16:05:38 GMT</pubDate></item>'
        raw2='<item><guid>https://test.itch.io/two</guid><title>Two</title><link>https://test.itch.io/two</link></item>'
        body=('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'+raw1+raw2+'</channel></rss>').encode()
        items=list(bot.rss_items(body))
        self.assertEqual([i["raw"] for i in items],[raw1,raw2])
        db=storage.connect(":memory:")
        storage.discover(db,"https://itch.io/games/newest/tag-x.xml",items,now=5)
        self.assertEqual(db.execute("SELECT raw_item FROM releases WHERE url='https://test.itch.io/game'").fetchone()[0],raw1)
        storage.discover(db,"https://itch.io/games/newest/tag-x.xml",[dict(url="https://test.itch.io/game",title="Game")],now=6)
        self.assertEqual(db.execute("SELECT raw_item FROM releases WHERE url='https://test.itch.io/game'").fetchone()[0],raw1)

    def test_post_layout_and_date(self):
        text,_=bot.post_text(row(published=1764728820,rom=1,listing="[Free] [Shooter]"))
        self.assertEqual(text,"Game\n[Free] [Shooter]\n\nAn excerpt\n\nPublished: Dec 3, 2025 at 2:27 AM UTC\n\nhttps://test.itch.io/game\n\n#GameBoy #GameBoyROM")
        for stamp,shown in ((1700000000,"Nov 14, 2023 at 10:13 PM UTC"),(1700006400,"Nov 15, 2023 at 12:00 AM UTC"),(1700049600,"Nov 15, 2023 at 12:00 PM UTC")):
            self.assertEqual(bot.published_text(stamp),shown)
        self.assertIn("Published: Unknown\n\n",bot.post_text(row(published=None))[0])

    def test_hashtags_follow_flags(self):
        for rom in (0,1):
            for ai in (0,1):
                text,facets=bot.post_text(row(rom=rom,ai_assisted=ai))
                tags=[f["features"][0]["tag"] for f in facets if "tag" in f["features"][0]]
                self.assertEqual(tags,["GameBoy"]+(["GameBoyROM"] if rom else [])+(["AIAssisted"] if ai else []))

    def test_untrusted_text_gets_no_facets_and_no_bidi_controls(self):
        text,facets=bot.post_text(row(title="Evil‮ #Fake https://evil.example",excerpt="#Spam https://evil.example"))
        self.assertNotIn("‮",text)
        uris=[f["features"][0].get("uri") for f in facets if "uri" in f["features"][0]]
        self.assertEqual(uris,["https://test.itch.io/game"])
        self.assertNotIn("Fake",[f["features"][0].get("tag") for f in facets])

    def test_limits_ellipsis_and_byte_offsets(self):
        for title,excerpt in (("🎮"*400,"x"),("Game","\U0001F469\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466"*400),("Title","word "*200),("Ğ"*10,"𝔘"*1000)):
            text,facets=bot.post_text(row(title=title,excerpt=excerpt))
            self.assertLessEqual(self.graphemes(text),300)
            self.assertLessEqual(len(text.encode()),3000)
            encoded=text.encode()
            for facet in facets:
                part=encoded[facet["index"]["byteStart"]:facet["index"]["byteEnd"]].decode()
                feature=facet["features"][0]
                self.assertEqual(part,feature.get("uri") or "#"+feature["tag"])
        text,_=bot.post_text(row(excerpt="word "*200))
        self.assertIn("…\n\nPublished:",text)
        text,_=bot.post_text(row(excerpt="short"))
        self.assertNotIn("…",text)

class PublishGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"db.sqlite3"
        db=storage.connect(self.path)
        for i in range(3):
            url=f"https://test.itch.io/game{i}"
            storage.discover(db,FEED,[dict(url=url,title="Game",published=100+i,excerpt="")],now=200)
            storage.decision(db,url,True,"ROM","rules")
        db.close()
        self.env={"BOT_PHASE":"publish","CHECKPOINT_GIT":"false","GITHUB_STEP_SUMMARY":"","GITHUB_OUTPUT":""}
    def tearDown(self): self.tmp.cleanup()

    def run_bot(self,**env):
        values=dict(self.env,**env)
        with patch.dict(os.environ,values),patch.object(bot,"DB",self.path):
            return bot.main()

    def mark_archive_imported(self):
        db=sqlite3.connect(self.path)
        db.execute("CREATE TABLE archive_backfill(account TEXT PRIMARY KEY,completed_at INTEGER NOT NULL,records_scanned INTEGER NOT NULL,uploaded_urls INTEGER NOT NULL,public_urls INTEGER NOT NULL,additional_urls INTEGER NOT NULL,total_union INTEGER NOT NULL,earliest_post TEXT,latest_post TEXT)")
        db.execute("INSERT INTO archive_backfill VALUES ('a',1,1,1,1,0,1,NULL,NULL)")
        db.commit()
        db.close()

    def test_preview_never_authenticates(self):
        with patch.object(bot,"Bluesky",side_effect=AssertionError("authenticated in preview")):
            self.assertEqual(self.run_bot(PUBLISH="false"),0)

    def test_publish_requires_both_flags(self):
        with patch.object(bot,"Bluesky",side_effect=AssertionError("authenticated")):
            for flags in ({},{"ARCHIVE_READY":"true"},{"PUBLISH_ENABLED":"true"}):
                with patch.dict(os.environ,{"ARCHIVE_READY":"","PUBLISH_ENABLED":""}),self.assertRaises(RuntimeError):
                    self.run_bot(PUBLISH="true",**flags)

    def test_publish_requires_completed_archive_import(self):
        with patch.object(bot,"Bluesky",side_effect=AssertionError("authenticated")),self.assertRaises(RuntimeError):
            self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true")

    def test_post_limits_are_validated(self):
        for value in ("26","-1","five"):
            with self.assertRaises(ValueError):
                self.run_bot(MAX_POSTS=value)
        with self.assertRaises(ValueError):
            self.run_bot(MAX_CLASSIFICATIONS="1000")

    def test_rate_limit_stops_publishing_and_backs_off(self):
        self.mark_archive_imported()
        calls=[]
        class Limited:
            def publish(self,r):
                calls.append(r["url"])
                raise bot.RateLimited("Bluesky rate limit reached")
        with patch.object(bot,"Bluesky",Limited):
            self.assertEqual(self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true"),1)
        self.assertEqual(len(calls),1)
        db=storage.connect(self.path)
        self.assertGreater(db.execute("SELECT next_retry FROM releases WHERE url=?",(calls[0],)).fetchone()[0],0)
        self.assertEqual(db.execute("SELECT count(*) FROM releases WHERE status='accepted'").fetchone()[0],3)
        db.close()

    def test_successful_post_is_persisted_and_cap_respected(self):
        self.mark_archive_imported()
        pds=FakePds()
        with patch.object(bot,"Bluesky",lambda: client(pds)),patch.object(bot,"creator_mention",return_value=None):
            self.assertEqual(self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true",MAX_POSTS="2"),0)
        self.assertEqual(pds.creates,2)
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT count(*) FROM posts").fetchone()[0],2)
        db.close()

    def test_artwork_failures_are_separate_and_eventually_publish_text(self):
        self.mark_archive_imported()
        pds=FakePds()
        url="https://test.itch.io/game0"
        path="https://img.itch.zone/invalid.png"
        db=storage.connect(self.path)
        self.addCleanup(db.close)
        with db:
            db.execute("UPDATE releases SET image_url=?,artwork_urls='[]' WHERE url=?",(path,url))
        opts=dict(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true",MAX_POSTS="1")
        with patch.object(bot,"Bluesky",lambda: client(pds)),patch.object(bot,"creator_mention",return_value=None), \
                patch.object(bot,"get",return_value=(200,{},b"broken image")):
            for failures in range(1,bot.ARTWORK_ATTEMPTS):
                self.assertEqual(self.run_bot(**opts),1)
                self.assertEqual(db.execute("SELECT status,retries,artwork_retries FROM releases WHERE url=?",
                                            (url,)).fetchone()[:],("accepted",0,failures))
                self.assertEqual(pds.creates,0)
                with db: db.execute("UPDATE releases SET next_retry=0 WHERE url=?",(url,))
            with patch.object(pds,"post",wraps=pds.post) as send:
                self.assertEqual(self.run_bot(**opts),0)
            self.assertNotIn("embed",send.call_args.kwargs["json"]["record"])
        self.assertEqual(pds.creates,1)
        self.assertEqual([r[0] for r in db.execute("SELECT stage FROM attempts")],
                         ["artwork"]*(bot.ARTWORK_ATTEMPTS-1))

    def test_artwork_rate_limit_never_counts_or_tries_other_images(self):
        self.mark_archive_imported()
        pds=FakePds()
        db=storage.connect(self.path)
        self.addCleanup(db.close)
        with db:
            db.execute("""UPDATE releases SET image_url='https://img.itch.zone/one',
                        rss_image='https://img.itch.zone/two',artwork_retries=2""")
        with patch.object(bot,"Bluesky",lambda: client(pds)), \
                patch.object(bot,"get",side_effect=bot.RateLimited("CDN 429")) as get:
            self.assertEqual(self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true"),1)
        get.assert_called_once()
        self.assertEqual(pds.creates,0)
        self.assertEqual(db.execute("SELECT artwork_retries FROM releases WHERE url LIKE '%game0'").fetchone()[0],2)
        self.assertEqual(db.execute("SELECT stage FROM attempts").fetchone()[0],"artwork")

    def test_repeated_publish_failures_are_held_until_overridden(self):
        self.mark_archive_imported()
        class Broken:
            def publish(self,r): raise RuntimeError("Cannot fit image")
        url="https://test.itch.io/game0"
        with patch.object(bot,"Bluesky",Broken):
            for _ in range(bot.PUBLISH_ATTEMPTS):
                db=storage.connect(self.path)
                with db: db.execute("UPDATE releases SET next_retry=0")
                db.close()
                self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true",MAX_POSTS="1")
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT status FROM releases WHERE url=?",(url,)).fetchone()[0],"rejected")
        self.assertEqual(db.execute("SELECT provider FROM decisions WHERE release_url=?",(url,)).fetchone()[0],"publish-failure")
        # Held releases stay out of the classification history used for accuracy reports.
        self.assertEqual(db.execute("SELECT count(*) FROM classification_observations WHERE provider='publish-failure'").fetchone()[0],0)
        db.close()
        # An override marking it true requeues it on the next discovery pass.
        overrides=Path(self.tmp.name)/"config"
        overrides.mkdir()
        for name in ("feeds.txt","prompt.md"): (overrides/name).write_text("")
        (overrides/"overrides.json").write_text('{"'+url+'": true}')
        with patch.object(bot,"CONFIG",overrides),patch.object(bot,"page_data",return_value=dict(meta={},title="Game",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=False)):
            self.run_bot(BOT_PHASE="discover",MAX_CLASSIFICATIONS="5")
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT status,retries FROM releases WHERE url=?",(url,)).fetchone()[:],("accepted",0))
        db.close()

    def test_rate_limits_do_not_count_toward_holding(self):
        self.mark_archive_imported()
        db=storage.connect(self.path)
        with db: db.execute("UPDATE releases SET retries=?",(bot.PUBLISH_ATTEMPTS+5,))
        db.close()
        class Limited:
            def publish(self,r): raise bot.RateLimited("Bluesky rate limit reached")
        with patch.object(bot,"Bluesky",Limited):
            self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true")
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT count(*) FROM releases WHERE status='accepted'").fetchone()[0],3)
        db.close()

    def test_rate_limits_do_not_use_up_publish_attempts(self):
        self.mark_archive_imported()
        url="https://test.itch.io/game0"
        errors=[bot.RateLimited("Bluesky rate limit reached")]*bot.PUBLISH_ATTEMPTS+[RuntimeError("HTTP 502")]
        class Flaky:
            def publish(self,r): raise errors.pop(0)
        with patch.object(bot,"Bluesky",Flaky):
            while errors:
                db=storage.connect(self.path)
                with db: db.execute("UPDATE releases SET next_retry=0")
                db.close()
                self.run_bot(PUBLISH="true",ARCHIVE_READY="true",PUBLISH_ENABLED="true",MAX_POSTS="1")
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT status,retries FROM releases WHERE url=?",(url,)).fetchone()[:],("accepted",1))
        db.close()

    def test_time_budget_leaves_items_queued(self):
        with patch.object(bot,"post_text",side_effect=AssertionError("processed past budget")),patch.object(bot.time,"monotonic",side_effect=[0,10**6,10**6]):
            self.assertEqual(self.run_bot(PUBLISH="false",TIME_BUDGET_SECONDS="1"),0)

def downgrade_to_v3(db):
    """Undo later schema changes so the next open runs those migrations."""
    with db:
        db.execute("DROP TABLE baseline_skipped")
        db.execute("ALTER TABLE feeds DROP COLUMN baselined")
        db.execute("DROP TABLE IF EXISTS scan_health")
        for column in ("tracked_at","last_result","last_attempt"):
            if column in [r[1] for r in db.execute("PRAGMA table_info(feeds)")]:
                db.execute(f"ALTER TABLE feeds DROP COLUMN {column}")
        if "listing" in [r[1] for r in db.execute("PRAGMA table_info(releases)")]:
            db.execute("ALTER TABLE releases DROP COLUMN listing")
        if "raw_item" in [r[1] for r in db.execute("PRAGMA table_info(releases)")]:
            db.execute("ALTER TABLE releases DROP COLUMN raw_item")
        for column in ("recheck_probes","recheck_after","artwork_urls","artwork_retries"):
            if column in [r[1] for r in db.execute("PRAGMA table_info(releases)")]:
                db.execute(f"ALTER TABLE releases DROP COLUMN {column}")
        db.execute("PRAGMA user_version=3")

class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"db.sqlite3"
    def tearDown(self): self.tmp.cleanup()

    def test_committed_database_migrates_without_loss(self):
        shutil.copy(ROOT/"state/releases.sqlite3",self.path)
        raw=sqlite3.connect(self.path)
        # The committed database may already be current; step the copy back to v3 to run later migrations on real data.
        if raw.execute("PRAGMA user_version").fetchone()[0]>=4:
            downgrade_to_v3(raw)
        before={t:raw.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("releases","decisions","posts","historical_posts")}
        statuses=raw.execute("SELECT status,count(*) FROM releases GROUP BY status").fetchall()
        raw.close()
        db=storage.connect(self.path)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],storage.SCHEMA_VERSION)
        self.assertEqual(db.execute("SELECT count(*) FROM feeds WHERE baselined=1").fetchone()[0],0)
        self.assertEqual(db.execute("SELECT count(*) FROM feeds WHERE etag IS NOT NULL OR modified IS NOT NULL").fetchone()[0],0)
        titles=[r[0] for r in db.execute("SELECT title FROM releases WHERE status NOT IN ('posted','archived')")]
        self.assertTrue(titles)
        self.assertFalse([t for t in titles if storage.LISTING_SUFFIX.search(t)])
        self.assertEqual({t:db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in before},before)
        self.assertEqual([tuple(r) for r in db.execute("SELECT status,count(*) FROM releases GROUP BY status")],statuses)
        self.assertTrue(storage.archive_verified(db))
        db.close()
        # Reopening an up-to-date database is a no-op.
        storage.connect(self.path).close()

    def test_failed_migration_rolls_back(self):
        db=storage.connect(self.path)
        with db:
            db.execute("INSERT INTO releases(url,title,first_seen,last_seen) VALUES ('https://a.itch.io/g','G [Free]',1,1)")
        downgrade_to_v3(db)
        db.close()
        with patch.object(storage,"LISTING_SUFFIX") as pattern:
            pattern.sub.side_effect=RuntimeError("interrupted")
            with self.assertRaises(RuntimeError):
                storage.connect(self.path)
        raw=sqlite3.connect(self.path)
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0],3)
        self.assertNotIn("baselined",[r[1] for r in raw.execute("PRAGMA table_info(feeds)")])
        raw.close()
        db=storage.connect(self.path)
        self.assertEqual(db.execute("SELECT title FROM releases").fetchone()[0],"G")
        db.close()

    def test_fresh_database_is_not_archive_verified(self):
        db=storage.connect(self.path)
        self.assertFalse(storage.archive_verified(db))
        db.close()

    def test_corrupt_database_is_refused(self):
        db=storage.connect(self.path)
        storage.discover(db,FEED,[dict(url=f"https://test.itch.io/g{i}",title="x"*500,published=None,excerpt="y"*500) for i in range(200)],now=1)
        db.close()
        data=bytearray(self.path.read_bytes())
        for offset in range(4096,len(data),4096):
            data[offset+100:offset+400]=b"\xff"*300
        self.path.write_bytes(bytes(data))
        with self.assertRaises((RuntimeError,sqlite3.DatabaseError)):
            storage.connect(self.path)

    def test_bootstrap_keeps_undated_and_recent_items(self):
        db=storage.connect(self.path)
        now=100*86400
        items=[dict(url="https://a.itch.io/old",title="Old",published=now-91*86400,excerpt=""),
               dict(url="https://a.itch.io/new",title="New",published=now-86400,excerpt=""),
               dict(url="https://a.itch.io/undated",title="Undated",published=None,excerpt="")]
        self.assertEqual(storage.discover(db,FEED,items,now=now),2)
        # Neither a later read nor another feed queues the item the baseline skipped.
        self.assertEqual(storage.discover(db,FEED,items,now=now+86400),0)
        self.assertEqual(storage.discover(db,FEED+"2",items,now=now+86400),0)
        self.assertEqual(db.execute("SELECT url FROM baseline_skipped").fetchall()[0][0],"https://a.itch.io/old")
        db.close()

    def test_feed_read_before_upgrade_gets_one_more_baseline(self):
        db=storage.connect(self.path)
        now=100*86400
        with db:
            db.execute("INSERT INTO feeds(url,last_success) VALUES (?,?)",(FEED,now-3600))
            db.execute("UPDATE feeds SET baselined=0")
        old=dict(url="https://a.itch.io/old",title="Old",published=now-91*86400,excerpt="")
        self.assertEqual(storage.discover(db,FEED,[old],now=now),0)
        public_late=dict(old,url="https://a.itch.io/private-for-months")
        self.assertEqual(storage.discover(db,FEED,[old,public_late],now=now+3600),1)
        db.close()

if __name__=="__main__":
    unittest.main()
