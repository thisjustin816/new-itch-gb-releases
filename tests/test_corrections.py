import calendar
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot
import storage

ROOT=Path(__file__).resolve().parent.parent
FEED="https://itch.io/games/newest/tag-gameboy.xml"
DID=bot.EXPECTED_DID
BASE="at://"+DID+"/app.bsky.feed.post/"

class FakeBluesky:
    def __init__(self,gone=(),limit=False):
        self.did=DID
        self.deleted=[]
        self.published=[]
        self.gone=set(gone)
        self.limit=limit
    def delete(self,uri):
        if self.limit: raise bot.RateLimited("Bluesky rate limit reached")
        self.deleted.append(uri)
        return "already_gone" if uri in self.gone else "deleted"
    def publish(self,row):
        self.published.append(row["url"])
        return {"uri":BASE+storage.record_key(row["url"]),"cid":"cid"}

class Response:
    def __init__(self,status=200,payload=None): self.status_code=status; self.payload=payload
    def json(self): return self.payload
    def raise_for_status(self):
        if self.status_code>=400: raise RuntimeError("HTTP "+str(self.status_code))

class FakeHttp:
    """A PDS holding some records; counts deleteRecord calls."""
    def __init__(self,records=()):
        self.records=set(records)
        self.deletes=[]
    def get(self,url,params=None,**kwargs):
        if params["rkey"] in self.records: return Response(payload={"uri":"x"})
        return Response(400,{"error":"RecordNotFound"})
    def post(self,url,json=None,**kwargs):
        self.deletes.append(json)
        self.records.discard(json["rkey"])
        return Response()

def client(http):
    b=object.__new__(bot.Bluesky)
    b.base="https://pds.example.bsky.network"
    b.did=DID
    b.http=http
    return b

class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.dir=Path(self.tmp.name)
        self.path=self.dir/"db.sqlite3"
        self.config=self.dir/"config"
        self.config.mkdir()
        for name in ("feeds.txt","prompt.md"): (self.config/name).write_text("")
        self.write_overrides({})
        self.summary=self.dir/"summary.md"
        # Seeded games share one page name; by default none of them is a renamed account.
        self.moves=set()
        redirects=patch.object(bot,"redirects_to",lambda old,new: (old,new) in self.moves)
        redirects.start()
        self.addCleanup(redirects.stop)
        db=storage.connect(self.path)
        db.execute("""CREATE TABLE historical_posts(release_url TEXT NOT NULL REFERENCES releases(url),
            uri TEXT NOT NULL,cid TEXT,created_at TEXT,PRIMARY KEY(release_url,uri))""")
        db.execute("""CREATE TABLE archive_backfill(account TEXT PRIMARY KEY,completed_at INTEGER NOT NULL,
            records_scanned INTEGER NOT NULL,uploaded_urls INTEGER NOT NULL,public_urls INTEGER NOT NULL,
            additional_urls INTEGER NOT NULL,total_union INTEGER NOT NULL,earliest_post TEXT,latest_post TEXT)""")
        db.execute("INSERT INTO archive_backfill VALUES ('a',1,1,1,1,0,1,NULL,NULL)")
        db.commit()
        db.close()
    def tearDown(self): self.tmp.cleanup()

    def write_overrides(self,value):
        text=value if isinstance(value,str) else json.dumps(value)
        (self.config/"overrides.json").write_text(text)

    def seed(self,name,status,uris=()):
        url=f"https://{name}.itch.io/game"
        db=storage.connect(self.path)
        storage.discover(db,FEED,[dict(url=url,title="Game "+name,published=1700000000,excerpt="")],now=1700000100)
        storage.decision(db,url,True,"ROM","rules")
        if status=="posted":
            storage.posted(db,url,uris[0],"cid")
        elif status=="archived":
            with db:
                db.execute("UPDATE releases SET status='archived' WHERE url=?",(url,))
                db.executemany("INSERT INTO historical_posts(release_url,uri) VALUES (?,?)",[(url,u) for u in uris])
        elif status=="rejected":
            storage.decision(db,url,False,"No","rules")
        db.close()
        return url

    def run_bot(self,fake=None,phase="publish",page=None,**env):
        values={"BOT_PHASE":phase,"CHECKPOINT_GIT":"false","GITHUB_STEP_SUMMARY":str(self.summary),"GITHUB_OUTPUT":"",
                "PUBLISH":"true","ARCHIVE_READY":"true","PUBLISH_ENABLED":"true","CLASSIFIER_MODE":"rules",**env}
        patches=[patch.dict(os.environ,values),patch.object(bot,"DB",self.path),patch.object(bot,"CONFIG",self.config)]
        if fake is not None: patches.append(patch.object(bot,"Bluesky",lambda: fake))
        if page is not None: patches.append(patch.object(bot,"page_data",return_value=page))
        for p in patches: p.start()
        try: return bot.main()
        finally:
            for p in reversed(patches): p.stop()

    def query(self,sql,*args):
        db=storage.connect(self.path)
        try: return [tuple(r) for r in db.execute(sql,args)]
        finally: db.close()

    def test_false_override_on_posted_release_deletes_post(self):
        url=self.seed("one","posted",[BASE+"3aaaaaaaaaaaa"])
        self.write_overrides({url:{"verdict":False,"note":"Not a GB game"}})
        fake=FakeBluesky()
        self.assertEqual(self.run_bot(fake),0)
        self.assertEqual(fake.deleted,[BASE+"3aaaaaaaaaaaa"])
        self.assertEqual(self.query("SELECT outcome FROM deleted_posts"),[("deleted",)])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",url),[("rejected",)])
        self.assertEqual(self.query("SELECT provider,verdict FROM decisions WHERE release_url=?",url),[("override",0)])
        self.assertIn("Not a GB game",self.summary.read_text())

    def test_false_override_on_archived_release_deletes_each_historical_uri(self):
        url=self.seed("old","archived",[BASE+"3aaaaaaaaaaaa",BASE+"3bbbbbbbbbbbb"])
        self.write_overrides({url:False})
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(sorted(fake.deleted),[BASE+"3aaaaaaaaaaaa",BASE+"3bbbbbbbbbbbb"])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",url),[("archived",)])
        self.assertEqual(self.query("SELECT count(*) FROM deleted_posts"),[(2,)])

    def test_partial_archived_deletion_finishes_on_the_next_run(self):
        url=self.seed("old","archived",[BASE+"3aaaaaaaaaaaa",BASE+"3bbbbbbbbbbbb"])
        self.write_overrides({url:False})
        fake=FakeBluesky()
        self.run_bot(fake,MAX_DELETES="1")
        self.assertEqual(len(fake.deleted),1)
        self.assertEqual(self.query("SELECT count(*) FROM decisions WHERE provider='override'"),[(0,)])
        self.run_bot(fake,MAX_DELETES="1")
        self.assertEqual(len(fake.deleted),2)
        self.assertEqual(self.query("SELECT provider FROM decisions WHERE release_url=?",url),[("override",)])

    def test_delete_cap_limits_deletions_per_run(self):
        urls=[self.seed(n,"posted",[BASE+"3"+n*12]) for n in ("a","b","c","d")]
        self.write_overrides({u:False for u in urls})
        fake=FakeBluesky()
        self.run_bot(fake,MAX_DELETES="2")
        self.assertEqual(len(fake.deleted),2)
        self.assertIn("2 more deletions are waiting",self.summary.read_text())
        with self.assertRaises(ValueError),patch.dict(os.environ,{"MAX_DELETES":"11"}): self.run_bot(fake)

    def test_deleted_post_is_never_reposted_after_override_removed(self):
        url=self.seed("one","posted",[BASE+"3aaaaaaaaaaaa"])
        self.write_overrides({url:False})
        self.run_bot(FakeBluesky())
        self.write_overrides({})
        fake=FakeBluesky()
        self.run_bot(fake,phase="discover")
        self.run_bot(fake)
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",url),[("rejected",)])

    def test_later_true_override_reposts_after_deletion(self):
        url=self.seed("one","posted",[BASE+"3aaaaaaaaaaaa"])
        self.write_overrides({url:False})
        self.run_bot(FakeBluesky())
        self.write_overrides({url:True})
        page=dict(meta={},title="Game one",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=False)
        fake=FakeBluesky()
        self.run_bot(fake,phase="all",page=page)
        self.assertEqual(fake.published,[url])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",url),[("posted",)])

    def test_reposted_game_can_be_deleted_again(self):
        url="https://one.itch.io/game"
        uri=BASE+storage.record_key(url)
        self.seed("one","posted",[uri])
        page=dict(meta={},title="Game one",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=False)
        self.write_overrides({url:False})
        self.run_bot(FakeBluesky())
        self.write_overrides({url:True})
        self.run_bot(FakeBluesky(),phase="all",page=page)
        self.assertEqual(self.query("SELECT count(*) FROM deleted_posts"),[(0,)])
        self.write_overrides({url:False})
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.deleted,[uri])

    def accept_at_new_address(self,status,uri):
        """A posted game, then the same page name accepted at another account."""
        old=self.seed("old",status,[uri])
        new=self.seed("new","accepted")
        return old,new

    def test_game_at_a_renamed_address_is_not_posted_again(self):
        for status in ("posted","archived"):
            with self.subTest(status):
                self.tearDown(); self.doCleanups(); self.setUp()
                uri=BASE+"3aaaaaaaaaaaa"
                old,new=self.accept_at_new_address(status,uri)
                self.moves={(old,new)}
                fake=FakeBluesky()
                self.assertEqual(self.run_bot(fake),0)
                self.assertEqual(fake.published,[])
                self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",new),[("archived",)])
                self.assertIn("earlier address "+old,self.summary.read_text())
                # A false override on the new address removes the post made at the old one.
                self.write_overrides({new:False})
                self.run_bot(fake)
                self.assertEqual(fake.deleted,[uri])

    def test_same_page_name_by_another_creator_is_posted(self):
        _,new=self.accept_at_new_address("archived",BASE+"3aaaaaaaaaaaa")
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.published,[new])

    def seed_page(self,url,title,published,uri=None,raw="<item/>",now=1700000100):
        db=storage.connect(self.path)
        storage.discover(db,FEED,[dict(url=url,title=title,published=published,excerpt="",raw=raw)],now=now)
        storage.decision(db,url,True,"ROM","rules")
        if uri: storage.posted(db,url,uri,"cid")
        db.close()
        return url

    def test_game_whose_page_name_changed_is_not_posted_again(self):
        # Reported case: the creator renamed the page between two hourly scans, and the title changed with it.
        uri=BASE+"3aaaaaaaaaaaa"
        old=self.seed_page("https://lqpr.itch.io/cd","Chadam",1797988518,uri)
        new=self.seed_page("https://lqpr.itch.io/cdi","Chadam, Round I",1797988518)
        fake=FakeBluesky()
        self.assertEqual(self.run_bot(fake),0)
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",new),[("archived",)])
        self.assertIn("earlier address "+old,self.summary.read_text())
        self.write_overrides({new:False})
        self.run_bot(fake)
        self.assertEqual(fake.deleted,[uri])

    def test_deleted_game_cannot_reappear_under_renamed_slug(self):
        uri=BASE+"3aaaaaaaaaaaa"
        old=self.seed_page("https://lqpr.itch.io/cd","Original",1797988518,uri)
        self.write_overrides({old:False})
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.deleted,[uri])
        self.write_overrides({})
        renamed=self.seed_page("https://lqpr.itch.io/cdi","Retitled",1797988518)
        unrelated=self.seed_page("https://other.itch.io/cd","Original",1797988518)
        self.run_bot(fake)
        self.assertEqual(fake.published,[unrelated])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",renamed),[("rejected",)])

    def test_live_rename_wins_over_deleted_duplicate(self):
        deleted_uri=BASE+"3aaaaaaaaaaaa"
        live_uri=BASE+"3bbbbbbbbbbbb"
        old=self.seed_page("https://lqpr.itch.io/deleted","Old duplicate",1797988518,deleted_uri)
        self.seed_page("https://lqpr.itch.io/live","Live page",1797988518,live_uri)
        self.write_overrides({old:False})
        fake=FakeBluesky()
        self.run_bot(fake)
        newest=self.seed_page("https://lqpr.itch.io/new","Renamed",1797988518)
        self.run_bot(fake)
        self.assertEqual(fake.deleted,[deleted_uri])
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",newest),[("archived",)])
        self.assertEqual(self.query("SELECT uri FROM historical_posts WHERE release_url=?",newest),[(live_uri,)])

    def test_rename_of_archived_alias_with_only_deleted_post_stays_excluded(self):
        uri=BASE+"3aaaaaaaaaaaa"
        original=self.seed_page("https://original.itch.io/old","Original",1797988518,uri)
        alias=self.seed("maker","archived",(uri,))
        self.write_overrides({original:False})
        fake=FakeBluesky()
        self.run_bot(fake)
        newest=self.seed("renamed","accepted")
        self.moves={(alias,newest)}
        self.run_bot(fake)
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",newest),[("rejected",)])

    def test_false_override_follows_confirmed_creator_rename(self):
        old=self.seed("old","rejected")
        new=self.seed("new","accepted")
        same_slug=self.seed("unrelated","accepted")
        self.write_overrides({old:False})
        self.moves={(old,new)}
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.published,[same_slug])

    def test_both_addresses_queued_in_one_run_post_once(self):
        old=self.seed_page("https://lqpr.itch.io/cd","Chadam",1797988518)
        self.seed_page("https://lqpr.itch.io/cdi","Chadam, Round I",1797988518)
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.published,[old])

    def test_second_page_name_change_links_the_latest_post(self):
        self.seed_page("https://lqpr.itch.io/a","A",1797988518,BASE+"3aaaaaaaaaaaa",now=1700000100)
        latest=self.seed_page("https://lqpr.itch.io/b","B",1797988518,BASE+"3bbbbbbbbbbbb",now=1700000200)
        self.seed_page("https://lqpr.itch.io/c","C",1797988518,now=1700000300)
        self.run_bot(FakeBluesky())
        self.assertIn("earlier address "+latest,self.summary.read_text())

    def test_other_games_are_not_taken_for_a_renamed_page(self):
        self.seed_page("https://lqpr.itch.io/cd","Chadam",1797988518,BASE+"3aaaaaaaaaaaa")
        others=[self.seed_page("https://lqpr.itch.io/later","Chadam",1797988519),
                self.seed_page("https://other.itch.io/game","Chadam",1797988518),
                self.seed_page("https://lqpr.itch.io/no-feed-item","Chadam",1797988518,raw=None)]
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(sorted(fake.published),sorted(others))

    def test_true_override_posts_a_page_whose_name_changed(self):
        self.seed_page("https://lqpr.itch.io/cd","Chadam",1797988518,BASE+"3aaaaaaaaaaaa")
        new=self.seed_page("https://lqpr.itch.io/cdi","Chadam, Round I",1797988518)
        self.write_overrides({new:True})
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.published,[new])

    def test_true_override_posts_a_game_at_a_renamed_address(self):
        old,new=self.accept_at_new_address("archived",BASE+"3aaaaaaaaaaaa")
        self.moves={(old,new)}
        self.write_overrides({new:True})
        fake=FakeBluesky()
        self.run_bot(fake)
        self.assertEqual(fake.published,[new])

    def test_preview_reports_a_renamed_address_without_changing_it(self):
        old,new=self.accept_at_new_address("archived",BASE+"3aaaaaaaaaaaa")
        self.moves={(old,new)}
        self.run_bot(None,PUBLISH="false")
        self.assertIn("earlier address "+old,self.summary.read_text())
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",new),[("accepted",)])

    def test_failed_address_check_defers_the_post(self):
        _,new=self.accept_at_new_address("archived",BASE+"3aaaaaaaaaaaa")
        fake=FakeBluesky()
        with patch.object(bot,"redirects_to",side_effect=RuntimeError("HTTP 503")):
            self.assertEqual(self.run_bot(fake),1)
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT status,retries FROM releases WHERE url=?",new),[("accepted",1)])

    def test_preview_lists_deletions_and_never_authenticates(self):
        url=self.seed("one","posted",[BASE+"3aaaaaaaaaaaa"])
        self.write_overrides({url:False})
        with patch.object(bot,"Bluesky",side_effect=AssertionError("authenticated in preview")):
            self.run_bot(None,PUBLISH="false")
        self.assertIn("Would delete "+BASE+"3aaaaaaaaaaaa",self.summary.read_text())
        self.assertEqual(self.query("SELECT count(*) FROM deleted_posts"),[(0,)])
        self.assertEqual(self.query("SELECT status FROM releases WHERE url=?",url),[("posted",)])

    def test_delete_rate_limit_stops_publishing(self):
        url=self.seed("one","posted",[BASE+"3aaaaaaaaaaaa"])
        self.seed("two","rejected")
        db=storage.connect(self.path)
        storage.decision(db,"https://two.itch.io/game",True,"ROM","rules")
        db.close()
        self.write_overrides({url:False})
        fake=FakeBluesky(limit=True)
        self.assertEqual(self.run_bot(fake),1)
        self.assertEqual(fake.published,[])
        self.assertEqual(self.query("SELECT count(*) FROM deleted_posts"),[(0,)])

    def test_true_override_on_unknown_url_inserts_and_posts(self):
        url="https://newgame.itch.io/missed"
        self.write_overrides({url:True})
        page=dict(meta={},title="Missed ROM",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=False,published_at=1700001234)
        fake=FakeBluesky()
        self.run_bot(fake,phase="all",page=page)
        self.assertEqual(fake.published,[url])
        self.assertEqual(self.query("SELECT title,published,status FROM releases WHERE url=?",url),[("Missed ROM",1700001234,"posted")])

    def test_missed_game_published_date_parsed_from_info_panel_abbr(self):
        self.assertEqual(bot.parse_itch_date("01 December 2026 @ 15:27 UTC"),calendar.timegm((2026,12,1,15,27,0)))
        for bad in (None,"","15 days ago","01 Dezember 2026 @ 15:27 UTC"): self.assertIsNone(bot.parse_itch_date(bad))

    def test_true_override_on_rejected_release_posts_normally(self):
        url=self.seed("two","rejected")
        self.write_overrides({url:True})
        page=dict(meta={},title="Game two",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=False)
        fake=FakeBluesky()
        self.run_bot(fake,phase="all",page=page)
        self.assertEqual(fake.published,[url])

class DeleteCallTests(unittest.TestCase):
    def test_already_deleted_record_is_recorded_without_delete_call(self):
        http=FakeHttp()
        self.assertEqual(client(http).delete(BASE+"3aaaaaaaaaaaa"),"already_gone")
        self.assertEqual(http.deletes,[])

    def test_existing_record_is_deleted_with_the_expected_body(self):
        http=FakeHttp(["3aaaaaaaaaaaa"])
        self.assertEqual(client(http).delete(BASE+"3aaaaaaaaaaaa"),"deleted")
        self.assertEqual(http.deletes,[{"repo":DID,"collection":"app.bsky.feed.post","rkey":"3aaaaaaaaaaaa"}])

    def test_delete_refuses_foreign_did_or_collection(self):
        http=FakeHttp(["3aaaaaaaaaaaa"])
        for uri in ("at://did:plc:someoneelse/app.bsky.feed.post/3aaaaaaaaaaaa",
                    "at://"+DID+"/app.bsky.feed.like/3aaaaaaaaaaaa","at://"+DID+"/app.bsky.feed.post/../x","https://bsky.app/x"):
            with self.assertRaises(ValueError): client(http).delete(uri)
        self.assertEqual(http.deletes,[])

    def test_killed_after_delete_recovers_as_already_gone(self):
        # The delete reached Bluesky but the run died before the database saved; the repeat finds nothing to remove.
        http=FakeHttp(["3aaaaaaaaaaaa"])
        bsky=client(http)
        self.assertEqual(bsky.delete(BASE+"3aaaaaaaaaaaa"),"deleted")
        self.assertEqual(bsky.delete(BASE+"3aaaaaaaaaaaa"),"already_gone")

class OverrideFileTests(unittest.TestCase):
    def test_override_note_object_form_is_accepted(self):
        verdicts,notes,problems=storage.load_overrides('{"https://a.itch.io/x":{"verdict":false,"note":"PC only"},"https://b.itch.io/y":true}')
        self.assertEqual(verdicts,{"https://a.itch.io/x":False,"https://b.itch.io/y":True})
        self.assertEqual(notes["https://a.itch.io/x"],"PC only")
        self.assertEqual(problems,[])

    def test_invalid_override_entry_is_skipped_and_reported(self):
        verdicts,_,problems=storage.load_overrides(json.dumps({"https://a.itch.io/x":True,"not a url":True,
            "https://c.itch.io/z":"yes","https://d.itch.io/w":{"verdict":True,"note":"x"*201},"https://e.itch.io/v":{"verdict":"no"}}))
        self.assertEqual(verdicts,{"https://a.itch.io/x":True})
        self.assertEqual(len(problems),4)

    def test_conflicting_duplicate_override_keys_are_skipped(self):
        verdicts,_,problems=storage.load_overrides('{"https://a.itch.io/x":true,"http://a.itch.io/x/":false,"https://b.itch.io/y":true,"https://b.itch.io/y":true}')
        self.assertEqual(verdicts,{"https://b.itch.io/y":True})
        self.assertEqual(len(problems),1)

    def test_override_file_that_is_not_an_object_stops_the_run(self):
        for text in ("[]","[1]","true","{"):
            with self.assertRaises(ValueError): storage.load_overrides(text)

    def test_committed_overrides_file_is_valid(self):
        _,_,problems=storage.load_overrides((ROOT/"config/overrides.json").read_text())
        self.assertEqual(problems,[])

class MigrationTests(unittest.TestCase):
    def test_schema_v6_migration_preserves_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"db.sqlite3"
            db=storage.connect(path)
            storage.discover(db,FEED,[dict(url="https://a.itch.io/x",title="X",published=1,excerpt="")],now=2)
            db.execute("DROP TABLE deleted_posts")
            db.execute("ALTER TABLE releases DROP COLUMN raw_item")
            db.execute("DROP TABLE scan_health")
            db.execute("ALTER TABLE feeds DROP COLUMN tracked_at")
            db.execute("ALTER TABLE feeds DROP COLUMN last_result")
            db.execute("ALTER TABLE feeds DROP COLUMN last_attempt")
            db.execute("ALTER TABLE releases DROP COLUMN recheck_probes")
            db.execute("ALTER TABLE releases DROP COLUMN recheck_after")
            db.execute("ALTER TABLE releases DROP COLUMN artwork_urls")
            db.execute("ALTER TABLE releases DROP COLUMN artwork_retries")
            db.execute("PRAGMA user_version=5")
            db.commit()
            db.close()
            db=storage.connect(path)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],storage.SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM releases").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM deleted_posts").fetchone()[0],0)
            db.close()

if __name__=="__main__":
    unittest.main()
