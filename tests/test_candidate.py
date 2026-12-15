import unittest
import candidate_classifier as c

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
