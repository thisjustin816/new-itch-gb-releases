import json
import unittest

import evaluate

class ScoreTests(unittest.TestCase):
    def test_score_and_report(self):
        rows=[dict(split="development",url="https://a.itch.io/1",expected=True,prediction=True,source="rules",reason="r"),
              dict(split="development",url="https://a.itch.io/2",expected=False,prediction=True,source="model",reason="Title: x"),
              dict(split="development",url="https://a.itch.io/3",expected=True,prediction=False,source="model",reason="y"),
              dict(split="development",url="https://a.itch.io/4",expected=False,error="fetch: gone")]
        s=evaluate.score(rows)
        self.assertEqual((s["coverage"],s["accuracy"],s["precision"],s["recall"],s["fp"],s["fn"]),("3/4","33.3%","50.0%","50.0%",1,1))
        text=evaluate.report(rows,None)
        self.assertIn("| development | 3/4 | 33.3% |",text)
        self.assertIn("expected False, got True by model",text)
        self.assertIn("https://a.itch.io/4: fetch: gone",text)

    def test_labels_are_unique_and_both_splits_have_both_classes(self):
        labels=json.loads((evaluate.ROOT/"evaluation/labels.json").read_text())
        self.assertEqual(len({r["url"] for r in labels}),len(labels))
        self.assertEqual(len({r["id"] for r in labels}),len(labels))
        self.assertEqual({(r["split"],r["expected"]) for r in labels},
                         {(s,e) for s in ("development","holdout") for e in (True,False)})
        self.assertTrue(all(type(r["expected"]) is bool for r in labels))
