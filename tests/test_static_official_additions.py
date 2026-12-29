"""1.19 catch-up (18 Dec 2026): a new hero and items from the official notes, and the Statz item collection.

Faith launched with 1.19 on 15 Dec. Three days later neither Statz nor Pred.gg listed her, omeda.city's catalogue had
been frozen since before 1.17, and items new since then (Kingsbane, Stigmata, Infused Bracers, Voidbinder, Helix
Treads) were missing or lacked a slot type and rarity, so they never counted as completed items.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    # Dawnstar on the Gold+ bundle of 28 Dec 2026, whose card came from the items page.
    SPLIT = {'name': 'Crusader-', 'active': False, 'cooldown': None, 'condition': 'On',
             'text': 'Immobilizing Heroes:\n• Gain 30% Attack Speed for 3s.\n• Apply 1 stack of Debilitating Strikes to the Target.'}
    JOINED = {'name': 'Crusader-', 'active': False, 'cooldown': None, 'condition': 'On Immobilizing Heroes:',
              'text': '• Gain 30% Attack Speed for 3s.\n• Apply 1 stack of Debilitating Strikes to the Target.'}

    def test_a_condition_split_by_the_card_is_read_whole(self):
        card = next(line for line in SAMPLE.splitlines() if 'alt="Kingsbane"' in line)
        whole = '<Condition>On Successful Basic Attack:</Condition>'
        self.assertIn(whole, card)
        items, _ = pm.statz_parse_items(card.replace(whole, '<Condition>On</Condition> Successful Basic Attack:'), minimum=1)
        self.assertEqual(self.items['kingsbane']['effects'], items['kingsbane']['effects'])

    def test_only_a_split_condition_is_joined(self):
        for condition, text in (('On Ability Cast:', '• Deal 70 Damage.'),                       # already whole
                                ('Ready: On', 'Immobilizing Heroes:\n• Gain 1.'),                # a colon anywhere counts as whole
                                ('For every 10% Missing Health', '• Gain 2.5 Magical Power.'),   # no colon on the source
                                ('', 'Restriction:\n• Subsequent applications are weaker.'),     # no condition at all
                                ('On', '• Restriction:\n• Limited to 1.'),                       # a bullet, not a phrase
                                ('On', 'Immobilizing Heroes:'),                                  # nothing would be left
                                ('On', 'Immobilizing Heroes:\nplain line\n• Gain 1.'),           # no bullet follows
                                (None, 'Immobilizing Heroes:\n• Gain 1.'), ('On', None), (1, 2),  # not text
                                ('On', 'Gain Solstone.\n• Increase Ward Cap from 2 to 3.')):
            effect = {'condition': condition, 'text': text}
            self.assertFalse(pm.join_split_condition(effect), (condition, text))
            self.assertEqual({'condition': condition, 'text': text}, effect)

    def test_a_saved_items_page_item_is_repaired_once_and_no_other_item_is(self):
        b = bundle()
        b['items'] = {'dawnstar': {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(self.SPLIT)]},
                      'other': {'name': 'Other', 'effects': [copy.deepcopy(self.SPLIT)]}}
        self.assertEqual(1, len(pm.repair_statz_item_conditions(b)))
        self.assertEqual([self.JOINED], b['items']['dawnstar']['effects'])
        self.assertEqual([self.SPLIT], b['items']['other']['effects'])
        self.assertEqual([], pm.repair_statz_item_conditions(b))
        self.assertEqual(1, len(b['text_normalization_repairs']))

    def test_publication_repairs_a_saved_bundle_without_changing_the_saved_copy(self):
        b = bundle()
        b['items'] = {'dawnstar': {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(self.SPLIT)]}}
        before = copy.deepcopy(b)
        self.assertEqual([self.JOINED], pm.review_saved_sources(b)['items']['dawnstar']['effects'])
        self.assertEqual(before, b)

    def test_a_malformed_effect_is_left_alone(self):
        b = bundle()
        b['items'] = {'dawnstar': {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [None, copy.deepcopy(self.SPLIT)]}}
        self.assertEqual([None, self.JOINED], pm.review_saved_sources(b)['items']['dawnstar']['effects'])

    def test_a_replay_restores_recorded_source_values_whole_and_logs_once(self):
        path = ['items', 'dawnstar', 'effects', 0]
        for kind in ('corrections', 'mechanics_resolutions'):
            for fields in (['text'], ['condition'], ['condition', 'text']):
                for nested in (False, True):
                    b = bundle()
                    rules = [{'path': path + [field], 'original': self.SPLIT[field]} for field in fields]
                    b[kind] = [{'prior_source_check': rule} for rule in rules] if nested else rules
                    b['items'] = {'dawnstar': {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(self.SPLIT)]}}
                    before = copy.deepcopy(b)
                    repaired = pm.review_saved_sources(b)
                    self.assertEqual(before, b)
                    unwound = pm.source_records_before_review(repaired)
                    pm.repair_statz_item_conditions(unwound)
                    self.assertEqual([self.JOINED], unwound['items']['dawnstar']['effects'], (kind, fields, nested))
                    self.assertEqual(1, len(unwound['text_normalization_repairs']))

    PATH = ['items', 'dawnstar', 'effects', 0]

    def saved(self, effect, logged=False, overlaid=False):
        """A saved bundle with one items-page effect, with or without a repair record and a Pred.gg overlay."""
        b, item = bundle(), {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(effect)]}
        b['items'] = {'dawnstar': {'name': 'Dawnstar', 'source': 'pred.gg', 'effects': [], 'previous_source': item} if overlaid else item}
        if logged:
            b['text_normalization_repairs'] = [copy.deepcopy(self.record())]
        return b

    def record(self):
        pair = lambda e: {'condition': e['condition'], 'text': e['text']}
        return {'path': self.PATH, 'before': pair(self.SPLIT), 'after': pair(self.JOINED),
                'reason': 'The items page split one condition between its condition and text fields.'}

    @staticmethod
    def source_effect(b):
        item = b['items']['dawnstar']
        return item.get('previous_source', item)['effects'][0]

    def test_every_way_out_of_review_keeps_the_repair_with_one_record(self):
        """29 Dec 2026: a split effect whose repair was already recorded was published split, because "no new record"
        was read as "nothing changed"."""
        def skipped(x):
            raise ValueError('packet does not fit')                # the full replay is skipped
        def rebuilt(x):                                            # a replay that writes the split back last
            out = copy.deepcopy(x)
            self.source_effect(out).update(copy.deepcopy(self.SPLIT))
            return out
        for overlaid in (False, True):
            for logged in (False, True):
                for name, step in (('none', None), ('skipped', skipped), ('last writer', rebuilt)):
                    b = self.saved(self.SPLIT, logged, overlaid)
                    before = copy.deepcopy(b)
                    out = b
                    for _ in range(3):
                        with mock.patch.object(pm, 'full_review_replay', side_effect=step), \
                                mock.patch.object(pm, 'bundle_is_publishable', return_value=step is not None):
                            if step:
                                out.update(pred_game_data={'heroes': {'narbash': {}}})
                                before.setdefault('pred_game_data', {'heroes': {'narbash': {}}})
                            out = json.loads(json.dumps(pm.review_saved_sources(out)))
                        case = (overlaid, logged, name)
                        self.assertEqual(self.JOINED, self.source_effect(out), case)
                        self.assertEqual([self.record()], out['text_normalization_repairs'], case)
                        self.assertEqual(b['sources'], out['sources'], case)
                    self.assertEqual(before, b, case)

    def test_nothing_to_repair_returns_the_same_bundle(self):
        for logged in (False, True):
            b = self.saved(self.JOINED, logged)
            self.assertIs(b, pm.review_saved_sources(b))

    def test_one_restored_half_never_stands_next_to_the_other_repaired_half(self):
        """A correction may have recorded either field, before or after the repair."""
        for effect in (self.SPLIT, self.JOINED):
            for overlaid in (False, True):
                for kind in ('corrections', 'mechanics_resolutions'):
                    for nested in (False, True):
                        for originals in ({'text': self.SPLIT}, {'condition': self.SPLIT}, {'text': self.JOINED},
                                          {'condition': self.JOINED}, {'condition': self.SPLIT, 'text': self.JOINED},
                                          {'condition': self.SPLIT, 'text': self.SPLIT}):
                            b = self.saved(effect, True, overlaid)
                            rules = [{'path': self.PATH + [field], 'original': source[field]} for field, source in originals.items()]
                            b[kind] = [{'prior_source_check': rule} for rule in rules] if nested else rules
                            before = copy.deepcopy(b)
                            out = pm.source_records_before_review(b)
                            case = (effect['condition'], overlaid, kind, nested, sorted(originals))
                            self.assertEqual([self.JOINED], out['items']['dawnstar']['effects'], case)
                            self.assertEqual([self.record()], out['text_normalization_repairs'], case)
                            self.assertEqual(before, b, case)

    def test_an_item_kept_from_an_earlier_collection_keeps_its_repair_record(self):
        """The recovery step joins and records the split; the item was then copied into the new collection without
        that record, so the published copy held repaired text and no trace of the repair."""
        sys.path.insert(0, str(ROOT / 'tests'))
        from test_static_audit_regressions import valid_complete
        other = [dict(self.record(), path=['items', 'other', 'effects', 0]), dict(self.record(), after={'condition': 'x', 'text': 'y'}),
                 {'path': ['perks', 'p', 'description'], 'before': 'a', 'after': 'b', 'reason': 'r'}, None]
        steps = {'retained': lambda new, old: pm.attach_retained_statz(new, old, 'HTTP 403', 'now'),
                 'discontinued': lambda new, old: pm.attach_discontinued_statz(new, old, '1.18', 'now')}
        for name, attach in steps.items():
            for effect, log in ((self.SPLIT, None), (self.SPLIT, [self.record()]), (self.JOINED, other + [self.record()]), (self.JOINED, None)):
                saved = valid_complete()
                saved.update(perks={}, items={'dawnstar': {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(effect)]}})
                for key in ('pairs', 'pairs_meta', 'pool_ratio', 'pool_note', 'matchup_note', 'image_index'):
                    saved.setdefault(key, None)
                if log:
                    saved['text_normalization_repairs'] = copy.deepcopy(log)
                new = copy.deepcopy(saved)
                new.pop('text_normalization_repairs', None)
                new.update(items={}, errors=[])
                with tempfile.TemporaryDirectory() as folder, mock.patch.object(pm, 'DATA_DIR', Path(folder)), \
                        mock.patch.object(pm, 'LATEST_BUNDLE', Path(folder) / 'latest_bundle.json'):
                    (Path(folder) / 'last_successful_gold.json').write_text(json.dumps(saved), encoding='utf8')
                    old = pm.retained_statz_bundle('gold')
                before = copy.deepcopy(old)
                attach(new, old)
                self.assertEqual(before, old)
                expected = [] if effect is self.JOINED and not log else [self.record()]
                for _ in range(2):
                    self.assertEqual(self.JOINED, self.source_effect(new), name)
                    self.assertEqual(expected, new.get('text_normalization_repairs', []), name)
                    new = json.loads(json.dumps(pm.review_saved_sources(new)))

    def restored(self, effect, log, **originals):
        """The source text after `originals` were put back into an effect, and the repairs then on record."""
        b = self.saved(effect)
        b['text_normalization_repairs'] = copy.deepcopy(log)
        b['corrections'] = [{'path': self.PATH + [field], 'original': value} for field, value in originals.items()]
        out = pm.source_records_before_review(b)
        got = self.source_effect(out)
        return (got['condition'], got['text']), out['text_normalization_repairs']

    def test_a_restored_value_that_is_not_a_recorded_half_stays_as_it_was_recorded(self):
        """Precheck of 58df5c9: a restored condition took a phrase from the log ("For every 10% Missing Health Immobilizing
        Heroes:"), and a whole condition beside a text with its own heading became "On Restriction:"."""
        condition, text = self.JOINED['condition'], self.JOINED['text']
        dashing = dict(self.record(), before={'condition': 'On', 'text': 'Dashing:\n' + text}, after={'condition': 'On Dashing:', 'text': text})
        health, heading = 'For every 10% Missing Health', 'Restriction:\n• Different.'
        for log in ([self.record()], [self.record(), dashing], [dashing, self.record()]):
            for originals, expected in (({'condition': health}, (health, text)), ({'text': heading}, (condition, heading)),
                                        ({'condition': condition, 'text': heading}, (condition, heading)),
                                        ({'condition': 'When', 'text': text}, ('When', text)),
                                        ({'text': '• Different.'}, (condition, '• Different.'))):
                self.assertEqual((expected, log), self.restored(self.JOINED, log, **originals), originals)
        # A split that is still there: the restored value meets the other half as it was read, under the card reader's rule.
        for originals, expected in (({'text': 'Other:\n• Different.'}, ('On Other:', '• Different.')),
                                    ({'condition': 'When'}, ('When Immobilizing Heroes:', text)),
                                    ({'text': '• Different.'}, ('On', '• Different.'))):
            for log in ([], [self.record()]):
                self.assertEqual(expected, self.restored(self.SPLIT, log, **originals)[0], originals)

    def test_a_restored_half_is_left_as_recorded_without_a_repair_record(self):
        """The same data describes a heading that a review wrote, so only a repair record may join it."""
        for field in ('condition', 'text'):
            effect = dict(self.SPLIT, **{field: self.JOINED[field]})
            self.assertEqual(((effect['condition'], effect['text']), []), self.restored(self.SPLIT, [], **{field: self.JOINED[field]}))

    def test_a_heading_that_a_withdrawn_review_added_leaves_no_words_behind(self):
        """Also when the reviewed copy was published in between, and for an item kept from an earlier collection."""
        card = dict(self.SPLIT, condition='For every 10% Missing Health', text='• Gain 30%.')
        def reviewed(b, official):
            effect = b['items']['dawnstar']['effects'][0]
            b['corrections'] = [{'path': self.PATH + ['text'], 'original': effect['text']}] if packet else []
            if packet:
                effect['text'] = 'While Shielded:\n' + effect['text']
        b = self.saved(card)
        b.update(pred_game_data={'heroes': {'narbash': {}}}, generated_at='2026-12-28T18:28:00+00:00')
        with mock.patch.object(pm, 'bundle_is_publishable', return_value=True), mock.patch.object(pm, 'apply_pred_game_data'), \
                mock.patch.object(pm, 'enrich_bundle', side_effect=reviewed), mock.patch.object(pm.patch_support, 'apply'):
            for packet in (True, True, False, False):
                b['tool_version'] = 'older'
                b = json.loads(json.dumps(pm.review_saved_sources(b)))
                effect = self.source_effect(b)
                heading = 'While Shielded:\n' if packet else ''
                self.assertEqual((card['condition'], heading + card['text']), (effect['condition'], effect['text']))
                source = self.source_effect(pm.source_records_before_review(b))
                self.assertEqual((card['condition'], card['text']), (source['condition'], source['text']))

    def test_a_full_replay_restores_into_the_text_as_it_was_read(self):
        b = self.saved(self.SPLIT)
        b.update(pred_game_data={'heroes': {'narbash': {}}}, generated_at='2026-12-28T18:28:00+00:00', tool_version='older',
                 corrections=[{'path': self.PATH + ['text'], 'original': 'Other:\n• Different.'}])
        with mock.patch.object(pm, 'bundle_is_publishable', return_value=True), mock.patch.object(pm, 'apply_pred_game_data'), \
                mock.patch.object(pm, 'enrich_bundle'), mock.patch.object(pm.patch_support, 'apply'):
            effect = self.source_effect(pm.review_saved_sources(b))
        self.assertEqual(('On Other:', '• Different.'), (effect['condition'], effect['text']))

    def test_two_repairs_that_disagree_settle_nothing(self):
        text = self.JOINED['text']
        dashing = dict(self.record(), before={'condition': 'On', 'text': 'Dashing:\n' + text}, after={'condition': 'On Dashing:', 'text': text})
        self.assertEqual((('On', text), [self.record(), dashing]), self.restored(self.JOINED, [self.record(), dashing], condition='On'))

    def test_only_a_complete_and_true_record_changes_text_or_follows_an_item(self):
        condition, text = self.JOINED['condition'], self.JOINED['text']
        without = lambda field: {k: v for k, v in self.record().items() if k != field}
        unsound = [without('after'), dict(self.record(), after=None), without('before'), without('path'), None, 'text',
                   dict(self.record(), path=self.PATH[:3] + [False]), dict(self.record(), path=self.PATH[:3] + [0.0]),
                   dict(self.record(), before={'condition': 'Never', 'text': self.SPLIT['text']}),
                   dict(self.record(), before={'condition': 'On'}), dict(self.record(), after={'condition': condition})]
        for entry in unsound:
            self.assertEqual((('On', text), [entry]), self.restored(self.JOINED, [entry], condition='On'), entry)
            old, new = self.saved(self.JOINED), self.saved(self.JOINED)
            old['text_normalization_repairs'] = [entry]
            pm.carry_text_repairs(new, old, 'items', 'dawnstar')
            self.assertNotIn('text_normalization_repairs', new, entry)
        # A sound record changes nothing where no source value was put back.
        self.assertEqual((('On', text), [self.record()]), self.restored(dict(self.JOINED, condition='On'), [self.record()]))

    def test_a_restored_half_is_joined_when_a_damaged_row_empties_the_log(self):
        for effect in (self.SPLIT, self.JOINED):
            for field in ('condition', 'text'):
                b = self.saved(effect, True)
                b['corrections'] = [{'path': self.PATH + [field], 'original': self.SPLIT[field]}, {'path': ['text_normalization_repairs'], 'original': []}]
                self.assertEqual(self.JOINED, self.source_effect(pm.source_records_before_review(b)))

    def test_a_whole_condition_survives_a_review_that_corrected_both_fields_and_was_withdrawn(self):
        """The packet put the split wording in both fields. Those words are the packet's, so they are shown as written.
        The card's own text has a separate heading and has to come back unchanged."""
        card = {'name': 'Fx', 'active': False, 'cooldown': None, 'condition': 'On Immobilizing Heroes:', 'text': 'Restriction:\n• Gain 30%.'}
        def reviewed(b, official):
            values = {'condition': self.SPLIT['condition'], 'text': 'Immobilizing Heroes:\n• New.'} if packet else {}
            effect = b['items']['dawnstar']['effects'][0]
            b['corrections'] = [{'path': self.PATH + [field], 'original': effect[field]} for field in values]
            effect.update(values)
        b, seen = self.saved(card), []
        b.update(pred_game_data={'heroes': {'narbash': {}}}, generated_at='2026-12-28T18:28:00+00:00')
        with mock.patch.object(pm, 'bundle_is_publishable', return_value=True), mock.patch.object(pm, 'apply_pred_game_data'), \
                mock.patch.object(pm, 'enrich_bundle', side_effect=reviewed), mock.patch.object(pm.patch_support, 'apply'):
            for packet in (True, False, False):
                b['tool_version'] = 'older'
                b = json.loads(json.dumps(pm.review_saved_sources(b)))
                effect = self.source_effect(b)
                seen.append((effect['condition'], effect['text'], len(b.get('text_normalization_repairs', []))))
        self.assertEqual([('On', 'Immobilizing Heroes:\n• New.', 0)] + [(card['condition'], card['text'], 0)] * 2, seen)

    def test_the_repair_record_that_fits_the_restored_text_is_used(self):
        """The card changed after an earlier repair, and a correction still holds the earlier text."""
        later = dict(self.SPLIT, text='Immobilizing Heroes:\n• A later text.')
        for effect in (later, self.JOINED):
            for original in (self.SPLIT, self.JOINED) if effect is self.JOINED else (self.SPLIT,):
                b = self.saved(effect, True)
                b['corrections'] = [{'path': self.PATH + ['text'], 'original': original['text']}]
                self.assertEqual(self.JOINED, self.source_effect(pm.source_records_before_review(b)))

    def test_the_same_repair_with_another_reason_is_not_recorded_twice(self):
        b = self.saved(self.SPLIT, True)
        b['text_normalization_repairs'][0]['reason'] = 'An earlier wording.'
        self.assertEqual(1, len(pm.review_saved_sources(b)['text_normalization_repairs']))
        del b['text_normalization_repairs'][0]['reason']                # no explanation at all: the full record is added
        self.assertEqual(self.record(), pm.review_saved_sources(b)['text_normalization_repairs'][1])

    def test_a_record_that_does_not_describe_a_real_join_restores_nothing(self):
        wrong = self.record()
        wrong['after'] = {'condition': self.JOINED['condition'], 'text': '• Something else.'}
        for log in ([wrong], [dict(self.record(), path=['items', 'other', 'effects', 0])], [None], {'x': 1}, True, None):
            b = self.saved(dict(self.JOINED, condition='On'))       # the phrase is missing and no valid record holds it
            b['text_normalization_repairs'] = log
            self.assertEqual([dict(self.JOINED, condition='On')], pm.source_records_before_review(b)['items']['dawnstar']['effects'])

    def test_damaged_audit_records_never_stop_a_repair(self):
        damaged = [(key, value) for key in ('corrections', 'mechanics_resolutions') for value in ([None], [{'prior_source_check': None}], {'x': 1})]
        damaged += [('text_normalization_repairs', value) for value in ([None], [None, {'path': None}], {'x': 1}, True, None, 'text')]
        for key, value in damaged:
            b = self.saved(self.SPLIT)
            b[key] = value
            b['perks'] = {'x': {'description': pm.clean_text(pm.pred_markup('<AbilityPowerText>Ability Damage</>', legacy_damage_labels=True)),
                                'pred_raw': {'description': '<AbilityPowerText>Ability Damage</>'}}, 'broken': None}
            b['items'].update(broken=None, half={'effects': None, 'pred_raw': None}, raw={'effects': [None, {'name': 'A'}], 'pred_raw': {'effects': [None]}})
            before = copy.deepcopy(b)
            out = pm.review_saved_sources(b)
            self.assertEqual(before, b)
            self.assertEqual(self.JOINED, self.source_effect(out), (key, value))
            self.assertEqual('Ability Damage', out['perks']['x']['description'])
            self.assertIn(self.record(), out['text_normalization_repairs'])
            kept = value if key == 'text_normalization_repairs' and isinstance(value, list) else []
            self.assertEqual(len(kept) + 2, len(out['text_normalization_repairs']))   # earlier rows stay

    def test_a_name_pred_gg_lists_twice_still_unwinds_to_the_source_record(self):
        """Pred.gg's second row for a name wraps the first one. One layer taken off left Pred.gg text as the source,
        and every replay added a layer."""
        b = self.saved(self.SPLIT)
        b['perks'] = {}
        row = {'data': {'displayName': 'Dawnstar', 'version': {'id': '1'}, 'stats': [], 'totalPrice': 1, 'effects': []}}
        b['pred_game_data'] = {'cohort': {'versions': ['1']}, 'heroes': {}, 'items': {}, 'perks': {},
                               'items_catalog': {'rows': [row, copy.deepcopy(row)]}}
        for _ in range(3):
            pm.apply_pred_game_data(b)
            self.assertIn('previous_source', b['items']['dawnstar']['previous_source'])
            b = pm.source_records_before_review(b)
            self.assertEqual({'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [self.JOINED]}, b['items']['dawnstar'])
        for source, left in (({'description': 'Statz text'}, {'p': {'description': 'Statz text'}}), ({}, {})):
            b['perks'] = {'p': {'description': 'B', 'previous_source': {'description': 'A', 'previous_source': source}}}
            self.assertEqual(left, pm.source_records_before_review(b)['perks'])

    def test_a_recorded_path_that_is_not_there_restores_nothing(self):
        b = self.saved(self.JOINED)
        b['corrections'] = [{'path': ['items', 'dawnstar', 'effects', 7], 'original': {}}, {'path': [], 'original': 'x'}]
        self.assertEqual([self.JOINED], pm.source_records_before_review(b)['items']['dawnstar']['effects'])

    def test_the_full_review_replay_repairs_before_it_reviews(self):
        split = {'name': 'Dawnstar', 'source': 'statz.gg items page', 'effects': [copy.deepcopy(self.SPLIT)]}
        for item in (split, {'name': 'Dawnstar', 'source': 'pred.gg', 'effects': [], 'previous_source': split}):
            b = bundle()
            b.update(items={'dawnstar': copy.deepcopy(item)}, pred_game_data={'heroes': {'narbash': {}}},
                     generated_at='2026-12-28T18:28:00+00:00', tool_version='older')
            before, seen = copy.deepcopy(b), []
            with mock.patch.object(pm, 'bundle_is_publishable', return_value=True), \
                    mock.patch.object(pm, 'enrich_bundle', side_effect=lambda x, official: seen.append(copy.deepcopy(x['items']))), \
                    mock.patch.object(pm, 'apply_pred_game_data'), mock.patch.object(patch_support, 'apply'):
                out = pm.review_saved_sources(b)
            self.assertIn('saved_source_review', out)   # the full replay ran, not the build-only one
            self.assertEqual([self.JOINED], seen[0]['dawnstar']['effects'])
            self.assertEqual(before, b)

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
