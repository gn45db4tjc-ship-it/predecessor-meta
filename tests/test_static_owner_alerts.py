"""PRED-M16: exercise the offline email entry point with saved synthetic signals."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import owner_alerts
from test_static_watchdog import NOW, iso, manifest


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
                'references': ['https://github.com/example/project/actions/runs/1'],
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
        later = NOW + owner_alerts.dt.timedelta(hours=24)
        notice, state = owner_alerts.plan(self.snapshot(), first['proposed_state'], later)
        self.assertIsNotNone(notice)
        self.assertIsNone(owner_alerts.plan(self.snapshot(), state, later)[0])

    def test_24_hour_threshold_and_no_real_recipient(self):
        self.assertIsNone(self.run_entry({'manifest': manifest(age=24, pred_age=24),
                                          'coverage_complete': True})['email_preview'])
        with self.assertRaises(ValueError):
            owner_alerts.preview(self.snapshot(), {}, NOW, 'owner@real.test')
