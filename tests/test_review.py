import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
        section=text.split("## Needs a look")[1].split("## Local model")[0]
        self.assertIn("2 unreviewed model decisions",section)
        self.assertNotIn("labeled-one",section)
        self.assertLess(section.index("posted-one"),section.index("accepted-one"))
        self.assertIn("audit_flags",csv_text.splitlines()[0])
        self.assertEqual(csv_text.count("rests on page text alone"),3)
    def test_section_reports_zero_when_nothing_is_flagged(self):
        text,_=self.run_report({f"https://a.itch.io/{n}":True for n in ("accepted-one","posted-one","labeled-one")})
        self.assertIn("0 unreviewed model decisions",text)

if __name__=="__main__":
    unittest.main()
