"""Pred.gg page tables (16 Dec 2026, owner's choice "Build a reader with unchecked rank"; section 11c).

The fixtures are the first four rows of live /heroes pages captured 16 Dec 2026 from the Windows collector with its own
request (Gold+ carry, Gold+ all roles, Paragon+ carry), cut down; no network in these tests."""
import copy
import datetime as dt
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import predecessor_meta as pm

FIX = Path(__file__).resolve().parent / 'fixtures' / 'pred-pages'
NOW = dt.datetime(2026, 12, 16, 7, 0, tzinfo=dt.timezone.utc)


def page(name):
    return (FIX / ('heroes-' + name + '.html')).read_text(encoding='utf-8')


class PageTableTests(unittest.TestCase):
    def test_live_tables_and_stated_filters_parse(self):
        carry = pm.pred_page_table(page('gold-carry'))
        self.assertEqual((carry['version_id'], carry['version'], carry['modes'], carry['role']), ('172', '1.18.2', ['RANKED'], 'CARRY'))
        # The 16 Dec capture predates the corrected Gold+ request and omits Master.
        self.assertEqual(carry['ranks'], ['43', '44', '45', '46', '47', '48', '49', '50', '51', '53'])
        self.assertEqual([r['slug'] for r in carry['rows']], ['feng-mao', 'crunch', 'bayle', 'shinbi'])
        self.assertEqual(carry['rows'][2], {'slug': 'bayle', 'name': 'Bayle', 'winRate': 69.23, 'banRate': 0.55, 'pickRate': 0.03, 'matches': 13})
        every = pm.pred_page_table(page('gold-all'))
        self.assertIsNone(every['role']); self.assertEqual(every['rows'][0]['slug'], 'kaelen'); self.assertEqual(every['rows'][0]['matches'], 8596)
        paragon = pm.pred_page_table(page('para-carry'))
        self.assertEqual(paragon['ranks'], ['53']); self.assertEqual(paragon['rows'][0]['slug'], 'gideon')

    def test_changed_or_filtered_pages_fail_loudly(self):
        html = page('gold-carry')
        cases = {
            'headers': html.replace('>Matches<', '>Games<', 1),
            'minimum': html.replace('name="" value=""/>', 'name="" value="100"/>', 1),
            'version': html.replace('Current Version (1.18.2)', 'Version (1.18.2)', 1),
            'duplicate': html.replace('href="/heroes/crunch" aria-label="Crunch"', 'href="/heroes/feng-mao" aria-label="Feng Mao"', 1).replace('data-preview-label="">Crunch<', 'data-preview-label="">Feng Mao<', 1),
            'name': html.replace('aria-label="Bayle"', 'aria-label="Someone"', 1),
            'rate': html.replace('>69.23%<', '>69,23%<', 1),
            'no table': html[:html.index('<table')],
            'two tables': html + '<table></table>',
        }
        for label, bad in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                pm.pred_page_table(bad)

    def test_no_game_rows_read_as_no_sample(self):
        html = page('gold-carry').replace('>100.00%</div>', '>NaN%</div>', 1).replace('<!--[0-->3<!--]--></td></tr>', '<!--[0-->0<!--]--></td></tr>', 1)
        row = pm.pred_page_table(html)['rows'][0]
        self.assertIsNone(row['winRate']); self.assertEqual(row['matches'], 0)
        with self.assertRaises(ValueError):   # NaN with games is not a reading
            pm.pred_page_table(page('gold-carry').replace('>100.00%</div>', '>NaN%</div>', 1))


def table(role, rows, version='1.19', ranks=None):
    return {'version_id': '173', 'version': version, 'modes': ['RANKED'], 'role': role.upper() if role else None,
            'ranks': list(ranks or pm.PRED_PAGE_RANKS['brackets']['gold']), 'rows': rows}


ROSTER = {'aurora': 'Aurora', 'kaelen': 'Kaelen'}
ROWS = [{'slug': 'kaelen', 'name': 'Kaelen', 'winRate': 54.82, 'banRate': 67.09, 'pickRate': 20.27, 'matches': 8596},
        {'slug': 'aurora', 'name': 'Aurora', 'winRate': None, 'banRate': 1.0, 'pickRate': 0.0, 'matches': 0}]


def failed_bundle(version='1.19'):
    err = {'source': 'Pred.gg current-patch statistics', 'severity': 'error', 'detail': 'Pred.gg: no structured page responses found'}
    other = {'source': 'statz.gg tier list', 'severity': 'error', 'detail': 'unrelated'}
    return {'bracket': {'segment': 'gold', 'label': 'Gold+'},
            'official': {'status': 'verified', 'live': {'version': version, 'hotfixes': []}},
            'heroes': {s: {'display_name': n, 'roles_order': ['jungle', 'midlane']} for s, n in ROSTER.items()},
            'scoped_statistics': {'status': 'failed', 'errors': [err], 'records': []}, 'errors': [other, err], 'sources': {}}


def pages_for(tables):
    pages = Mock()
    def get(url, ttl=0, kind='payloads'):
        assert kind == 'table'
        role = dict(x.split('=') for x in url.split('?')[1].split('&')).get('role')
        t = tables(role.lower() if role else None)
        if isinstance(t, Exception): raise t
        return {'table': t, 'fetched_at': NOW.isoformat(), 'seconds': 0.2}
    pages.get.side_effect = get
    return pages


class AttachTests(unittest.TestCase):
    def test_tables_become_an_unconfirmed_sample_with_exact_wins(self):
        b = failed_bundle()
        out = pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: table(role, copy.deepcopy(ROWS))))
        self.assertEqual(out['status'], 'unconfirmed'); self.assertIs(b['scoped_statistics'], out)
        self.assertFalse(out['cohort_confirmed']); self.assertEqual(out['patch'], '1.19'); self.assertEqual(out['versions'], ['173'])
        self.assertEqual(out['bracket_label'], 'Gold+'); self.assertIn('rank unconfirmed', out['label'])
        row = out['roles']['jungle']['rows'][0]
        self.assertEqual((row['slug'], row['matches'], row['wonGames']), ('kaelen', 8596, 4712))
        self.assertAlmostEqual(row['shownWinRate'], 54.82); self.assertAlmostEqual(row['winRate'], 100 * 4712 / 8596)
        self.assertFalse(row['rank_confirmed']); self.assertIsNone(row['filter'])
        self.assertEqual(len(out['roles']['jungle']['rows']), 1)   # no games: no row, never a zero rate
        self.assertEqual(sorted({r['role'] for r in out['rows']}), ['jungle', 'midlane'])
        self.assertEqual(b['sources']['pred_scoped']['status'], 'unconfirmed')
        details = [e['detail'] for e in b['errors']]
        self.assertNotIn('Pred.gg: no structured page responses found', details); self.assertIn('unrelated', details)
        self.assertTrue(any(e['severity'] == 'warning' and 'rank filter is unconfirmed' in e['detail'] for e in b['errors']))
        # Never history: a page-table sample is not 'ok' and states no filter echo.
        with self.assertRaises(ValueError): pm.scoped_snapshot(b)

    def test_a_new_hero_not_on_the_roster_is_left_out_and_named(self):
        # Faith launched in 1.19 before Statz listed her. Pred.gg listing her must not fail every role.
        faith = {'slug': 'faith', 'name': 'Faith', 'winRate': 48.5, 'banRate': 3.0, 'pickRate': 9.0, 'matches': 200}
        b = failed_bundle()
        out = pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: table(role, copy.deepcopy(ROWS) + [dict(faith)])))
        self.assertEqual(out['status'], 'unconfirmed')
        self.assertEqual(out['not_on_roster'], {'faith': 'Faith'})
        self.assertNotIn('faith', {r['slug'] for r in out['rows']}); self.assertNotIn('faith', out['hero_wide'])
        self.assertEqual({r['slug'] for r in out['rows']}, {'kaelen'})
        warn = [e for e in b['errors'] if e['source'] == 'Pred.gg page table']
        self.assertEqual(len(warn), 1); self.assertEqual(warn[0]['severity'], 'warning'); self.assertIn('Faith', warn[0]['detail'])
        self.assertFalse(any(e['severity'] == 'error' and e['source'].startswith('Pred.gg page table') for e in b['errors']))
        # A malformed row is still a failed page, and a known hero with a different name still fails the join.
        for bad in ({**faith, 'slug': 'Faith!'}, {**faith, 'name': ' '}, {**ROWS[0], 'name': 'Someone'}):
            with self.subTest(bad=bad):
                b = failed_bundle()
                out = pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: table(role, [copy.deepcopy(ROWS[1]), dict(bad)] + ([] if bad['slug'] == 'kaelen' else [copy.deepcopy(ROWS[0])]))))
                self.assertEqual(out['status'], 'failed'); self.assertNotIn('not_on_roster', out)

    def test_ranked_requests_cover_each_bracket_through_paragon(self):
        first_ids = {'bronze': 37, 'silver': 40, 'gold': 43, 'platinum': 46, 'diamond': 49, 'master': 52, 'paragon': 53}
        for bracket, first in first_ids.items():
            with self.subTest(bracket=bracket):
                ranks = [str(i) for i in range(first, 54)]
                b = failed_bundle()
                b['bracket'] = {'segment': bracket, 'label': bracket.title() + '+'}
                pages = pages_for(lambda role: table(role, ROWS, ranks=ranks))
                out = pm.attach_pred_page_statistics(b, pages=pages)
                self.assertEqual(out['status'], 'unconfirmed')
                self.assertFalse(out['cohort_confirmed'])
                self.assertEqual(out['ranks'], ranks)
                self.assertEqual(out['bracket_label'], b['bracket']['label'])
                self.assertEqual(pages.get.call_count, 1 + len(pm.ROLES))
                for call, role in zip(pages.get.call_args_list, [None] + list(pm.ROLES)):
                    expected = {'gameMode': ['RANKED'], 'ranks': [','.join(ranks)]}
                    if role: expected['role'] = [role.upper()]
                    self.assertEqual(parse_qs(urlsplit(call.args[0]).query), expected)

    def test_master_rejects_an_older_patch_or_paragon_alone(self):
        for version, ranks, reason in [
            ('1.18.2', ['52', '53'], 'not the verified live patch 1.19'),
            ('1.19', ['53'], 'different mode, rank or role filter'),
        ]:
            with self.subTest(version=version, ranks=ranks):
                b = failed_bundle()
                b['bracket'] = {'segment': 'master', 'label': 'Master+'}
                pages = pages_for(lambda role: table(role, ROWS, version=version, ranks=ranks))
                out = pm.attach_pred_page_statistics(b, pages=pages)
                self.assertEqual(out['status'], 'failed')
                self.assertFalse(out['rows'])
                self.assertFalse(out['hero_wide'])
                self.assertTrue(any(reason in e['detail'] for e in out['errors']))

    def test_a_different_patch_rank_or_role_is_never_relabelled(self):
        old_gold = pm.pred_page_table(page('gold-carry'))['ranks']
        for label, make in {
            'older patch': lambda role: table(role, copy.deepcopy(ROWS), version='1.18.2'),
            'old Gold+ without Master': lambda role: table(role, ROWS, ranks=old_gold),
            'other rank': lambda role: table(role, copy.deepcopy(ROWS), ranks=['53']),
            'other role': lambda role: table('carry', copy.deepcopy(ROWS)),
            'empty': lambda role: table(role, []),
        }.items():
            with self.subTest(label):
                b = failed_bundle()
                out = pm.attach_pred_page_statistics(b, pages=pages_for(make))
                self.assertEqual(out['status'], 'failed'); self.assertFalse(out['rows'])
                self.assertTrue(any('no structured page responses' in e['detail'] for e in b['errors']))

    def test_a_failed_role_stays_failed_and_a_block_stops_the_reader(self):
        b = failed_bundle()
        out = pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: ValueError('boom') if role == 'midlane' else table(role, copy.deepcopy(ROWS))))
        self.assertEqual(out['status'], 'unconfirmed'); self.assertEqual(out['roles']['midlane']['status'], 'failed')
        self.assertEqual({r['role'] for r in out['rows']}, {'jungle'})
        b = failed_bundle(); calls = []
        def blocked(role):
            calls.append(role); return pm.SourceBlocked('HTTP 429') if role == 'jungle' else table(role, copy.deepcopy(ROWS))
        out = pm.attach_pred_page_statistics(b, pages=pages_for(blocked))
        self.assertEqual(calls, [None, 'jungle']); self.assertEqual(out['status'], 'failed')

    def test_runs_only_after_the_embedded_reader_found_no_data_and_only_for_known_ranks(self):
        b = failed_bundle(); b['scoped_statistics']['errors'][0]['detail'] = 'Pred.gg: zero hero statistic rows'
        pages = Mock(); self.assertIsNone(pm.attach_pred_page_statistics(b, pages=pages)); pages.get.assert_not_called()
        b = failed_bundle(); b['bracket']['segment'] = 'unknown'; pages = Mock()
        out = pm.attach_pred_page_statistics(b, pages=pages)
        self.assertEqual(out['status'], 'failed'); pages.get.assert_not_called()
        self.assertTrue(any('No Pred.gg rank IDs are known for unknown+' in e['detail'] for e in b['errors']))

    def test_page_cache_is_separate_and_api_routes_stay_closed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            fetch = Mock(return_value=(page('gold-carry'), 200, .1))
            pages = pm.PredPages(cache_dir=root, fetch=fetch)
            url = pm.pred_page_url('gold', 'carry')
            first = pages.get(url, ttl=0, kind='table'); second = pages.get(url, ttl=0, kind='table')
            self.assertEqual(first['table']['role'], 'CARRY'); self.assertIs(first, second); fetch.assert_called_once()
            with self.assertRaisesRegex(ValueError, 'public game pages only'):
                pages.get('https://pred.gg/gql', kind='table')


if __name__ == '__main__':
    unittest.main()
