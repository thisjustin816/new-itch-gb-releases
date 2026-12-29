import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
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

    def run_bot(self, page=AMBIGUOUS_PAGE, *, responses=None, pages=None, real_page=False, **env):
        with patch.dict(os.environ, self.env | env, clear=True), patch.object(bot, "DB", self.path), \
                patch.object(bot, "CONFIG", self.config), patch.object(bot, "Bluesky", return_value=self.pds) as auth, \
                patch.object(bot, "get", return_value=(200, {}, EMPTY_RSS), side_effect=responses), \
                patch.object(bot, "page_data", return_value=page, side_effect=bot.page_data if real_page else pages) as fetch:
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

    def test_model_flip_queues_review_and_cannot_publish_through_normal_phases(self):
        self.reject_ambiguous()
        updated = dict(AMBIGUOUS_PAGE, meta={"tags":"gameboy"}, content="Title: Game\nDescription: Thanks for 100 downloads!")
        self.run_bot(page=updated, BOT_PHASE="discover")
        self.assertEqual(self.db.execute("SELECT status,needs_model FROM releases WHERE url=?",
                                         (AMBIGUOUS,)).fetchone()[:], ("rejected", 1))
        self.assertIn("needs_model=true", self.output.read_text())
        model = Mock(identity="model", last_evidence=[])
        model.classify.return_value = (True, "updated instructions")
        self.output.unlink()
        with patch.object(bot.classifier, "Classifier", return_value=model):
            self.assertEqual(self.run_bot(page=updated, BOT_PHASE="classify"),0)
        self.assertIn("checkpoint_ok=true",self.output.read_text())
        self.assertIn("phase_degraded=false",self.output.read_text())
        self.assertEqual(self.db.execute("SELECT status,needs_model FROM releases WHERE url=?",
                                         (AMBIGUOUS,)).fetchone()[:], ("rejected", 0))
        self.assertEqual(self.db.execute("SELECT verdict,reason FROM decisions WHERE release_url=?",
                                         (AMBIGUOUS,)).fetchone()[:],(0,"Jam tag only"))
        observations=self.db.execute("SELECT verdict,evidence FROM classification_observations WHERE release_url=? ORDER BY id",
                                     (AMBIGUOUS,)).fetchall()
        self.assertEqual([r["verdict"] for r in observations],[0,1])
        self.assertTrue(json.loads(observations[-1]["evidence"])["review_required"])
        self.assertEqual(self.run_bot(BOT_PHASE="publish"),0)
        self.assertEqual([call.args[0]["url"] for call in self.pds.publish.call_args_list],[ACCEPTED])
        (self.config/"overrides.json").write_text(json.dumps({AMBIGUOUS:True}))
        self.assertEqual(self.run_bot(page=updated,BOT_PHASE="all"),0)
        self.assertEqual(self.pds.publish.call_args.args[0]["url"],AMBIGUOUS)

    def test_stable_rom_with_text_edit_does_not_reopen_rejection(self):
        old=dict(AMBIGUOUS_PAGE,files=["game.gb"],gb=True,content="Title: Game\nDownload: game.gb")
        storage.decision(self.db,AMBIGUOUS,False,"Previous rejection","model",
                         hashlib.sha256(old["content"].encode()).hexdigest(),
                         evidence=json.dumps({"concrete_evidence":["rom"],"gb_extension_detected":True}))
        self.run_bot(page=dict(old,content=old["content"]+"\nDescription: Thanks!"),BOT_PHASE="discover")
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?", (AMBIGUOUS,)).fetchone()[0],"rejected")
        evidence=self.db.execute("SELECT evidence FROM classification_observations WHERE release_url=? ORDER BY id DESC",
                                 (AMBIGUOUS,)).fetchone()[0]
        self.assertTrue(json.loads(evidence)["review_required"])

    def seed_rejected_snapshot(self):
        storage.decision(self.db,AMBIGUOUS,False,"Previous rejection","rules",
                         hashlib.sha256(AMBIGUOUS_PAGE["content"].encode()).hexdigest(),
                         evidence=json.dumps({"concrete_evidence":[]}))
        with self.db:
            self.db.execute("UPDATE releases SET recheck_after=0,recheck_probes=0 WHERE url=?",(AMBIGUOUS,))

    def last_recheck(self):
        return self.db.execute("""SELECT r.status,o.verdict,o.evidence FROM releases r
            JOIN classification_observations o ON o.release_url=r.url
            WHERE r.url=? ORDER BY o.id DESC LIMIT 1""",(AMBIGUOUS,)).fetchone()

    def test_free_form_rule_positives_and_zips_remain_review_only(self):
        cases=[
            ("install_instructions","This is a PC game and does not run on a Game Boy.","quest.exe"),
            ("install_instructions","Press play and enjoy the Game Boy style graphics.","quest.exe"),
            ("formatted_description","A Game Boy style platformer. It is a PC game and will not run on real hardware.","quest.exe"),
            ("formatted_description","Inspired by the lovely games made with GB Studio.","quest.exe"),
            ("formatted_description","The music was made with GB Studio, the game is a PC build.","quest.exe"),
            ("install_instructions","Run this game on SameBoy.","quest.exe"),
            ("formatted_description","A Game Boy puzzle game.","Quest Game Boy ROM.zip 1 MB"),
        ]
        for section,line,filename in cases:
            with self.subTest(line=line):
                self.seed_rejected_snapshot()
                html=(f'<h1>Quest</h1><div class="{section}"><p>{line}</p></div>'
                      f'<div class="upload_list_widget"><span class="upload_name">{filename}</span></div>').encode()
                def reply(url,*args,**kwargs):
                    return 200,{},EMPTY_RSS if url==FEED else html
                self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
                status,verdict,evidence=self.last_recheck()
                self.assertEqual((status,verdict),("rejected",1))
                self.assertTrue(json.loads(evidence)["review_required"])
                self.auth.assert_not_called()
        self.run_bot(BOT_PHASE="publish")
        self.assertEqual([call.args[0]["url"] for call in self.pds.publish.call_args_list],[ACCEPTED])

    def test_browser_recheck_requires_embedded_emulator_runtime(self):
        host="https://html-classic.itch.zone/html/123/index.html"
        embed=f'<iframe src="{host}"></iframe>'
        for frame,script,expected,needs_model in (
            (embed,"<script>c.gb=2</script>",("rejected",0),False),
            (embed,'<script>loadRom("rom/game.gb")</script>',("rejected",1),True),
            (f'<p>{host}</p>','<script src="binjgb.js"></script>',("rejected",1),True),
            (embed,'<div data-rom="rom/game.gb"></div><script src="player.js"></script>',("rejected",1),True),
            (embed,'<script>fetch(`rom/game.gb`)</script>',("rejected",1),True),
            (embed,'<script src="dist/wasmboy.wasm.umd.js"></script>',("accepted",1),False),
            (embed,'<script type="module">import { WasmBoy } from "./wasmboy.esm.js";</script>',("accepted",1),False),
            (embed,'<iframe src="gambatte/index.html?rom=game.gb"></iframe>',("accepted",1),False),
        ):
            with self.subTest(frame=frame,script=script):
                self.seed_rejected_snapshot()
                html=(f'<h1>Quest</h1>{frame}<table class="game_info_panel_widget">'
                      '<tr><td>Platforms</td><td>HTML5</td></tr></table>').encode()
                def reply(url,*args,**kwargs):
                    return 200,{}, {FEED:EMPTY_RSS, AMBIGUOUS:html, host:script.encode()}[url]
                self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
                queued=self.db.execute("SELECT needs_model FROM releases WHERE url=?",(AMBIGUOUS,)).fetchone()[0]
                self.assertEqual(queued,int(needs_model))
                if needs_model:
                    model=Mock(identity="model",last_evidence=[])
                    model.classify.return_value=(True,"Browser build hint")
                    with patch.object(bot.classifier,"Classifier",return_value=model):
                        self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="classify"),0)
                    model.classify.assert_called_once()
                status,verdict,evidence=self.last_recheck()
                self.assertEqual((status,verdict),expected)
                self.assertEqual(json.loads(evidence)["review_required"],expected==("rejected",1))

    def test_jam_tag_with_weak_browser_evidence_reaches_model_but_recheck_stays_held(self):
        host="https://html-classic.itch.zone/html/123/index.html?v=1700000000"
        html=(f'<h1>Quest</h1><iframe src="{host}"></iframe><table class="game_info_panel_widget">'
              '<tr><td>Platforms</td><td>HTML5</td></tr><tr><td>Tags</td><td>gbjam</td></tr></table>').encode()
        for build,hint in (
            ('<script>loadRom("rom/game.gb")</script>',True),
            ('<div data-rom="rom/game.gb"></div><script src="player.js"></script>',True),
            ('<script>fetch(`rom/game.gb`)</script>',True),
            ("<script>EJS_core = 'gb';</script>",True),
            ('<script>c.gb=2</script>',False),
            ('<p>binjgb and SameBoy</p>',False),
            ('<p>Example path: "rom/game.gb"</p>',False),
            ('Example path: "rom/game.gb"',False),
            ('<script src="three.min.js"></script>',False),
        ):
            for previous in ("pending","rejected"):
                with self.subTest(build=build,previous=previous):
                    self.seed_rejected_snapshot()
                    if previous=="pending":
                        with self.db:
                            self.db.execute("UPDATE releases SET status='pending' WHERE url=?",(AMBIGUOUS,))
                    def reply(url,*args,**kwargs):
                        return 200,{}, {FEED:EMPTY_RSS,AMBIGUOUS:html,host:build.encode()}[url]
                    self.output.unlink(missing_ok=True)
                    self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
                    self.assertIn(f"needs_model={str(hint).lower()}",self.output.read_text())
                    model=Mock(identity="model",last_evidence=[])
                    model.classify.return_value=(True,"Browser build hint")
                    with patch.object(bot.classifier,"Classifier",return_value=model):
                        self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="classify"),0)
                    if hint:
                        model.classify.assert_called_once()
                        page=model.classify.call_args.args[0]
                        self.assertTrue(page["weak_web_emulator_hint"])
                        self.assertFalse(page["verified_emulator"])
                    else:
                        model.classify.assert_not_called()
                    status,verdict,evidence=self.last_recheck()
                    self.assertEqual(status,"accepted" if hint and previous=="pending" else "rejected")
                    self.assertEqual(verdict,int(hint))
                    self.assertEqual(json.loads(evidence)["review_required"],hint and previous=="rejected")
                    self.summary.unlink(missing_ok=True)
                    self.assertEqual(self.run_bot(BOT_PHASE="publish",PUBLISH="false"),0)
                    self.auth.assert_not_called()
                    self.assertEqual(AMBIGUOUS in self.summary.read_text(),hint and previous=="pending")
                    self.assertEqual(self.db.execute("SELECT count(*) FROM posts").fetchone()[0],0)

    def test_versioned_builds_classify_and_reopen_through_staged_preview(self):
        host="https://html-classic.itch.zone/html/123/index.html?v=1700000000&mode=play"
        for wrapper in ('<iframe src="{}#play"></iframe>',
                        '<div class="iframe_placeholder" data-iframe="&lt;iframe src=&quot;{}#play&quot;&gt;"></div>'):
            for status in ("pending","rejected"):
                with self.subTest(wrapper=wrapper,status=status):
                    self.seed_rejected_snapshot()
                    if status=="pending":
                        with self.db:
                            self.db.execute("UPDATE releases SET status='pending' WHERE url=?",(AMBIGUOUS,))
                    # Encode for the outer attribute and once more for the HTML nested in the placeholder.
                    versioned=host.replace("&","&amp;" if wrapper.startswith("<iframe") else "&amp;amp;")
                    frame=wrapper.format(versioned)
                    html=(f'<h1>Versioned Quest</h1>{frame}<table class="game_info_panel_widget">'
                          '<tr><td>Platforms</td><td>HTML5</td></tr></table>').encode()
                    fetched=[]
                    def reply(url,*args,**kwargs):
                        fetched.append(url)
                        return 200,{}, {FEED:EMPTY_RSS,AMBIGUOUS:html,host:b'<script src="binjgb.js"></script>'}[url]
                    self.output.unlink(missing_ok=True)
                    self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
                    self.assertIn("needs_model=false",self.output.read_text())
                    self.assertEqual(fetched,[FEED,AMBIGUOUS,host])
                    with patch.object(bot.classifier,"Classifier") as model:
                        self.assertEqual(self.run_bot(BOT_PHASE="classify"),0)
                    model.assert_not_called()
                    self.assertEqual(self.run_bot(BOT_PHASE="publish",PUBLISH="false"),0)
                    self.auth.assert_not_called()
                    self.assertEqual(self.last_recheck()[:2],("accepted",1))
                    self.assertIn(AMBIGUOUS,self.summary.read_text())
                    self.assertEqual(self.db.execute("SELECT count(*) FROM posts").fetchone()[0],0)

    def test_structured_gb_studio_field_must_be_new_and_uncontradicted(self):
        for extra,description,expected in (
            ("","","accepted"),
            ('<tr><td>Platforms</td><td>Windows</td></tr>',"","rejected"),
            ("","The music was made with GB Studio, the game is a PC build.","rejected"),
            ("","This does not run on a Game Boy.","rejected"),
            ("","It doesn't run on a Game Boy.","rejected"),
            ("","This isn’t a Game Boy game.","rejected"),
        ):
            with self.subTest(extra=extra,description=description):
                self.seed_rejected_snapshot()
                html=(f'<h1>Quest</h1><div class="formatted_description"><p>{description}</p></div>'
                      f'<table class="game_info_panel_widget"><tr><td>Made with</td><td>GB Studio</td></tr>{extra}</table>').encode()
                def reply(url,*args,**kwargs):
                    return 200,{},EMPTY_RSS if url==FEED else html
                self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
                status,verdict,evidence=self.last_recheck()
                self.assertEqual((status,verdict),(expected,1))
                self.assertEqual(json.loads(evidence)["review_required"],expected=="rejected")

    def test_restoring_rejected_page_withdraws_suggestion_but_preserves_history(self):
        self.seed_rejected_snapshot()
        changed=dict(AMBIGUOUS_PAGE,install=["Run this on SameBoy."],content="Install: Run this on SameBoy.")
        self.run_bot(page=changed,BOT_PHASE="discover")
        self.assertTrue(json.loads(self.last_recheck()["evidence"])["review_required"])
        with self.db:
            self.db.execute("UPDATE releases SET recheck_after=0 WHERE url=?",(AMBIGUOUS,))
        self.run_bot(BOT_PHASE="discover")
        self.assertEqual(self.last_recheck()[:2],("rejected",0))
        self.assertTrue(json.loads(self.last_recheck()["evidence"])["review_withdrawn"])
        rows=self.db.execute("SELECT verdict,evidence FROM classification_observations WHERE release_url=? ORDER BY id",(AMBIGUOUS,)).fetchall()
        self.assertEqual([row["verdict"] for row in rows],[0,1,0])
        self.assertTrue(json.loads(rows[1]["evidence"])["review_required"])
        self.assertEqual(self.db.execute("SELECT verdict,reason FROM decisions WHERE release_url=?",(AMBIGUOUS,)).fetchone()[:],
                         (0,"Previous rejection"))

    def test_recheck_withdrawal_database_failure_stops_before_authentication(self):
        self.seed_rejected_snapshot()
        storage.observe_recheck_candidate(self.db,AMBIGUOUS,"Suggested yes","model","new",
                                         '{"review_required":true}',"prompt")
        with patch.object(storage,"finish_unchanged_recheck",side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_bot()
        self.auth.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertTrue(json.loads(self.last_recheck()["evidence"])["review_required"])

    def test_new_rom_cannot_bypass_false_override_or_deletion(self):
        rom=dict(AMBIGUOUS_PAGE,files=["game.gb"],gb=True,content="Download: game.gb")
        self.reject_ambiguous("override")
        (self.config/"overrides.json").write_text(json.dumps({AMBIGUOUS:False}))
        self.run_bot(page=rom,BOT_PHASE="discover")
        self.fetch.assert_not_called()
        self.reject_ambiguous()
        (self.config/"overrides.json").write_text("{}")
        with self.db:
            self.db.execute("INSERT INTO deleted_posts VALUES ('at://gone',?,1,'deleted')",(AMBIGUOUS,))
        self.run_bot(page=rom,BOT_PHASE="discover")
        self.fetch.assert_not_called()
        self.run_bot(BOT_PHASE="publish")
        self.assertEqual([call.args[0]["url"] for call in self.pds.publish.call_args_list],[ACCEPTED])
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?", (AMBIGUOUS,)).fetchone()[0],"rejected")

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

    def test_damaged_feed_does_not_block_healthy_feed_or_checkpoint(self):
        for raw,kind in ((b"<channel<item<link</item></link>","KeyError"),
                         (b'<rss version="2.0"><channel><item><title>&#9999999900;', "OverflowError")):
            with self.subTest(kind=kind):
                broken=FEED.replace("gameboy","broken")
                (self.config/"feeds.txt").write_text(broken+"\n"+FEED)
                def reply(url,*args,**kwargs):
                    return 200,{},raw if url==broken else EMPTY_RSS
                self.output.unlink(missing_ok=True)
                self.assertEqual(self.run_bot(responses=reply,BOT_PHASE="discover"),0)
                self.assertIn("checkpoint_ok=true",self.output.read_text())
                self.assertIn("discovery_status=partial",self.output.read_text())
                self.assertIn(kind,self.db.execute("SELECT last_error FROM feeds WHERE url=?",(broken,)).fetchone()[0])

    def test_page_extract_error_defers_item_and_processes_next_page(self):
        other="https://maker.itch.io/next"
        storage.discover(self.db,FEED,[dict(url=other,title="Next")])
        with self.db:
            self.db.execute("UPDATE releases SET needs_model=0 WHERE url=?",(AMBIGUOUS,))
        html=b'<h1 class="game_title">Game</h1><div class="formatted_description">Game Boy</div><div class="upload_list_widget"><span class="upload_name">game.gb</span></div>'
        extract=bot.classifier.extract
        def reply(url,*args,**kwargs):
            return 200,{},EMPTY_RSS if url==FEED else html
        with patch.object(bot.classifier,"extract",side_effect=[KeyError("broken page"),extract(html,{ "meta":{}, "files":["game.gb"], "image":None,"ai":False})]):
            self.assertEqual(self.run_bot(responses=reply,real_page=True,BOT_PHASE="discover"),0)
        self.assertIn("checkpoint_ok=true",self.output.read_text())
        self.assertEqual(self.db.execute("SELECT stage FROM attempts WHERE release_url=?",(AMBIGUOUS,)).fetchone()[0],"classify")
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?",(other,)).fetchone()[0],"accepted")

    def test_feed_database_failure_blocks_checkpoint_and_authentication(self):
        with patch.object(storage,"discover",side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.run_bot()
        self.auth.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_optional_removed_pages_retire_without_degrading_either_phase(self):
        for code,phase in ((404,"discover"),(410,"classify")):
            with self.subTest(code=code):
                self.reject_ambiguous()
                with self.db:
                    self.db.execute("UPDATE releases SET recheck_probes=0,needs_model=? WHERE url=?",(int(phase=="classify"),AMBIGUOUS))
                self.output.unlink(missing_ok=True)
                with patch.object(bot.classifier,"Classifier",return_value=Mock()):
                    self.assertEqual(self.run_bot(pages=bot.ItchHTTPError(code),BOT_PHASE=phase),0)
                self.assertIn("phase_degraded=false",self.output.read_text())
                self.assertIn("checkpoint_ok=true",self.output.read_text())
                self.assertEqual(self.db.execute("SELECT recheck_probes,needs_model FROM releases WHERE url=?",
                                                (AMBIGUOUS,)).fetchone()[:],(storage.RECHECK_PROBES,0))

    def test_optional_rate_limit_stops_requests_without_masking_primary_alert(self):
        self.reject_ambiguous()
        other="https://maker.itch.io/other"
        storage.discover(self.db,FEED,[dict(url=other,title="Other")])
        storage.decision(self.db,other,False,"No","rules","previous")
        self.assertEqual(self.run_bot(responses=RuntimeError("feed down"),pages=bot.RateLimited("429"),BOT_PHASE="discover"),0)
        self.assertEqual(self.fetch.call_count,1)
        self.assertIn("phase_degraded=false",self.output.read_text())
        self.assertIn("discovery_alert=true",self.output.read_text())
        self.assertIn("needs_model=false",self.output.read_text())
        self.assertEqual(self.db.execute("SELECT stage FROM attempts").fetchone()[0],"recheck")

    def test_optional_parser_and_network_errors_defer_without_using_probe(self):
        for error in (KeyError("broken page"),bot.requests.ConnectionError("offline")):
            with self.subTest(error=error):
                self.reject_ambiguous()
                self.output.unlink(missing_ok=True)
                self.assertEqual(self.run_bot(pages=error,BOT_PHASE="discover"),0)
                self.assertIn("phase_degraded=false",self.output.read_text())
                self.assertEqual(self.db.execute("SELECT recheck_probes,retries FROM releases WHERE url=?",
                                                (AMBIGUOUS,)).fetchone()[:],(0,1))

    def test_slow_feeds_leave_time_for_rules(self):
        clock=[1000]
        urls=[FEED.replace("gameboy",str(i)) for i in range(5)]
        (self.config/"feeds.txt").write_text("\n".join(urls))
        with self.db:
            self.db.execute("UPDATE releases SET needs_model=0 WHERE url=?",(AMBIGUOUS,))
        def slow(*args,**kwargs):
            clock[0]+=160
            return 200,{},EMPTY_RSS
        rom=dict(AMBIGUOUS_PAGE,gb=True,files=["game.gb"])
        with patch.object(bot.time,"monotonic",lambda:clock[0]):
            self.assertEqual(self.run_bot(rom,responses=slow,BOT_PHASE="discover",TIME_BUDGET_SECONDS="600"),0)
        self.fetch.assert_called_once_with(AMBIGUOUS)
        self.assertEqual(self.db.execute("SELECT status FROM releases WHERE url=?",(AMBIGUOUS,)).fetchone()[0],"accepted")
        self.assertEqual(self.db.execute("SELECT feeds_skipped FROM scan_health").fetchone()[0],3)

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
        with patch.object(bot, "get", side_effect=[first, first, unchanged]) as get:
            feeds = bot.scan(self.db, float("inf"))
        self.assertEqual([call.args[0] for call in get.call_args_list], [self.c, self.b, self.a])
        self.assertEqual(get.call_args_list[2].args[2], {"If-None-Match": '"rss-a"'})
        self.assertEqual(bot.discovery_health(self.db, feeds, 0), ("healthy", False))
        self.assertEqual(self.db.execute("SELECT status,feeds_ok FROM scan_health").fetchone()[:], ("healthy", 3))

    def test_first_throttled_feed_gets_one_scan_cooldown(self):
        first=(200,{},EMPTY_RSS)
        with patch.object(bot,"get",side_effect=bot.RateLimited("retry later")):
            bot.scan(self.db,float("inf"))
        with patch.object(bot,"get",return_value=first) as get:
            bot.scan(self.db,float("inf"))
        self.assertEqual([call.args[0] for call in get.call_args_list],[self.b,self.c,self.a])

    def test_every_feed_gets_a_turn_across_240_throttled_hourly_scans(self):
        feeds=[FEED.replace("gameboy",str(i)) for i in range(23)]
        (self.root/"feeds.txt").write_text("\n".join(feeds))
        db=storage.connect(":memory:")
        self.addCleanup(db.close)
        for capacity in (1,3,5,8,22):
            with self.subTest(capacity=capacity), redirect_stdout(StringIO()):
                with db:
                    db.execute("DELETE FROM feeds")
                successes={url:[] for url in feeds}
                hit_limit=set()
                for hour in range(240):
                    reads=0
                    def reply(url,*args,**kwargs):
                        nonlocal reads
                        if reads==capacity:
                            hit_limit.add(url)
                            raise bot.RateLimited("429")
                        successes[url].append(hour)
                        reads+=1
                        return 200,{},EMPTY_RSS
                    with patch.object(bot.time,"time",return_value=1_800_000_000+hour*3600), \
                            patch.object(bot,"get",side_effect=reply):
                        bot.scan(db,float("inf"))
                self.assertTrue(hit_limit)
                for hours in successes.values():
                    self.assertTrue(hours)
                    self.assertGreaterEqual(len(hours),10)
                    self.assertLessEqual(max(b-a for a,b in zip(hours,hours[1:])),23)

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
