"""Regression tests for manual collection using synthetic article cards."""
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

CFG = fixture.CFG
NOW = fixture.NOW
UUID1, UUID2, UUID3 = fixture.UUID1, fixture.UUID2, fixture.UUID3
row = fixture.row


class ManualPublishTests(unittest.TestCase):
    def test_seed_baselined_latest_and_preserve_date_artwork(self):
        cards = g.tcg_items([row(UUID1, date='Dec 21, 2026'), row(UUID2, date='Dec 20, 2026')], 'modern')
        old = g.update({}, cards, NOW, CFG)
        old.pop('published_ids')  # A real legacy v1.0 state.
        saved = copy.deepcopy(old)
        tested = g.update(old, cards, NOW, CFG, test_latest=True)
        self.assertEqual(old, saved)
        self.assertEqual(tested['baseline'], old['baseline'])
        self.assertEqual(tested['seen'], old['seen'])
        self.assertEqual(tested['new_count'], 1)
        self.assertEqual(tested['items'], [cards[0]])
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / 'modern.xml'
            g.write_rss(dest, CFG['sources'][0], tested, 'https://example.github.io/rss')
            item = ET.parse(dest).find('channel/item')
            self.assertEqual(item.findtext('guid'), 'tcgplayer:' + UUID1)
            self.assertEqual(item.findtext('pubDate'), 'Mon, 21 Dec 2026 00:00:00 GMT')
            self.assertEqual(item.find(f'{{{g.XML_MEDIA}}}thumbnail').get('url'), cards[0]['image'])
            self.assertEqual(item.findtext('link'), cards[0]['url'])

    def test_repeated_test_and_scheduled_run_no_duplicate(self):
        cards = g.tcg_items([row(UUID1), row(UUID2, date='Dec 26, 2026')], 'modern')
        old = g.update({}, cards, NOW, CFG)
        tested = g.update(old, cards, NOW, CFG, test_latest=True)
        repeat = g.update(tested, cards, NOW + timedelta(minutes=1), CFG, test_latest=True)
        scheduled = g.update(repeat, cards, NOW + timedelta(hours=1), CFG)
        self.assertEqual(repeat['new_count'], 0)
        self.assertEqual(scheduled['new_count'], 0)
        self.assertEqual(scheduled['items'], tested['items'])

    def test_test_does_not_consume_other_new_candidates(self):
        baseline = g.tcg_items([row(UUID1, date='Dec 26, 2026')], 'modern')
        old = g.update({}, baseline, NOW, CFG)
        cards = g.tcg_items([row(UUID1, date='Dec 26, 2026'), row(UUID2), row(UUID3)], 'modern')
        tested = g.update(old, cards, NOW, CFG, test_latest=True)
        latest = cards[0]['id']
        other = cards[1]['id']
        self.assertEqual(tested['new_count'], 1)
        self.assertIn(latest, tested['seen'])
        self.assertNotIn(other, tested['seen'])
        scheduled = g.update(tested, cards, NOW + timedelta(hours=1), CFG)
        self.assertEqual(scheduled['new_count'], 1)
        self.assertEqual({x['id'] for x in scheduled['items']}, {latest, other})

    def test_initial_test_baselines_remaining_cards(self):
        cards = g.tcg_items([row(UUID1), row(UUID2, date='Dec 20, 2026')], 'modern')
        tested = g.update({}, cards, NOW, CFG, test_latest=True)
        self.assertEqual(tested['new_count'], 1)
        self.assertEqual(set(tested['seen']), {UUID1, UUID2})
        self.assertEqual(g.update(tested, cards, NOW, CFG)['new_count'], 0)

    def test_old_latest_is_valid_but_implausible_future_is_not(self):
        cards = g.tcg_items([row(UUID1, date='Sep 1, 2022'), row(UUID2, date='Jan 1, 2030')], 'modern')
        tested = g.update({}, cards, NOW, CFG, test_latest=True)
        self.assertEqual([x['id'] for x in tested['items']], [UUID1])

    def test_published_id_history_survives_eviction(self):
        cfg = copy.deepcopy(CFG)
        cfg['max_items'] = 1
        cards = g.tcg_items([row(UUID1, date='Dec 26, 2026')], 'modern')
        tested = g.update({}, cards, NOW, cfg, test_latest=True)
        cfg2 = copy.deepcopy(cfg)
        later = g.tcg_items([row(UUID2), row(UUID1, date='Dec 26, 2026')], 'modern')
        scheduled = g.update(tested, later, NOW + timedelta(hours=1), cfg2)
        self.assertEqual([x['id'] for x in scheduled['items']], [UUID2])
        replay = g.update(scheduled, cards, NOW + timedelta(hours=2), cfg2, test_latest=True)
        self.assertEqual(replay['new_count'], 0)
        self.assertEqual(replay['items'], scheduled['items'])

    def test_enabled_selection(self):
        active = [x for x in CFG['sources'] if x['enabled']]
        self.assertEqual(g.select_collection_sources(active, ''), active)
        self.assertEqual([x['id'] for x in g.select_collection_sources(active, 'tcgplayer-modern')], ['tcgplayer-modern'])
        with self.assertRaises(ValueError):
            g.select_collection_sources(active[1:], 'tcgplayer-modern')

    def run_cli(self, base, state_file, collect_side_effect):
        args = ['generate.py', '--config', str(fixture.ROOT / 'config.json'), '--state', str(state_file), '--output', str(base / 'public'), '--base-url', 'https://example.github.io/rss', '--test-source', 'tcgplayer-modern']
        fake_playwright = types.ModuleType('playwright.sync_api')
        fake_playwright.sync_playwright = MagicMock()
        with patch.dict(sys.modules, {'playwright.sync_api': fake_playwright}), patch.object(sys, 'argv', args), patch.object(g, 'collect', side_effect=collect_side_effect) as collector, patch.object(g.time, 'sleep'), patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(base / 'summary.md')}):
            result = g.main()
        return result, collector

    def test_manual_cli_collects_only_selected_and_preserves_all_feeds(self):
        current = datetime.now(timezone.utc)
        date = current.strftime('%b %d, %Y')
        mod = g.tcg_items([row(UUID1, date=date)], 'modern')
        commander = g.tcg_items([row(UUID2, format='Commander', date=date)], 'commander')
        previous = {'version': 1, 'feeds': {'tcgplayer-modern': g.update({}, mod, current, CFG), 'tcgplayer-commander': g.update({}, commander, current, CFG, test_latest=True)}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            state_file = path / 'state.json'
            state_file.write_text(json.dumps(previous))
            result, collector = self.run_cli(path, state_file, lambda *args: mod)
            self.assertEqual(result, 0)
            self.assertEqual(collector.call_count, 1)
            self.assertEqual(collector.call_args.args[0]['id'], 'tcgplayer-modern')
            self.assertEqual(len(list((path / 'public' / 'feeds').glob('*.xml'))), 9)
            saved = json.loads(state_file.read_text())
            self.assertEqual(saved['feeds']['tcgplayer-commander'], previous['feeds']['tcgplayer-commander'])
            self.assertEqual(saved['feeds']['tcgplayer-modern']['new_count'], 1)
            commander_xml = ET.parse(path / 'public' / 'feeds' / 'tcgplayer-commander.xml')
            self.assertEqual(commander_xml.findtext('channel/item/guid'), 'tcgplayer:' + UUID2)
            self.assertIn('TEST: 1 article added', (path / 'summary.md').read_text())

    def test_failed_test_returns_nonzero_and_does_not_write_state(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            state_file = path / 'state.json'
            previous = '{"version":1,"feeds":{}}'
            state_file.write_text(previous)
            def fail(*args):
                raise g.SourceError('Fixture listing unavailable')
            result, collector = self.run_cli(path, state_file, fail)
            self.assertEqual(result, 1)
            self.assertEqual(state_file.read_text(), previous)
            self.assertEqual(collector.call_count, 1)
            self.assertIn('Manual test failed', (path / 'summary.md').read_text())


if __name__ == '__main__':
    unittest.main()
