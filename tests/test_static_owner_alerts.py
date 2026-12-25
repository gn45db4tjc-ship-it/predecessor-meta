"""PRED-M16: exercise the offline email entry point with saved synthetic signals."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest

import owner_alerts
from test_static_watchdog import NOW, iso, manifest

REPO = 'https://github.com/gn45db4tjc-ship-it/predecessor-meta'


class FakeMail:
    def __init__(self):
        self.messages = []

    def accept_preview(self, email):
        if email:
            assert email['to'] == 'will@example.invalid'
            assert email['delivery_enabled'] is False
            self.messages.append(email)


class OwnerEmail(unittest.TestCase):
    def snapshot(self):
        m = manifest(age=25, published_at=iso(5))
        for c in m['cohorts'].values():
            c['patch'] = '1.18'
        return {'manifest': m, 'coverage_complete': True,
                'references': [REPO + '/actions/runs/1'],
                'observer_problems': [{'id': 'missing-run', 'summary': 'No scheduled publication run recorded.',
                                       'next_attempt': 'Next observer check remains scheduled.'}]}

    def run_entry(self, snapshot, state=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'snapshot.json').write_text(json.dumps(snapshot))
            (root / 'state.json').write_text(json.dumps(state or {}))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result = owner_alerts.main(['--snapshot', str(root / 'snapshot.json'), '--state',
                                           str(root / 'state.json'), '--now', NOW.isoformat()])
            self.assertEqual(json.loads(output.getvalue()), result)
            return result

    def test_a_problem_that_could_not_be_judged_is_not_reported_cleared(self):
        # Poller verify of PR #241 at 8678a76: a missing rank has no dates, and its old alert read as cleared.
        first = self.run_entry(self.snapshot())
        self.assertIn('stats-age', first['proposed_state']['active'])
        for cohort in ({'status': 'unavailable'}, None):
            snapshot = dict(self.snapshot(), manifest=manifest(), observer_problems=[])
            snapshot['manifest']['cohorts'] = {k: cohort if k == 'gold' else v for k, v in snapshot['manifest']['cohorts'].items() if k != 'gold' or cohort}
            after = self.run_entry(snapshot, first['proposed_state'])
            self.assertIn('stats-age', after['proposed_state']['active'])
        self.assertNotIn('stats-age', self.run_entry(dict(self.snapshot(), manifest=manifest(), observer_problems=[]), first['proposed_state'])['proposed_state']['active'])

    def test_stale_ranks_missing_publication_and_retries_collapse_to_one_email(self):
        snapshot, mail = self.snapshot(), FakeMail()
        first = self.run_entry(snapshot)
        mail.accept_preview(first['email_preview'])
        for _ in range(3):
            again = self.run_entry(snapshot, first['proposed_state'])
            mail.accept_preview(again['email_preview'])
        self.assertEqual(len(mail.messages), 1)
        body = mail.messages[0]['body']
        for text in ('Statistics older than 24 hours', 'Gold+', 'Statz hero pages', '1.18',
                     '2026-10-02', 'missing-run', '/actions/runs/1', 'Owner action:'):
            self.assertIn(text, body)

    def test_hold_retry_and_green_publication_do_not_claim_source_recovery(self):
        snapshot = self.snapshot()
        snapshot['observer_problems'] = []
        snapshot['manifest']['source_pauses'] = {'pred': 'owner hold'}
        snapshot['manifest']['required_retry'] = {'pending': True, 'blocked': False, 'attempts': 1, 'next_at': iso(-3)}
        first = self.run_entry(snapshot)
        self.assertEqual(first['proposed_state']['active'], ['publication-quiet', 'stats-age'])
        self.assertIn('Intentional source hold: pred', first['email_preview']['body'])
        self.assertIn('Temporary retry pending', first['email_preview']['body'])

        # Only publication recovered. The source dates are still stale.
        snapshot['manifest']['published_at'] = iso(0)
        partial = self.run_entry(snapshot, first['proposed_state'])
        self.assertEqual(partial['proposed_state']['active'], ['stats-age'])
        self.assertIn('pred', partial['proposed_state']['holds'])
        self.assertIn('data needs attention', partial['email_preview']['subject'])
        body = partial['email_preview']['body']
        self.assertIn('Statistics older than 24 hours: Gold+', body)
        self.assertNotIn('publication-quiet', body)
        self.assertNotIn('cleared', body)
        self.assertIn('does not establish a site outage', body)
        self.assertIn('does not establish source recovery', body)
        self.assertIsNone(self.run_entry(snapshot, partial['proposed_state'])['email_preview'])

        snapshot['manifest'] = manifest()
        clear = self.run_entry(snapshot, partial['proposed_state'])
        self.assertIn('cleared', clear['email_preview']['subject'])
        self.assertIsNone(self.run_entry(snapshot, clear['proposed_state'])['email_preview'])

    def test_clear_only_on_complete_healthy_evidence_and_remind_once_per_day(self):
        first = self.run_entry(self.snapshot())
        snapshot = {'manifest': manifest(), 'coverage_complete': False, 'observer_problems': []}
        self.assertIsNone(self.run_entry(snapshot, first['proposed_state'])['email_preview'])
        snapshot['coverage_complete'] = True
        clear = self.run_entry(snapshot, first['proposed_state'])
        self.assertIn('cleared', clear['email_preview']['subject'])
        self.assertIsNone(self.run_entry(snapshot, clear['proposed_state'])['email_preview'])
        later = NOW + dt.timedelta(hours=24)
        notice, state = owner_alerts.plan(self.snapshot(), first['proposed_state'], later)
        self.assertIsNotNone(notice)
        self.assertIsNone(owner_alerts.plan(self.snapshot(), state, later)[0])

    def hold_snapshot(self, hours):
        # Publication, check-ins and statistics stay fresh while Pred.gg ages from NOW.
        m = manifest(age=-hours, collector_age=-hours, published_at=iso(-hours),
                     pred_age=0, source_pauses={'pred': 'held on 1.18.2'})
        return {'manifest': m, 'coverage_complete': True, 'observer_problems': []}

    def test_hold_alone_gets_one_notice_and_one_reminder_only_after_seven_days(self):
        mail, state = FakeMail(), {}
        for hours in (0, 0, 24, 48, 72, 96, 120, 144, 168, 169, 169, 192, 384):
            result = owner_alerts.preview(self.hold_snapshot(hours), state, NOW + dt.timedelta(hours=hours),
                                          'will@example.invalid')
            state = result['proposed_state']
            mail.accept_preview(result['email_preview'])
            with self.subTest(hours=hours):
                self.assertEqual(len(mail.messages), 1 if hours <= 168 else 2)
        for message in mail.messages:
            self.assertIn('Intentional source hold: pred', message['body'])
            self.assertNotIn('24 hours', message['body'])
        self.assertIn('reminder', mail.messages[-1]['body'].lower())

    def test_ordinary_problem_keeps_24_hour_reminders_independent_of_a_hold(self):
        state = {}
        for hours, expect_hold, expect_problem in ((0, False, True), (6, True, False),
                                                   (23, False, False), (24, False, True),
                                                   (168, False, True), (175, True, False)):
            snapshot = self.hold_snapshot(hours)
            if hours == 0:
                snapshot['manifest']['source_pauses'] = {}
            snapshot['observer_problems'] = [{'id': 'missing-run', 'summary': 'Run missing.'}]
            notice, state = owner_alerts.plan(snapshot, state, NOW + dt.timedelta(hours=hours))
            with self.subTest(hours=hours):
                self.assertEqual(notice is not None, expect_hold or expect_problem)
                if notice:
                    self.assertEqual('Intentional source hold:' in notice['body'], expect_hold)
                    self.assertEqual('missing-run' in notice['body'], expect_problem)

    def test_ending_a_hold_exposes_stale_pred_and_a_new_hold_starts_fresh(self):
        _, state = owner_alerts.plan(self.hold_snapshot(0), {}, NOW)
        resumed = self.hold_snapshot(48)
        resumed['manifest']['source_pauses'] = {}
        stale, state = owner_alerts.plan(resumed, state, NOW + dt.timedelta(hours=48))
        self.assertIn('pred-age', stale['body'])
        restarted, state = owner_alerts.plan(self.hold_snapshot(49), state, NOW + dt.timedelta(hours=49))
        self.assertIsNotNone(restarted)
        self.assertIn('Intentional source hold: pred', restarted['body'])
        self.assertNotIn('pred-age', restarted['body'])
        self.assertNotIn('cleared', restarted['subject'])

    def test_only_this_repository_run_and_issue_links_without_whitespace_are_evidence(self):
        snapshot = self.snapshot()
        valid = [REPO + '/actions/runs/12/job/34', REPO + '/issues/264#issuecomment-123']
        snapshot['references'] = valid + [
            'https://github.com/another/project/issues/1',
            REPO + '-fork/actions/runs/2', REPO + '/pull/3/issues/4',
            REPO + '/issues/5 extra', REPO + '/actions/runs/6\nextra',
            REPO + '/issues/7\n', REPO + '/issues/8\t',
        ]
        body = self.run_entry(snapshot)['email_preview']['body']
        self.assertEqual([line for line in body.splitlines() if line.startswith('Evidence:')],
                         ['Evidence: ' + link for link in valid])
        self.assertNotIn('extra', body)

    def test_malformed_observer_rows_do_not_mask_valid_problems_or_claim_recovery(self):
        snapshot = {'manifest': manifest(), 'coverage_complete': True,
                    'observer_problems': [{'summary': 'No ID.'}, {'id': ' '}, None,
                                          {'id': 'missing-run', 'summary': 'No run.'}]}
        first = self.run_entry(snapshot)
        self.assertIn('missing-run', first['email_preview']['body'])
        self.assertNotIn('No ID.', first['email_preview']['body'])
        snapshot['observer_problems'] = [{'summary': 'No ID.'}]
        replay = self.run_entry(snapshot, first['proposed_state'])
        self.assertIsNone(replay['email_preview'])
        self.assertIn('missing-run', replay['proposed_state']['active'])

    def test_observer_summary_and_next_attempt_each_stay_on_one_line(self):
        snapshot = {'manifest': manifest(), 'coverage_complete': True,
                    'observer_problems': [{'id': 'missing-run', 'summary': 'No\r\nrun.',
                                           'next_attempt': 'Try\nagain\rtomorrow.'}]}
        body = self.run_entry(snapshot)['email_preview']['body']
        self.assertIn('No run.\nTry again tomorrow.\n', body)
        self.assertNotIn('\r', body)

    def test_omitted_observer_cannot_clear_a_problem_but_an_explicit_empty_list_can(self):
        snapshot = {'manifest': manifest(), 'coverage_complete': True,
                    'observer_problems': [{'id': 'missing-run', 'summary': 'Run missing.'}]}
        first = self.run_entry(snapshot)
        del snapshot['observer_problems']
        unknown = self.run_entry(snapshot, first['proposed_state'])
        self.assertIsNone(unknown['email_preview'])
        self.assertIn('missing-run', unknown['proposed_state']['active'])
        snapshot['observer_problems'] = []
        clear = self.run_entry(snapshot, unknown['proposed_state'])
        self.assertIn('cleared', clear['email_preview']['subject'])

    def test_overdue_queue_needs_a_review_index_to_confirm_recovery(self):
        snapshot = {'manifest': manifest(), 'coverage_complete': True, 'observer_problems': [],
                    'review_index': {'rechecks': [{'id': 'gold', 'first_queued_at': iso(30)}]}}
        first, state = owner_alerts.plan(snapshot, {}, NOW)
        self.assertIn('queue-overdue', first['body'])
        del snapshot['review_index']
        for missing in ({}, {'review_index': {}}, {'review_index': {'rechecks': ['bad']}}):
            with self.subTest(missing=missing):
                unknown, retained = owner_alerts.plan(snapshot | missing, state, NOW)
                self.assertIsNone(unknown)
                self.assertIn('queue-overdue', retained['active'])
        snapshot['review_index'] = {'rechecks': []}
        clear, _ = owner_alerts.plan(snapshot, state, NOW)
        self.assertIn('cleared', clear['subject'])

    def test_same_id_preserves_both_diagnoses_and_collapses_duplicate_rows(self):
        snapshot = {'manifest': manifest(age=25), 'coverage_complete': True, 'observer_problems': []}
        _, prior = owner_alerts.plan(snapshot, {}, NOW)
        row = {'id': 'stats-age', 'summary': 'Outside check found a delay.',
               'next_attempt': 'Check the run again.'}
        snapshot['observer_problems'] = [row, dict(row)]
        for previous in ({}, prior):
            with self.subTest(previous=previous):
                notice, state = owner_alerts.plan(snapshot, previous, NOW)
                self.assertIsNotNone(notice)
                for text in ('Statistics older than 24 hours', 'Next scheduled attempt:',
                             'Outside check found a delay.', 'Check the run again.'):
                    self.assertEqual(notice['body'].count(text), 1)
                self.assertIsNone(owner_alerts.plan(snapshot, state, NOW)[0])

    def test_invalid_manifest_or_hold_records_preserve_problems_and_report_incomplete_coverage(self):
        previous = {'active': ['missing-run'], 'notified_at': NOW.isoformat()}
        for field, bad in (('cohorts', ['bad']), ('cohorts', {'gold': 'bad'}),
                           ('required_retry', 'bad'), ('required_retry', []),
                           ('source_pauses', ['bad']), ('source_pauses', None),
                           ('holds', 'bad'), ('holds', {'pred': ['bad']}), ('holds', [])):
            with self.subTest(field=field, bad=bad):
                snapshot = self.hold_snapshot(0)
                snapshot['observer_problems'] = [{'id': 'new', 'summary': 'New alert.'}]
                prior = dict(previous)
                if field == 'holds':
                    prior['holds'] = bad
                else:
                    snapshot['manifest'][field] = bad
                notice, state = owner_alerts.plan(snapshot, prior, NOW)
                self.assertIn('Coverage incomplete', notice['body'])
                self.assertIn('New alert.', notice['body'])
                self.assertIn('missing-run', state['active'])
                self.assertNotIn('cleared', notice['subject'])

    def test_non_pred_hold_silences_only_its_age_until_one_reminder_after_a_week(self):
        state = {}
        for hours, expected in ((0, True), (24, False), (168, False), (169, True), (360, False)):
            m = manifest(age=30, pred_age=-hours, collector_age=-hours, published_at=iso(-hours),
                         source_pauses={'statz': 'owner hold'})
            snapshot = {'manifest': m, 'coverage_complete': True, 'observer_problems': []}
            notice, state = owner_alerts.plan(snapshot, state, NOW + dt.timedelta(hours=hours))
            with self.subTest(hours=hours):
                self.assertEqual(notice is not None, expected)
                if notice:
                    self.assertIn('Intentional source hold: statz', notice['body'])
                    self.assertNotIn('stats-age', notice['body'])
        m['source_pauses'] = {}
        resumed, _ = owner_alerts.plan(snapshot, state, NOW + dt.timedelta(hours=360))
        self.assertIsNotNone(resumed)
        self.assertIn('stats-age', resumed['body'])

    def test_custom_hold_keeps_unrelated_watchdog_reminders_and_survives_incomplete_check(self):
        state = {}
        for hours in (0, 12, 24):
            m = manifest(age=-hours, pred_age=30, collector_age=-hours, published_at=iso(-hours),
                         source_pauses={'omeda': 'maintenance'})
            snapshot = {'manifest': m, 'coverage_complete': True,
                        'observer_problems': [{'id': 'omeda-age', 'summary': 'Old mechanics.'}]}
            if hours == 12:
                del snapshot['observer_problems']
                m['source_pauses'] = {}
            notice, state = owner_alerts.plan(snapshot, state, NOW + dt.timedelta(hours=hours))
            with self.subTest(hours=hours):
                if hours == 12:
                    self.assertIsNone(notice)
                else:
                    self.assertIsNotNone(notice)
                    self.assertIn('pred-age', notice['body'])
                    self.assertNotIn('omeda-age', notice['body'])
                    self.assertEqual('Intentional source hold: omeda' in notice['body'], hours == 0)

    def test_inspect_link_action_requires_printed_evidence(self):
        for references, expected in (([], False), ([REPO + '/issues/1\nextra'], False),
                                     ([REPO + '/actions/runs/1/attempts/2?check=3'], True)):
            with self.subTest(references=references):
                snapshot = self.hold_snapshot(0)
                snapshot['references'] = references
                body = self.run_entry(snapshot)['email_preview']['body']
                self.assertEqual('Evidence: ' in body, expected)
                self.assertEqual('inspect the linked' in body, expected)
                self.assertIn('preserve source holds', body)

    def test_damaged_hold_history_cannot_repeat_start_or_reminder(self):
        for bad in ({'started_at': 'not a date', 'reminded': True},
                    {'started_at': '0001-01-01T00:00:00+12:00', 'reminded': False},
                    {'started_at': None, 'reminded': False}, {}, 'bad record'):
            with self.subTest(history=bad):
                state = {'holds': {'pred': bad}}
                for hours in (0, 169, 384):
                    notice, state = owner_alerts.plan(self.hold_snapshot(hours), state,
                                                       NOW + dt.timedelta(hours=hours))
                    self.assertIsNone(notice)
                    self.assertIn('pred', state['holds'])
                # A confirmed end retires even damaged history. A later hold is new.
                ended = {'manifest': manifest(pred_age=-385, age=-385, collector_age=-385,
                                               published_at=iso(-385)),
                         'coverage_complete': True, 'observer_problems': []}
                _, state = owner_alerts.plan(ended, state, NOW + dt.timedelta(hours=385))
                self.assertNotIn('pred', state['holds'])
                restart, _ = owner_alerts.plan(self.hold_snapshot(386), state, NOW + dt.timedelta(hours=386))
                self.assertIn('Intentional source hold: pred', restart['body'])

    def test_damaged_hold_container_does_not_rearm_current_holds(self):
        snapshot = self.hold_snapshot(0)
        snapshot['observer_problems'] = [{'id': 'delay', 'summary': 'Another problem.'}]
        notice, state = owner_alerts.plan(snapshot, {'holds': []}, NOW)
        self.assertIn('Coverage incomplete', notice['body'])
        self.assertIn('Another problem.', notice['body'])
        self.assertNotIn('Intentional source hold:', notice['body'])
        self.assertIsNone(owner_alerts.plan(snapshot, state, NOW)[0])

    def test_bad_nested_records_keep_valid_observations_and_prevent_recovery(self):
        for path in ('app', 'local_collector', 'patch_check', 'cohorts.gold.label',
                     'cohorts.gold.health', 'cohorts.gold.health.core_statistics',
                     'cohorts.gold.source_dates', 'cohorts.gold.source_dates.statz_hero_pages',
                     'cohorts.gold.source_dates.pred_scoped', 'cohorts.gold.last_attempt',
                     'cohorts.gold.last_attempt.errors'):
            with self.subTest(path=path):
                snapshot = self.snapshot()
                row = snapshot['manifest']
                *parents, field = path.split('.')
                for name in parents:
                    row = row[name]
                if field == 'errors':
                    row['status'] = 'failed'
                row[field] = 42
                notice, state = owner_alerts.plan(snapshot, {'active': ['old']}, NOW)
                self.assertIn('Coverage incomplete', notice['body'])
                self.assertIn('missing-run', notice['body'])
                self.assertIn('old', state['active'])

    def test_malformed_rechecks_fall_back_to_legacy_packets(self):
        packet = {'id': 'pending', 'review_due': True, 'generated_at': iso(30)}
        snapshot = {'manifest': manifest(), 'coverage_complete': True, 'observer_problems': []}
        for bad in (None, 'bad', {}, [None]):
            with self.subTest(rechecks=bad):
                snapshot['review_index'] = {'rechecks': bad, 'packets': [packet]}
                notice, _ = owner_alerts.plan(snapshot, {}, NOW)
                self.assertIsNotNone(notice)
                self.assertIn('queue-overdue', notice['body'])
                self.assertIn('current review packet', notice['body'])
        snapshot['review_index'] = {'rechecks': [], 'packets': [packet]}
        self.assertIsNone(owner_alerts.plan(snapshot, {}, NOW)[0])

    def test_losing_a_second_diagnosis_is_quiet_and_keeps_the_reminder_clock(self):
        other = {'id': 'stats-age', 'summary': 'Observer also sees a delay.'}
        state = {}
        for hours, extra, expect in ((0, True, True), (6, False, False), (23, False, False),
                                     (24, False, True), (25, True, True)):
            m = manifest(age=30, pred_age=-hours, collector_age=-hours, published_at=iso(-hours))
            snapshot = {'manifest': m, 'coverage_complete': True,
                        'observer_problems': [other] if extra else []}
            notice, state = owner_alerts.plan(snapshot, state, NOW + dt.timedelta(hours=hours))
            with self.subTest(hours=hours):
                self.assertEqual(notice is not None, expect)
                self.assertEqual(state['active'], ['stats-age'])
                self.assertEqual(state['multiple'], ['stats-age'] if extra else [])
                if not expect:
                    self.assertEqual(state['notified_at'], NOW.isoformat())
                else:
                    self.assertIn('Statistics older than 24 hours', notice['body'])

    def test_malformed_id_lists_retain_valid_ids_without_making_up_problems(self):
        snapshot = {'manifest': manifest(), 'coverage_complete': True,
                    'observer_problems': [{'id': 'new', 'summary': 'New incident.'}]}
        for field in ('active', 'multiple'):
            for bad in ('old', 42, {'old': True}, ['old', [], {}, 4, ' ', 'bad\nid']):
                with self.subTest(field=field, bad=bad):
                    previous = {'active': ['old'], 'notified_at': NOW.isoformat()}
                    previous[field] = bad
                    notice, state = owner_alerts.plan(snapshot, previous, NOW)
                    retained = field == 'multiple' or isinstance(bad, list)
                    self.assertIn('Coverage incomplete', notice['body'])
                    self.assertEqual(state['active'], ['new', 'old'] if retained else ['new'])
                    self.assertEqual(state['multiple'], ['old'] if field == 'multiple'
                                     and isinstance(bad, list) else [])

    def test_invalid_snapshot_state_and_reference_containers_are_incomplete(self):
        prior = {'active': ['old'], 'notified_at': NOW.isoformat()}
        for bad in (['bad'], 'bad', 42):
            with self.subTest(snapshot=bad):
                notice, state = owner_alerts.plan(bad, prior, NOW)
                self.assertIn('Coverage incomplete', notice['body'])
                self.assertIn('old', state['active'])
            with self.subTest(state=bad):
                notice, _ = owner_alerts.plan(self.snapshot(), bad, NOW)
                self.assertIn('Coverage incomplete', notice['body'])
        for bad in (42, True, REPO + '/issues/1', {REPO + '/issues/1': True}):
            with self.subTest(references=bad):
                snapshot = self.snapshot() | {'references': bad}
                notice, state = owner_alerts.plan(snapshot, prior, NOW)
                self.assertIn('Coverage incomplete', notice['body'])
                self.assertIn('old', state['active'])
                self.assertNotIn('Evidence:', notice['body'])
                self.assertNotIn('inspect the linked', notice['body'])

    def test_preview_accepts_only_one_well_formed_synthetic_recipient(self):
        for bad in (None, 42, [], '@example.invalid', 'a@b@example.invalid', 'a\tb@example.invalid',
                    'a\x00b@example.invalid', 'a\x7fb@example.invalid', 'a\u00a0b@example.invalid',
                    'a..b@example.invalid', '.a@example.invalid', 'a.@example.invalid',
                    'a,b@example.invalid', 'a@example.invalid\n'):
            with self.subTest(recipient=bad), self.assertRaises(ValueError):
                owner_alerts.preview(self.snapshot(), {}, NOW, bad)
        recipient = 'owner.test+preview@example.invalid'
        result = owner_alerts.preview(self.snapshot(), {}, NOW, recipient)
        self.assertEqual(result['email_preview']['to'], recipient)
        self.assertFalse(result['email_preview']['delivery_enabled'])

    def test_untrusted_fields_cannot_add_body_lines(self):
        snapshot = self.snapshot()
        m = snapshot['manifest']
        m['source_pauses'] = {'source\nname': 'Access\r\nEvidence: forged'}
        m['patch_check']['status'] = 'broken\nOwner action: forged'
        gold = m['cohorts']['gold']
        gold['label'] = 'Gold\u2028label'
        gold['patch'] = '1.18\rpatch'
        gold['health']['core_statistics']['source'] = 'Statz\u0085pages'
        body = self.run_entry(snapshot)['email_preview']['body']
        self.assertIn('source name (Access Evidence: forged)', body)
        self.assertIn('check is broken Owner action: forged', body)
        self.assertIn('Gold label: last good patch 1.18 patch', body)
        self.assertIn('source Statz pages.', body)
        self.assertIn('Statistics older than 24 hours: Gold label', body)
        self.assertEqual([line for line in body.splitlines() if line.startswith('Evidence:')],
                         ['Evidence: ' + REPO + '/actions/runs/1'])
        self.assertEqual(sum(line.startswith('Owner action:') for line in body.splitlines()), 1)
        self.assertEqual(body.splitlines(), body.split('\n'))

    def test_24_hour_threshold_and_no_real_recipient(self):
        self.assertIsNone(self.run_entry({'manifest': manifest(age=24, pred_age=24),
                                          'coverage_complete': True})['email_preview'])
        with self.assertRaises(ValueError):
            owner_alerts.preview(self.snapshot(), {}, NOW, 'owner@real.test')
