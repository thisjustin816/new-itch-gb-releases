import unittest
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
