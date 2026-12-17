import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot
import metrics
import storage

FEED="https://itch.io/games/newest/tag-gameboy.xml"
GB=dict(meta={},title="Game",subtitle="",install=[],files=["game.gb"],gb=True,gba=False,content="x",evidence=[],image=None,ai=True)
NOT_GB=dict(GB,files=["game.zip"],gb=False,gba=True)

class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.dir=Path(self.tmp.name)
        self.path=self.dir/"db.sqlite3"
        self.config=self.dir/"config"
        self.config.mkdir()
        for name in ("feeds.txt","prompt.md"): (self.config/name).write_text("")
        self.overrides({})
        self.db=storage.connect(self.path)
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def overrides(self,value): (self.config/"overrides.json").write_text(json.dumps(value))

    def add(self,name,status,listed=True,published=1700000000):
        url=f"https://{name}.itch.io/game"
        storage.discover(self.db,FEED if listed else "https://itch.io/other.xml",[dict(url=url,title=name,published=published,excerpt="")],now=1700000100)
        if not listed:
            with self.db: self.db.execute("DELETE FROM release_feeds WHERE release_url=?",(url,))
        with self.db: self.db.execute("UPDATE releases SET status=? WHERE url=?",(status,url))
        return url

    def run_bot(self,page=GB,**env):
        values={"BOT_PHASE":"discover","CHECKPOINT_GIT":"false","GITHUB_STEP_SUMMARY":"","GITHUB_OUTPUT":"","CLASSIFIER_MODE":"rules",**env}
        self.db.commit()
        with patch.dict(os.environ,values),patch.object(bot,"DB",self.path),patch.object(bot,"CONFIG",self.config),patch.object(bot,"page_data",return_value=page):
            return bot.main()

    def row(self,url): return self.db.execute("SELECT * FROM releases WHERE url=?",(url,)).fetchone()
    def count(self,table,url=None):
        return self.db.execute(f"SELECT count(*) FROM {table}"+(" WHERE release_url=?" if url else ""),(url,) if url else ()).fetchone()[0]

    def test_listed_archived_game_gets_an_observation_and_stays_archived(self):
        url=self.add("old","archived")
        self.run_bot()
        row=self.row(url)
        self.assertEqual((row["status"],row["ai_assisted"],row["needs_model"]),("archived",1,0))
        self.assertEqual(self.count("decisions",url),0)
        self.assertEqual(self.db.execute("SELECT verdict,provider FROM classification_observations WHERE release_url=?",(url,)).fetchone()[:],(1,"rules"))
        self.run_bot()
        self.assertEqual(self.count("classification_observations",url),1)

    def test_a_no_observation_never_changes_status(self):
        url=self.add("old","archived")
        self.run_bot(NOT_GB)
        self.assertEqual(self.row(url)["status"],"archived")
        self.assertEqual(self.db.execute("SELECT verdict FROM classification_observations").fetchone()[0],0)

    def test_archived_game_in_no_feed_is_untouched(self):
        url=self.add("old","archived",listed=False)
        self.run_bot()
        self.assertEqual(self.count("classification_observations",url),0)

    def test_override_and_deleted_archived_games_are_skipped(self):
        held=self.add("held","archived")
        gone=self.add("gone","archived")
        with self.db: self.db.execute("INSERT INTO deleted_posts VALUES ('at://x',?,1,'deleted')",(gone,))
        self.overrides({held:False})
        self.run_bot()
        self.assertEqual(self.count("classification_observations",held)+self.count("classification_observations",gone),0)

    def test_pending_games_use_the_budget_first(self):
        old=self.add("old","archived",published=1699999000)
        new=self.add("new","pending",published=1700000050)
        self.run_bot(MAX_CLASSIFICATIONS="1")
        self.assertEqual(self.count("classification_observations",new),1)
        self.assertEqual(self.count("classification_observations",old),0)
        self.run_bot(MAX_CLASSIFICATIONS="1")
        self.assertEqual(self.count("classification_observations",old),1)

    def test_archived_game_that_needs_the_model_asks_for_it(self):
        url=self.add("old","archived")
        ambiguous=dict(GB,files=[],gb=False,gba=False)
        with patch.object(bot.classifier,"rule",return_value=None):
            self.run_bot(ambiguous)
        self.assertEqual(self.row(url)["needs_model"],1)
        self.assertEqual(self.count("classification_observations",url),0)

    def decide(self,name,feed,page):
        url=f"https://{name}.itch.io/game"
        storage.discover(self.db,feed,[dict(url=url,title=name,published=1700000000,excerpt="")],now=1700000100)
        self.run_bot(page)
        row=self.row(url)
        return row["rom"],json.loads(self.db.execute("SELECT evidence FROM classification_observations WHERE release_url=?",(url,)).fetchone()[0])

    def test_rom_hashtag_needs_a_rom_file_or_an_archive_on_a_rom_feed_page(self):
        rom_feed="https://itch.io/games/newest/tag-gameboy-rom.xml"
        web=dict(GB,files=["game.zip"],gb=False,gba=False,web_emulator=True)
        no_archive=dict(web,files=["game.exe"])
        for name,feed,page,expected in (("zipfeed",rom_feed,web,1),("sevenzip",rom_feed,dict(web,files=["Game.7Z"]),1),
                                        ("exefeed",rom_feed,no_archive,0),("zipnofeed",FEED,web,0),
                                        ("filenofeed",FEED,GB,1),("filefeed",rom_feed,GB,1)):
            rom,evidence=self.decide(name,feed,page)
            self.assertEqual(rom,expected,name)
        self.assertTrue(self.decide("zipfeed2",rom_feed,web)[1]["rom_feed_or_file"])
        self.assertTrue(self.decide("exefeed2",rom_feed,no_archive)[1]["rom_feed_or_file"])

    def test_answers_count_an_archived_game_with_an_observation(self):
        yes=self.add("yes","archived")
        no=self.add("no","archived")
        self.add("unseen","archived")
        storage.observe(self.db,yes,True,"GB/GBC file in download listing","rules","h",False)
        storage.observe(self.db,no,False,"No Game Boy evidence","qwen","h",False)
        got=metrics.release_answers(self.db,{},0)
        self.assertEqual({u:k["answer"] for u,k in got.items()},{yes:True,no:False})
        self.assertEqual(metrics.release_answers(self.db,{no:True},0)[no]["answer"],True)

if __name__=="__main__": unittest.main()
