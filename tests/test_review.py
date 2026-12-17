import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import metrics
import review_report
import storage

def row(verdict,provider="qwen",**evidence):
    return dict(verdict=verdict,provider=provider,evidence=json.dumps(evidence))

class AuditFlagTests(unittest.TestCase):
    def test_model_yes_without_file_or_rom_tag_is_flagged(self):
        flags=review_report.audit_flags(row(1,gb_extension_detected=False,gba_extension_detected=False,rom_feed_or_file=False))
        self.assertEqual(len(flags),1)
        self.assertNotIn(".gba file is listed",flags[0])
    def test_model_yes_with_gba_file_says_so(self):
        flags=review_report.audit_flags(row(1,gb_extension_detected=False,gba_extension_detected=True,rom_feed_or_file=False))
        self.assertIn(".gba file is listed",flags[0])
    def test_model_yes_with_gb_file_or_rom_tag_is_not_flagged(self):
        self.assertEqual(review_report.audit_flags(row(1,gb_extension_detected=True,rom_feed_or_file=False)),[])
        self.assertEqual(review_report.audit_flags(row(1,gb_extension_detected=False,rom_feed_or_file=True)),[])
    def test_model_no_on_a_rom_tagged_release_is_flagged(self):
        self.assertEqual(len(review_report.audit_flags(row(0,rom_feed_or_file=True))),1)
        self.assertEqual(review_report.audit_flags(row(0,rom_feed_or_file=False)),[])
    def test_rules_overrides_and_missing_evidence_are_not_flagged(self):
        self.assertEqual(review_report.audit_flags(row(1,"rules",gb_extension_detected=False,rom_feed_or_file=False)),[])
        self.assertEqual(review_report.audit_flags(row(1,"override",gb_extension_detected=False,rom_feed_or_file=False)),[])
        self.assertEqual(review_report.audit_flags(dict(verdict=1,provider="qwen",evidence=None)),[])

class ReportTests(unittest.TestCase):
    def build(self,tmp,labels):
        root=Path(tmp)
        (root/"state").mkdir()
        (root/"config").mkdir()
        (root/"config/overrides.json").write_text(json.dumps(labels))
        db=storage.connect(root/"state/releases.sqlite3")
        weak=json.dumps(dict(gb_extension_detected=False,gba_extension_detected=False,rom_feed_or_file=False))
        for name,status in (("accepted-one","accepted"),("posted-one","posted"),("labeled-one","accepted")):
            url=f"https://a.itch.io/{name}"
            with db:
                db.execute("INSERT INTO releases(url,title,listing,published,first_seen,last_seen,excerpt,rss_image) VALUES (?,?,?,?,?,?,?,?)",
                           (url,name,"",1,1,1,"",None))
            storage.decision(db,url,True,"model said yes","qwen",evidence=weak)
            with db:
                db.execute("UPDATE releases SET status=? WHERE url=?",(status,url))
        db.close()
        return root
    def run_report(self,labels):
        with tempfile.TemporaryDirectory() as tmp:
            root=self.build(tmp,labels)
            with patch.object(review_report,"ROOT",root),patch.dict(os.environ,{"GITHUB_STEP_SUMMARY":""}):
                review_report.main()
            return (root/"review-output/review.md").read_text(),(root/"review-output/classifications.csv").read_text(encoding="utf-8-sig")
    def test_needs_a_look_lists_flagged_rows_posted_first_and_skips_labeled(self):
        text,csv_text=self.run_report({"https://a.itch.io/labeled-one":True})
        section=text.split("## Needs a look")[1].split("## Corrections")[0]
        self.assertIn("2 unreviewed model decisions",section)
        self.assertNotIn("labeled-one",section)
        self.assertLess(section.index("posted-one"),section.index("accepted-one"))
        self.assertIn("audit_flags",csv_text.splitlines()[0])
        self.assertEqual(csv_text.count("rests on page text alone"),3)
    def test_section_reports_zero_when_nothing_is_flagged(self):
        text,_=self.run_report({f"https://a.itch.io/{n}":True for n in ("accepted-one","posted-one","labeled-one")})
        self.assertIn("0 unreviewed model decisions",text)
    def test_object_form_overrides_and_notes_appear_in_the_report(self):
        text,_=self.run_report({"https://a.itch.io/labeled-one":{"verdict":False,"note":"Windows only"},"https://a.itch.io/bad":"maybe"})
        section=text.split("## Corrections")[1].split("## Feed hit rate")[0]
        self.assertIn("Windows only",section)
        self.assertIn("Excluded",section)
        self.assertIn("Skipped https://a.itch.io/bad",text)
    def test_feed_csv_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=self.build(tmp,{})
            with patch.object(review_report,"ROOT",root),patch.dict(os.environ,{"GITHUB_STEP_SUMMARY":""}):
                review_report.main()
            self.assertIn("hit_rate",(root/"review-output/feeds.csv").read_text(encoding="utf-8-sig").splitlines()[0])

class TagPrecisionTests(unittest.TestCase):
    def test_wilson_interval_brackets_the_rate_and_widens_for_small_samples(self):
        lo,hi=metrics.wilson(8,10); lo2,hi2=metrics.wilson(80,100)
        self.assertLess(lo,0.8); self.assertGreater(hi,0.8)
        self.assertGreater(lo2,lo); self.assertLess(hi2,hi)
        self.assertEqual(metrics.wilson(0,0),(0.0,1.0))
    def build(self,right,wrong,tags="GBJam"):
        db=storage.connect(":memory:"); now=1_000_000_000; verdicts={}
        for i in range(right+wrong):
            url=f"https://a.itch.io/g{i}"
            with db:
                db.execute("INSERT INTO releases(url,title,first_seen,last_seen,status) VALUES (?,?,?,?,?)",(url,url,now-86400,now,"posted"))
            storage.decision(db,url,True,"r","qwen",evidence=json.dumps(dict(metadata=dict(tags=tags))))
            verdicts[url]=i<right
        return db,verdicts,now
    def test_weak_tag_with_enough_labels_is_proposed_as_strict(self):
        db,v,now=self.build(2,10)
        row=metrics.tag_precision(db,v,set(),set(),now)[0]
        self.assertEqual((row["tag"],row["labeled"],row["correct"],row["proposal"]),("gbjam",12,2,"add to strict"))
    def test_reliable_tag_is_proposed_as_trusted_and_small_samples_are_not_proposed(self):
        db,v,now=self.build(60,0,"GBDK")
        self.assertEqual(metrics.tag_precision(db,v,set(),set(),now)[0]["proposal"],"add to trusted")
        db,v,now=self.build(1,3)
        self.assertEqual(metrics.tag_precision(db,v,set(),set(),now)[0]["proposal"],"not enough labels")
    def test_a_strict_tag_that_turns_reliable_is_proposed_for_removal(self):
        db,v,now=self.build(30,0)
        self.assertEqual(metrics.tag_precision(db,v,{"gbjam"},set(),now)[0]["proposal"],"remove from strict")
    def test_labels_outside_the_window_are_ignored(self):
        db,v,now=self.build(2,10)
        self.assertEqual(metrics.tag_precision(db,v,set(),set(),now+200*86400),[])

class HitRateTests(unittest.TestCase):
    def setUp(self):
        self.db=storage.connect(":memory:")
        self.now=1_000_000_000
    def add(self,name,status,verdict=None,feed="f1",age_days=1,tags="",deleted=False):
        url=f"https://a.itch.io/{name}"
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO feeds(url) VALUES (?)",(feed,))
            self.db.execute("INSERT INTO releases(url,title,first_seen,last_seen,status) VALUES (?,?,?,?,?)",
                            (url,name,self.now-age_days*86400,self.now,status))
            self.db.execute("INSERT INTO release_feeds VALUES (?,?)",(url,feed))
        if verdict is not None:
            storage.decision(self.db,url,verdict,"r","qwen",evidence=json.dumps(dict(metadata=dict(tags=tags))))
            with self.db: self.db.execute("UPDATE releases SET status=? WHERE url=?",(status,url))
        if deleted:
            with self.db: self.db.execute("INSERT INTO deleted_posts VALUES (?,?,?,?)",("at://x/"+name,url,self.now,"deleted"))
        return url
    def rate(self,verdicts=None,feed="f1"):
        return next(r for r in metrics.feed_rates(self.db,verdicts or {},self.now) if r["feed"]==feed)
    def test_hit_rate_uses_labels_then_deletions_then_the_classifier(self):
        self.add("yes","posted",True)
        self.add("deleted","posted",True,deleted=True)
        flipped=self.add("flipped","rejected",False)
        self.add("no","rejected",False)
        r=self.rate({flipped:True})
        self.assertEqual((r["decided"],r["yes"],r["labeled"]),(4,2,1))
        self.assertEqual(r["rate"],0.5)
    def test_pending_unlabeled_archived_and_old_releases_are_excluded(self):
        self.add("pending","pending")
        self.add("archived","archived")
        self.add("old","posted",True,age_days=120)
        self.add("yes","posted",True)
        r=self.rate()
        self.assertEqual((r["decided"],r["yes"],r["pending"]),(1,1,1))
    def test_a_label_makes_an_archived_release_count(self):
        url=self.add("archived","archived")
        r=self.rate({url:False})
        self.assertEqual((r["decided"],r["yes"]),(1,0))
    def test_feeds_without_answers_sort_last_and_show_no_rate(self):
        self.add("a","posted",True,feed="f1")
        self.add("b","pending",feed="f2")
        rows=metrics.feed_rates(self.db,{},self.now)
        self.assertEqual([r["feed"] for r in rows],["f1","f2"])
        self.assertIsNone(rows[1]["rate"])
    def test_tag_rates_need_a_minimum_and_count_every_tag(self):
        for i in range(3): self.add(f"j{i}","posted" if i==0 else "rejected",i==0,tags="GBJam, Pixel Art")
        self.add("solo","posted",True,tags="Rare")
        rows=metrics.tag_rates(self.db,{},self.now)
        self.assertEqual([(r["tag"],r["decided"],r["yes"]) for r in rows],[("gbjam",3,1),("pixel art",3,1)])

if __name__=="__main__":
    unittest.main()
