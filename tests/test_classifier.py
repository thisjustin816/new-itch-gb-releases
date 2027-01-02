import unittest
import calendar
import json
from unittest.mock import MagicMock, patch

import bot
import classifier as c

class CandidateTests(unittest.TestCase):
    def page(self,html):
        return c.extract(html,dict(meta={},files=[],gb=False,gba=False,content="",image=None,ai=False))
    def test_install_extracted(self):
        page=self.page('<h1 class="game_title">Test</h1><div class="formatted_description"><p>A demo</p></div><div class="install_instructions">Requires a Game Boy flash cartridge or SameBoy.</div>')
        self.assertTrue(c.rule(page)[0])
        self.assertTrue(any(e["section"]=="Install" for e in page["evidence"]))
    def test_gba_not_other_project(self):
        page=self.page('<h1 class="game_title">Example GBA</h1><div class="formatted_description"><p>See other Game Boy Color project.</p></div>')
        self.assertFalse(c.rule(page)[0])
    def test_archive_not_extension(self):
        page=self.page('<h1 class="game_title">Example</h1><div class="upload_list_widget"><div class="upload_name">game.gb.zip</div></div>')
        self.assertFalse(page["gb"])
        self.assertIsNone(c.rule(page))
    def test_html_only_neutral(self):
        page=self.page('<h1 class="game_title">Example</h1><div class="formatted_description"><p>Run in browser.</p></div>')
        self.assertIsNone(c.rule(page))

class SignalRuleTests(unittest.TestCase):
    def page(self,description,platforms="Windows",uploads=("Game.zip","213 MB"),title="Example"):
        if uploads and isinstance(uploads[0],str):uploads=[uploads]
        files="".join(f'<div class="upload_name"><strong class="name">{n}</strong> <span class="file_size"><span>{size}</span></span></div>' for n,size in uploads)
        html=f'<h1 class="game_title">{title}</h1><div class="upload_list_widget">{files}</div><div class="formatted_description"><p>{description}</p></div>'
        return c.extract(html,dict(meta={"platforms":platforms},files=[],image=None,ai=False))
    def test_upload_sizes_in_megabytes(self):
        self.assertEqual(self.page("x",uploads=("rom.zip","230 kB"))["sizes"],[230/1024])
        self.assertEqual(self.page("x")["sizes"],[213.0])
    def test_description_hardware_support_is_positive(self):
        page=self.page("Fully compatible with any Game Boy emulator and playable on original hardware via flashcart.",platforms="HTML5",uploads=("",""))
        self.assertTrue(c.rule(page)[0])
    def test_hardware_sentence_needs_game_boy(self):
        self.assertIsNone(c.rule(self.page("Playable on original hardware via flashcart.",platforms="HTML5",uploads=("",""))))
    def test_gba_hardware_sentence_is_not_positive(self):
        self.assertIsNone(c.rule(self.page("Runs on a Game Boy Advance flash cart.",platforms="HTML5",uploads=("",""))))
    def test_large_desktop_only_build_is_negative(self):
        self.assertFalse(c.rule(self.page("This Game Boy inspired game features a vast world."))[0])
    def test_large_desktop_build_with_rom_is_left_to_model(self):
        self.assertIsNone(c.rule(self.page("The bundle also includes the Game Boy ROM.")))
    def test_small_or_browser_build_is_left_to_model(self):
        self.assertIsNone(c.rule(self.page("Game Boy inspired.",uploads=("Game.zip","2 MB"))))
        self.assertIsNone(c.rule(self.page("Game Boy inspired.",platforms="HTML5, Windows")))

    def test_gb_emulator_in_description_is_positive(self):
        self.assertTrue(c.rule(self.page("Open it in BGB or SameBoy.",platforms="HTML5",uploads=[]))[0])
    def test_small_rom_download_on_game_boy_page_is_positive(self):
        page=self.page("A Game Boy puzzle game.",platforms="HTML5",uploads=("rom.zip","194 kB"))
        self.assertEqual(c.rule(page),(True,"Small ROM or Game Boy download"))
        self.assertTrue(c.rule(self.page("A puzzle game.",platforms="HTML5",uploads=("Game Boy Color edition.zip","256 kB")))[0])
    def test_small_rom_download_needs_game_boy_and_no_other_system(self):
        self.assertIsNone(c.rule(self.page("A puzzle game.",platforms="HTML5",uploads=("rom.zip","194 kB"))))
        self.assertIsNone(c.rule(self.page("A Game Boy puzzle game.",platforms="HTML5",uploads=[("rom.zip","194 kB"),("game_NES.zip","40 kB")])))
        self.assertIsNone(c.rule(self.page("A Game Boy puzzle game.",platforms="HTML5",uploads=[("rom.zip","194 kB"),("game_GBA.zip","4 MB")])))
        self.assertIsNone(c.rule(self.page("A Game Boy puzzle game.",platforms="HTML5",uploads=("rom.zip","12 MB"))))

    def test_engine_with_gb_tool_and_game_boy_text_is_left_to_model(self):
        page=self.page("A Game Boy game wrapped for desktop.",platforms="Windows, HTML5",uploads=("Game.zip","2 MB"))
        page["meta"]["made with"]="Godot , GB Studio"
        self.assertIsNone(c.rule(page))
    def test_engine_with_gb_tool_and_no_game_boy_text_is_negative(self):
        page=self.page("An ocean war game.",platforms="Windows, HTML5",uploads=("Game.zip","2 MB"))
        page["meta"]["made with"]="Godot , GB Studio"
        self.assertEqual(c.rule(page),(False,"Made with: Godot , GB Studio"))
    def test_gb_tool_alone_is_positive(self):
        page=self.page("An ocean war game.",platforms="Windows, HTML5",uploads=("Game.zip","2 MB"))
        page["meta"]["made with"]="GB Studio"
        self.assertTrue(c.rule(page)[0])

    def test_description_saying_made_with_a_gb_tool_is_positive(self):
        for text in ("Made in GBstudio.","A short game made with GB Studio!","Built using GB-Studio and a lot of coffee.","Created with gb_studio","Made entirely in GBDK-2020."):
            page=self.page(text,platforms="HTML5",uploads=("Game.zip","5 MB"))
            self.assertEqual(c.rule(page),(True,"Description says it was made with a Game Boy development tool"),text)
    def test_description_only_mentioning_a_gb_tool_is_left_to_the_model(self):
        for text in ("I started in GBstudio, then moved to Godot.","This was made with Godot after a GB Studio prototype.","Not made with GB Studio.",
                     "Made with GB Studio and Godot.","Check out my other GB Studio games.","I prototyped it in GB Studio."):
            page=self.page(text,platforms="HTML5",uploads=("Game.zip","5 MB"))
            self.assertIsNone(c.rule(page),text)
    def test_made_with_a_gb_tool_does_not_override_a_gba_title(self):
        page=self.page("Made with GB Studio.",platforms="HTML5",uploads=("Game.zip","5 MB"),title="Example (GBA edition)")
        self.assertFalse(c.rule(page)[0])

    def test_a_page_whose_downloads_are_all_patches_is_negative(self):
        for names in (["Crystal_CZ.bps"],["fix.ips","fix2.UPS"],["patch.xdelta"],["hack.ppf"]):
            page=self.page("Translation of a Game Boy game. Bring your own ROM.",platforms="HTML5",uploads=[(n,"530 kB") for n in names])
            self.assertEqual(c.rule(page),(False,"Patch only, needs the player's own ROM"),names)
    def test_downloads_named_patch_are_patches(self):
        for name in ("Patch_v4_fr_eng.zip","duck_duck_workboy_patch_1.0.0.zip","English Patch.7z","fixes-patches.zip"):
            page=self.page("A Game Boy translation.",platforms="HTML5",uploads=[(name,"41 kB")])
            self.assertEqual(c.rule(page),(False,"Patch only, needs the player's own ROM"),name)
    def test_a_name_that_only_contains_patch_inside_a_word_is_not_a_patch(self):
        page=self.page("A Game Boy game.",platforms="HTML5",uploads=[("Dispatcher.zip","5 MB")])
        self.assertNotEqual(c.rule(page),(False,"Patch only, needs the player's own ROM"))
    def test_a_patch_beside_a_rom_or_other_download_is_not_patch_only(self):
        for uploads in ([("game.gb","64 kB"),("game.bps","10 kB")],[("game.bps","10 kB"),("Windows build.zip","5 MB")]):
            page=self.page("A Game Boy game.",platforms="HTML5",uploads=uploads)
            self.assertNotEqual(c.rule(page),(False,"Patch only, needs the player's own ROM"),uploads)
    def test_patch_only_page_with_a_browser_emulator_is_left_to_the_other_rules(self):
        page=self.page("A Game Boy game.",platforms="HTML5",uploads=[("game.bps","10 kB")])
        page["web_emulator"]=True
        self.assertEqual(c.rule(page),(True,"Browser build runs a GB/GBC emulator"))
    def test_patch_word_in_the_text_alone_is_not_enough(self):
        self.assertIsNone(c.rule(self.page("Patch notes: fixed a bug in my Game Boy game.",platforms="HTML5",uploads=("game.zip","5 MB"))))

    def test_downloads_named_for_gba_only_are_negative(self):
        page=self.page("A visual novel.",uploads=[("Windows / PC","38 MB"),("Game Boy Advance ROM","15 MB")])
        self.assertEqual(c.rule(page),(False,"Downloads are named for the GBA only"))
        self.assertIsNone(c.rule(self.page("A visual novel.",platforms="HTML5",uploads=[("Game Boy edition.zip","2 MB"),("Game_GBA.zip","3 MB")])))

class JamTagTests(unittest.TestCase):
    def page(self,description,tags,uploads=("Game.zip","5 MB"),platforms="Windows"):
        files=f'<div class="upload_name"><strong class="name">{uploads[0]}</strong> <span class="file_size"><span>{uploads[1]}</span></span></div>'
        html=f'<h1 class="game_title">Example</h1><div class="upload_list_widget">{files}</div><div class="formatted_description"><p>{description}</p></div>'
        return c.extract(html,dict(meta={"platforms":platforms,"tags":tags},files=[uploads[0]],gb=False,gba=False,content="",image=None,ai=False))
    def test_jam_tag_without_game_boy_text_is_negative(self):
        for tags in ("GBJam","4swords , GBJam , zelda","GB Jam","GBCJam","Game Boy Jam"):
            self.assertEqual(c.rule(self.page("A platformer made for the jam.",tags)),(False,"Jam tag only, with no Game Boy evidence"),tags)
    def test_jam_tag_with_game_boy_text_goes_to_model(self):
        self.assertIsNone(c.rule(self.page("A platformer for the Game Boy, made for the jam.","GBJam")))
    def test_gba_text_does_not_count_as_game_boy_text(self):
        self.assertEqual(c.rule(self.page("A port of a Game Boy Advance classic.","GBJam"))[0],False)
    def test_other_tags_are_not_affected(self):
        self.assertIsNone(c.rule(self.page("A platformer.","Pixel Art , Platformer")))
    def test_definite_rules_still_win_over_jam_tag(self):
        page=self.page("A platformer.","GBJam",uploads=("game.gb","64 KB"))
        page["gb"]=True
        self.assertTrue(c.rule(page)[0])

class TagTrustTests(unittest.TestCase):
    def test_tag_names_ignore_case_spaces_and_hyphens(self):
        for tags in ("GBJam","gb-jam","GB Jam","x , Game Boy Jam","Game-Boy-Colour-Jam"):
            self.assertTrue(c.strict_page(tags),tags)
    def test_tags_that_only_contain_a_jam_name_are_not_strict(self):
        for tags in ("gbjam14","My First Game Jam","Pixel Art , Platformer",""):
            self.assertFalse(c.strict_page(tags),tags)
    def test_a_trusted_tag_lifts_strictness_and_neutral_tags_do_not(self):
        strict,trusted={"gbjam"},{"gbdk"}
        self.assertTrue(c.strict_page("GBJam , Game Boy",strict,trusted))
        self.assertFalse(c.strict_page("GBJam , GBDK",strict,trusted))
    def test_loader_reads_tiers_and_rejects_typos(self):
        self.assertEqual(c.load_tag_trust("# note\nstrict GB Jam  # why\ntrusted gbdk\n"),({"gbjam"},{"gbdk"}))
        for bad in ("stict gbjam","strict","strict --"):
            with self.assertRaises(ValueError): c.load_tag_trust(bad)
    def test_committed_list_has_the_four_jam_tags_strict_and_the_game_boy_tool_and_rom_tags_trusted(self):
        self.assertLessEqual({"gbjam","gbcjam","gameboyjam"},c.STRICT_TAGS)
        self.assertLessEqual({"gameboyrom","gbstudio","gbdk","rgbds","zgb","gbc","gameboycolor"},c.TRUSTED_TAGS)
        self.assertFalse(c.STRICT_TAGS&c.TRUSTED_TAGS)
    def test_a_jam_page_with_a_trusted_tag_and_no_game_boy_text_goes_to_the_model(self):
        self.assertTrue(c.strict_page("GBJam , Pixel Art"))
        self.assertFalse(c.strict_page("GBJam , GBStudio"))
        self.assertFalse(c.strict_page("GBJam , Game Boy ROM"))

class WebBuildTests(unittest.TestCase):
    GAME='<h1 class="game_title">X</h1><div class="iframe_placeholder" data-iframe="&lt;iframe src=&quot;https://html-classic.itch.zone/html/123/index.html&quot;&gt;"></div><div class="formatted_description"><p>Fun.</p></div><table class="game_info_panel_widget"><tr><td>Platforms</td><td>HTML5</td></tr></table>'
    def page(self,build=None,error=None):
        def fake(url,limit,headers=None):
            if "html-classic" not in url:return 200,{},self.GAME.encode()
            self.assertEqual(url,"https://html-classic.itch.zone/html/123/index.html")
            self.assertLessEqual(limit,1_000_000)
            if error:raise error
            return 200,{},build.encode()
        with patch.object(bot,"get",side_effect=fake):
            return bot.page_data("https://x.itch.io/game")
    def test_emulator_markers(self):
        for entry in ['<script src="binjgb.js">','<script src="js/gameboycore.js">',"EJS_core = 'gb';",'loadRom("rom/game.gbc")']:
            self.assertTrue(c.web_emulator(entry),entry)
        for entry in ['<script src="three.min.js">','<script src="godot.js">',"EJS_core = 'gba';"]:
            self.assertFalse(c.web_emulator(entry),entry)
    def test_verified_runtime_requires_structured_script_or_configured_loader(self):
        for entry,expected in (
            ("<script>c.gb=2</script>",(False,False)),
            ("<script>c.gbc=2</script>",(False,False)),
            ('<script>loadRom("rom/game.gbc")</script>',(True,False)),
            ('<p>binjgb and SameBoy</p>',(False,False)),
            ('<script src="js/binjgb.js"></script>',(True,True)),
            ("<script>EJS_core = 'gb';</script><script src='loader.js'></script>",(True,True)),
            ("<script>EJS_core = 'gba';</script><script src='loader.js'></script>",(False,False)),
        ):
            with self.subTest(entry=entry):
                self.assertEqual(c.web_emulator_evidence(entry),expected)

    def test_first_pass_distinguishes_players_from_unverified_rom_references(self):
        for entry,expected in (
            ('<script src="dist/wasmboy.wasm.umd.js"></script>',True),
            ('<script type="module">import { WasmBoy } from "./wasmboy.esm.js";</script>',True),
            ('<div data-rom="rom/game.gb"></div><script src="player.js"></script>',None),
            ('<script>fetch(`rom/game.gb`)</script>',None),
            ('<iframe src="gambatte/index.html?rom=game.gb"></iframe>',True),
            ('<script>c.gb=2</script>',False),
            ('<p>binjgb and SameBoy</p>',False),
        ):
            with self.subTest(entry=entry):
                page=self.page(entry)
                verdict=c.rule(page)
                self.assertIs(verdict[0] if verdict else None,expected)
                self.assertIs(page["verified_emulator"],expected is True)
                if expected is None:
                    self.assertIn("runtime is unverified",page["content"])

    def test_build_url_preserves_query_and_rejects_unapproved_authorities_and_paths(self):
        valid="https://html-classic.itch.zone/html/123/index.html?v=1700000000"
        self.assertEqual(bot.web_build_url(valid+"#play"),valid)
        for url in (
            "https://evil.example/html/123/index.html?v=1",
            "https://html-classic.itch.zone.evil.example/html/123/index.html",
            "https://html-classic.itch.zone:444/html/123/index.html",
            "https://user@html-classic.itch.zone/html/123/index.html",
            "https://html-classic.itch.zone/html/123/../../other",
            "https://html-classic.itch.zone/html/123/%2e%2e/other",
        ):
            with self.subTest(url=url):
                self.assertIsNone(bot.web_build_url(url))
                raw=f'<iframe src="{url}"></iframe>'.encode()
                with patch.object(bot,"get") as get:
                    self.assertEqual(bot.web_build(raw,bot.BeautifulSoup(raw,"html.parser")),(None,False))
                get.assert_not_called()

    def test_gb_emulator_build_is_positive(self):
        page=self.page('<script src="binjgb.js"></script>')
        self.assertEqual(c.rule(page),(True,"Browser build runs a GB/GBC emulator"))
    def test_browser_only_build_without_emulator_is_negative(self):
        self.assertEqual(c.rule(self.page('<script src="three.min.js"></script>')),(False,"Browser-only build without a GB/GBC emulator"))
    def test_failed_build_fetch_is_unknown(self):
        page=self.page(error=RuntimeError("HTTP 404"))
        self.assertIsNone(page["web_emulator"])
        self.assertIsNone(c.rule(page))
    def test_rate_limit_on_build_stops_the_run(self):
        with self.assertRaises(bot.RateLimited):
            self.page(error=bot.RateLimited("HTTP 429 from html-classic.itch.zone"))
    def test_build_redirects_stay_under_html(self):
        src="https://html-classic.itch.zone/html/123/index.html"
        self.assertTrue(bot.safe_redirect(src,"https://html-classic.itch.zone/html/123/web/index.html"))
        self.assertFalse(bot.safe_redirect(src,"https://html-classic.itch.zone/other"))
        self.assertFalse(bot.safe_redirect(src,"https://evil.example/html/123/index.html"))

class SavedBorderlineTests(unittest.TestCase):
    """Rule decisions for the shapes of borderline pages the bot has classified. None means the model decides."""
    def page(self,title,tags="Game Boy",files=(),description="A game.",made_with=None,platforms=None,web=None):
        meta={k:v for k,v in {"tags":tags,"made with":made_with,"platforms":platforms}.items() if v}
        uploads="".join(f'<div class="upload_name">{f}</div>' for f in files)
        html=f'<h1 class="game_title">{title}</h1><div class="upload_list_widget">{uploads}</div><div class="formatted_description"><p>{description}</p></div>'
        return c.extract(html,dict(meta=meta,files=[],image=None,ai=False,web_emulator=web))
    def verdict(self,*args,**kwargs):
        result=c.rule(self.page(*args,**kwargs))
        return result and result[0]
    def test_playdate_edition_made_with_a_game_boy_tool_is_negative(self):
        self.assertEqual(c.rule(self.page("Bug Sprayer (Playdate Edition)","Game Boy , gbstudio , Playdate",["BugSprayer.zip 91 kB"],
            made_with="Tiled , GB Studio , Playdate")),(False,"Title explicitly identifies Playdate edition"))
    def test_pillow_pinky_retro_download_and_tags(self):
        html=b"""<h1 class="game_title">Pillow Pinky Retro</h1>
        <div class="game_info_panel_widget"><table>
        <tr><td>Tags</td><td>2D , Black and White , Boss Fight , Fantasy , Game Boy , Pixel Art , Playdate , re , Singleplayer</td></tr>
        <tr><td>AI disclosure</td><td>AI Assisted , Code Used AI to help with the coding</td></tr></table></div>
        <div class="upload_list_widget"><div class="upload_name"><strong class="name">Pillow Pinky Retro.pdx (2).zip</strong> 35 MB</div></div>
        <div class="formatted_description"><p>Pillow Pinky Retro, is a GameBoy inspired 2d platformer, You play as Pillow Pinky you land on a planet and you have to collect fuel to leave, you can collect StarFruit to unlock new levels also includes Playdate Achievements.</p></div>"""
        with patch.object(bot,"get",return_value=(200,{},html)):
            page=bot.page_data("https://gxplay.itch.io/pillow-pinky-retro")
        self.assertTrue(page["ai"])
        self.assertEqual(len(page["files"]),2)
        self.assertEqual(c.rule(page),(False,"Playdate-only release"))

    def test_playdate_package_or_target_with_game_boy_inspiration(self):
        for filename in ("cart.pdx","cart.PDX.ZIP 3 MB","cart.pdx (2).zip 35 MB"):
            self.assertIs(self.verdict("Cart",files=[filename],made_with="GB Studio"),False,filename)
        for text in ("A Game Boy-inspired game","Inspired by the GameBoy","Game Boy Color inspired"):
            for tags,platform in (("Game Boy, Playdate",None),("Game Boy","Playdate")):
                self.assertEqual(self.verdict("Cart",tags,["cart.zip 1 MB"],text,platforms=platform),False)

    def test_playdate_does_not_hide_game_boy_builds_or_ambiguous_pages(self):
        for rom in ("cart.gb","cart.GBC"):
            self.assertTrue(self.verdict("Cart","Game Boy, Playdate",["cart.pdx.zip",rom],"GameBoy inspired"))
        self.assertTrue(self.verdict("Cart",files=["cart.pdx"],web=True))
        self.assertTrue(self.verdict("Cart","Game Boy, Playdate",["cart.pdx"],
            "GameBoy inspired. GB Studio source code included.",made_with="GB Studio"))
        for extra in ("Cart_GameBoy.zip","Cart.gbc.zip","GBDK-source.zip","Cart_GB_source.zip"):
            self.assertIsNot(self.verdict("Cart","Game Boy, Playdate",["cart.pdx",extra],"GameBoy inspired"),False)
        for tags in ("Game Boy, Playdate jam","Game Boy, NotPlaydate","Game Boy"):
            self.assertIsNone(self.verdict("Puppy Playdate",tags,["cart.pdx.txt"],"Game Boy-inspired art"))
        self.assertIsNone(self.verdict("Cart","Game Boy, Playdate",["cart.zip"],"A Game Boy game"))
        self.assertIsNone(self.verdict("Cart","Game Boy, Playdate",["cart.zip"],
            "GameBoy inspired. Includes a Game Boy ROM and source code."))
        self.assertIsNone(self.verdict("Cart","Game Boy, Playdate",["cart.pdx"],platforms="HTML5"))
    def test_playdate_preserves_distribution_evidence_in_the_full_description(self):
        for evidence in ("Includes GBStudio source code.", "Includes GB-Studio source code.",
                         "Includes GBDK-2020 source code.",
                         "Includes a Game Boy ROM. The soundtrack is sold separately.",
                         "x"*365+" Includes a Game Boy ROM.", "x"*1600+" Includes a Game Boy ROM."):
            with self.subTest(evidence=evidence[-60:]):
                self.assertIsNone(self.verdict("Cart","Playdate, Game Boy",["cart.zip"],
                                               "GameBoy inspired. "+evidence))

    def test_separate_rom_and_emulator_mentions_do_not_make_a_dual_release(self):
        for text in ("Game Boy inspired. Runs with a built-in Game Boy emulator.",
                     "GameBoy-inspired. The Game Boy ROM is on a separate page."):
            for file in ("game.pdx.zip","game.zip"):
                self.assertIs(self.verdict("Cart","Playdate, Game Boy",[file],text),False)
        page=self.page("Cart (Playdate Edition)",files=["game.pdx.zip"],web=True)
        page["verified_emulator"]=True
        self.assertTrue(c.rule(page)[0])

    def test_a_build_that_needs_the_players_own_rom_is_negative(self):
        upload=["GB SHINOBI for GAMEBOY COLOR v1.0 (needs rombuilder v1.7 below) 336 kB"]
        for text in ("No original ROM is included. You must supply your own original game.",
                     "Select the recipe, supply your original Game Gear ROM and choose Build game.",
                     "You will need your own ROM to play this Game Boy hack."):
            self.assertEqual(c.rule(self.page("GB SHINOBI for GAME BOY COLOR","game-boy-color",upload,text)),(False,"Needs the player's own ROM"),text)
    def test_own_rom_wording_does_not_reject_a_playable_game(self):
        text="You must supply your own original game."
        self.assertTrue(self.verdict("Hack","Game Boy",["hack.gbc 1 MB"],text))
        self.assertTrue(self.verdict("Hack","Game Boy",description=text,platforms="HTML5",web=True))
        for text in ("Download the ROM and use your own flash cart on a Game Boy.","Use your original Game Boy to play the ROM.",
                     "Design your own game for the Game Boy.","Bring your own snacks, then load the ROM on a Game Boy."):
            self.assertTrue(self.verdict("Cart","Game Boy",["Game Boy ROM.zip 64 kB"],text),text)
    def test_playdate_as_a_title_word_or_beside_a_game_boy_build_is_not_rejected(self):
        self.assertTrue(self.verdict("Puppy Playdate",made_with="GB Studio"))
        self.assertTrue(self.verdict("Bug Sprayer for Game Boy and Playdate",made_with="GB Studio"))
        self.assertTrue(self.verdict("Bug Sprayer (Playdate Edition)",files=["bug.gb 32 kB","bug.pdx.zip 91 kB"]))
    def test_a_game_boy_tag_alone_with_no_downloads_is_left_to_the_model(self):
        self.assertIsNone(self.verdict("Los sandillines UN VIDA","2D , Game Boy , No AI , random"))
    def test_a_game_boy_tag_alone_on_a_page_with_downloads_is_negative(self):
        reason=(False,"Game Boy tag only, with no other Game Boy evidence")
        self.assertEqual(c.rule(self.page("Arena","2D , Battle Royale , Game Boy",["arena.zip 4.7 kB"],"")),reason)
        self.assertEqual(c.rule(self.page("Arena","Game Boy",["arena.zip 1.2 GB"],"Needs 16 GB RAM and 2GB of space.")),reason)
    def test_any_other_sign_of_the_game_boy_keeps_the_page_with_the_model(self):
        self.assertIsNone(self.verdict("Gerome's adventure (GB edition)",files=["Gerome's adventure GB 256 kB"],description=""))
        self.assertIsNone(self.verdict("Fighter 2 GB",files=["fighter.zip 64 kB"]))
        self.assertIsNone(self.verdict("Arena",files=["arena_GB.zip 64 kB"]))
        self.assertIsNone(self.verdict("Arena","Game Boy , gbstudio",["arena.zip 64 kB"]))
        self.assertIsNone(self.verdict("Arena",None,["arena.zip 64 kB"]))
        self.assertIsNone(self.verdict("Arena",files=["arena.zip 64 kB"],platforms="HTML5",web=None))
        for text in ("A Game-Boy styled game.","The zip has the ROM.","Play it in an emulator.","ゲームボーイ用のゲームです。","GB版です。","Игра для Геймбой."):
            self.assertIsNone(self.verdict("Arena",files=["arena.zip 64 kB"],description=text),text)
    def test_the_same_page_is_a_yes_once_its_rom_is_uploaded(self):
        self.assertTrue(self.verdict("Los sandillines UN VIDA","2D , Game Boy , No AI , random",["los-sandillines.gb 128 kB"]))
    def test_gb_in_the_title_of_a_browser_lookalike_is_not_evidence(self):
        self.assertFalse(self.verdict("PRISM VALE GB",description="A Game Boy-style monochrome platformer.",platforms="HTML5",web=False))
    def test_ports_away_from_the_game_boy_are_not_an_automatic_yes(self):
        self.assertIsNone(self.verdict("Tomb Raider - Curse of the Sword (NES)","famicom , Game Boy , gbc",["Tomb Raider.nes 768 kB"],
            "A port of the Game Boy Color game for the NES/Famicom."))
    def test_a_rom_beside_other_builds_is_a_yes(self):
        self.assertTrue(self.verdict("Space Survivor",files=["Space_Survivor.cia 7.6 MB","Space_Survivor.gbc 1 MB"]))
        self.assertTrue(self.verdict("VM8 - Megademo",files=["megademo.gg 512 kB","megademo.sms 512 kB","megademo.gb 512 kB"]))
    def test_a_rom_beside_general_engine_builds_goes_to_the_model(self):
        self.assertIsNone(self.verdict("TANKMAGE",files=["Tankmage-Win-64.zip 35 MB","Tankmage.gbc 512 kB"],made_with="Aseprite , Godot , GB Studio"))
    def test_a_gba_build_beside_other_builds_is_negative(self):
        self.assertFalse(self.verdict("MINI MUSUME","GBJam",["MMPA_source.zip 4.8 MB","MiniMusumePrettyAdvance.gba 6 MB","mmprt_linux.zip 4.8 MB"],platforms="HTML5 , Windows , Linux"))
    def test_a_jam_entry_for_windows_is_negative(self):
        self.assertFalse(self.verdict("Coins'n Bones DEMO","GBJam",["Coins'n Bones DEMO.zip 5.7 MB"],"A platformer made for GBJam 14 inspired by Wario Land.",platforms="Windows"))

class ModelOutputTests(unittest.TestCase):
    def classify(self,response):
        model=object.__new__(c.Classifier)
        model.ready=True
        model.base="http://127.0.0.1:11434"
        model.model="test"
        model.http=MagicMock()
        model.http.post.return_value.json.return_value={"response":json.dumps(response),"done_reason":"stop"}
        page=c.extract('<h1 class="game_title">Example</h1><div class="formatted_description"><p>Runs on a Game Boy.</p></div>',
                       dict(meta={},files=[],image=None,ai=False))
        return model.classify(page)

    def test_reason_quotes_cited_evidence(self):
        verdict,reason=self.classify({"verdict":True,"evidence_ids":[2]})
        self.assertTrue(verdict)
        self.assertEqual(reason,"Description: Runs on a Game Boy.")

    def test_unknown_evidence_id_is_refused(self):
        for response in ({"verdict":True,"evidence_ids":[9]},{"verdict":True,"evidence_ids":[1],"reason":"posted anyway"},{"verdict":"yes","evidence_ids":[1]}):
            with self.assertRaises(RuntimeError):
                self.classify(response)

class PageDateTests(unittest.TestCase):
    def page(self,*rows):
        panel="".join(f'<tr><td>{label}</td><td><abbr title="{title}">x</abbr></td></tr>' for label,title in rows)
        html=('<h1 class="game_title">Cart</h1><div class="game_info_panel_widget"><table>'+panel+'</table></div>'
              '<div class="upload_list_widget"><div class="upload_name">cart.gb</div></div><div class="formatted_description"><p>A game.</p></div>').encode()
        with patch.object(bot,"get",return_value=(200,{},html)):
            return bot.page_data("https://test.itch.io/cart")
    def test_release_date_is_used_before_published(self):
        page=self.page(("Published","27 May 2025 @ 12:00 UTC"),("Release date","18 December 2025 @ 12:35 UTC"))
        self.assertEqual(page["published_at"],calendar.timegm((2025,12,18,12,35,0)))
    def test_published_date_is_the_fallback(self):
        self.assertEqual(self.page(("Published","27 May 2025 @ 12:00 UTC"))["published_at"],calendar.timegm((2025,5,27,12,0,0)))
        self.assertEqual(self.page(("Published","27 May 2025 @ 12:00 UTC"),("Release date","not a date"))["published_at"],calendar.timegm((2025,5,27,12,0,0)))
    def test_a_release_date_in_the_future_is_ignored(self):
        page=self.page(("Published","27 May 2025 @ 12:00 UTC"),("Release date","01 January 2099 @ 00:00 UTC"))
        self.assertEqual(page["published_at"],calendar.timegm((2025,5,27,12,0,0)))
    def test_release_date_alone_is_used_when_there_is_no_published_row(self):
        self.assertEqual(self.page(("Release date","18 December 2025 @ 12:35 UTC"))["published_at"],calendar.timegm((2025,12,18,12,35,0)))
    def test_no_dates_gives_none(self):
        self.assertIsNone(self.page(("Status","x"))["published_at"])

class PageDataTests(unittest.TestCase):
    def test_page_data_returns_extracted_page(self):
        html=b"""<h1 class="game_title">Cart</h1><div class="game_info_panel_widget"><table>
        <tr><td>Made with</td><td>GB Studio</td></tr><tr><td>AI Disclosure</td><td>AI Assisted</td></tr></table></div>
        <div class="upload_list_widget"><div class="upload_name">cart.gb.zip</div></div>
        <div class="formatted_description"><p>A puzzle game.</p></div>"""
        with patch.object(bot,"get",return_value=(200,{},html)):
            page=bot.page_data("https://test.itch.io/cart")
        self.assertEqual(page["title"],"Cart")
        self.assertFalse(page["gb"])
        self.assertTrue(page["ai"])
        self.assertTrue(page["evidence"])
        self.assertEqual(c.rule(page),(True,"Made with: GB Studio"))
