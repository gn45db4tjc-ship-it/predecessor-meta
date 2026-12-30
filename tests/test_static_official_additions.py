"""1.19 catch-up (18 Dec 2026): a new hero and items from the official notes, and the Statz item collection.

Faith launched with 1.19 on 15 Dec. Three days later neither Statz nor Pred.gg listed her, omeda.city's catalogue had
been frozen since before 1.17, and items new since then (Kingsbane, Stigmata, Infused Bracers, Voidbinder, Helix
Treads) were missing or lacked a slot type and rarity, so they never counted as completed items.
"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import patch_support  # noqa: E402
import predecessor_meta as pm  # noqa: E402

ADDITIONS = json.loads((ROOT / 'official-additions.json').read_text(encoding='utf-8'))
SAMPLE = (ROOT / 'tests' / 'fixtures' / 'statz' / 'items-sample.html').read_text(encoding='utf-8')


def bundle(version='1.19', status='verified'):
    return {'official': {'status': status, 'live': {'version': version}},
            'heroes': {'narbash': {'slug': 'narbash', 'display_name': 'Narbash', 'statz_roles': ['support'], 'roles': {}}},
            'perks': {}, 'items': {}, 'sources': {}, 'errors': []}


class OfficialAdditionsTests(unittest.TestCase):
    def test_faith_is_added_on_a_verified_live_patch_from_her_patch_on(self):
        for version in ('1.19', '1.19.1', '1.20'):
            b = bundle(version)
            patch_support.add_official_additions(b, ADDITIONS)
            self.assertIn('faith', b['heroes'], version)
            self.assertEqual({'voidbinder', 'helix-treads'}, set(b['items']), version)
            self.assertEqual({'Libellus', 'Book Buddy', 'Soul Shards'}, {p['display_name'] for p in b['perks'].values()})
        for version, status in (('1.18.2', 'verified'), ('1.19', 'failed'), ('', 'verified')):
            b = bundle(version, status)
            patch_support.add_official_additions(b, ADDITIONS)
            self.assertNotIn('faith', b['heroes'], (version, status))
            self.assertEqual({}, b['items'])

    def test_a_collected_source_is_never_replaced(self):
        b = bundle()
        b['heroes']['faith-statz'] = {'slug': 'faith-statz', 'display_name': 'Faith', 'statz_roles': ['support']}
        b['items']['voidbinder'] = {'name': 'Voidbinder', 'stats': {'Magical power': '75.0'}}
        b['items']['helix'] = {'name': 'Helix Treads', 'stats': {}}
        b['perks']['libellus-statz'] = {'display_name': 'Libellus', 'description': 'collected'}
        before = copy.deepcopy(b)
        added = patch_support.add_official_additions(b, ADDITIONS)
        self.assertNotIn('faith', b['heroes'])
        self.assertEqual(before['items'], b['items'])
        self.assertEqual(['book-buddy', 'soul-shards'], sorted(k for kind, k in added if kind == 'perk'))

    def test_faith_carries_her_official_identity_and_no_statistics(self):
        faith = ADDITIONS['additions'][0]['heroes']['faith']
        self.assertEqual(['Passive', 'LMB', 'Q', 'E', 'RMB', 'R'], [a['key'] for a in faith['abilities']])
        self.assertEqual(['support'], faith['roles_order'])
        self.assertEqual('unavailable', faith['roles']['support']['status'])
        self.assertFalse({'winRate', 'tier', 'playedGames'} & set(faith['roles']['support']))
        self.assertTrue(faith['official_kit']['source'].startswith('https://www.predecessorgame.com/'))
        self.assertTrue(faith['official_kit']['identity_source'].endswith('/heroes/faith'))
        for item in ADDITIONS['additions'][0]['items'].values():
            self.assertFalse(item['completed_item'], item['name'])   # never an automatic purchase until a source lists it

    def test_publication_reapplies_when_the_additions_change(self):
        original = pm.guidance_fingerprint()
        path = patch_support.ADDITIONS_PATH
        saved = path.read_bytes()
        try:
            path.write_bytes(saved + b' ')
            self.assertNotEqual(original, pm.guidance_fingerprint())
        finally:
            path.write_bytes(saved)
        self.assertEqual(original, pm.guidance_fingerprint())


class PredRosterTests(unittest.TestCase):
    def test_pred_gg_need_not_list_a_hero_known_only_from_the_official_notes(self):
        heroes = {'narbash': {'display_name': 'Narbash', 'statz_roles': ['support']},
                  'faith': copy.deepcopy(ADDITIONS['additions'][0]['heroes']['faith'])}
        self.assertEqual([], pm.pred_missing_heroes({'narbash'}, heroes))
        self.assertEqual(['narbash'], pm.pred_missing_heroes({'faith'}, heroes))
        heroes['faith']['statz_roles'] = ['support']   # once Statz lists her, Pred.gg must too
        self.assertEqual(['faith'], pm.pred_missing_heroes({'narbash'}, heroes))


class StatzItemsTests(unittest.TestCase):
    def setUp(self):
        self.items, self.ambiguous = pm.statz_parse_items(SAMPLE, minimum=1)

    def test_cards_parse_like_the_hero_page_item_text(self):
        self.assertEqual(9, len(self.items))   # the repeated identical Infused Bracers card counts once
        self.assertEqual([], self.ambiguous)
        king = self.items['kingsbane']
        self.assertEqual(('Passive', 'Epic', 3000), (king['slot_type'], king['rarity'], king['total_price']))
        self.assertEqual({'Attack speed': '40.0%', 'Hybrid penetration': '10.0', 'Ability haste': '15.0'}, king['stats'])
        self.assertEqual([{'name': 'Regicide', 'active': False, 'cooldown': None, 'condition': 'On Successful Basic Attack:',
                           'text': '• Deal 25 Damage On-Hit.\n• Increases by +3 each time you hit a Hero, up to 80.\n'
                                   '• The damage increase resets if a Hero is not hit within 2.5s.'}], king['effects'])
        self.assertEqual(('Crest', None), (self.items['tempest']['slot_type'], self.items['tempest']['total_price']))
        self.assertTrue(self.items['tempest']['effects'][0]['active'])
        self.assertEqual('Infused-Bracers.webp', self.items['infusedbracers']['image'])

    def test_a_name_listed_twice_with_different_contents_is_left_out(self):
        card = next(line for line in SAMPLE.splitlines() if 'alt="Kingsbane"' in line)
        doubled = SAMPLE + card.replace('<span>3000</span>', '<span>3100</span>')
        items, ambiguous = pm.statz_parse_items(doubled, minimum=1)
        self.assertEqual(['kingsbane'], ambiguous)
        self.assertNotIn('kingsbane', items)
        with self.assertRaises(pm.StatzParseError):
            pm.statz_parse_items(SAMPLE)   # a real page lists far more than nine items
        with self.assertRaises(pm.StatzParseError):
            pm.statz_parse_items('<html>no cards</html>', minimum=1)

    def test_join_adds_missing_items_and_gives_new_items_a_slot_and_rarity(self):
        b = bundle()
        b['items'] = {'kingsbane': {'name': 'Kingsbane', 'stats': {'Attack speed': '40.0%'}, 'effects': []},
                      'elafrost': {'name': 'Elafrost', 'stats': {}, 'effects': []}}
        b['omeda_items'] = {1: {'display_name': 'Elafrost', 'slot_type': 'Passive', 'rarity': 'Epic', 'build_paths': [], 'requirements': ['Tunic']}}
        pm.attach_statz_items(b, {'items': self.items, 'ambiguous': [], 'fetched_at': '2026-12-18T21:00:00+00:00', 'secs': 0.4})
        self.assertEqual({'Attack speed': '40.0%'}, b['items']['kingsbane']['stats'])   # hero-page text kept
        self.assertEqual('Stigmata', b['items']['stigmata']['name'])
        self.assertEqual('statz.gg items page', b['items']['stigmata']['source'])
        self.assertEqual('Stigmata.webp', b['image_index']['items']['stigmata'])
        self.assertEqual('ok', b['sources']['statz_items']['status'])
        pm.normalize_item_catalog(b)
        self.assertTrue(b['items']['kingsbane']['completed_item'])
        self.assertEqual(pm.STATZ_ITEMS_URL, b['items']['kingsbane']['metadata_source'])
        self.assertEqual('https://omeda.city/items.json', b['items']['elafrost']['metadata_source'])   # omeda first, with build paths
        self.assertEqual(['Tunic'], b['items']['elafrost']['item_meta']['requirements'])
        self.assertFalse(b['items']['stigmata']['completed_item'])   # a Rare component

    def test_an_unavailable_page_is_a_warning_and_changes_nothing(self):
        b = bundle()
        b['items'] = {'kingsbane': {'name': 'Kingsbane', 'stats': {}, 'effects': []}}
        pm.attach_statz_items(b, error='FetchError: HTTP 500')
        self.assertEqual('failed', b['sources']['statz_items']['status'])
        self.assertEqual('warning', b['errors'][-1]['severity'])
        self.assertNotIn('statz_meta', b['items']['kingsbane'])


if __name__ == '__main__':
    unittest.main()
