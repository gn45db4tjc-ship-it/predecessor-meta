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
        snapshot['manifest']['source_pauses'] = {'pred': 'owner hold'}
        snapshot['manifest']['required_retry'] = {'pending': True, 'next_at': iso(-3)}
        first = self.run_entry(snapshot)
        body = first['email_preview']['body']
        self.assertIn('Intentional source hold: pred', body)
        self.assertIn('Temporary retry pending', body)
        snapshot['manifest']['published_at'] = iso(0)
        partial = self.run_entry(snapshot, first['proposed_state'])
        self.assertIn('data needs attention', partial['email_preview']['subject'])
        self.assertIn('does not establish a site outage', body)
        self.assertIn('does not establish source recovery', body)

    def test_clear_only_on_complete_healthy_evidence_and_remind_once_per_day(self):
        first = self.run_entry(self.snapshot())
        snapshot = {'manifest': manifest(), 'coverage_complete': False}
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
        return {'manifest': m, 'coverage_complete': True}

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

    def test_24_hour_threshold_and_no_real_recipient(self):
        self.assertIsNone(self.run_entry({'manifest': manifest(age=24, pred_age=24),
                                          'coverage_complete': True})['email_preview'])
        with self.assertRaises(ValueError):
            owner_alerts.preview(self.snapshot(), {}, NOW, 'owner@real.test')
