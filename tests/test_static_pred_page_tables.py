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

    def test_every_structural_reader_reason_is_published_as_written(self):
        cases = {
            '<table></table><table></table>': 'Pred.gg page: more than one statistics table',
            '<table><tbody><tr><td><tr>': 'Pred.gg page: nested table row',
            '<table><thead><th><td>': 'Pred.gg page: nested table cell',
            '<table><tbody><tr><td><a href="/a"></a><a href="/b"></a>': 'Pred.gg page: two hero links in one row',
        }
        for html, reason in cases.items():
            with self.assertRaises(pm.PredPageError) as caught:
                pm.pred_page_table(html)
            self.assertEqual(pm.pred_page_failure(caught.exception), reason, html)
        many = '<table><tbody>' + '<tr><td>x</td></tr>' * (pm.PRED_PAGE_MAX_ROWS + 1) + '</tbody></table>'
        with self.assertRaises(pm.PredPageError) as caught:
            pm.pred_page_table(many)
        self.assertEqual(pm.pred_page_failure(caught.exception), 'Pred.gg page: too many table rows')

    def test_page_and_server_text_never_reaches_the_bundle(self):
        # Muse, PR #241 round 12: page text in an error message reached the published bundle's errors.
        marker = 'SECRET-PAGE-TEXT'
        html = page('gold-carry')
        for bad in (html.replace('>Matches<', '>' + marker + '<', 1), html.replace('Current Version (1.18.2)', 'Current Version (' + marker + ')', 1)):
            with self.assertRaises(pm.PredPageError) as caught:
                pm.pred_page_table(bad)
            self.assertNotIn(marker, str(caught.exception))
        def raising(role):
            if role is None: return pm.FetchError('HTTPError: HTTP Error 503: ' + marker + ' (for https://pred.gg/heroes)')
            if role == 'carry': return KeyError(marker)
            if role == 'jungle':   # urllib's own HTTPError: its code is a real status (an arbitrary .code attribute is not)
                import io, urllib.error
                return urllib.error.HTTPError('https://pred.gg/heroes', 502, marker, {}, io.BytesIO(marker.encode()))
            return table(role, copy.deepcopy(ROWS))
        b = failed_bundle()
        out = pm.attach_pred_page_statistics(b, pages=pages_for(raising))
        self.assertEqual(out['status'], 'unconfirmed')
        self.assertNotIn(marker, repr(b))
        details = {e['source']: e['detail'] for e in b['errors']}
        self.assertEqual(details['Pred.gg page table all roles'], 'FetchError (HTTPError): the page could not be fetched (details in the collection log)')
        self.assertEqual(details['Pred.gg page table carry'], 'KeyError: the page could not be read (details in the collection log)')
        self.assertEqual(details['Pred.gg page table jungle'], 'HTTPError: HTTP 502: the page could not be read (details in the collection log)')
        self.assertEqual(out['roles']['carry']['error'], details['Pred.gg page table carry'])
        # The reader's own reasons, with only validated values, are still published as written.
        b = failed_bundle()
        pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: table(role, copy.deepcopy(ROWS), version='1.18.2')))
        self.assertTrue(any(e['detail'].startswith('Pred.gg shows version 1.18.2, not the verified live patch 1.19') for e in b['errors']))

    def test_redacted_failures_keep_what_the_same_day_retry_reads(self):
        # Codex review of PR #261: a 503 or a dropped connection must still schedule the Windows same-day retry,
        # and an access stop or a pause must still never be retried.
        import static_publish as sp
        marker = 'SECRET-PAGE-TEXT'
        def attempt(error):
            b = failed_bundle()
            pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: error if role == 'carry' else table(role, copy.deepcopy(ROWS))))
            self.assertNotIn(marker, repr(b))
            return {'errors': [e for e in b['errors'] if e['source'].startswith('Pred.gg page table')]}
        url = 'https://pred.gg/heroes?role=CARRY'
        transient = [pm.FetchError('HTTP 503 for ' + url), pm.FetchError('URLError: <urlopen error ' + marker + '> (for ' + url + ')'),
                     pm.FetchError('TimeoutError: ' + marker + ' (for ' + url + ')'), pm.FetchError('RemoteDisconnected: ' + marker + ' (for ' + url + ')')]
        for error in transient:
            with self.subTest(str(error)[:30]):
                self.assertTrue(sp.pred_retryable(attempt(error)))
        for error in (pm.SourceBlocked('HTTP 429 from ' + url + ' - the site is rate-limiting or blocking requests; stopping.'),
                      pm.FetchError('Pred.gg collection paused: ' + marker + ' No request was sent.'),
                      pm.FetchError('HTTP 404 for ' + url)):
            with self.subTest(str(error)[:30]):
                self.assertFalse(sp.pred_retryable(attempt(error)))
        self.assertEqual(pm.pred_page_failure(pm.FetchError('HTTP 503 for ' + url)), 'FetchError: HTTP 503: the page could not be fetched (details in the collection log)')
        self.assertEqual(pm.pred_page_failure(pm.FetchError('HTTP 404 for ' + url)), 'FetchError: HTTP 404: the page could not be fetched (details in the collection log)')
        # Text that only names a status, such as a page or server body, never counts as one (verify 2 of PR #261).
        self.assertEqual(pm.pred_page_failure(pm.FetchError('body says HTTP 503 for https://x ' + marker)), 'FetchError: the page could not be fetched (details in the collection log)')
        self.assertFalse(sp.pred_retryable({'errors': [{'source': 'Pred.gg page table carry', 'severity': 'error', 'detail': pm.pred_page_failure(pm.FetchError('body says HTTP 503 for https://x ' + marker))}]}))

    def test_the_retry_decision_matches_the_unredacted_text(self):
        # Codex verify of PR #261: pred_retryable must decide on the published (redacted) error exactly as it decided
        # on the full error text before redaction, a stop first, and the published text never holds the message. The one
        # deliberate difference, a status named only in untrusted text, is tested above.
        import static_publish as sp
        marker = 'SECRET-PAGE-TEXT'
        url = 'https://pred.gg/heroes?role=CARRY'
        cases = [pm.FetchError('HTTP 503 for ' + url), pm.FetchError('HTTP 404 for ' + url),
                 pm.FetchError('URLError: <urlopen error ' + marker + '> (for ' + url + ')'),
                 pm.FetchError('OSError: read timed out ' + marker + ' (for ' + url + ')'),
                 pm.FetchError('OSError: [WinError 121] The semaphore timeout period has expired ' + marker + ' (for ' + url + ')'),
                 pm.FetchError('ConnectionError: access denied ' + marker + ' (for ' + url + ')'),
                 pm.FetchError('ValueError: ' + marker + ' (for ' + url + ')'),
                 pm.FetchError('Pred.gg collection paused: ' + marker + ' No request was sent.'),
                 pm.SourceBlocked('HTTP 429 from ' + url + ' - the site is rate-limiting or blocking requests; stopping.'),
                 OSError('read timed out ' + marker), ConnectionError('access denied ' + marker), ValueError(marker)]
        def decision(detail):
            return sp.pred_retryable({'errors': [{'source': 'Pred.gg page table carry', 'severity': 'error', 'detail': detail}]})
        for error in cases:
            with self.subTest(repr(error)[:50]):
                published = pm.pred_page_failure(error)
                self.assertNotIn(marker, published)
                self.assertEqual(decision(published), decision(type(error).__name__ + ': ' + str(error)))
        self.assertTrue(decision(pm.pred_page_failure(OSError('read timed out'))))
        self.assertFalse(decision(pm.pred_page_failure(ConnectionError('access denied'))))

    def test_retry_and_stop_classes_survive_the_real_fetch_wrapping(self):
        # Codex verify 2 of PR #261: redaction dropped the message-only signals pred_retryable read, so a plain OSError
        # timeout and Windows error 121 stopped being retried and ConnectionError("access denied") started being
        # retried. Each case goes through the real http_get wrapping (urlopen mocked), the page-table attach and
        # static_publish.pred_retryable, with a marker planted in every piece of server or exception text.
        import http.client, io, static_publish as sp, urllib.error
        from unittest import mock
        marker = 'SECRET-PAGE-TEXT'
        def http_error(code, body=marker):
            return urllib.error.HTTPError('https://pred.gg/heroes', code, 'Reason ' + marker, {}, io.BytesIO(body.encode()))
        localized = OSError('Le d\u00e9lai de temporisation du s\u00e9maphore a expir\u00e9 ' + marker); localized.winerror = 121
        retried = {
            'HTTP 503': http_error(503), 'HTTP 502': http_error(502),
            'read timed out': OSError('read timed out ' + marker),
            'Windows error 121': OSError(121, 'The semaphore timeout period has expired ' + marker),
            'Windows error 121, localized text': localized,
            'socket timeout': TimeoutError(marker),
            'connection reset': ConnectionResetError(104, 'Connection reset by peer ' + marker),
            'dropped connection': http.client.RemoteDisconnected('Remote end closed connection ' + marker),
            'URLError timeout': urllib.error.URLError(TimeoutError('timed out ' + marker)),
            'URLError refused': urllib.error.URLError(ConnectionRefusedError(111, 'Connection refused ' + marker)),
        }
        never = {
            'access denied': ConnectionError('access denied ' + marker),
            'HTTP 403': http_error(403), 'HTTP 429': http_error(429), 'HTTP 401': http_error(401), 'HTTP 404': http_error(404),
            'HTTP 400 whose body names a 503': http_error(400, 'Upstream said HTTP 503 for https://pred.gg/ ' + marker),
            'other error whose text names a 503': ValueError('HTTP 503 for https://pred.gg/heroes ' + marker),
        }
        def attempt(raised):
            b = failed_bundle()
            def fetch_carry(role):
                if role != 'carry': return table(role, copy.deepcopy(ROWS))
                with mock.patch('urllib.request.urlopen', side_effect=raised):
                    try: pm.http_get('https://pred.gg/heroes?role=CARRY')
                    except Exception as e: return e
                self.fail('http_get returned')
            pm.attach_pred_page_statistics(b, pages=pages_for(fetch_carry))
            self.assertNotIn(marker, repr(b))
            return {'errors': [e for e in b['errors'] if e['source'].startswith('Pred.gg page table')]}
        for label, raised in retried.items():
            with self.subTest(retried=label):
                self.assertTrue(sp.pred_retryable(attempt(raised)), attempt(raised))
        for label, raised in never.items():
            with self.subTest(never=label):
                self.assertFalse(sp.pred_retryable(attempt(raised)), attempt(raised))

    def test_an_access_stop_anywhere_in_the_attempt_wins_over_a_transient_error(self):
        import static_publish as sp
        # The transient error comes first (carry), the stop later in the same attempt (support, after carry).
        url = 'https://pred.gg/heroes?role='
        transient = pm.FetchError('TimeoutError: timed out (for ' + url + 'CARRY)'); transient.category = 'timeout'
        for stop in (pm.SourceBlocked('HTTP 429 from ' + url + 'SUPPORT - the site is rate-limiting or blocking requests; stopping.'),
                     pm.FetchError('ConnectionError: access denied (for ' + url + 'SUPPORT)'),
                     pm.FetchError('HTTP 401 for ' + url + 'SUPPORT')):
            with self.subTest(str(stop)[:40]):
                b = failed_bundle()
                pm.attach_pred_page_statistics(b, pages=pages_for(lambda role: transient if role == 'carry' else stop if role == 'support' else table(role, copy.deepcopy(ROWS))))
                errors = [e for e in b['errors'] if e['source'].startswith('Pred.gg page table')]
                self.assertEqual({e['source'] for e in errors} >= {'Pred.gg page table carry', 'Pred.gg page table support'}, True, errors)
                self.assertTrue(sp.pred_retryable({'errors': [e for e in errors if e['source'].endswith('carry')]}))
                self.assertFalse(sp.pred_retryable({'errors': errors}))

    # VERIFY-3 of PR #261: end-to-end, offline. Each failure is raised by a mocked urllib.request.urlopen inside the real
    # http_get (or, for a pause or a stop, raised as PredPages raises it), attached by attach_pred_page_statistics and
    # judged by static_publish.pred_retryable on the whole attempt.
    MARK = 'SECRET-PAGE-TEXT'

    @classmethod
    def http_failure(cls, raised):
        """The exception http_get raises when urlopen raises `raised`."""
        from unittest import mock
        with mock.patch('urllib.request.urlopen', side_effect=raised):
            try: pm.http_get('https://pred.gg/heroes?role=X')
            except Exception as e: return e
        raise AssertionError('http_get returned')

    @classmethod
    def http_error(cls, code, body=None):
        import io, urllib.error
        return urllib.error.HTTPError('https://pred.gg/heroes', code, 'Reason ' + cls.MARK, {}, io.BytesIO((body or cls.MARK).encode()))

    def attempt_with(self, failures):
        """Attach with failures = {role: exception}; every other role gets a good table. Returns (bundle, attempt,
        roles requested)."""
        import static_publish as sp
        asked = []
        def tables(role):
            asked.append(role)
            return failures[role] if role in failures else table(role, copy.deepcopy(ROWS))
        b = failed_bundle()
        pm.attach_pred_page_statistics(b, pages=pages_for(tables))
        text = repr(b)
        for raw in (self.MARK, 'bytes read', 'more expected', 'Connection reset by peer', 'semaphore', 'Remote end closed'):
            self.assertNotIn(raw, text, 'no raw exception detail anywhere in the bundle (global and role errors)')
        errors = [e for e in b['errors'] if e['source'].startswith('Pred.gg page table')]
        return b, sp.pred_retryable({'errors': errors}), asked

    def transients(self):
        import http.client, urllib.error
        localized = OSError('Le d\u00e9lai de temporisation du s\u00e9maphore a expir\u00e9 ' + self.MARK); localized.winerror = 121
        cases = {
            'HTTP 502': self.http_error(502), 'HTTP 503': self.http_error(503),
            'read timed out': OSError('read timed out ' + self.MARK),
            'Windows error 121': OSError(121, 'The semaphore timeout period has expired ' + self.MARK),
            'Windows error 121, localized': localized,
            'connection reset': ConnectionResetError(104, 'Connection reset by peer ' + self.MARK),
            'remote disconnected': http.client.RemoteDisconnected('Remote end closed connection ' + self.MARK),
            'URLError around an IncompleteRead of 403 bytes': urllib.error.URLError(http.client.IncompleteRead(b'x' * 403, 5)),
        }
        # Byte counts that happen to equal an access status are transport details, never a denial.
        for n in (400, 401, 403, 429, 430):
            cases['IncompleteRead, %d bytes read' % n] = http.client.IncompleteRead(b'x' * n, 5)
        for n in (401, 403, 429):
            cases['IncompleteRead, %d bytes still expected' % n] = http.client.IncompleteRead(b'x' * 5, n)
        return {label: self.http_failure(raised) for label, raised in cases.items()}

    def test_transport_failures_retry_including_byte_counts_that_look_like_statuses(self):
        for label, error in self.transients().items():
            with self.subTest(label):
                _, retry, _ = self.attempt_with({'carry': error})
                self.assertTrue(retry, label + ' alone schedules the same-day retry')

    def test_client_errors_and_statuses_named_only_in_text_never_retry(self):
        cases = {'HTTP 404': self.http_failure(self.http_error(404)), 'HTTP 400': self.http_failure(self.http_error(400)),
                 'HTTP 410': self.http_failure(self.http_error(410)),
                 'HTTP 400 whose body names a 503': self.http_failure(self.http_error(400, 'Upstream said HTTP 503 for https://pred.gg/ ' + self.MARK)),
                 'ValueError naming a 503': self.http_failure(ValueError('HTTP 503 for https://pred.gg/heroes ' + self.MARK)),
                 'page text naming a 503': ValueError('HTTP 503 for https://pred.gg/heroes ' + self.MARK)}
        for label, error in cases.items():
            with self.subTest(label):
                _, retry, _ = self.attempt_with({'carry': error})
                self.assertFalse(retry, label)

    def test_a_real_stop_vetoes_a_transient_anywhere_in_the_attempt(self):
        stops = {'HTTP 401': self.http_failure(self.http_error(401)),
                 'HTTP 403': self.http_failure(self.http_error(403)),
                 'HTTP 429': self.http_failure(self.http_error(429)),
                 'SourceBlocked': pm.SourceBlocked('Pred.gg stopped after HTTP 403/429; no further requests'),
                 'collection paused': pm.FetchError('Pred.gg collection paused: ' + self.MARK + ' No request was sent.'),
                 'access denied': self.http_failure(ConnectionError('access denied ' + self.MARK))}
        transients = self.transients()
        for t_label in ('HTTP 503', 'read timed out', 'IncompleteRead, 403 bytes read', 'connection reset'):
            with self.subTest(alone=t_label):   # each transient retries on its own
                _, retry, _ = self.attempt_with({'jungle': transients[t_label]})
                self.assertTrue(retry, t_label)
        for t_label in ('HTTP 503', 'read timed out', 'IncompleteRead, 403 bytes read', 'connection reset'):
            transient = transients[t_label]
            for s_label, stop in stops.items():
                early_exit = isinstance(stop, pm.SourceBlocked)
                # jungle is read before support: the transient first, then the stop; and the stop first, then the transient.
                for transient_role, stop_role in (('jungle', 'support'), ('support', 'jungle')):
                    with self.subTest(transient=t_label, stop=s_label, transient_role=transient_role):
                        b, retry, asked = self.attempt_with({transient_role: transient, stop_role: stop})
                        self.assertFalse(retry, 'the stop wins')
                        sources = {e['source'] for e in b['errors'] if e['severity'] == 'error'}
                        self.assertIn('Pred.gg page table ' + stop_role, sources)
                        if early_exit and stop_role == 'jungle':
                            # SourceBlocked ends the reader: nothing after it is requested.
                            self.assertNotIn('support', asked)
                        else:
                            self.assertIn('Pred.gg page table ' + transient_role, sources, 'both errors are in the attempt')

    def proxy_failure(self, code, reason='Forbidden'):
        """What http_get raises when a proxy answers CONNECT with `code`: http.client's own OSError, wrapped by urllib."""
        import urllib.error
        return self.http_failure(urllib.error.URLError(OSError('Tunnel connection failed: %d %s %s' % (code, reason, self.MARK))))

    def test_a_proxy_that_refuses_the_tunnel_is_an_access_answer_and_never_retried(self):
        # VERIFY-5 on the owner PC: a proxy's 401/403/429 to CONNECT was read as a dropped connection and retried.
        transients = self.transients()
        for code, reason in ((401, 'Unauthorized'), (403, 'Forbidden'), (429, 'Too Many Requests')):
            denial = self.proxy_failure(code, reason)
            with self.subTest(code=code, alone=True):
                b, retry, _ = self.attempt_with({'jungle': denial})
                self.assertFalse(retry)
                self.assertEqual(pm.pred_page_status(denial), code)
                self.assertIn('HTTP %d: ' % code + pm.PRED_FAILURE_REASONS['refused'], repr(b))
            for transient_role, stop_role in (('jungle', 'support'), ('support', 'jungle')):
                with self.subTest(code=code, transient_role=transient_role):
                    b, retry, _ = self.attempt_with({transient_role: transients['HTTP 503'], stop_role: denial})
                    self.assertFalse(retry, 'the proxy denial wins in either order')
        for code in (502, 503):
            with self.subTest(code=code):
                _, retry, _ = self.attempt_with({'carry': self.proxy_failure(code, 'Service Unavailable')})
                self.assertTrue(retry, 'a proxy server error is retried like any 5xx')
        with self.subTest('407'):
            _, retry, _ = self.attempt_with({'carry': self.proxy_failure(407, 'Proxy Authentication Required')})
            self.assertFalse(retry, 'other client errors are not retried')

    def test_a_proxy_refusal_is_not_retried_within_the_collection_either(self):
        # PredPages.fetch_retrying waits and asks again after a dropped connection (2.53.3); a proxy's 4xx is an answer.
        import tempfile, urllib.error
        from pathlib import Path
        for code, retried in ((401, False), (403, False), (407, False), (429, False), (503, True)):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                error, asked, waits = self.proxy_failure(code), [], []
                def fetch(url):
                    asked.append(url)
                    if len(asked) == 1: raise error
                    return ('<html></html>', 200, .1)
                pages = pm.PredPages(cache_dir=Path(root), fetch=fetch, sleep=waits.append)
                if retried:
                    self.assertEqual(pages.fetch_retrying('https://pred.gg/heroes')[1], 200)
                    self.assertEqual(len(asked), 2)
                else:
                    with self.assertRaises(pm.FetchError): pages.fetch_retrying('https://pred.gg/heroes')
                    self.assertEqual((len(asked), waits), (1, []), 'asked once, with no wait')
        with tempfile.TemporaryDirectory() as root:   # a dropped connection is still retried
            asked = []
            def flaky(url):
                asked.append(url)
                if len(asked) == 1: raise self.http_failure(ConnectionResetError(104, 'reset ' + self.MARK))
                return ('<html></html>', 200, .1)
            pm.PredPages(cache_dir=Path(root), fetch=flaky, sleep=lambda s: None).fetch_retrying('https://pred.gg/heroes')
            self.assertEqual(len(asked), 2)

    def test_a_proxy_status_wins_over_its_reason_text(self):
        # VERIFY-8: a proxy 503 whose reason phrase says "HTTP 401" took one attempt and recorded a Pred.gg source block.
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            asked = []
            def fetch(url):
                asked.append(url)
                raise self.proxy_failure(503, 'HTTP 401 Unauthorized')
            pages = pm.PredPages(cache_dir=Path(root), fetch=fetch, sleep=lambda s: None)
            with self.assertRaises(pm.FetchError):
                pages.get('https://pred.gg/heroes', kind='table')
            self.assertEqual(len(asked), 1 + len(pm.PRED_RETRY_WAITS), 'a proxy 5xx is retried like any server error')
            self.assertFalse(pages.blocked.is_set(), 'and records no Pred.gg source block')
        with tempfile.TemporaryDirectory() as root:   # a proxy 401 is not Pred.gg's 401 either
            pages = pm.PredPages(cache_dir=Path(root), fetch=lambda url: (_ for _ in ()).throw(self.proxy_failure(401, 'Unauthorized')),
                                 sleep=lambda s: None)
            with self.assertRaises(pm.FetchError):
                pages.get('https://pred.gg/heroes', kind='table')
            self.assertFalse(pages.blocked.is_set())
        with tempfile.TemporaryDirectory() as root:   # while Pred.gg's own 401 still stops access
            pages = pm.PredPages(cache_dir=Path(root), fetch=lambda url: (_ for _ in ()).throw(self.http_failure(self.http_error(401))),
                                 sleep=lambda s: None)
            with self.assertRaises(pm.FetchError):
                pages.get('https://pred.gg/heroes', kind='table')
            self.assertTrue(pages.blocked.is_set())

    def test_an_unwrapped_transport_error_publishes_its_own_category(self):
        # VERIFY-8 M24: retry/stop alone cannot tell 'connection' from 'read' here, since both lines name IncompleteRead.
        import http.client
        for label, error, category in (('incomplete read', http.client.IncompleteRead(b'x' * 403, 5), 'connection'),
                                       ('remote disconnected', http.client.RemoteDisconnected(self.MARK), 'connection'),
                                       ('timeout', TimeoutError(self.MARK), 'timeout'),
                                       ('value error', ValueError(self.MARK), 'read')):
            with self.subTest(label):
                self.assertEqual(pm.pred_page_category(error, None), category)
                self.assertEqual(pm.pred_page_failure(error), type(error).__name__ + ': ' + pm.PRED_FAILURE_REASONS[category]
                                 + ' (details in the collection log)')

    def test_proxy_status_controls_the_initial_request_and_same_day_retry(self):
        import tempfile
        import static_publish as sp
        # The first /heroes request goes through the embedded reader, before the page-table fallback.
        cases = [
            ('proxy 407', self.proxy_failure(407, 'Proxy Authentication Required'), [], False, False),
            ('proxy 407 quoting 503', self.proxy_failure(407, 'HTTP 503'), [], False, False),
            ('proxy 401', self.proxy_failure(401, 'HTTP 401'), [], False, False),
            ('proxy 503', self.proxy_failure(503, 'HTTP 401'), [5, 15], True, False),
            ('origin 401', self.http_failure(self.http_error(401)), [], False, True),
        ]
        for name, error, expected_waits, retry, blocked in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as root:
                fetch, waits = Mock(side_effect=error), []
                pages = pm.PredPages(cache_dir=Path(root), fetch=fetch, sleep=waits.append)
                b = failed_bundle()
                b['errors'] = []
                pm.attach_scoped_statistics(b, pages=pages)
                self.assertEqual(fetch.call_count, 1 + len(expected_waits))
                self.assertEqual(waits, expected_waits)
                self.assertEqual(pages.blocked.is_set(), blocked)
                self.assertEqual(pages.access_file.exists(), blocked)
                self.assertEqual(sp.pred_retryable(b), retry)
                self.assertEqual(len(b['errors']), 1)
                self.assertIn('HTTP %d' % pm.pred_page_status(error), b['errors'][0]['detail'])
                self.assertNotIn(self.MARK, repr(b))

        # Table failures keep the original exception for the local log, even after exhausting retries.
        with tempfile.TemporaryDirectory() as root:
            error = self.proxy_failure(503, 'HTTP 401')
            pages = pm.PredPages(cache_dir=Path(root), fetch=Mock(side_effect=error), sleep=Mock())
            with self.assertRaises(pm.FetchError) as raised:
                pages.get('https://pred.gg/heroes', kind='table')
            self.assertIs(raised.exception, error)
            self.assertFalse(pages.access_file.exists())
            self.assertNotIn(self.MARK, pm.pred_page_failure(error))

    def test_only_the_standard_tunnel_message_supplies_a_proxy_status(self):
        import http.client, urllib.error
        cases = {'not at the start': (urllib.error.URLError(OSError('page says Tunnel connection failed: 403 Forbidden')), None),
                 'text reason, not an exception': (urllib.error.URLError('Tunnel connection failed: 403 Forbidden'), None),
                 'byte count': (urllib.error.URLError(http.client.IncompleteRead(b'x' * 403, 5)), None),
                 'no status': (OSError('Tunnel connection failed: Forbidden'), None),
                 'four digits': (OSError('Tunnel connection failed: 4030 Forbidden'), None),
                 'bare, unwrapped': (OSError('Tunnel connection failed: 429 Too Many Requests'), 429),
                 'wrapped': (urllib.error.URLError(OSError('Tunnel connection failed: 403 Forbidden')), 403)}
        for label, (error, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(pm.tunnel_status(error), expected)
                self.assertEqual(pm.pred_page_status(error), expected)

    def test_a_pause_after_an_access_stop_still_slows_the_next_refresh(self):
        import re
        import static_publish as sp
        slows = lambda text: re.search(r'403|429|blocked|rate.limit', text, re.I)   # as RefreshManager and static_publish read it
        stopped = 'Pred.gg collection paused: Public access stopped at 2026-12-16T08:00:00Z: HTTP %d from https://pred.gg/heroes. No request was sent.'
        for code in (403, 429):
            text = pm.pred_page_failure(pm.FetchError(stopped % code))
            self.assertTrue(slows(text), text)
            self.assertFalse(sp.pred_retryable({'errors': [{'source': 'Pred.gg page table', 'severity': 'error', 'detail': text}]}), text)
            self.assertNotIn('2026-12-16', text)
        plain = pm.pred_page_failure(pm.FetchError('Pred.gg collection paused: the owner paused it. No request was sent.'))
        self.assertFalse(slows(plain), plain)
        self.assertIn(pm.PRED_FAILURE_REASONS['paused'], plain)

    def test_an_end_of_file_error_is_a_dropped_connection(self):
        self.assertEqual(pm.fetch_failure_category(EOFError('marker')), 'connection')
        self.assertEqual(pm.fetch_failure_category(pm.urllib.error.URLError(EOFError('marker'))), 'connection')
        self.assertEqual(pm.pred_page_category(EOFError('marker')), 'connection')

    def test_each_published_category_carries_only_its_own_retry_word(self):
        import static_publish as sp
        transient, stopping = {'timeout', 'connection'}, {'blocked', 'refused', 'paused', 'stopped'}
        for category, reason in pm.PRED_FAILURE_REASONS.items():
            with self.subTest(category):
                self.assertEqual(bool(sp.PRED_TRANSIENT.search(reason)), category in transient, reason)
                self.assertEqual(bool(sp.PRED_STOP.search(reason)), category in stopping, reason)
        self.assertFalse(sp.PRED_TRANSIENT.search(' (details in the collection log)') or sp.PRED_STOP.search(' (details in the collection log)'))

    def test_the_whole_published_text_carries_only_its_own_retry_word(self):
        # The full line, with its type name, kind and status, not only the reason: a class name such as TimeoutError or
        # SSLError must never make a non-transient failure retry, and nothing but a stop may read as one.
        import http.client, urllib.error, ssl
        import static_publish as sp
        raw = {'HTTP 404': self.http_error(404), 'HTTP 410': self.http_error(410), 'HTTP 503': self.http_error(503),
               'HTTP 401': self.http_error(401), 'HTTP 403': self.http_error(403), 'HTTP 429': self.http_error(429),
               'socket timeout': TimeoutError(self.MARK), 'SSL error': ssl.SSLError(1, self.MARK),
               'URLError, text reason': urllib.error.URLError(self.MARK),
               'permission error': PermissionError(13, 'Access is denied ' + self.MARK),
               'value error': ValueError(self.MARK), 'key error': KeyError(self.MARK)}
        cases = {label: self.http_failure(e) for label, e in raw.items()}
        cases.update({'unwrapped ' + label: e for label, e in (('timeout', TimeoutError(self.MARK)), ('value error', ValueError(self.MARK)),
                                                             ('incomplete read', http.client.IncompleteRead(b'x' * 403, 5)))})
        cases.update(self.transients())
        cases.update({'proxy %d' % code: self.proxy_failure(code) for code in (401, 403, 407, 429, 503)})
        # Expected (retried the same day, reads as a stop), stated per case rather than derived from the code under test.
        RETRY, STOP, NEITHER = (True, False), (False, True), (False, False)
        expected = {'HTTP 404': NEITHER, 'HTTP 410': NEITHER, 'HTTP 503': RETRY, 'HTTP 401': STOP, 'HTTP 403': STOP, 'HTTP 429': STOP,
                    'socket timeout': RETRY, 'SSL error': RETRY, 'URLError, text reason': RETRY, 'permission error': STOP,
                    'value error': NEITHER, 'key error': NEITHER, 'unwrapped timeout': RETRY, 'unwrapped value error': NEITHER,
                    'unwrapped incomplete read': RETRY, 'proxy 401': STOP, 'proxy 403': STOP, 'proxy 407': NEITHER,
                    'proxy 429': STOP, 'proxy 503': RETRY}
        expected.update({label: RETRY for label in self.transients()})
        self.assertEqual(set(expected), set(cases))
        for label, error in cases.items():
            with self.subTest(label):
                text = pm.pred_page_failure(error)
                self.assertNotIn(self.MARK, text)
                retry, stop = expected[label]
                self.assertEqual(bool(sp.PRED_STOP.search(text)), stop, text)
                self.assertEqual(sp.pred_retryable({'errors': [{'severity': 'error', 'source': 'Pred.gg page table', 'detail': text}]}), retry, text)

    def test_failure_classes_come_from_numbers_and_types_not_wording(self):
        import errno, urllib.error
        class WinTimeout(OSError): pass
        win = WinTimeout('Zeitüberschreitung ' + self.MARK); win.winerror = 10060
        cases = {'winerror 10060': (win, 'timeout'),
                 'errno ETIMEDOUT': (OSError(errno.ETIMEDOUT, 'opaque ' + self.MARK), 'timeout'),
                 'URLError with a text reason': (urllib.error.URLError('name lookup ' + self.MARK), 'connection'),
                 'URLError around a timeout': (urllib.error.URLError(TimeoutError(self.MARK)), 'timeout'),
                 'plain OSError': (OSError('opaque ' + self.MARK), None),
                 'value error': (ValueError(self.MARK), None)}
        for label, (error, expected) in cases.items():
            with self.subTest(label):
                self.assertEqual(pm.fetch_failure_category(error), expected)
        looped = urllib.error.URLError('placeholder'); looped.reason = looped
        a, b = urllib.error.URLError('a'), urllib.error.URLError('b'); a.reason, b.reason = b, a
        for label, error in (('a URLError that is its own reason', looped), ('two URLErrors naming each other', a)):
            with self.subTest(label):   # the cycle guard ends the walk instead of looping forever
                self.assertIsNone(pm.fetch_failure_category(error))
                self.assertIsNone(pm.tunnel_status(error))

    def test_the_published_kind_is_a_bounded_type_name_only(self):
        url = ' (for https://pred.gg/heroes)'
        cases = {'a type name': ('ConnectionResetError: ' + self.MARK + url, ' (ConnectionResetError)'),
                 'a 61-character name': ('E' * 61 + ': ' + self.MARK + url, ' (' + 'E' * 61 + ')'),
                 'a 62-character name': ('E' * 62 + ': ' + self.MARK + url, ''),
                 'no name prefix': (self.MARK + ': more' + url, ''),
                 'a name with a space': ('Bad Name: ' + self.MARK + url, ''),
                 'a status line': ('HTTP 404 for https://pred.gg/heroes', '')}
        for label, (message, kind) in cases.items():
            with self.subTest(label):
                text = pm.pred_page_failure(pm.FetchError(message))
                self.assertNotIn(self.MARK, text)
                self.assertTrue(text.startswith('FetchError' + kind + ': '), text)

    def test_only_a_real_status_code_counts(self):
        import io, urllib.error
        class Coded(Exception):
            def __init__(self, code): super().__init__(self_text); self.code = code
        class CodedHTTP(urllib.error.HTTPError):
            def __init__(self, code):
                super().__init__('https://pred.gg/heroes', 500, self_text, {}, io.BytesIO(b'')); self.code = code
        self_text = 'HTTP 503 for https://pred.gg/heroes'
        for code, expected in ((503, 503), (429, 429), (100, 100), (599, 599), (True, None), (False, None), (99, None), (600, None),
                               (503.0, None), ('503', None), (None, None)):
            with self.subTest(code=code):
                self.assertEqual(pm.pred_page_status(CodedHTTP(code)), expected, 'an HTTPError code in range')
                self.assertIsNone(pm.pred_page_status(Coded(code)), 'any other exception\'s code attribute never counts')
        for other in (SystemExit(403), type('Exit', (Exception,), {'code': 429})('x')):
            self.assertIsNone(pm.pred_page_status(other), 'a code attribute on another exception is not an HTTP status')
        self.assertEqual(pm.pred_page_status(pm.FetchError(self_text)), 503)
        self.assertIsNone(pm.pred_page_status(pm.FetchError('ValueError: ' + self_text)), 'only at the very start')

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
