import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backfill_markers
import bot
import classifier
import markers
import storage

FEED="https://itch.io/games/newest/tag-gameboy.xml"

def page(**over):
    base=dict(meta={"platforms":"Windows","tags":"gbjam, pixel"},title="Game",subtitle="A Game Boy jam game",install=["Run it"],
              files=["game.zip"],gb=False,gba=False,content="x",image=None,ai=False,web_emulator=None,
              evidence=[dict(id=1,section="Description",text="Made in Godot for the GBA")])
    return dict(base,**over)

class ComputeTests(unittest.TestCase):
    def test_markers_report_the_page_signals(self):
        m=markers.compute(page(),"decision")
        self.assertEqual((m["tag_tier"],m["install_mentions_gb"]),("strict",False))
        self.assertNotIn("subtitle_mentions_gb",m)
        tool=markers.compute(page(evidence=[dict(id=1,section="Description",text="Made in GBstudio")]),"decision")
        self.assertTrue(tool["description_mentions_gb"])
        self.assertEqual((m["description_mentions_gb"],m["description_mentions_gba"],m["description_names_engine"]),(False,True,True))
        self.assertEqual((m["apk_only"],m["desktop_only"],m["web_emulator"]),(False,True,None))
        self.assertNotIn("cited_sections",m)
    def test_made_with_markers_separate_a_clean_statement_from_a_qualified_one(self):
        def of(text,made=""):
            return markers.compute(page(meta={"platforms":"HTML5","tags":"","made with":made},evidence=[dict(id=1,section="Description",text=text)]),"decision")
        clean=of("Made in GBstudio.")
        self.assertEqual((clean["made_with_phrase"],clean["made_with_phrase_qualified"]),(True,False))
        for text in ("Made with GB Studio and Godot.","I started in GB Studio, then moved on. Made with GB Studio."):
            m=of(text); self.assertEqual((m["made_with_phrase"],m["made_with_phrase_qualified"]),(True,True),text)
        mention=of("Check out my other GB Studio games.")
        self.assertEqual((mention["made_with_phrase"],mention["made_with_phrase_qualified"]),(False,False))
        self.assertEqual([of("x",v)["made_with_field"] for v in ("GB Studio","Godot","Godot , GB Studio","Aseprite")],["gb_tool","engine","mixed",None])
    def test_tag_tier_follows_the_tier_file(self):
        self.assertEqual(markers.tag_tier("GB Studio, gbjam"),"trusted")
        self.assertEqual(markers.tag_tier("gbjam"),"strict")
        self.assertEqual(markers.tag_tier("pixel, puzzle"),"neutral")
        self.assertEqual(markers.tag_tier(""),"neutral")
    def test_apk_only_needs_every_download_to_be_an_apk(self):
        self.assertTrue(markers.compute(page(files=["a.apk","b.APK"]),"decision")["apk_only"])
        self.assertFalse(markers.compute(page(files=["a.apk","a.gb"]),"decision")["apk_only"])
        self.assertFalse(markers.compute(page(files=[]),"decision")["apk_only"])
    def test_cited_sections_are_sorted_names_only(self):
        reason="Download: game.apk; Metadata platforms: Android; Download: other.apk"
        self.assertEqual(markers.cited_sections(reason),["Download","Metadata platforms"])
        self.assertEqual(markers.compute(page(),"decision",["Title","Download","Title"])["cited_sections"],["Download","Title"])
    def test_a_page_that_cannot_be_read_gives_an_error_marker_not_an_exception(self):
        self.assertEqual(markers.compute({},"decision"),dict(version=markers.VERSION,source="decision",error="KeyError"))
    def test_markers_hold_no_page_text(self):
        text=json.dumps(markers.compute(page(),"decision",["Description"]))
        for word in ("Godot","jam game","Run it","game.zip"): self.assertNotIn(word,text)
    def test_attach_keeps_the_other_evidence(self):
        out=json.loads(markers.attach('{"gb_extension_detected":true}',{"version":1}))
        self.assertEqual(out,{"gb_extension_detected":True,"markers":{"version":1}})
        self.assertEqual(json.loads(markers.attach(None,{"version":1})),{"markers":{"version":1}})

class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"db.sqlite3"
        self.config=Path(self.tmp.name)/"config"
        self.config.mkdir()
        for name in ("feeds.txt","prompt.md"): (self.config/name).write_text("")
        (self.config/"overrides.json").write_text("{}")
        self.db=storage.connect(self.path)
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def add(self,name,status="pending",published=1700000000):
        url=f"https://{name}.itch.io/game"
        storage.discover(self.db,FEED,[dict(url=url,title=name,published=published,excerpt="")],now=1700000100)
        with self.db: self.db.execute("UPDATE releases SET status=? WHERE url=?",(status,url))
        return url
    def observe(self,url,provider="rules",reason="GB/GBC file in download listing",evidence='{"gb_extension_detected":true}'):
        with self.db:
            self.db.execute("INSERT INTO classification_observations(release_url,verdict,reason,provider,evidence,decided_at) VALUES (?,1,?,?,?,1)",
                            (url,reason,provider,evidence))
    def evidence(self,url):
        return [json.loads(r[0]) if r[0] else None for r in self.db.execute("SELECT evidence FROM classification_observations WHERE release_url=? ORDER BY id",(url,))]

class DecisionTests(Setup):
    def test_new_decision_records_markers_and_the_verdict_matches_the_rule(self):
        url=self.add("fresh")
        p=dict(page(),meta={"platforms":"Windows","tags":"gbjam"},files=["game.gb"],gb=True)
        env={"BOT_PHASE":"discover","CHECKPOINT_GIT":"false","GITHUB_STEP_SUMMARY":"","GITHUB_OUTPUT":"","CLASSIFIER_MODE":"rules"}
        self.db.commit()
        with patch.dict(os.environ,env),patch.object(bot,"DB",self.path),patch.object(bot,"CONFIG",self.config),patch.object(bot,"page_data",return_value=p):
            bot.main()
        ev=self.evidence(url)[0]
        self.assertEqual(ev["markers"]["source"],"decision")
        self.assertEqual(ev["gb_extension_detected"],True)
        row=self.db.execute("SELECT verdict,reason FROM classification_observations WHERE release_url=?",(url,)).fetchone()
        self.assertEqual((bool(row[0]),row[1]),classifier.rule(p))

class BackfillTests(Setup):
    def run_backfill(self,fetch,limit=15,seconds=600):
        saved=[]
        result=backfill_markers.run(self.db,fetch,limit,seconds,lambda: saved.append(1))
        return result,saved
    def test_old_observations_get_markers_and_nothing_else_changes(self):
        url=self.add("old","archived")
        self.observe(url)
        before=[tuple(r) for r in self.db.execute("SELECT status,ai_assisted FROM releases")]
        (done,deferred),_=self.run_backfill(lambda u: page())
        self.assertEqual((done,deferred),(1,0))
        ev=self.evidence(url)[0]
        self.assertEqual((ev["gb_extension_detected"],ev["markers"]["source"]),(True,"refetch"))
        self.assertEqual(before,[tuple(r) for r in self.db.execute("SELECT status,ai_assisted FROM releases")])
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0],0)
        self.assertEqual(self.run_backfill(lambda u: 1/0)[0],(0,0))
    def test_model_observation_keeps_the_sections_it_cited(self):
        url=self.add("m")
        self.observe(url,provider="qwen2.5",reason="Download: a.apk; Metadata platforms: Android",evidence=None)
        self.run_backfill(lambda u: page(files=["a.apk"]))
        m=self.evidence(url)[0]["markers"]
        self.assertEqual((m["cited_sections"],m["apk_only"]),(["Download","Metadata platforms"],True))
    def test_free_text_model_reason_gives_no_cited_sections(self):
        url=self.add("f")
        self.observe(url,provider="qwen2.5",reason="The description mentions Game Boy features.",evidence=None)
        self.run_backfill(lambda u: page())
        self.assertNotIn("cited_sections",self.evidence(url)[0]["markers"])
    def test_model_markers_from_an_older_definition_are_read_again(self):
        def seeded(name,provider,source,version):
            url=self.add(name)
            self.observe(url,provider=provider,evidence=json.dumps({"markers":{"version":version,"source":source}}))
            return url
        stale=seeded("stale","qwen2.5","refetch",markers.VERSION-1)
        seeded("rules","rules","refetch",markers.VERSION-1)
        seeded("decided","qwen2.5","decision",markers.VERSION-1)
        seeded("current","qwen2.5","refetch",markers.VERSION)
        fetched=[]
        (done,_),_=self.run_backfill(lambda u: fetched.append(u) or page())
        self.assertEqual((done,fetched),(1,[stale]))
        self.assertEqual(self.evidence(stale)[0]["markers"]["version"],markers.VERSION)
        self.assertEqual(self.run_backfill(lambda u: 1/0)[0],(0,0))
    def test_override_observations_are_skipped(self):
        url=self.add("o")
        self.observe(url,provider="override")
        self.assertEqual(self.run_backfill(lambda u: 1/0)[0],(0,0))
    def test_removed_page_is_marked_so_it_is_not_tried_again(self):
        url=self.add("gone")
        self.observe(url)
        def fetch(u): raise RuntimeError("HTTP 404")
        self.assertEqual(self.run_backfill(fetch)[0],(1,0))
        self.assertEqual(self.evidence(url)[0]["markers"]["unavailable"],"HTTP 404")
        self.assertEqual(self.run_backfill(lambda u: 1/0)[0],(0,0))
    def test_other_errors_defer_and_are_retried(self):
        url=self.add("slow")
        self.observe(url)
        def fetch(u): raise RuntimeError("timed out")
        self.assertEqual(self.run_backfill(fetch)[0],(0,1))
        self.assertNotIn("markers",self.evidence(url)[0])
        self.assertEqual(self.run_backfill(lambda u: page())[0],(1,0))
    def test_rate_limit_stops_the_run(self):
        urls=[self.add(n) for n in ("a","b")]
        for u in urls: self.observe(u)
        calls=[]
        def fetch(u):
            calls.append(u)
            raise bot.RateLimited("HTTP 429")
        self.assertEqual(self.run_backfill(fetch)[0],(0,0))
        self.assertEqual(len(calls),1)
    def test_limit_and_one_fetch_per_page(self):
        urls=[self.add(n) for n in ("a","b","c")]
        self.observe(urls[0])
        self.observe(urls[0],reason="again")
        for u in urls[1:]: self.observe(u)
        fetched=[]
        def fetch(u):
            fetched.append(u)
            return page()
        self.assertEqual(self.run_backfill(fetch,limit=2)[0],(2,0))
        self.assertEqual(fetched,[urls[0]])
        self.assertEqual(self.run_backfill(fetch,limit=5)[0],(2,0))
        self.assertEqual(fetched,[urls[0],urls[1],urls[2]])

if __name__=="__main__": unittest.main()
