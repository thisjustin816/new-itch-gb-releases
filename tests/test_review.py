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
    return dict(verdict=verdict,provider=provider,evidence=json.dumps(evidence),reason="Made with: GB Studio")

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
    def test_model_yes_the_markers_do_not_support_is_flagged(self):
        weak=dict(gb_extension_detected=True,rom_feed_or_file=True)
        def markers(**m): return dict(weak,markers=dict(description_mentions_gb=False,tag_tier="neutral",**m))
        self.assertEqual(len(review_report.audit_flags(row(1,**markers()))),1)
        self.assertEqual(review_report.audit_flags(row(1,**dict(weak,markers=dict(description_mentions_gb=True,tag_tier="neutral")))),[])
        self.assertEqual(review_report.audit_flags(row(1,**dict(weak,markers=dict(description_mentions_gb=False,tag_tier="trusted")))),[])
        self.assertEqual(review_report.audit_flags(row(1,**dict(weak,markers=dict(error="KeyError")))),[])
        self.assertEqual(review_report.audit_flags(row(0,rom_feed_or_file=False,markers=dict(description_mentions_gb=False,tag_tier="neutral"))),[])
    def test_rule_yes_with_indirect_evidence_and_rule_no_with_rom_are_flagged(self):
        self.assertEqual(len(review_report.audit_flags(row(1,"rules",download_listing=[],gb_extension_detected=False))),1)
        self.assertEqual(len(review_report.audit_flags(row(0,"rules",rom_feed_or_file=True))),1)
        self.assertEqual(review_report.audit_flags(row(1,"rules",download_listing=["x.gb"],gb_extension_detected=True)),[])
        self.assertEqual(review_report.audit_flags(row(1,"rules",download_listing=[],markers={"web_emulator":True})),[])

    def test_overrides_and_missing_evidence_are_not_flagged(self):
        self.assertEqual(review_report.audit_flags(row(1,"override",gb_extension_detected=False,rom_feed_or_file=False)),[])
        self.assertEqual(review_report.audit_flags(dict(verdict=1,provider="qwen",evidence=None)),[])

    def test_rule_sample_is_bounded_stable_and_recent(self):
        now=4_000_000
        rows=[(dict(provider="rules", release_url=f"https://x.itch.io/{i}", verdict=i%2,
                    decided_at=now),["flag"]) for i in range(20)]
        rows.append((dict(provider="rules", release_url="https://x.itch.io/old", verdict=1,
                          decided_at=0),["flag"]))
        sample=review_report.rule_sample(rows,now)
        self.assertEqual(sample,review_report.rule_sample(reversed(rows),now))
        self.assertNotEqual(sample,review_report.rule_sample(rows,now+7*86400))
        self.assertEqual([r["verdict"] for r,_ in sample],[1,1,0,0])
        self.assertNotIn(rows[-1],sample)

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
    def test_report_never_prints_precision_or_accuracy(self):
        text,_=self.run_report({"https://a.itch.io/labeled-one":False})
        for word in ("precision","accuracy:","recall"):
            self.assertNotIn(word,text.lower().replace("not accuracy",""))
    def test_held_recheck_is_listed_with_prior_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=self.build(tmp,{})
            url="https://a.itch.io/accepted-one"
            with storage.connect(root/"state/releases.sqlite3") as db:
                storage.decision(db,url,False,"Prior rejection","model","old")
                storage.observe_recheck_candidate(db,url,"Suggested yes","model","new",
                                                  '{"review_required":true}',"prompt")
                answer=metrics.release_answers(db,{},0)[url]
                self.assertFalse(answer["answer"])
                self.assertFalse(answer["corrected"])
            with patch.object(review_report,"ROOT",root),patch.dict(os.environ,{"GITHUB_STEP_SUMMARY":""}):
                review_report.main()
            report=(root/"review-output/review.md").read_text()
            held=report.split("## Rechecks awaiting approval")[1].split("## Needs a look")[0]
            self.assertIn("accepted-one",held)
            self.assertIn("rejected",held)
            self.assertIn("Suggested yes without new concrete Game Boy evidence",held)

    def test_withdrawn_recheck_leaves_review_queue_but_remains_in_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=self.build(tmp,{})
            url="https://a.itch.io/accepted-one"
            with storage.connect(root/"state/releases.sqlite3") as db:
                storage.decision(db,url,False,"Prior rejection","model","old")
                storage.observe_recheck_candidate(db,url,"Suggested yes","model","new",
                                                  '{"review_required":true}',"prompt")
                storage.finish_unchanged_recheck(db,url)
            with patch.object(review_report,"ROOT",root),patch.dict(os.environ,{"GITHUB_STEP_SUMMARY":""}):
                review_report.main()
            report=(root/"review-output/review.md").read_text()
            held=report.split("## Rechecks awaiting approval")[1].split("## Needs a look")[0]
            self.assertIn("0 suggested approvals",held)
            self.assertIn("Suggested yes",(root/"review-output/classifications.csv").read_text())

    def test_feed_csv_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=self.build(tmp,{})
            with patch.object(review_report,"ROOT",root),patch.dict(os.environ,{"GITHUB_STEP_SUMMARY":""}):
                review_report.main()
            self.assertIn("proof",(root/"review-output/feeds.csv").read_text(encoding="utf-8-sig").splitlines()[0])

class FeedRowTests(unittest.TestCase):
    NOW=1_000_000_000
    def setUp(self):
        self.db=storage.connect(":memory:")
    def add(self,name,status,verdict=None,feed="https://itch.io/games/newest/tag-gameboy.xml",age_days=1,provider="qwen",reason="r",ai=0,deleted=False):
        url=f"https://a.itch.io/{name}"
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO feeds(url) VALUES (?)",(feed,))
            self.db.execute("INSERT INTO releases(url,title,first_seen,last_seen,status,ai_assisted) VALUES (?,?,?,?,?,?)",
                            (url,name,self.NOW-age_days*86400,self.NOW,status,ai))
            self.db.execute("INSERT INTO release_feeds VALUES (?,?)",(url,feed))
        if verdict is not None:
            storage.decision(self.db,url,verdict,reason,provider)
            with self.db: self.db.execute("UPDATE releases SET status=?,ai_assisted=? WHERE url=?",(status,ai,url))
        if deleted:
            with self.db: self.db.execute("INSERT INTO deleted_posts VALUES (?,?,?,?)",("at://x/"+name,url,self.NOW,"deleted"))
        return url
    def row(self,verdicts=None,feed="https://itch.io/games/newest/tag-gameboy.xml"):
        return next(r for r in metrics.feed_rows(self.db,verdicts or {},self.NOW) if r["feed"]==feed)
    def test_override_then_deleted_post_then_classifier_decide_the_answer(self):
        self.add("yes","posted",True)
        self.add("deleted","posted",True,deleted=True)
        flipped=self.add("flipped","rejected",False)
        self.add("no","rejected",False)
        r=self.row({flipped:True})
        self.assertEqual((r["decided"],r["yes"],r["corrections"]),(4,2,2))
    def test_pending_unlabeled_archived_and_old_releases_are_left_out(self):
        self.add("pending","pending")
        self.add("archived","archived")
        self.add("old","posted",True,age_days=120)
        self.add("yes","posted",True)
        self.assertEqual((self.row()["decided"],self.row()["yes"]),(1,1))
    def test_an_override_makes_an_archived_release_count_but_not_as_a_correction(self):
        url=self.add("archived","archived")
        r=self.row({url:False})
        self.assertEqual((r["decided"],r["yes"],r["corrections"]),(1,0,0))
    def test_proof_share_counts_rule_yeses_except_made_with(self):
        self.add("file","posted",True,provider="rules",reason="GB/GBC file in download listing")
        self.add("tool","posted",True,provider="rules",reason="Made with: GB Studio")
        self.add("model","posted",True)
        self.assertEqual(self.row()["proof"],1)
    def test_class_maps_the_feed_slug_to_its_tag_tier(self):
        with patch.object(metrics.classifier,"STRICT_TAGS",{"gbjam"}),patch.object(metrics.classifier,"TRUSTED_TAGS",{"gbstudio"}):
            self.assertEqual(metrics.feed_class("https://itch.io/games/newest/tag-gbjam.xml"),"strict")
            self.assertEqual(metrics.feed_class("https://itch.io/games/newest/tag-gb-jam.xml"),"strict")
            self.assertEqual(metrics.feed_class("https://itch.io/games/newest/tag-gameboy.xml"),"neutral")
            self.assertEqual(metrics.feed_class("https://itch.io/games/newest/made-with-gb-studio.xml"),"trusted")
    def test_shares_show_few_or_none_for_small_samples(self):
        self.assertEqual(metrics.share(3,0),"none")
        self.assertEqual(metrics.share(5,9),"few")
        self.assertEqual(metrics.share(5,10),"50%")
    def test_feeds_without_answers_sort_last(self):
        self.add("a","posted",True)
        self.add("b","pending",feed="https://itch.io/games/newest/tag-gbc.xml")
        rows=metrics.feed_rows(self.db,{},self.NOW)
        self.assertEqual([r["tag"] for r in rows],["tag-gameboy","tag-gbc"])
    def test_summary_counts_only_classified_games(self):
        self.add("a","posted",True,ai=1)
        self.add("b","posted",True,provider="rules",reason="GB/GBC file in download listing")
        self.add("c","rejected",False)
        self.add("archived","archived")
        s=metrics.summary(self.db,{},self.NOW)
        self.assertEqual((s["decided"],s["yes"],s["no"],s["posted"],s["ai"],s["by_rules"]),(3,2,1,2,1,1))

if __name__=="__main__":
    unittest.main()
