import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import storage

FEED = "https://itch.io/games/newest/tag-gameboy.xml"
ACCEPTED = "https://maker.itch.io/accepted"
AMBIGUOUS = "https://maker.itch.io/ambiguous"
AMBIGUOUS_PAGE = dict(meta={}, title="Game", subtitle="", install=[], files=[], gb=False, gba=False,
                      content="Title: Game", evidence=[], image=None, ai=False)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "db.sqlite3"
        self.config = root / "config"
        self.config.mkdir()
        (self.config / "feeds.txt").write_text(FEED)
        (self.config / "overrides.json").write_text("{}")
        (self.config / "prompt.md").write_text("prompt")
        self.output = root / "output"
        self.summary = root / "summary"
        self.env = {
            "BOT_PHASE": "all", "CLASSIFIER_MODE": "local", "PUBLISH": "true",
            "PUBLISH_ENABLED": "true", "ARCHIVE_READY": "true", "CHECKPOINT_GIT": "false",
            "GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(self.summary),
        }
        db = storage.connect(self.path)
        self.addCleanup(db.close)
        self.db = db
        with db:
            db.execute("CREATE TABLE archive_backfill(total_union INTEGER)")
            db.execute("INSERT INTO archive_backfill VALUES (1)")
        storage.discover(db, FEED, [dict(url=url, title="Game") for url in (ACCEPTED, AMBIGUOUS)])
        storage.decision(db, ACCEPTED, True, "ROM", "rules")
        with db:
            db.execute("UPDATE releases SET needs_model=1 WHERE url=?", (AMBIGUOUS,))
        self.pds = Mock()
        self.pds.publish.return_value = {"uri": "at://did:plc:test/app.bsky.feed.post/test"}

    def run_bot(self, page=AMBIGUOUS_PAGE, **env):
        with patch.dict(os.environ, self.env | env, clear=True), patch.object(bot, "DB", self.path), \
                patch.object(bot, "CONFIG", self.config), patch.object(bot, "Bluesky", return_value=self.pds) as auth, \
                patch.object(bot, "get", return_value=(200, {}, EMPTY_RSS)), \
                patch.object(bot, "page_data", return_value=page) as fetch:
            self.auth = auth
            self.fetch = fetch
            return bot.main()

    def reject_ambiguous(self, provider="rules"):
        digest = hashlib.sha256(AMBIGUOUS_PAGE["content"].encode()).hexdigest()
        storage.decision(self.db, AMBIGUOUS, False, "Jam tag only", provider, digest,
                         evidence=json.dumps({"download_listing": []}))

    def test_recheck_changes_only_on_material_change_and_keeps_old_observation(self):
        self.reject_ambiguous()
        self.run_bot(BOT_PHASE="discover")
        self.fetch.assert_called_once_with(AMBIGUOUS)
        self.assertEqual(self.db.execute("SELECT count(*) FROM classification_observations WHERE release_url=?",
                                         (AMBIGUOUS,)).fetchone()[0], 1)
        self.run_bot(BOT_PHASE="discover")
        self.fetch.assert_not_called()
        with self.db:
            self.db.execute("UPDATE releases SET recheck_after=0 WHERE url=?", (AMBIGUOUS,))
        rom = dict(AMBIGUOUS_PAGE, files=["game.gb"], gb=True, content="Title: Game\nDownload: game.gb")
        self.run_bot(page=rom, BOT_PHASE="discover")
        self.auth.assert_not_called()
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?", (AMBIGUOUS,)).fetchone()[0],
                         "accepted")
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT verdict FROM classification_observations WHERE release_url=? ORDER BY id", (AMBIGUOUS,)
        )], [0, 1])

    def test_changed_ambiguous_recheck_stays_rejected_until_verdict(self):
        self.reject_ambiguous()
        updated = dict(AMBIGUOUS_PAGE, content="Title: Game\nDescription: updated instructions")
        self.run_bot(page=updated, BOT_PHASE="discover")
        self.assertEqual(self.db.execute("SELECT status,needs_model FROM releases WHERE url=?",
                                         (AMBIGUOUS,)).fetchone()[:], ("rejected", 1))
        self.assertIn("needs_model=true", self.output.read_text())
        model = Mock(identity="model", last_evidence=[])
        model.classify.return_value = (True, "updated instructions")
        with patch.object(bot.classifier, "Classifier", return_value=model):
            self.run_bot(page=updated, BOT_PHASE="classify")
        self.assertEqual(self.db.execute("SELECT status,needs_model FROM releases WHERE url=?",
                                         (AMBIGUOUS,)).fetchone()[:], ("accepted", 0))

    def test_recheck_ignores_manual_rejections_and_post_history(self):
        self.reject_ambiguous("override")
        self.assertEqual(storage.recheck_candidates(self.db, {}, False, 2), [])
        self.reject_ambiguous()
        self.assertEqual(storage.recheck_candidates(self.db, {AMBIGUOUS: False}, False, 2), [])
        with self.db:
            self.db.execute("CREATE TABLE historical_posts(release_url TEXT, uri TEXT)")
            self.db.execute("INSERT INTO historical_posts VALUES (?, 'at://old')", (AMBIGUOUS,))
        self.assertEqual(storage.recheck_candidates(self.db, {}, False, 2), [])

    def test_recheck_respects_probe_cap_and_regular_queue_budget(self):
        self.reject_ambiguous()
        pending = "https://maker.itch.io/new"
        storage.discover(self.db, FEED, [dict(url=pending, title="Game")])
        self.run_bot(BOT_PHASE="discover", MAX_CLASSIFICATIONS="1")
        self.fetch.assert_called_once_with(pending)
        with self.db:
            self.db.execute("UPDATE releases SET recheck_probes=? WHERE url=?", (storage.RECHECK_PROBES, AMBIGUOUS))
        self.run_bot(BOT_PHASE="discover")
        self.fetch.assert_not_called()

    def test_model_setup_failure_still_publishes_accepted_release(self):
        model = Mock()
        model.ensure.side_effect = RuntimeError("Ollama unavailable")
        with patch.object(bot.classifier, "Classifier", return_value=model):
            self.assertEqual(self.run_bot(), 1)
        model.close.assert_called_once()
        self.assertEqual(self.pds.publish.call_args.args[0]["url"], ACCEPTED)
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?", (AMBIGUOUS,)).fetchone()[0], "pending")
        self.assertIn("Model setup deferred", self.summary.read_text())

    def test_inference_failure_leaves_retry_and_safe_phase_output(self):
        model = Mock()
        model.classify.side_effect = RuntimeError("bad inference response")
        with patch.object(bot.classifier, "Classifier", return_value=model):
            self.assertEqual(self.run_bot(BOT_PHASE="classify"), 0)
        self.auth.assert_not_called()
        self.assertEqual(self.db.execute("SELECT stage FROM attempts").fetchone()[0], "model")
        self.assertIn("phase_degraded=true\ncheckpoint_ok=true", self.output.read_text())
        self.assertEqual(self.run_bot(BOT_PHASE="publish"), 0)
        self.assertEqual(self.pds.publish.call_args.args[0]["url"], ACCEPTED)

    def test_failed_inference_checkpoint_cannot_publish(self):
        model = Mock()
        model.classify.side_effect = RuntimeError("bad inference response")
        failure = subprocess.CalledProcessError(1, ["git", "push"])
        with patch.object(bot.classifier, "Classifier", return_value=model), \
                patch.object(storage, "commit_file", side_effect=[None, failure]):
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_bot(CHECKPOINT_GIT="true")
        self.assertNotIn("checkpoint_ok", self.output.read_text())
        self.auth.assert_not_called()

    def test_database_error_propagates_out_of_classification(self):
        model = Mock(identity="model", last_evidence=[])
        model.classify.return_value = (False, "model verdict")
        with patch.object(bot.classifier, "Classifier", return_value=model), \
                patch.object(storage, "decision", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_bot()
        self.assertNotIn("checkpoint_ok", self.output.read_text())
        self.auth.assert_not_called()

    def test_publish_stops_before_auth_if_remote_checkpoint_is_unverified(self):
        with patch.object(storage, "commit_file"), patch.object(
            storage.subprocess, "check_output", side_effect=["local\n", "other\trefs/heads/main\n"]
        ):
            with self.assertRaisesRegex(RuntimeError, "cannot be verified"):
                self.run_bot(BOT_PHASE="publish", CHECKPOINT_GIT="true")
        self.auth.assert_not_called()

    def test_publish_stops_before_auth_if_initial_checkpoint_fails(self):
        with patch.object(storage, "checkpoint", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_bot(BOT_PHASE="publish")
        self.auth.assert_not_called()


EMPTY_RSS = b"<rss version='2.0'><channel><title>Test</title><link>https://itch.io</link></channel></rss>"


class FeedHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.connect(self.root / "db.sqlite3")
        self.addCleanup(self.db.close)
        self.a, self.b, self.c = [FEED.replace("gameboy", name) for name in ("a", "b", "c")]
        (self.root / "feeds.txt").write_text("\n".join((self.a, self.b, self.c, self.a)))
        config = patch.object(bot, "CONFIG", self.root)
        config.start()
        self.addCleanup(config.stop)

    def test_rate_limit_rotates_skipped_feeds_and_keeps_conditional_requests(self):
        first = (200, {"ETag": '"rss-a"'}, EMPTY_RSS)
        with patch.object(bot, "get", side_effect=[first, bot.RateLimited("retry later")]) as get:
            feeds = bot.scan(self.db, float("inf"))
        self.assertEqual([call.args[0] for call in get.call_args_list], [self.a, self.b])
        self.assertEqual(bot.discovery_health(self.db, feeds, 0), ("partial", False))
        self.assertEqual(self.db.execute("SELECT last_result FROM feeds WHERE url=?", (self.c,)).fetchone()[0],
                         "skipped_rate_limit")
        unchanged = (304, {}, b"")
        with patch.object(bot, "get", side_effect=[first, unchanged, first]) as get:
            feeds = bot.scan(self.db, float("inf"))
        self.assertEqual([call.args[0] for call in get.call_args_list], [self.c, self.a, self.b])
        self.assertEqual(get.call_args_list[1].args[2], {"If-None-Match": '"rss-a"'})
        self.assertEqual(bot.discovery_health(self.db, feeds, 0), ("healthy", False))
        self.assertEqual(self.db.execute("SELECT status,feeds_ok FROM scan_health").fetchone()[:], ("healthy", 3))

    def test_malformed_feed_keeps_validators_and_stale_alert_reports_backlog(self):
        storage.discover(self.db, self.a, [dict(url=ACCEPTED, title="Game")], etag='"good"', now=100)
        with self.db:
            self.db.execute("UPDATE releases SET needs_model=1")
        partial_rss = EMPTY_RSS.replace(b"</channel></rss>", b"<item><link>https://maker.itch.io/broken</link>")
        with patch.object(bot, "get", side_effect=[(200, {"ETag": '"bad"'}, partial_rss),
                                                   (304, {}, b""), RuntimeError("HTTP 503")]):
            feeds = bot.scan(self.db, float("inf"))
        self.assertEqual(bot.discovery_health(self.db, feeds, 0), ("failed", True))
        self.assertEqual(self.db.execute("SELECT last_success,etag,last_result FROM feeds WHERE url=?",
                                         (self.a,)).fetchone()[:], (100, '"good"', "error"))
        self.assertEqual(self.db.execute("SELECT feeds_failed,feeds_stale,pending_model FROM scan_health")
                         .fetchone()[:], (3, 1, 1))

    def test_exhausted_budget_defers_without_any_requests(self):
        with patch.object(bot, "get") as get:
            feeds = bot.scan(self.db, -1)
        get.assert_not_called()
        self.assertEqual(bot.discovery_health(self.db, feeds, 0), ("failed", True))
        self.assertEqual(self.db.execute("SELECT feeds_skipped FROM scan_health").fetchone()[0], 3)
