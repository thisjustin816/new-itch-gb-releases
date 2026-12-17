import tempfile
import unittest
from pathlib import Path

import stats
import storage

NOW=1_800_000_000
DAY="2027-01-15"

def database():
    db=storage.connect(":memory:")
    feed="https://itch.io/games/newest/tag-gameboy-rom.xml"
    with db:
        db.execute("INSERT INTO feeds(url) VALUES (?)",(feed,))
        for i,(status,verdict,ai) in enumerate((("posted",True,1),("posted",True,0),("rejected",False,0))):
            url=f"https://a.itch.io/g{i}"
            db.execute("INSERT INTO releases(url,title,first_seen,last_seen) VALUES (?,?,?,?)",(url,url,NOW-86400,NOW))
            db.execute("INSERT INTO release_feeds VALUES (?,?)",(url,feed))
    for i,(status,verdict,ai) in enumerate((("posted",True,1),("posted",True,0),("rejected",False,0))):
        url=f"https://a.itch.io/g{i}"
        storage.decision(db,url,verdict,"GB/GBC file in download listing" if verdict else "no","rules" if i==0 else "qwen")
        with db: db.execute("UPDATE releases SET status=?,ai_assisted=? WHERE url=?",(status,ai,url))
    return db

class RenderTests(unittest.TestCase):
    def test_block_states_the_figures_and_leaves_out_archived_games(self):
        db=database()
        with db: db.execute("INSERT INTO releases(url,title,first_seen,last_seen,status) VALUES ('https://a.itch.io/old','old',?,?,'archived')",(NOW-86400,NOW))
        block=stats.render(db,{},NOW)
        self.assertIn("As of 2027-01-15",block)
        self.assertIn("**2 Game Boy games** found out of 3 itch releases checked",block)
        self.assertIn("**50% AI-assisted**",block)
        self.assertRegex(block,r"\| tag-gameboy-rom \| \w+ \| 3 \| 2 \| few \|")
    def test_feeds_without_games_are_named_in_a_sentence_not_listed_as_rows(self):
        db=database()
        with db: db.execute("INSERT INTO feeds(url) VALUES ('https://itch.io/games/newest/tag-zgb.xml')")
        block=stats.render(db,{},NOW)
        self.assertNotIn("| tag-zgb |",block)
        self.assertIn("No decided games from `tag-zgb`.",block)
    def test_empty_database_says_so(self):
        self.assertIn("no releases have been classified",stats.render(storage.connect(":memory:"),{},NOW))

class UpdateTests(unittest.TestCase):
    def readme(self,tmp,text):
        path=Path(tmp)/"README.md"
        path.write_text(text,encoding="utf-8")
        return path
    def test_stats_block_is_replaced_between_markers_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=self.readme(tmp,f"# Title\n\nIntro.\n\n{stats.START}\nAs of 2027-01-14, old\n{stats.END}\n\n## Next\nKeep.\n")
            new=stats.update(path,"As of 2027-01-15, new",DAY)
        self.assertEqual(new,f"# Title\n\nIntro.\n\n{stats.START}\nAs of 2027-01-15, new\n{stats.END}\n\n## Next\nKeep.\n")
    def test_block_updates_once_per_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=self.readme(tmp,f"{stats.START}\nAs of {DAY}, done\n{stats.END}\n")
            self.assertIsNone(stats.update(path,"As of 2027-01-15, again",DAY))
    def test_missing_or_duplicated_markers_skip_the_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text in ("# no markers\n",f"{stats.START}\nonly start\n",f"{stats.END}\n{stats.START}\n",f"{stats.START}{stats.END}{stats.START}{stats.END}"):
                self.assertIsNone(stats.update(self.readme(tmp,text),"x",DAY),text)

if __name__=="__main__":
    unittest.main()
