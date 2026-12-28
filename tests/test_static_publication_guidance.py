"""Freshness Phase 2b (2.44.0): a merged review reaches the site at the next publication, not the next collection.

Before, publication re-applied the full reviewed packet (grades included) only when the bundle's tool version differed,
and a build-only replay returned early, so a review PR that changed grades was invisible until the next collection
(12-24 h, longer when the PC collector was off). Observations in fixtures are synthetic."""
import copy, json, unittest
from unittest.mock import patch
import static_publish as p
from test_static_independent_sources import partial

VERSION = p.base.VERSION


def collected(**extra):
    b = partial()
    b.update(tool_version=VERSION, guidance={'builds': [], 'meta_review': {'entries': ['as collected']}})
    b['pred_game_data']['heroes'] = {'unit-test-fixture': {}}
    b.update(extra)
    return b


class Unreadable:
    """Pred.gg pages that can't be read: no page is recorded."""
    records = []

    def get(self, url, ttl=0):
        raise ValueError('Pred.gg could not be read')


def unread(**extra):
    """A saved bundle whose Pred.gg game-data collection failed outright, with the record the collector itself writes."""
    b = collected(guidance_fingerprint='an-older-packet', collector={'host': 'windows', 'tool_version': '2.59.0'})
    del b['pred_game_data'], b['sources']['pred_game_data']
    b['scoped_statistics'] = {'source': 'Pred.gg', 'status': 'failed', 'roles': {}, 'hero_wide': {}, 'rows': [], 'records': [], 'errors': [], 'seconds': 0.5}
    b['sources']['pred_scoped'] = {'url': 'https://pred.gg/heroes', 'status': 'failed', 'fetched_at': None, 'secs': 0.5}
    b['heroes']['unit-test-fixture'].update(roles_order=['jungle'], role_evidence={'jungle': 'statz.gg role sample'})
    p.base.attach_pred_game_data(b, pages=Unreadable())
    b.update(extra)
    return json.loads(json.dumps(b))   # as saved


GONE = object()


def changed(b, path, value):
    b = copy.deepcopy(b)
    parent = b
    for key in path[:-1]:
        parent = parent[key]
    if value is GONE:
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    return b


def enrich(out, official):
    out['guidance'] = {'builds': ['reviewed'], 'meta_review': {'entries': ['rechecked']}}


class PublicationGuidance(unittest.TestCase):
    def test_a_changed_packet_is_applied_at_publication_even_on_the_same_version(self):
        b = collected(guidance_fingerprint='an-older-packet')
        original = copy.deepcopy(b)
        with patch.object(p.base, 'enrich_bundle', side_effect=enrich), patch.object(p.base, 'apply_pred_game_data'):
            r = p.base.review_saved_sources(b)
        self.assertEqual(b, original)                                          # the input is never changed
        self.assertEqual(r['guidance']['meta_review']['entries'], ['rechecked'])  # grades, not only builds
        self.assertEqual(r['guidance_fingerprint'], p.base.guidance_fingerprint())
        for key in ('generated_at', 'sources', 'tier_list', 'errors'):
            self.assertEqual(r[key], b[key], key)                              # no source or sample date changes
        self.assertIs(p.base.review_saved_sources(r), r)                       # applied once

    def test_grades_are_applied_when_pred_gg_could_not_be_read_at_all(self):
        # 27 Dec 2026: Pred.gg was unreadable and the Windows collector still carried the previous packet, so each publication
        # applied PR 281's build plans but not its 1.19 grades, on every rank.
        b = unread()
        original = copy.deepcopy(b)
        with patch.object(p.base, 'enrich_bundle', side_effect=enrich), patch.object(p.base, 'apply_pred_game_data') as pred:
            r = p.base.review_saved_sources(b)
            pred.assert_not_called()                                           # there is no Pred.gg record to apply
        self.assertEqual(b, original)
        self.assertEqual(r['guidance']['meta_review']['entries'], ['rechecked'])
        self.assertEqual(r['guidance_fingerprint'], p.base.guidance_fingerprint())
        for key in ('generated_at', 'sources', 'tier_list', 'errors', 'pred_game_data'):
            self.assertEqual(r[key], b[key], key)
        self.assertIs(p.base.review_saved_sources(r), r)

    # The cases below are the list settled on PR 288 (28 Dec 2026) after three rules each missed one. The letters are the rows of
    # Codex's diagnosis. Every case changes one thing in a bundle the collector itself wrote.
    def refused(self, cases):
        for name, b in cases:
            with self.subTest(name), patch.object(p.base, 'enrich_bundle') as e:
                self.assertIs(p.base.pred_read_nothing(b), False)
                # Kits in the record keep main's route; damaged errors or sources stop at other gates.
                kits = isinstance(b.get('pred_game_data'), dict) and b['pred_game_data'].get('heroes')
                if not kits and isinstance(b.get('errors'), list) and all(isinstance(x, dict) for x in b['errors']) and b.get('sources'):
                    p.base.review_saved_sources(b)
                    e.assert_not_called()

    def test_genuine_failures_are_accepted(self):
        b = unread()
        self.assertIs(p.base.pred_read_nothing(b), True)
        self.assertEqual(set(b['pred_game_data']['coverage']) - {'expected_heroes', 'expected_roles'},
                         {'hero_kits', 'item_definitions', 'perks', 'overview', 'items', 'counters', 'catalog_items', 'kept_from_previous'})
        slow = changed(changed(b, ('pred_game_data', 'seconds'), 123.45), ('sources', 'pred_game_data', 'secs'), 123.45)
        quiet = copy.deepcopy(b)
        quiet['pred_game_data']['errors'][0]['detail'] = ''
        next(e for e in quiet['errors'] if e['source'] == 'Pred.gg game data')['detail'] = ''
        older = changed(b, ('pred_game_data', 'coverage', 'kept_from_previous'), GONE)
        grown = copy.deepcopy(b)
        grown['heroes']['added-later'] = {'roles_order': ['carry', 'support'], 'abilities': [], 'official_kit': {}}   # from the official notes
        grown['heroes']['unit-test-fixture']['roles_order'].append('carry')
        grown['heroes']['unit-test-fixture']['role_evidence']['carry'] = 'Reviewed planning role (1.19); active'
        warned = copy.deepcopy(b)
        warned['errors'].append({'source': 'Pred.gg API', 'severity': 'warning', 'detail': 'token expires soon'})
        tables = changed(b, ('scoped_statistics',), {'source': 'Pred.gg', 'errors': [], 'seconds': 0.5, 'status': 'failed', 'method': 'page_table', 'cohort_confirmed': False, 'rows': [], 'records': [],
                                                    'hero_wide': {}, 'roles': {'carry': {'status': 'failed', 'url': 'x', 'error': 'x'}}})
        tables['sources']['pred_scoped']['method'] = 'page_table'
        for name, good in (('slow', slow), ('no detail', quiet), ('nine keys, no collector', changed(older, ('collector',), GONE)),
                           ('ten keys, no collector', changed(b, ('collector',), GONE)),
                           ('nine keys, 2.52.0', changed(older, ('collector', 'tool_version'), '2.52.0')),
                           ('ten keys, 2.52.1', changed(b, ('collector', 'tool_version'), '2.52.1')),
                           ('heroes added by a replay', grown), ('another warning', warned), ('tables unreadable too', tables),
                           ('other data retained', dict(b, retained_sources={'statz': {}}, collector=dict(b['collector'], retained_from={'statz': 'windows'}))),
                           ('packet citation', dict(b, loadout_catalog={'source': 'https://pred.gg/eternals'}))):
            with self.subTest(name):
                self.assertIs(p.base.pred_read_nothing(good), True)

    def test_a_record_that_differs_from_the_collectors_is_refused(self):   # A, B, C
        b = unread()
        record, wrong = b['pred_game_data'], (GONE, None, False, True, 0, 1, 0.5, -1, '', 'x', [], ['x'], {}, {'x': 1})
        same = lambda x, y: x is not GONE and json.dumps(x) == json.dumps(y)
        cases = [('record ' + repr(v), changed(b, ('pred_game_data',), v)) for v in wrong]
        for key, value in record.items():
            for v in wrong:
                if not same(v, value):
                    cases.append((key + ' ' + repr(v), changed(b, ('pred_game_data', key), v)))
        for key in record['coverage']:
            for v in wrong + (0.0, 10**6):
                if same(v, record['coverage'][key]):
                    continue
                cases.append(('coverage ' + key + ' ' + repr(v), changed(b, ('pred_game_data', 'coverage', key), v)))
        for status in ('partial', 'ok', 'retained', 'Failed', 'failed '):
            cases.append(('status ' + status, changed(b, ('pred_game_data', 'status'), status)))
        for key in ('cohort', 'not_on_roster', 'items_catalog', 'eternals_catalog', 'assets', 'field_protections', 'inactive_item_slugs',
                    'counts_note', 'attempted_at', 'a_field_added_later'):
            cases += [('extra ' + key + ' ' + repr(v), changed(b, ('pred_game_data', key), v)) for v in (None, [], {}, ['x'])]
        cases += [('extra coverage ' + repr(k), changed(b, ('pred_game_data', 'coverage', k), 0)) for k in ('later', 'expected_later', 5)]
        for key in ('source', 'severity', 'detail', 'extra'):   # the bundle's copy changes with it, so only the record is wrong
            for v in (GONE, None, 0, ['x'], {'x': 1}) + (('warning',) if key != 'detail' else ()):
                if key == 'extra' and v is GONE:
                    continue
                c = changed(b, ('pred_game_data', 'errors', 0, key), v)
                c['errors'][-1] = copy.deepcopy(c['pred_game_data']['errors'][0])
                cases.append(('error ' + key + ' ' + repr(v), c))
        cases.append(('two errors', changed(b, ('pred_game_data', 'errors'), record['errors'] * 2)))
        for v in (-1, 0, 5, 0.001, True, None, '0', float('nan'), float('inf')):
            cases.append(('both clocks ' + repr(v), changed(changed(b, ('pred_game_data', 'seconds'), v), ('sources', 'pred_game_data', 'secs'), v)))
        cases += [('nine keys, 2.59.0', changed(b, ('pred_game_data', 'coverage', 'kept_from_previous'), GONE)),
                  ('ten keys, 2.52.0', changed(b, ('collector', 'tool_version'), '2.52.0'))]
        self.refused(cases)

    def test_a_bundle_that_disagrees_with_the_record_is_refused(self):   # S, E, R, T
        b = unread()
        game, wrong = ('sources', 'pred_game_data'), (GONE, None, False, [], {}, '', 'x', 5)
        cases = [('source ' + repr(v), changed(b, game, v)) for v in wrong]
        for key in ('status', 'url', 'secs', 'fetched_at'):
            cases += [('source ' + key + ' ' + repr(v), changed(b, game + (key,), v)) for v in wrong if not (key == 'fetched_at' and v is None)]
        cases += [('source ok', changed(b, game + ('status',), 'ok')), ('source dated', changed(b, game + ('fetched_at',), '2026-12-27T00:00:00Z')),
                  ('source retained', changed(b, game + ('attempted_at',), None)), ('no sources', dict(b, sources={}))]
        mine, others = b['errors'][-1], b['errors'][:-1]
        self.assertEqual(mine, b['pred_game_data']['errors'][0])
        self.assertTrue(others)                                                # an unrelated error stays, so only this one is missing
        cases += [('errors ' + repr(v)[:40], dict(b, errors=v)) for v in (None, {}, [], others, others + [mine, mine], others + [dict(mine, detail='x')],
                  others + [mine, dict(mine, detail='x')], others + [dict(mine, severity='warning')], others + [dict(mine, more=1)], b['errors'] + [None], b['errors'] + ['x'])]
        cases += [('retained ' + repr(v), dict(b, retained_sources={'pred': v})) for v in (None, {}, {'mechanics_fetched_at': 'x'})]
        cases += [('retained is ' + repr(v), dict(b, retained_sources=v)) for v in (None, False, [], 'x')]
        cases += [('retained from ' + repr(v), changed(b, ('collector', 'retained_from'), v)) for v in (None, False, [], 'x')]
        cases += [(key + ' null', dict(b, **{key: None})) for key in ('collector', 'corrections', 'mechanics_resolutions', 'loadout_catalog')]
        cases += [('scoped clock ' + repr(v), changed(b, ('scoped_statistics', 'seconds'), v)) for v in (GONE, None, 0, 0.6, '0.5')]
        cases += [('scoped source clock ' + repr(v), changed(b, ('sources', 'pred_scoped', 'secs'), v)) for v in (GONE, None, 0, 0.6)]
        cases += [('scoped clocks %r %r' % (x, y), changed(changed(b, ('scoped_statistics', 'seconds'), x), ('sources', 'pred_scoped', 'secs'), y)) for x, y in ((5, 5), (5.0, 5), (5, 5.0))]
        cases += [('scoped method', changed(b, ('scoped_statistics', 'method'), 'page_table')), ('source method', changed(b, ('sources', 'pred_scoped', 'method'), 'page_table'))]
        cases += [('retained from', changed(b, ('collector', 'retained_from'), {'pred': 'windows'}))]
        hero = next(iter(b['heroes']))
        for key in ('pred_source', 'pred_image_url', 'pred_attributes', 'pred_main_attributes', 'previous_abilities', 'previous_classes'):
            cases += [('hero ' + key + ' ' + repr(v), changed(b, ('heroes', hero, key), v)) for v in (None, ['x'])]
        for key in ('pred_raw', 'pred_source', 'previous_source'):
            cases.append(('ability ' + key, changed(b, ('heroes', hero, 'abilities'), [{'key': 'Q', key: {}}])))
            cases += [(kind + ' ' + key, dict(b, **{kind: {'x': {'name': 'x', key: {}}}})) for kind in ('items', 'perks')]
        cases += [('item from Pred.gg', dict(b, items={'x': {'source': 'Pred.gg \u00b7 official fields take priority'}})),
                  ('perk from Pred.gg', dict(b, perks={'x': {'source': 'Pred.gg \u00b7 official review takes priority'}})),
                  ('fetched eternals', dict(b, loadout_catalog={'source': 'https://pred.gg/eternals?version=169'}))]
        cases += [('item available ' + repr(v), dict(b, items={'x': {'available_current_patch': v}})) for v in (True, False)]
        cases += [(kind + ' ' + key, dict(b, **{kind: [{'id': 'x', key: {}}]})) for kind in ('corrections', 'mechanics_resolutions')
                  for key in ('pred_source_check', 'prior_source_check')]
        # A hero or role that no later replay could have added means the record isn't this bundle's.
        cases += [('unexplained hero', changed(b, ('heroes', 'x'), {'roles_order': [], 'abilities': []})),
                  ('unexplained role', changed(b, ('heroes', hero, 'roles_order'), ['jungle', 'carry']))]
        for key in ('source', 'rows', 'records', 'errors', 'hero_wide', 'roles'):
            cases += [('scoped ' + key + ' ' + repr(v), changed(b, ('scoped_statistics', key), v)) for v in (GONE, None, 0, 'x')]
        cases += [('scoped address ' + repr(v), changed(b, ('sources', 'pred_scoped', 'url'), v)) for v in (GONE, None, 'https://pred.gg')]
        for status in ('ok', 'partial', 'retained', 'unconfirmed', None):
            cases += [('scoped ' + str(status), changed(b, ('scoped_statistics', 'status'), status)),
                      ('scoped source ' + str(status), changed(b, ('sources', 'pred_scoped', 'status'), status))]
        cases += [('scoped source dated', changed(b, ('sources', 'pred_scoped', 'fetched_at'), '2026-12-27T00:00:00Z'))]
        cases += [('scoped ' + k, changed(b, ('scoped_statistics', k), v)) for k, v in (('rows', [{}]), ('records', [{}]), ('hero_wide', {'x': {}}),
                  ('not_on_roster', {'x': 'X'}), ('version_id', '169'), ('versions', ['169']), ('patch', '1.19'), ('cohort_confirmed', True),
                  ('roles', {'carry': {'status': 'ok'}}), ('roles', {'carry': {'status': 'failed', 'rows': [{}]}}), ('roles', {'carry': None}))]
        cases += [('no scoped statistics', changed(b, ('scoped_statistics',), GONE)), ('no scoped source', changed(b, ('sources', 'pred_scoped'), GONE))]
        self.refused(cases)

    def test_the_overlay_is_skipped_by_the_saved_bundle_not_the_enriched_one(self):
        def adds_a_hero(out, official):
            enrich(out, official)
            out['heroes']['added-now'] = {'roles_order': ['carry']}
            out['perks'] = {'x': {'source': 'Pred.gg \u00b7 cited by the packet'}}
        with patch.object(p.base, 'enrich_bundle', side_effect=adds_a_hero), patch.object(p.base, 'apply_pred_game_data') as pred:
            p.base.full_review_replay(unread())
            pred.assert_not_called()
            p.base.full_review_replay(collected(guidance_fingerprint='an-older-packet'))   # a bundle with kits keeps its Pred.gg pass
            pred.assert_called_once()

    def test_an_unchanged_packet_on_the_same_version_is_left_alone(self):
        b = collected(guidance_fingerprint=p.base.guidance_fingerprint())
        with patch.object(p.base, 'enrich_bundle') as e:
            self.assertIs(p.base.review_saved_sources(b), b)
            e.assert_not_called()

    def test_the_fingerprint_covers_the_packet_and_its_supplement(self):
        first = p.base.guidance_fingerprint()
        self.assertRegex(first, r'^[0-9a-f]{16}$')
        with patch.object(p.base, 'guidance_packet_path', return_value=p.base.TOOL_DIR / 'free_hosting.json'):
            self.assertNotEqual(p.base.guidance_fingerprint(), first)


    def test_repeated_replays_never_duplicate_enrichment_notices(self):
        # Each full replay re-created three enrichment notices without removing the previous ones (7 -> 10 -> 13 on the
        # live Paragon+ bundle on 2 Oct). A replay now drops them before re-enriching.
        def enrich_with_notice(out, official):
            out['guidance'] = {'builds': []}
            out.setdefault('errors', []).append({'source': 'Statz build definitions', 'severity': 'warning', 'detail': 'missing descriptions'})
        b = collected(guidance_fingerprint='an-older-packet')
        with patch.object(p.base, 'enrich_bundle', side_effect=enrich_with_notice), patch.object(p.base, 'apply_pred_game_data'):
            once = p.base.full_review_replay(b)
            twice = p.base.full_review_replay(once)
        count = lambda x: sum(e.get('source') == 'Statz build definitions' for e in x['errors'])
        self.assertEqual((count(once), count(twice)), (1, 1))
        self.assertEqual([e for e in twice['errors'] if e.get('source') != 'Statz build definitions'],
                         [e for e in b['errors'] if e.get('source') != 'Statz build definitions'])

    def test_unwinding_skips_a_correction_on_a_record_the_review_added(self):
        # Live Gold+ on 2 Oct: the official 1.17 fallback perk Peal has no source record (previous_source None), so the
        # unwind removed it and then failed restoring its correction ("KeyError: 'peal'"), and the replay was skipped.
        b = collected()
        b['perks'] = {'peal': {'name': 'Peal', 'description': 'official text', 'previous_source': None}}
        b['corrections'] = [{'id': 'patch-1.17-perks-peal-description', 'path': ['perks', 'peal', 'description'], 'original': 'source text'}]
        unwound = p.base.source_records_before_review(b)
        self.assertNotIn('peal', unwound['perks'])

    def test_the_fingerprint_survives_publication_so_the_replay_runs_once(self):
        from shared_server import public_bundle
        self.assertEqual(public_bundle({'guidance_fingerprint': 'abc', 'settings': {'private': 1}}), {'guidance_fingerprint': 'abc'})

if __name__ == '__main__':
    unittest.main()
