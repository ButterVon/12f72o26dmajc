import copy
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import generate as g

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / 'config.json').read_text())
NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
UUID1 = '11111111-1111-1111-1111-111111111111'
UUID2 = '22222222-2222-2222-2222-222222222222'
UUID3 = '33333333-3333-3333-3333-333333333333'

def row(uuid=UUID1, **changes):
    return dict(title='Fixture Modern news & decks', url=f'/content/article/Sample-Article/{uuid}/', format='Modern', game='Magic: The Gathering', author='Example Author', date='Dec 27, 2026', description='Preview only', image='https://mktg-assets.tcgplayer.com/sample.jpg', **{}) | changes

class FeedTests(unittest.TestCase):
    def test_config(self):
        g.validate_config(CFG)
        self.assertEqual(len(CFG['sources']), 9)
    def test_category_product_other_game_and_dedup(self):
        data = g.tcg_items([
            row(),
            row(url=f'/content/article/Alternate-Slug/{UUID1}/?utm_source=example'),
            row(UUID2, format='Commander'),
            row(UUID3, game='Pokémon'),
            row(url='/product/123/card'),
            row(url=f'https://evil.example/content/article/x/{UUID2}/'),
            row(UUID2, date='Today'),
        ], 'modern')
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['id'], UUID1)
        self.assertNotIn('?', data[0]['url'])
        self.assertEqual(data[0]['category'], 'Modern')
    def test_empty_listing_is_error(self):
        with self.assertRaises(g.SourceError):
            g.tcg_items([row(format='Standard')], 'modern')
    def test_baseline_and_new_only(self):
        old = g.tcg_items([row()], 'modern')
        state = g.update({}, old, NOW, CFG)
        self.assertEqual(state['items'], [])
        self.assertIn(UUID1, state['seen'])
        candidates = g.tcg_items([row(), row(UUID2, title='New Modern article'), row(UUID3, date='Sep 1, 2022')], 'modern')
        second = g.update(state, candidates, NOW + timedelta(hours=1), CFG)
        self.assertEqual([x['id'] for x in second['items']], [UUID2])
        self.assertEqual(second['new_count'], 1)
        third = g.update(second, candidates, NOW + timedelta(hours=2), CFG)
        self.assertEqual(third['new_count'], 0)
        self.assertEqual(third['items'], second['items'])
    def test_optional_recent_seed(self):
        cfg = copy.deepcopy(CFG)
        cfg['initial_recent_count'] = 1
        items = g.tcg_items([row(), row(UUID2, date='Dec 1, 2026')], 'modern')
        self.assertEqual(len(g.update({}, items, NOW, cfg)['items']), 1)
    def test_rss_xml_and_stable_guids(self):
        cfg = copy.deepcopy(CFG)
        cfg['initial_recent_count'] = 1
        data = g.update({}, g.tcg_items([row()], 'modern'), NOW, cfg)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'modern.xml'
            g.write_rss(path, CFG['sources'][0], data, 'https://example.github.io/rss')
            root = ET.parse(path).getroot()
            item = root.find('channel/item')
            self.assertEqual(root.attrib['version'], '2.0')
            self.assertEqual(item.findtext('guid'), 'tcgplayer:' + UUID1)
            self.assertEqual(item.findtext('title'), 'Fixture Modern news & decks')
            self.assertEqual(item.findtext('pubDate'), 'Sun, 27 Dec 2026 00:00:00 GMT')
            self.assertEqual(item.findtext('category'), 'Modern')
    def test_goldfish_native_filter(self):
        blob = b'<rss version="2.0"><channel><item><title>Example Goldfish article</title><link>https://www.mtggoldfish.com/articles/example?ref=1</link><pubDate>Sun, 27 Dec 2026 09:00:00 GMT</pubDate><description>&lt;b&gt;A preview&lt;/b&gt;</description></item><item><title>Card listing</title><link>https://www.mtggoldfish.com/price/x</link><pubDate>Sun, 27 Dec 2026 09:00:00 GMT</pubDate></item></channel></rss>'
        items = g.goldfish_items(blob)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['url'], 'https://www.mtggoldfish.com/articles/example')
        self.assertEqual(items[0]['description'], 'A preview')
    def test_atom(self):
        blob = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Example</title><link href="https://www.mtggoldfish.com/articles/example"/><published>2026-12-27T10:00:00Z</published></entry></feed>'
        self.assertEqual(len(g.goldfish_items(blob)), 1)
    def test_status_page_with_error_and_escaped_title(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / 'index.html'
            g.write_index(p, CFG, {'tcgplayer-modern':{'last_error':'<script>alert(1)</script>'}}, 'https://example.github.io/rss', NOW)
            content = p.read_text()
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', content)
            self.assertIn('/feeds/tcgplayer-modern.xml', content)
            self.assertIn('Check failed', content)
    @unittest.skipIf(os.environ.get('SKIP_BROWSER_TEST') == '1', 'Browser binary unavailable in this test environment')
    def test_rendered_card_extractor(self):
        # Synthetic fixture with the actual observed test IDs and DOM structure.
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            kwargs = {'headless': True}
            if os.environ.get('CHROMIUM_PATH'):
                kwargs['executable_path'] = os.environ['CHROMIUM_PATH']
            browser = pw.chromium.launch(**kwargs)
            page = browser.new_page()
            page.set_content(f'<a href="/content/article/Sample/{UUID1}/"><span><div class="martech-card"><p data-testid="RouterLink__FormatTag__format">Modern</p><span data-testid="GridCard__GridArticleCard__vertical">Magic: The Gathering</span><p data-testid="GridCard__GridArticleCard__title">Sample article</p><p data-testid="GridCard__GridArticleCard__date">Dec 27, 2026</p><p data-testid="GridCard__GridArticleCard__author">Example Author</p></div></span></a><a href="/product/1">product</a>')
            result = g.tcg_items(page.evaluate(g.EXTRACT_CARDS), 'modern')
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]['title'], 'Sample article')
            browser.close()

if __name__ == '__main__':
    unittest.main()
