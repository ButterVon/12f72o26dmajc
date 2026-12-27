"""V1.2 regression tests; no external image requests or Discord deliveries."""
import copy
import json
import os
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import test_generate as fixture
import generate as g

CFG, NOW = fixture.CFG, fixture.NOW
SOURCE = CFG['sources'][0]
IMAGE = 'https://mktg-assets.tcgplayer.com/hero.jpg?width=800&quality=90'

def card():
    article = g.tcg_items([fixture.row(date='Dec 21, 2026', image=IMAGE)], 'modern')[0]
    return dict(article, image_type='image/jpeg', image_length=12345)

class ArtworkTests(unittest.TestCase):
    def xml(self, data, now=NOW, source=SOURCE):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / 'feed.xml'
            g.write_rss(dest, source, data, 'https://example.github.io/rss', now)
            return ET.parse(dest)
    def test_all_four_image_formats_and_real_date(self):
        root = self.xml({'items': [card()]})
        item = root.find('channel/item')
        self.assertEqual(item.findtext('pubDate'), 'Mon, 21 Dec 2026 00:00:00 GMT')
        self.assertEqual(item.findtext('guid'), 'tcgplayer:' + fixture.UUID1)
        self.assertEqual(item.find(f'{{{g.XML_MEDIA}}}thumbnail').get('url'), IMAGE)
        content = item.find(f'{{{g.XML_MEDIA}}}content')
        self.assertEqual(content.attrib, {'url': IMAGE, 'medium': 'image', 'type': 'image/jpeg', 'fileSize': '12345'})
        self.assertEqual(item.find('enclosure').attrib, {'url': IMAGE, 'type': 'image/jpeg', 'length': '12345'})
        self.assertIn('<img src="https://mktg-assets.tcgplayer.com/hero.jpg?width=800&amp;quality=90"', item.findtext('description'))
    def test_enclosure_omitted_when_unknown_length(self):
        item = self.xml({'items':[dict(card(), image_length=0)]}).find('channel/item')
        self.assertIsNone(item.find('enclosure'))
        self.assertIsNotNone(item.find(f'{{{g.XML_MEDIA}}}content'))
    def test_unsafe_image_rejected(self):
        for value in ('javascript:alert(1)', 'http://mktg-assets.tcgplayer.com/a.jpg', 'https://127.0.0.1/a.jpg', 'https://tcgplayer.com.evil.example/a.jpg', 'https://tcgplayer.com@evil.example/a.jpg', 'https://tcgplayer.com:444/a.jpg', 'https://tcgplayer.com/a.svg'):
            self.assertEqual(g.safe_image(value), '', value)
        item = self.xml({'items':[dict(card(), image='https://evil.example/p.png')]}).find('channel/item')
        self.assertIsNone(item.find(f'{{{g.XML_MEDIA}}}content'))
        self.assertNotIn('<img', item.findtext('description'))
    def test_goldfish_media_and_enclosure(self):
        xml = b'<rss xmlns:media="http://search.yahoo.com/mrss/" version="2.0"><channel><item><title>Example</title><link>https://www.mtggoldfish.com/articles/a</link><pubDate>Sun, 27 Dec 2026 09:00:00 GMT</pubDate><media:content url="https://assets.mtggoldfish.com/hero.jpg" type="image/jpeg" fileSize="123"/></item><item><title>Second</title><link>https://www.mtggoldfish.com/articles/b</link><pubDate>Sun, 27 Dec 2026 09:00:00 GMT</pubDate><enclosure url="https://www.mtggoldfish.com/image.png" type="image/png" length="456"/></item></channel></rss>'
        items = {x['title']:x for x in g.goldfish_items(xml)}
        self.assertEqual(items['Example']['image_length'], 123)
        self.assertEqual(items['Example']['image_type'], 'image/jpeg')
        self.assertEqual(items['Second']['image_length'], 456)
    def test_goldfish_html_and_atom(self):
        xml = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Example</title><link href="https://www.mtggoldfish.com/articles/a"/><published>2026-12-27T09:00:00Z</published><summary type="html">&lt;img src="/images/hero.jpg"&gt;Test</summary></entry></feed>'
        item = g.goldfish_items(xml)[0]
        self.assertEqual(item['image'], 'https://www.mtggoldfish.com/images/hero.jpg')
        self.assertEqual(item['description'], 'Test')
    def test_open_graph_fallback_uses_robots_and_no_body_republication(self):
        artless = dict(card(), image='', image_length=0, image_type='')
        robots = MagicMock()
        markup = b'<html><meta property="og:image" content="https://mktg-assets.tcgplayer.com/fixture-modern-news-decks.jpg"><body>Private fixture full story</body></html>'
        with patch.object(g, 'fetch', return_value=markup), patch.object(g, 'probe_image', return_value={'image_type':'image/jpeg','image_length':555}):
            enriched = g.enrich_image(artless, 'tcgplayer', robots)
        self.assertEqual(enriched['image'], 'https://mktg-assets.tcgplayer.com/fixture-modern-news-decks.jpg')
        self.assertEqual(enriched['image_length'], 555)
        self.assertEqual(enriched['description'], artless['description'])
        robots.check.assert_called_once_with(artless['url'])
    def test_blocked_og_does_not_fetch(self):
        robots = MagicMock()
        robots.check.side_effect = g.SourceError('Disallowed')
        with patch.object(g, 'fetch') as fetch:
            item = g.enrich_image(dict(card(), image=''), 'tcgplayer', robots)
        self.assertFalse(item['image'])
        fetch.assert_not_called()
    def test_head_metadata_not_fabricated(self):
        robots = MagicMock()
        response = MagicMock()
        response.headers.get_content_type.return_value='image/jpeg'
        response.headers.get.return_value='321'
        response.__enter__.return_value=response
        opener=MagicMock()
        opener.open.return_value=response
        with patch.object(g,'build_opener',return_value=opener):
            self.assertEqual(g.probe_image(IMAGE,'tcgplayer',robots), {'image_type':'image/jpeg','image_length':321})
            self.assertEqual(opener.open.call_args.args[0].get_method(),'HEAD')
        response.headers.get.return_value=None
        with patch.object(g,'build_opener',return_value=opener):
            self.assertEqual(g.probe_image(IMAGE,'tcgplayer',robots)['image_length'],0)
    def test_labeled_repost_preserves_history_survives_normal_run_and_expires(self):
        a=card()
        old=g.update({},[a],NOW,CFG,test_latest=True)
        frozen=copy.deepcopy(old)
        replay=g.repost_artwork(old,[a],NOW,'123456')
        self.assertEqual(old,frozen)
        for key in ('seen','published_ids','baseline'):
            self.assertEqual(replay[key],old[key])
        entries=self.xml(replay).findall('channel/item')
        self.assertEqual(len(entries),2)
        self.assertTrue(entries[0].findtext('title').startswith('[Artwork test] '))
        self.assertEqual(entries[0].findtext('guid'),entries[1].findtext('guid')+':artwork-test:123456')
        self.assertEqual(entries[0].findtext('pubDate'),entries[1].findtext('pubDate'))
        self.assertEqual(g.repost_artwork(replay,[a],NOW,'123456'),replay)
        scheduled=g.update(replay,[a],NOW+timedelta(hours=1),CFG)
        self.assertEqual(scheduled['new_count'],0)
        self.assertEqual(self.xml(scheduled,NOW+timedelta(hours=1)).findtext('channel/item/guid'),entries[0].findtext('guid'))
        self.assertEqual(len(self.xml(scheduled,NOW+timedelta(hours=24)).findall('channel/item')),1)
        new_test=g.repost_artwork(replay,[a],NOW+timedelta(minutes=2),'123457')
        self.assertEqual(len(self.xml(new_test,NOW+timedelta(minutes=2)).findall('channel/item')),2)
        self.assertTrue(self.xml(new_test,NOW+timedelta(minutes=2)).findtext('channel/item/guid').endswith(':123457'))
    def test_repost_refuses_if_no_image(self):
        with self.assertRaises(g.SourceError):
            g.repost_artwork({}, [dict(card(), image='')], NOW, '123456')
    def test_dashboard_preview_is_escaped_and_present(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'index.html'
            state={'tcgplayer-modern':g.repost_artwork({},[card()],NOW,'123')}
            g.write_index(p, CFG, state,'https://example.github.io/rss',NOW)
            html=p.read_text()
            self.assertIn('class="thumb"',html)
            self.assertIn('width=800&amp;quality=90',html)
            self.assertIn('Artwork test entry active',html)
    def test_manual_cli_preserves_other_feed_and_emits_test(self):
        current=datetime.now(timezone.utc)
        a=card()
        a['published']=(current-timedelta(days=1)).isoformat()
        old=g.update({},[a],current,CFG,test_latest=True)
        other={'baseline':current.isoformat(),'seen':['other'],'items':[]}
        state={'version':1,'feeds':{'tcgplayer-modern':old,'tcgplayer-commander':other}}
        fake_playwright=types.ModuleType('playwright.sync_api')
        fake_playwright.sync_playwright=MagicMock()
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)
            sp=path/'state.json';sp.write_text(json.dumps(state))
            args=['generate.py','--config',str(fixture.ROOT/'config.json'),'--state',str(sp),'--output',str(path/'public'),'--base-url','https://example.github.io/rss','--test-source','tcgplayer-modern','--repost-image']
            with patch.dict(sys.modules,{'playwright.sync_api':fake_playwright}),patch.object(sys,'argv',args),patch.object(g,'collect',return_value=[a]) as collect,patch.object(g.time,'sleep'),patch.dict(os.environ,{'GITHUB_RUN_ID':'42','GITHUB_STEP_SUMMARY':str(path/'summary.md')}):
                self.assertEqual(g.main(),0)
            self.assertEqual(collect.call_count,1)
            self.assertEqual(json.loads(sp.read_text())['feeds']['tcgplayer-commander'],other)
            files=list((path/'public'/'feeds').glob('*.xml'))
            self.assertEqual(len(files),9)
            self.assertTrue(ET.parse(path/'public'/'feeds'/'tcgplayer-modern.xml').findtext('channel/item/guid').endswith('artwork-test:42'))
            self.assertIn('ARTWORK TEST:',(path/'summary.md').read_text())

    def test_user_supplied_card_src_preferred_over_default(self):
        title = 'The Best Modern Decks in Magic: The Gathering Right Now (December 2026)'
        slug = 'MTG-The-Best-Modern-Decks-In-Magic-The-Gathering-Right-Now-December-2026.jpg'
        expected = 'https://mktg-assets.tcgplayer.com/fit-in/750x4000/filters:quality(75)/web/promo/2026-12/' + slug
        default = 'https://mktg-assets.tcgplayer.com/default-tcgplayer.jpg'
        item = fixture.row(title=title, image=expected, image_data=default, image_current=default)
        self.assertEqual(g.tcg_items([item], 'modern')[0]['image'], expected)
        self.assertEqual(g.safe_image(default), '')
        item['image'] = default
        item['image_data'] = expected
        self.assertEqual(g.tcg_items([item], 'modern')[0]['image'], expected)

    def test_user_supplied_article_hero_beats_generic_og(self):
        title = 'The Best Modern Decks in Magic: The Gathering Right Now (December 2026)'
        image = 'https://mktg-assets.tcgplayer.com/fit-in/1000x1000/filters:quality(75)/web/promo/2026-12/MTG-The-Best-Modern-Decks-In-Magic-The-Gathering-Right-Now-December-2026.jpg'
        raw = f'<meta property="og:image" content="https://mktg-assets.tcgplayer.com/tcgplayer-default.jpg"><img class="image" src="{image}" alt="{title}">'
        row = g.tcg_items([fixture.row(title=title, image='')], 'modern')[0]
        with patch.object(g,'fetch',return_value=raw.encode()), patch.object(g,'probe_image',return_value={}):
            result=g.enrich_image(row,'tcgplayer',MagicMock())
        self.assertEqual(result['image'],image)

    def test_rendered_hero_fallback_replaces_unmatched_card(self):
        page=MagicMock()
        row=dict(card(),image='https://mktg-assets.tcgplayer.com/brandgraphic.jpg')
        page.url=row['url']
        page.goto.return_value.status=200
        image='https://mktg-assets.tcgplayer.com/web/promo/2026-12/fixture-article.jpg'
        page.evaluate.return_value=[{'alt':'Unrelated image','src':'https://mktg-assets.tcgplayer.com/other.jpg'},{'alt':row['title'],'src':image}]
        with patch.object(g,'probe_image',return_value={}):
            result=g.enrich_image(row,'tcgplayer',MagicMock(),page=page)
        self.assertEqual(result['image'],image)
        self.assertNotIn('image_length',result)

    def test_generic_og_and_unmatched_legacy_cache_rejected(self):
        row=dict(card(),image='',image_length=0)
        meta=b'<meta property="og:image" content="https://mktg-assets.tcgplayer.com/web/promo/2026-12/brandgraphic.jpg">'
        cached={'image':'https://mktg-assets.tcgplayer.com/brandgraphic.jpg'}
        with patch.object(g,'fetch',return_value=meta),patch.object(g,'probe_image') as probe:
            result=g.enrich_image(row,'tcgplayer',MagicMock(),cached)
        self.assertEqual(result['image'],'')
        probe.assert_not_called()

if __name__=='__main__':
    unittest.main()
