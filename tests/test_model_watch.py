import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import model_watch as watch


class DiscoveryTests(unittest.TestCase):
    def test_pin_drift_blocks_even_registry_access(self):
        for env in ({"OLLAMA_MODEL": "someone/cloud"}, {"OLLAMA_MODEL_DIGEST": "845d"},
                    {"OLLAMA_MODEL_DIGEST": "a"*64}):
            with patch.dict(os.environ, env, clear=True), patch.object(watch, "manifest") as get:
                with self.assertRaises(RuntimeError):
                    watch.discover()
                get.assert_not_called()

    def test_alias_change_never_pulls(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(watch, "manifest",
                side_effect=[(watch.PINS[watch.BASE], 1), (watch.PINS[watch.CANDIDATE], 1), ("a"*64, 1)]), \
                patch.object(watch, "infer") as infer:
            with self.assertRaisesRegex(RuntimeError, "Registry change"):
                watch.main("compare")
            infer.assert_not_called()

    def test_catalog_filters_cloud_large_unsupported_and_duplicates(self):
        tags = [watch.CANDIDATE, watch.CANDIDATE, "qwen3:30b-instruct-2507-q4_K_M",
                "qwen3:4b-instruct-2507-q8_0", "qwen3:8b-instruct-2712-q4_K_M",
                "qwen3:4b-instruct-2507-q4_K_M-cloud", "other:4b-instruct-2507-q4_K_M"]
        html = "".join(f'<a href="/library/{t}">tag</a>' for t in tags)
        self.assertEqual(watch.catalog("qwen3", html), {tags[0], tags[4]})
        with self.assertRaises(RuntimeError):
            watch.catalog("qwen3", "<html>offline</html>")
        with self.assertRaises(ValueError):
            watch.manifest(tags[4])

    def test_manifest_parser_and_network_failure(self):
        def layer(kind, size):
            return dict(mediaType="application/vnd.ollama.image."+kind, size=size)
        with patch.object(requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            for kinds in ([layer("model", 1)], [layer("projector", 1), layer("license", 1)],
                          [layer("model", watch.MAX_BYTES), layer("license", 1)],
                          [layer("model", -1), layer("license", 1)]):
                response.raw.read.return_value = json.dumps(dict(schemaVersion=2, layers=kinds)).encode()
                with self.assertRaises(ValueError):
                    watch.manifest(watch.BASE)
            raw = json.dumps(dict(schemaVersion=2, layers=[layer("model", 12),layer("license", 2)])).encode()
            response.raw.read.return_value = raw
            self.assertEqual(watch.manifest(watch.BASE), (hashlib.sha256(raw).hexdigest(),14))
            response.status_code = 503
            with self.assertRaises(RuntimeError):
                watch.manifest(watch.BASE)

    def test_development_only_and_stable_key(self):
        rows = watch.development()
        self.assertEqual({r["split"] for r in rows}, {"development"})
        key = watch.fingerprint(rows)
        self.assertEqual(key, watch.fingerprint(watch.development()))
        self.assertNotEqual(key, watch.fingerprint(rows[:-1]))

    def test_workflow_deduplicates_success_only(self):
        # Exercise the actual bash decision with a stub instead of GitHub.
        workflow = (watch.ROOT/".github/workflows/model-watch.yml").read_text()
        script = workflow.split("run: |\n",1)[1].split("      - name:",1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/"output"
            for previous, ok, found in (("", "true", "false"), ("21","false","false"), ("21","true","true")):
                env = dict(GITHUB_REPOSITORY="example/bot", GITHUB_OUTPUT=str(out), GITHUB_SERVER_URL="https://github.com",
                           GITHUB_STEP_SUMMARY=str(Path(tmp)/"summary"), WATCH_KEY="a"*64, PREV=previous, OK=ok)
                stub = 'gh() { if [[ "$2" == *artifacts* ]]; then echo "$PREV"; else echo "$OK"; fi; }\n'
                subprocess.run(["bash","-c",stub+script],env=env,check=True)
                self.assertEqual(out.read_text().splitlines()[-1], "found="+found)


class PairedTests(unittest.TestCase):
    def test_one_snapshot_and_rule_pass(self):
        rows = watch.development()[:2]
        with patch.object(watch.time, "sleep"), patch.object(watch.bot, "page_data", side_effect=["a","b"]) as fetch, \
                patch.object(watch.classifier, "rule", side_effect=[(True,"ok"),None]):
            fixed, pending = watch.sample(rows)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(pending, [(rows[1],"b")])
        self.assertTrue(fixed[0]["prediction"])

    def test_throttle_stops_fetches(self):
        with patch.object(watch.bot,"page_data",side_effect=watch.bot.RateLimited("wait")) as fetch:
            with self.assertRaisesRegex(RuntimeError,"rate-limited"):
                watch.sample(watch.development()[:2])
            self.assertEqual(fetch.call_count,1)

    def test_false_positive_regression_and_slowdown(self):
        rows = [dict(id=i,expected=i>=5,prediction=i>=5,seconds=1) for i in range(10)]
        baseline = [dict(r) for r in rows]
        baseline[0]["prediction"] = baseline[1]["prediction"] = True
        self.assertIn("Review the candidate",watch.compare(rows,[],baseline,rows))
        for changes in ({'prediction':True}, {'seconds':5}):
            trial = [dict(r) for r in rows]
            trial[2].update(changes)
            self.assertIn("Keep the production",watch.compare(rows,[],baseline,trial))
        with self.assertRaises(ValueError):
            watch.compare(rows,[],baseline,rows[:-1])

    def test_digest_mismatch_timeout_and_bad_response_close_server(self):
        tag = watch.BASE
        for failure in ("digest","timeout","read","invalid"):
            model = Mock(identity=tag+"@"+watch.PINS[tag],env={})
            if failure == "digest":
                model.identity = "unexpected"
            model.classify.side_effect = requests.Timeout() if failure=="timeout" else RuntimeError("bad response")
            if failure == "read":
                model.classify.side_effect = requests.ReadTimeout()
            with patch.object(watch.classifier,"Classifier",return_value=model), \
                    patch.object(watch.shutil,"disk_usage",return_value=Mock(free=10**10)):
                with self.assertRaises(RuntimeError):
                    watch.infer(tag,[({}, {})])
            model.close.assert_called_once()
            if failure == "digest":
                model.classify.assert_not_called()

    def test_read_timeout_and_budget_preserve_cost_and_close_server(self):
        tag = watch.BASE
        model = Mock(identity=tag+"@"+watch.PINS[tag], env={})
        model.classify.side_effect = [requests.ReadTimeout(), (False, "ok")]
        with patch.object(watch.classifier, "Classifier", return_value=model), \
                patch.object(watch.shutil, "disk_usage", return_value=Mock(free=10**10)), \
                patch.object(watch.time, "monotonic", side_effect=[0,1,1,2,2,242,242,242,243,601]):
            results = watch.infer(tag, [({}, {})]*3)
        self.assertEqual([r["prediction"] for r in results], [None, False, None])
        self.assertEqual(results[0]["seconds"], 240)
        self.assertEqual(results[2]["missed"], "budget")
        model.close.assert_called_once()

    def test_partial_comparison_only_scores_pairs_and_blocks_recommendation(self):
        rows = [dict(id=i, expected=i>=5, prediction=i>=5, seconds=1) for i in range(12)]
        baseline = [dict(r) for r in rows]
        baseline[0].update(prediction=None, seconds=240, missed="timeout")
        baseline[1]["prediction"] = baseline[2]["prediction"] = True
        rows[1].update(prediction=None, seconds=0, missed="budget")
        result = watch.compare(rows, [], baseline, rows)
        self.assertIn("10/12 | 1 | 0", result)
        self.assertIn("10/12 | 0 | 0", result)
        self.assertIn("251.0", result)
        self.assertIn("1 timed out", result)
        self.assertIn("1 skipped", result)
        self.assertIn("Keep the production pin", result)
        with self.assertRaisesRegex(RuntimeError, "No matched"):
            watch.compare(rows, [], baseline[:2], rows[:2])

    def test_comparison_entry_point_caps_candidate_at_baseline_attempts(self):
        rows = watch.development()[:2]
        pending = [(rows[0], {"evidence":["long"]}), (rows[1], {"evidence":["a"]})]
        first = dict(rows[1], prediction=False, seconds=1)
        skipped = dict(rows[0], prediction=None, missed="budget", seconds=0)
        with patch.object(watch, "discover"), patch.object(watch, "development", return_value=rows), \
                patch.dict(os.environ, WATCH_KEY=watch.fingerprint(rows)), \
                patch.object(watch.os, "sysconf", side_effect=[2**22, 4096]), \
                patch.object(watch, "sample", return_value=([], pending)), \
                patch.object(watch, "infer", side_effect=[[first, skipped], [first]]) as infer, \
                patch.object(Path, "write_text") as save:
            watch.main("compare")
        self.assertEqual(infer.call_args.args, (watch.CANDIDATE, [(rows[1], {"evidence":["a"]})]))
        self.assertIn("1/2", save.call_args.args[0])
