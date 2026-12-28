"""Display vocabulary must be accepted as action vocabulary at the tool boundary."""
import json
import unittest

from tests.test_world_domains import TestWorldDomains, Q, C


class ToolArgumentNormalization(unittest.TestCase):
    def world(self):
        t = TestWorldDomains(); w = t.world()
        t.site(w, 'scenario:qc', Q, 1, 1); t.site(w, 'scenario:cc', C, 6, 6)
        return t, w

    @staticmethod
    def own_label(player):
        row = next(r for r in player.observe()['facts']['view'] if r['owner'] == Q)
        x, y = row['position']
        return row['name'], f"{row['name']}({x}, {y})", f"{row['name']}（{x}，{y}）", (x, y)

    def test_mixed_and_fullwidth_place_labels(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        name, label, fullwidth, (x, y) = self.own_label(p)
        for ref in (label, fullwidth, f'{name} {x} {y}', f'{x} {y}', f'({x}, {y})'):
            receipt = p.submit('query', {'panel': 'tile', 'place': ref})
            self.assertTrue(receipt['ok'], (ref, receipt.get('message')))
            self.assertEqual(tuple(receipt['data']['position']), (x, y))

    def test_nation_display_name_targets(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        for target in ('楚', '楚（scenario:chu）', 'scenario:chu', 'nation/scenario:chu'):
            receipt = p.submit('intelligence', {'action': 'send_letter', 'target': target, 'text': '你好'})
            self.assertTrue(receipt['ok'], (target, receipt.get('message')))

    def test_content_aliases_and_chinese_building(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        self.assertTrue(p.submit('economy', {'action': 'buy', 'resource': 'supplies', 'quantity': 1})['ok'])
        self.assertTrue(p.submit('economy', {'action': 'buy', 'resource': '装', 'quantity': 1})['ok'])
        name, label, _, _ = self.own_label(p)
        self.assertTrue(p.submit('build', {'kind': '农场', 'site': label})['ok'])
        catalog = p.submit('query', {'panel': 'building_catalog', 'kind': '补给厂'})
        self.assertTrue(catalog['ok'], catalog.get('message'))
        self.assertEqual([row['id'] for row in catalog['data']], ['native:supply-factory'])

    def test_query_cross_panel_limit_and_unknown(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        foreign = p.submit('query', {'panel': 'foreign', 'limit': 1})
        self.assertTrue(foreign['ok'], foreign.get('message'))
        self.assertTrue(len(foreign['data']['nations']) <= 1)
        bad = p.submit('query', {'panel': 'foreign', 'bogus': 1})
        self.assertFalse(bad['ok'])
        self.assertIn('未知参数', bad.get('message', ''))

    def test_quote_panel_is_readonly_and_consistent(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        name, label, _, _ = self.own_label(p)
        before = json.dumps(w.runtime.save_mod_state(w), sort_keys=True)
        for args in ({'panel': 'quote', 'action': 'build', 'kind': '农场', 'site': label},
                     {'panel': 'quote', 'action': 'recruit', 'kind': '民兵'},
                     {'panel': 'quote', 'action': 'letter', 'target': '楚', 'text_length': 2},
                     {'panel': 'quote', 'action': 'borrow'}):
            receipt = p.submit('query', args)
            self.assertTrue(receipt['ok'], (args, receipt.get('message')))
            self.assertIn('action', receipt['data'])
        self.assertEqual(before, json.dumps(w.runtime.save_mod_state(w), sort_keys=True))

    def test_site_planning_accepts_site_place_or_xy_and_hints_on_error(self):
        t, w = self.world(); p = w.runtime.player(w, Q)
        name, label, fullwidth, (x, y) = self.own_label(p)
        before = json.dumps(w.runtime.save_mod_state(w), sort_keys=True)
        expected = p.submit('query', {'panel': 'site_planning', 'x': x, 'y': y})
        self.assertTrue(expected['ok'], expected.get('message'))
        for args in ({'panel': 'site_planning', 'site': label},
                     {'panel': 'site_planning', 'place': fullwidth},
                     {'panel': 'site_planning', 'site': name}):
            receipt = p.submit('query', args)
            self.assertTrue(receipt['ok'], (args, receipt.get('message')))
            self.assertEqual(receipt['data'], expected['data'])
        missing = p.submit('query', {'panel': 'site_planning'})
        self.assertFalse(missing['ok'])
        self.assertIn('缺少参数', missing['message'])
        self.assertIn('site/place', missing['message'])
        wrapped = p.submit('query', {'arguments': {'panel': 'market'}})
        self.assertFalse(wrapped['ok'])
        self.assertIn('不要外包 arguments', wrapped['message'])
        schema = next(s['function'] for s in p.actions() if s['function']['name'] == 'query')
        panel_desc = schema['parameters']['properties']['panel']['description']
        self.assertIn('site_planning（需 site/place 或 x、y）', panel_desc)
        self.assertIn('tile（需 site/place 或 x、y）', panel_desc)
        self.assertNotIn('唯一按单格', schema['description'])

        for args in ({'place': '6 6'}, {'site': 'scenario:cc'}, {'site': name, 'x': x, 'y': y},
                     {'site': name, 'place': '6 6'}, {'site': name, 'count': 0}, {'x': x}):
            with self.subTest(args=args):
                self.assertFalse(p.submit('query', {'panel': 'site_planning', **args})['ok'])
        self.assertEqual(before, json.dumps(w.runtime.save_mod_state(w), sort_keys=True))
        branches = {b['properties']['panel']['enum'][0]: b for b in schema['parameters']['oneOf']}
        self.assertEqual(branches['trade_quote']['required'], ['panel', 'resource', 'quantity', 'side'])
        self.assertIn('letter', branches['intel']['properties']['kind']['enum'])
        self.assertNotIn('enum', schema['parameters']['properties']['kind'])
        self.assertNotIn('quantity', branches['trade_quote']['properties'])

    def test_query_copy_upgrade_requires_exact_previous_contract(self):
        from copy import deepcopy
        from engine.session import SaveFormatError
        from host import GameHost
        from mods.native.save_upgrade import _before_garrison, _before_query_slimming, prepare_upgrade
        from tests.test_human import config

        cfg = config()
        host = GameHost.new(cfg)
        current = host.to_save()
        previous = _before_query_slimming(host.world.runtime, current['dependencies'])
        for manifest in (previous, _before_garrison(previous)):
            old = {**current, 'dependencies': manifest}
            original = deepcopy(old)
            self.assertEqual(prepare_upgrade(old, cfg), current)
            self.assertEqual(old, original)
            bad = deepcopy(manifest)
            query = next(t['function'] for t in bad['tools'] if t['function']['name'] == 'query')
            query['parameters']['required'] = []
            with self.assertRaises(SaveFormatError):
                prepare_upgrade({**old, 'dependencies': bad}, cfg)
