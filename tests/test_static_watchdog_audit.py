"""Watchdog fail-open and stall paths (Codex audit #239 F11-F14; PRED-M11).

F11: an unreadable review index (404 after a publication, or bad JSON) read as "no overdue rechecks" and closed an
open overdue alert. F12: a watchdog.json of valid JSON with the wrong type ([1]) raised on every later run, so the
watchdog stopped for good. F13: a partial attempt caused only by optional Pred.gg data asked for full cloud
collections, which cannot read Pred.gg. F14: a required retry whose hourly run was dropped kept suppressing every
refresh, and the alert advertised a retry time that had already passed.
"""
import contextlib
import datetime as dt
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import watchdog
from tests.test_static_watchdog import NOW, FakeIssues, ids, iso, manifest

OVERDUE = {'rechecks': [{'id': 'plan:x', 'first_queued_at': iso(30), 'reason': 'r'}], 'packets': []}


class UnreadableQueue(unittest.TestCase):
    def test_an_unreadable_index_keeps_the_overdue_alert_open(self):
        state = watchdog.next_state({}, watchdog.check(manifest(), OVERDUE, NOW), {'dispatch': False}, NOW - dt.timedelta(hours=2))
        api = FakeIssues([{'number': 4, 'title': 'Watchdog: Rechecks are overdue', 'body': '<!-- watchdog:queue-overdue -->'}])
        # Muse review of PR #241: a wrong-typed rechecks beside a packets list, and non-object entries.
        for index in (None, [], {'something': 1}, {'rechecks': 'x'}, {'rechecks': 'x', 'packets': []},
                      {'rechecks': {'a': 1}, 'packets': []}, {'rechecks': ['x']}, {'rechecks': [], 'packets': [3]},
                      # Codex verify of PR #241 (VERIFY-4 g): the producer's "queue unknown" is an explicit null, and
                      # an entry with no readable date cannot be judged.
                      {'rechecks': None, 'packets': []}, {'rechecks': [{'id': 'grade:x'}], 'packets': []},
                      {'rechecks': [{'id': 'grade:x', 'first_queued_at': 'soon'}]}, {'packets': [{'id': 'p', 'review_due': True}]}):
            with self.subTest(index=index):
                problems = watchdog.check(manifest(), index, NOW)
                self.assertNotIn('queue-overdue', ids(problems))
                unknown = watchdog.unknown_ids(manifest(), index, state)
                self.assertEqual(unknown, {'queue-overdue'})
                new = watchdog.next_state(state, problems, {'dispatch': False}, NOW, unknown)
                self.assertIn('queue-overdue', new['open'])
                self.assertFalse(any(m['event'] == 'cleared' for m in new['misses']))
                watchdog.sync_issues(problems, new, {'dispatch': False}, api, NOW, unknown)
                self.assertEqual(api.issues[4]['state'], 'open')

    def test_a_readable_empty_queue_still_clears_it(self):
        state = watchdog.next_state({}, watchdog.check(manifest(), OVERDUE, NOW), {'dispatch': False}, NOW - dt.timedelta(hours=2))
        index = {'rechecks': [], 'packets': []}
        self.assertEqual(watchdog.unknown_ids(manifest(), index, state), set())
        new = watchdog.next_state(state, watchdog.check(manifest(), index, NOW), {'dispatch': False}, NOW)
        self.assertNotIn('queue-overdue', new['open'])

    def test_an_unreadable_manifest_closes_nothing(self):
        state = {'open': {'stats-age': {'first_seen': iso(3)}, 'collector-quiet': {'first_seen': iso(3)}}}
        self.assertLessEqual({'stats-age', 'collector-quiet'}, watchdog.unknown_ids(None, None, state))

    def test_an_unreadable_manifest_closes_nothing_after_the_state_is_lost(self):
        # Poller verify of PR #241 on d02b3ec: only ids in the saved state were unknown, so a lost or repaired state
        # closed every open alert issue while the manifest could not be read.
        for lost in ({}, None, watchdog.clean_state([1])[0], watchdog.clean_state({'open': 'x'})[0]):
            with self.subTest(lost=lost):
                api = FakeIssues([{'number': n, 'title': 't', 'body': '<!-- watchdog:%s -->' % pid}
                                  for n, pid in enumerate(sorted(watchdog.PROBLEMS), 1)])
                problems, unknown = watchdog.check(None, None, NOW), watchdog.unknown_ids(None, None, lost, NOW)
                watchdog.sync_issues(problems, watchdog.next_state(lost, problems, {'dispatch': False}, NOW, unknown),
                                     {'dispatch': False}, api, NOW, unknown)
                self.assertEqual([c for c in api.calls if c[0] == 'close'], [])

    def test_every_problem_id_is_listed(self):
        raised = set(re.findall(r"problem\(\s*'([a-z-]+)'", Path(watchdog.__file__).read_text(encoding='utf-8')))
        self.assertEqual(raised, set(watchdog.PROBLEMS))


class OverflowingTimes(unittest.TestCase):
    def test_a_time_past_the_calendar_reads_as_no_time(self):
        # Codex verify of PR #241 (VERIFY-4 g): an offset that moves a time past year 1 raised OverflowError in the
        # dispatch history and stopped the watchdog.
        for value in ('0001-01-01T00:00:00+05:00', '9999-12-31T23:59:59-05:00'):
            self.assertIsNone(watchdog.utc(value), value)
        state = {'dispatches': ['0001-01-01T00:00:00+05:00', iso(1)], 'open': {'x': {'first_seen': '0001-01-01T00:00:00+05:00'}}}
        new = watchdog.next_state(state, [], {'dispatch': False}, NOW)
        self.assertEqual(new['dispatches'], [iso(1)])
        self.assertEqual([m['hours'] for m in new['misses'] if m['event'] == 'cleared'], [None])


class UnusableTimes(unittest.TestCase):
    """Codex verify of PR #241 (VERIFY-7 g)."""
    def test_an_open_record_with_an_unusable_first_seen_still_opens_its_issue(self):
        for value in (['bad'], 'x', '0001-01-01T00:00:00+05:00', '9999-12-31T23:59:59Z', '2099-01-01T00:00:00Z'):
            with self.subTest(value=value):
                state, notes = watchdog.clean_state({'open': {'queue-overdue': {'first_seen': value}}})
                self.assertEqual(bool(notes), value != '2099-01-01T00:00:00Z')
                api = FakeIssues([])
                for now in (NOW, NOW + dt.timedelta(hours=2)):
                    found = [p for p in watchdog.check(manifest(), OVERDUE, now) if p['id'] == 'queue-overdue']
                    state, _ = watchdog.clean_state(watchdog.next_state(state, found, {'dispatch': False}, now))
                    watchdog.sync_issues(found, state, {'dispatch': False}, api, now)
                self.assertEqual(len(api.issues), 1)

    def test_a_retry_time_at_the_end_of_the_calendar_never_stops_the_check(self):
        live = manifest(required_retry={'pending': True, 'attempts': 1, 'limit': 2, 'next_at': '9999-12-31T23:59:59Z'})
        live['cohorts']['gold'] = {'status': 'unavailable'}
        self.assertFalse(watchdog.retry_missed(live, NOW))
        found = watchdog.check(live, {'rechecks': []}, NOW)
        state = {'open': {p['id']: {'first_seen': iso(2)} for p in found}}
        self.assertFalse(watchdog.refresh_decision(live, found, state, NOW)['dispatch'])


class WrongShapedState(unittest.TestCase):
    def run_main(self, text):
        folder = Path(tempfile.mkdtemp())
        (folder / 'state.json').write_text(text, encoding='utf-8')
        (folder / 'm.json').write_text(json.dumps(manifest()), encoding='utf-8')
        (folder / 'i.json').write_text(json.dumps({'rechecks': [], 'packets': []}), encoding='utf-8')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = watchdog.main(['--state', str(folder / 'state.json'), '--out', str(folder / 'next.json'),
                                  '--manifest', str(folder / 'm.json'), '--review-index', str(folder / 'i.json')])
        return code, json.loads((folder / 'next.json').read_text(encoding='utf-8')), out.getvalue()

    def test_a_wrong_shaped_file_is_repaired_not_fatal(self):
        for text in ('[1]', '"x"', '{"open": [1]}', '{"dispatches": {"a": 1}}', '{"misses": 5}', 'not json'):
            with self.subTest(text=text):
                code, new, out = self.run_main(text)
                self.assertEqual(code, 0)
                self.assertIn('Watchdog state repaired', out)
                self.assertIn('repaired', [e['event'] for e in new['misses']])

    def test_valid_history_survives_a_bad_entry(self):
        good = {'open': {'stats-age': {'first_seen': iso(3)}, 'bad': 7}, 'dispatches': [iso(2), 5], 'misses': [{'id': 'x'}, 'y']}
        state, notes = watchdog.clean_state(good)
        self.assertEqual(state['open'], {'stats-age': {'first_seen': iso(3)}})
        self.assertEqual(state['dispatches'], [iso(2)])
        self.assertEqual(state['misses'], [{'id': 'x'}])
        self.assertEqual(len(notes), 3)

    def test_a_good_state_has_no_notes(self):
        self.assertEqual(watchdog.clean_state({'open': {}, 'dispatches': [], 'misses': []})[1], [])
        self.assertEqual(watchdog.clean_state({})[1], [])


class OptionalPredOnly(unittest.TestCase):
    def failing(self, errors, status='partial'):
        m = manifest()
        m['cohorts']['gold']['last_attempt'] = {'status': status, 'at': iso(2), 'errors': errors}
        return m

    def test_optional_pred_only_is_reported_without_a_refresh(self):
        m = self.failing([{'source': 'Pred.gg', 'severity': 'error', 'detail': 'HTTP 403 access stop'},
                          {'source': 'Pred.gg game data', 'severity': 'error', 'detail': 'paused'}])
        problems = watchdog.check(m, {'rechecks': []}, NOW)
        self.assertEqual(ids(problems), ['attempt-pred-only'])
        self.assertFalse(problems[0]['refresh'])
        state = {'open': {'attempt-pred-only': {'first_seen': iso(3)}}}
        self.assertFalse(watchdog.refresh_decision(m, problems, state, NOW)['dispatch'])

    def test_a_required_source_error_still_asks_for_a_refresh(self):
        m = self.failing([{'source': 'Pred.gg', 'severity': 'error', 'detail': '403'},
                          {'source': 'statz.gg hero pages', 'severity': 'error', 'detail': 'timeout'}])
        problems = watchdog.check(m, {'rechecks': []}, NOW)
        self.assertEqual(ids(problems), ['attempt-failed'])
        self.assertTrue(problems[0]['refresh'])

    def test_a_failed_attempt_is_never_optional(self):
        self.assertEqual(ids(watchdog.check(self.failing([{'source': 'Pred.gg', 'detail': 'x'}], status='failed'), {'rechecks': []}, NOW)),
                         ['attempt-failed'])


class MissedRetry(unittest.TestCase):
    def retry(self, eligible_hours_ago, last_attempt_hours_ago):
        m = manifest(last_full_attempt_at=iso(last_attempt_hours_ago),
                     required_retry={'pending': True, 'blocked': False, 'attempts': 1, 'limit': 2, 'next_at': iso(eligible_hours_ago)})
        m['cohorts']['gold']['last_attempt'] = {'status': 'failed', 'at': iso(last_attempt_hours_ago),
                                                'errors': [{'source': 'statz.gg hero pages', 'severity': 'error', 'detail': 'timeout'}]}
        m['local_collector'] = None   # no Windows collector to wait for, as when the PC is off
        return m

    def test_a_retry_not_yet_run_is_awaited_with_its_real_slot(self):
        m = self.retry(-0.3, 2.7)   # eligible in 18 minutes
        problems = watchdog.check(m, {'rechecks': []}, NOW)
        state = {'open': {'attempt-failed': {'first_seen': iso(2)}}}
        decision = watchdog.refresh_decision(m, problems, state, NOW)
        self.assertFalse(decision['dispatch'])
        self.assertIn('first hourly run after it is at', decision['reason'])

    def test_a_dropped_retry_run_no_longer_suppresses_recovery(self):
        m = self.retry(3, 6)        # eligible 3 hours ago, nothing has run since
        self.assertTrue(watchdog.retry_missed(m, NOW))
        problems = watchdog.check(m, {'rechecks': []}, NOW)
        self.assertIn('has not happened', [p for p in problems if p['id'] == 'attempt-failed'][0]['next_attempt'])
        state = {'open': {'attempt-failed': {'first_seen': iso(2)}}}
        self.assertTrue(watchdog.refresh_decision(m, problems, state, NOW)['dispatch'])

    def test_block_and_limit_still_hold_after_a_missed_slot(self):
        m = self.retry(3, 6)
        m['required_retry'].update(blocked=True)
        problems = watchdog.check(m, {'rechecks': []}, NOW)
        state = {'open': {'attempt-failed': {'first_seen': iso(2)}}}
        self.assertFalse(watchdog.refresh_decision(m, problems, state, NOW)['dispatch'])
        m['required_retry'].update(blocked=False, attempts=2)
        self.assertFalse(watchdog.refresh_decision(m, problems, state, NOW)['dispatch'])

    def test_the_first_slot_is_the_next_23_past(self):
        self.assertEqual(watchdog.first_slot(dt.datetime(2026, 11, 3, 20, 27, tzinfo=dt.timezone.utc)).hour, 21)
        self.assertEqual(watchdog.first_slot(dt.datetime(2026, 11, 3, 20, 23, tzinfo=dt.timezone.utc)).hour, 20)


class ExpiredRecoveryHold(unittest.TestCase):
    """Will's decision of 28 Nov 2026 on PR #241: keep the 24-hour recovery hold, and alert when it ends with a rank
    still missing."""
    def test_an_expired_hold_with_a_rank_missing_opens_an_alert(self):
        live = manifest()
        live['recovery_expired'] = {'ranks': ['silver'], 'since': iso(26), 'hold_hours': 24, 'reason': 'sha256 differs'}
        found = [p for p in watchdog.check(live, OVERDUE, NOW) if p['id'] == 'recovery-expired']
        self.assertEqual(len(found), 1)
        self.assertIn('silver', found[0]['summary'])
        self.assertFalse(found[0]['refresh'])
        api = FakeIssues([])
        # Like every watchdog alert, the issue opens once the problem has persisted past one hourly check.
        state = watchdog.next_state({}, [found[0]], {'dispatch': False}, NOW - dt.timedelta(hours=2))
        state = watchdog.next_state(state, [found[0]], {'dispatch': False}, NOW)
        watchdog.sync_issues([found[0]], state, {'dispatch': False}, api, NOW)
        self.assertTrue(any('watchdog:recovery-expired' in (i.get('body') or '') for i in api.issues.values()))

    def test_an_expired_hold_on_the_live_manifest_names_the_manifest(self):
        # Muse round 5 on PR #241: '*' means the live manifest itself could not be read.
        live = manifest()
        live['recovery_expired'] = {'ranks': ['*'], 'since': iso(26), 'hold_hours': 24, 'reason': 'unreadable'}
        found = [p for p in watchdog.check(live, OVERDUE, NOW) if p['id'] == 'recovery-expired']
        self.assertEqual(len(found), 1)
        self.assertIn('the live manifest still not restored', found[0]['summary'])
        self.assertNotIn('*', found[0]['summary'])
        # Beside a rank whose name is known, both are named (Muse review of PR #298).
        live['recovery_expired']['ranks'] = ['*', 'silver']
        found = [p for p in watchdog.check(live, OVERDUE, NOW) if p['id'] == 'recovery-expired']
        self.assertIn('the live manifest, silver still not restored', found[0]['summary'])

    def test_a_rank_the_alert_names_is_never_refreshed_as_missing(self):
        # Codex verify of PR #241 (VERIFY-7 d): the same rank was also reported missing, which asked for a refresh.
        for named, missing, dispatch in ((['silver'], ['silver'], False), (['*'], ['silver'], False), (['silver'], ['silver', 'gold'], True), (None, ['silver'], True)):
            with self.subTest(named=named, missing=missing):
                live = manifest()
                live['local_collector'] = {'status': 'connected', 'checked_at': iso(5)}
                for rank in missing:
                    live['cohorts'][rank] = {'status': 'unavailable'}
                if named:
                    live['recovery_expired'] = {'ranks': named, 'since': iso(26), 'hold_hours': 24, 'reason': 'x'}
                found = watchdog.check(live, {'rechecks': []}, NOW)
                self.assertIn('rank-missing', ids(found))
                state = {'open': {p['id']: {'first_seen': iso(2)} for p in found}}
                self.assertEqual(watchdog.refresh_decision(live, found, state, NOW)['dispatch'], dispatch)

    def test_no_alert_without_an_expired_hold(self):
        for extra in ({}, {'recovery_expired': {}}, {'recovery_expired': {'ranks': []}}, {'recovery_expired': 'x'}):
            live = dict(manifest(), **extra)
            self.assertNotIn('recovery-expired', ids(watchdog.check(live, OVERDUE, NOW)), extra)


if __name__ == '__main__':
    unittest.main()
