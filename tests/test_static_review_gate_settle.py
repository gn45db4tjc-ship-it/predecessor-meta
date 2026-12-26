"""Review gate after the merge (Codex audit #239 F1, F2, F7; PRED-M12).

F1: the ranks live before the merge are recorded, and the live check afterwards requires Gold+ and each of them.
F2: a durable pending record, a revert built on the newest main, and confirmation that the revert is live; a run
that stops anywhere is finished by a later resume. F7: old nightly live-check successes expire.
"""
import datetime as dt
import http.client
import json
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import review_gate as gate

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 11, 27, 12, tzinfo=UTC)


def at(minutes):
    return (T0 + dt.timedelta(minutes=minutes)).isoformat()


class FakeOps:
    """Records every call. `verify_results` is consumed per verify call; `revert_result` may be an exception."""

    def __init__(self, merged=None, dispatch=True, verify_results=(), revert_result='revert222', now=T0):
        self.calls, self.records, self.closed = [], {}, []
        self.merged_info = merged
        self.dispatch = dispatch if isinstance(dispatch, list) else [dispatch]
        self.verify_results = list(verify_results)
        self.revert_result = revert_result
        self.clock = now
        self.next_issue = 50
        self.alarm_ok = True
        self.close_ok = True
        self.git_tiers = {'legion/carry': 'S'}   # what git says the merge changed
        self.main = set()                         # the gate's own reverts that main holds, or an exception
        self.editors = []                         # who else edited the record, or an exception
        self.acts = []                            # what others did to its issue, or an exception

    def now(self):
        return self.clock

    def dispatch_publish(self):
        self.calls.append('dispatch')
        return self.dispatch.pop(0) if len(self.dispatch) > 1 else self.dispatch[0]

    def verify(self, sha, tiers, required):
        self.calls.append(('verify', sha, dict(tiers), None if required is None else list(required)))
        result = self.verify_results.pop(0) if self.verify_results else ['still not live']
        if isinstance(result, Exception):
            raise result
        return result

    def merged(self, pr):
        self.calls.append('merged?')
        return self.merged_info

    def tiers(self, merge):
        return dict(self.git_tiers)

    def on_main(self, commit):
        if isinstance(self.main, Exception):
            raise self.main
        return str(commit) in self.main

    def other_editors(self, issue):
        if isinstance(self.editors, Exception):
            raise self.editors
        return self.editors

    def others_acts(self, issue):
        if isinstance(self.acts, Exception):
            raise self.acts
        return self.acts

    def revert(self, merge, pr, before_push):
        self.calls.append(('revert', merge))
        if isinstance(self.revert_result, Exception):
            raise self.revert_result
        before_push(self.revert_result)
        self.main.add(self.revert_result)
        return self.revert_result

    def comment(self, pr, text):
        self.calls.append(('comment', text))

    def alarm(self, title, body):
        self.calls.append(('alarm', title))
        return self.alarm_ok

    def save(self, record):
        record['updated_at'] = self.clock.isoformat()
        if not record.get('issue'):
            record['issue'] = self.next_issue; self.next_issue += 1
        self.records[record['issue']] = json.loads(json.dumps(record))
        self.calls.append(('save', record['stage']))
        return record

    def close(self, record):
        self.save(record)
        self.calls.append(('close', self.close_ok))
        if self.close_ok:
            self.closed.append(record['issue'])
        return self.close_ok

    def open_records(self):
        return [json.loads(json.dumps(r)) for i, r in self.records.items() if i not in self.closed]

    def alarms(self):
        return [c[1] for c in self.calls if c[0] == 'alarm']


def record(stage='merging', **extra):
    base = gate.new_record(7, 'head999', {'expected_ranks': ['gold', 'silver'], 'expected_tiers': {'legion/carry': 'S'}},
                           'https://github.com/o/r/actions/runs/1', now=T0)
    base.update(stage=stage, **extra)
    return base


MERGED = {'sha': 'merge111', 'head': 'head999', 'at': at(1)}


class Settle(unittest.TestCase):
    def test_a_verified_merge_closes_the_record_without_a_revert(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        self.assertEqual(gate.settle(record(), ops), 'verified')
        self.assertIn(('verify', 'merge111', {'legion/carry': 'S'}, ['gold', 'silver']), ops.calls)
        self.assertNotIn(('revert', 'merge111'), ops.calls)
        self.assertEqual(ops.alarms(), []); self.assertEqual(ops.closed, [50])

    def test_a_failed_dispatch_still_verifies_then_reverts_and_confirms_the_revert(self):
        ops = FakeOps(merged=MERGED, dispatch=[False, True], verify_results=[['gold carries old'], []])
        self.assertEqual(gate.settle(record(), ops), 'revert-confirmed')
        verifies = [c for c in ops.calls if c[0] == 'verify']
        self.assertEqual(verifies[0][1], 'merge111')
        # The revert is confirmed on every rank that was live before the merge, without the merged grades.
        self.assertEqual(verifies[1], ('verify', 'revert222', {}, ['gold', 'silver']))
        self.assertIn('publish.yml could not be dispatched', ops.records[50]['problems'])
        self.assertEqual(ops.alarms(), ['Review gate reverted PR #7']); self.assertEqual(ops.closed, [50])

    def test_each_stage_is_saved_before_the_next_starts(self):
        ops = FakeOps(merged=MERGED, verify_results=[['x'], []])
        gate.settle(record(), ops)
        order = [c for c in ops.calls if c[0] in ('save', 'revert') or c == 'dispatch']
        self.assertLess(order.index(('save', 'merged')), order.index('dispatch'))
        self.assertLess(order.index(('save', 'reverting')), order.index(('revert', 'merge111')))
        self.assertLess(order.index(('save', 'reverted')), len(order) - 1)

    def test_a_revert_that_fails_alarms_once_and_stays_pending(self):
        ops = FakeOps(merged=MERGED, verify_results=[['not live']], revert_result=gate.RevertError('push rejected'))
        self.assertEqual(gate.settle(record(), ops), 'reverting')
        self.assertEqual(ops.alarms(), ['Review gate: merge merge111 NOT reverted (PR #7)'])
        self.assertEqual(ops.closed, [])
        again = ops.open_records()[0]
        gate.settle(again, ops)                                   # a resume tries again but does not alarm twice
        self.assertEqual(len(ops.alarms()), 1)

    def test_a_revert_that_does_not_show_live_stays_pending_for_the_resume(self):
        ops = FakeOps(merged=MERGED, verify_results=[['x'], ['silver carries merged']])
        self.assertEqual(gate.settle(record(), ops), 'reverted')
        self.assertEqual(ops.alarms(), ['Review gate: revert of merge111 not confirmed live (PR #7)'])
        self.assertEqual(ops.closed, [])
        ops.verify_results = [[]]
        self.assertEqual(gate.settle(ops.open_records()[0], ops), 'revert-confirmed')
        self.assertNotIn(('revert', 'merge111'), ops.calls[ops.calls.index(('save', 'reverted')) + 1:])   # no second revert

    def test_a_pr_the_gate_did_not_merge_is_left_untouched(self):
        # Not merged at all is closed quietly. Merged some other way is left alone too, but the owner is told.
        for merged in (None, dict(MERGED, head='other'), dict(MERGED, at=at(90)), dict(MERGED, sha=None)):
            ops = FakeOps(merged=merged)
            self.assertEqual(gate.settle(record(), ops), 'refused' if merged else 'not-merged')
            self.assertEqual(len(ops.alarms()), 1 if merged else 0)
            self.assertFalse([c for c in ops.calls if c == 'dispatch' or c[0] in ('verify', 'revert')])


class CodexReviewOf243(unittest.TestCase):
    """Findings of Codex's review of PR #243 at 855a996."""

    def test_a_merge_commit_missing_from_the_checkout_is_never_judged(self):
        error = subprocess.CalledProcessError(128, ['git', 'ls-tree'])
        clock = iter(range(0, 10000, 30))
        with unittest.mock.patch.object(gate, 'fingerprint', side_effect=error), self.assertRaises(gate.Unchecked):
            gate.verify_live('merge111', {}, ['gold'], minutes=1, state=lambda: {}, sleep=lambda s: None, clock=lambda: next(clock))

    def test_the_real_verify_fetches_main_before_fingerprinting(self):
        ops, order = gate.GateOps(), []
        live = {'gold': {'fingerprint': 'fp', 'tiers': {}}}
        with unittest.mock.patch.object(ops, 'fetch_main', side_effect=lambda: order.append('fetch') or True), \
                unittest.mock.patch.object(gate, 'git', return_value='tip\n'), unittest.mock.patch.object(gate, 'live_state', return_value=live), \
                unittest.mock.patch.object(gate, 'fingerprint', side_effect=lambda sha: order.append(sha) or 'fp'):
            self.assertEqual(ops.verify('merge111', {}, ['gold']), [])
        self.assertEqual(order, ['fetch', 'merge111', 'tip'])
        with unittest.mock.patch.object(gate, 'live_state', side_effect=lambda: order.append('site') or live), \
                unittest.mock.patch.object(ops, 'fetch_main', side_effect=lambda: order.append('fetch') or True), \
                unittest.mock.patch.object(gate, 'git', return_value='tip\n'), unittest.mock.patch.object(gate, 'fingerprint', return_value='fp'):
            ops.verify('merge111', {}, ['gold'])
        self.assertEqual(order[3:], ['site', 'fetch'])     # main is read last, so a change during the download counts

    def test_an_alarm_github_did_not_create_is_sent_again_on_the_next_resume(self):
        ops = FakeOps(merged=MERGED, verify_results=[['not live']], revert_result=gate.RevertError('push rejected'))
        ops.alarm_ok = False
        gate.settle(record(), ops)
        self.assertEqual(ops.records[50]['alarmed'], [])
        ops.alarm_ok = True
        gate.settle(ops.open_records()[0], ops)
        self.assertEqual(len(ops.alarms()), 2); self.assertEqual(ops.records[50]['alarmed'], ['not-reverted'])

    def test_a_confirmed_revert_stays_open_until_its_notice_is_delivered(self):
        ops = FakeOps(merged=MERGED, verify_results=[['x'], []])
        ops.alarm_ok = False
        self.assertEqual(gate.settle(record(), ops), 'revert-confirmed')
        self.assertEqual(ops.closed, [])
        ops.alarm_ok = True
        ops.clock += dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'revert-confirmed'})
        self.assertEqual(ops.closed, [50])
        self.assertNotIn(('revert', 'merge111'), ops.calls[-5:])   # finishing the notice does not redo the work

    def test_a_record_given_up_on_stays_open_until_the_owner_is_told(self):
        ops = FakeOps(merged=MERGED)
        ops.save(record('reverted', merge='merge111', revert='revert222', attempts=gate.RESUME_LIMIT))
        ops.alarm_ok = False
        ops.clock += dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'abandoned'})
        self.assertEqual(ops.closed, [])
        ops.alarm_ok = True
        ops.clock += dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'abandoned'})
        self.assertEqual(ops.open_records(), [])
        self.assertFalse([c for c in ops.calls if c[0] in ('verify', 'revert')])


class ForgedRecords(unittest.TestCase):
    """Codex security review of PR #243: someone with Triage access can open and label an issue, so a record is
    trusted only from the workflow's own account, and every stage must match what GitHub says about the PR."""

    def issues(self, *rows):
        return json.dumps([{'number': n, 'state': 'open', 'user': {'login': login}, 'created_at': created, 'body': gate.record_body(r)}
                           for n, login, created, r in rows])

    def test_only_issues_the_workflow_opened_are_records_and_their_time_comes_from_github(self):
        ops = gate.GateOps()
        body = self.issues((1, 'github-actions[bot]', at(0), record()), (2, 'someone', at(0), record()))
        done = subprocess.CompletedProcess([], 0, stdout=body, stderr='')
        with unittest.mock.patch.object(ops, 'gh', return_value=done):
            records = ops.open_records()
        self.assertEqual([r['issue'] for r in records], [1])
        self.assertEqual(records[0]['created_at'], at(0))

    def test_a_later_stage_github_does_not_back_is_refused_without_a_revert(self):
        cases = [None,                                   # the PR was never merged
                 dict(MERGED, head='other'),             # merged at another head
                 dict(MERGED, sha='elsewhere'),          # merged as another commit than the record claims
                 dict(MERGED, at=at(-60)),               # merged before the record existed
                 dict(MERGED, at=at(300))]               # merged long after it
        for merged in cases:
            for stage in ('merged', 'reverting', 'reverted'):
                ops = FakeOps(merged=merged, verify_results=[[]])
                self.assertEqual(gate.settle(record(stage, merge='merge111', revert='revert222'), ops), 'refused', (merged, stage))
                self.assertFalse([c for c in ops.calls if c == 'dispatch' or c[0] in ('verify', 'revert')], (merged, stage))
                self.assertEqual(ops.alarms(), ['Review gate: refused a pending record for PR #7'])
                self.assertEqual(ops.closed, [50])


class Resume(unittest.TestCase):
    def test_only_records_whose_run_has_certainly_stopped_are_resumed(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        ops.save(record()); ops.clock = T0 + dt.timedelta(minutes=gate.RESUME_AFTER_MINUTES - 1)
        self.assertEqual(gate.resume(ops), {})
        ops.clock = T0 + dt.timedelta(minutes=gate.RESUME_AFTER_MINUTES)
        self.assertEqual(gate.resume(ops), {'7': 'verified'})

    def test_a_run_stopped_after_the_merge_is_finished_by_the_resume(self):
        ops = FakeOps(merged=MERGED, verify_results=[['x'], []])
        ops.save(record('merged', merge='merge111'))
        ops.clock += dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'revert-confirmed'})

    def test_after_the_limit_the_owner_gets_it_and_the_record_closes(self):
        ops = FakeOps(merged=MERGED)
        ops.save(record('reverted', merge='merge111', revert='revert222', attempts=gate.RESUME_LIMIT))
        ops.clock += dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'abandoned'})
        self.assertEqual(ops.alarms(), ['Review gate: gave up on PR #7 at stage reverted'])
        self.assertEqual(ops.open_records(), [])

    def test_the_record_survives_the_issue_body_round_trip(self):
        r = record('reverting', merge='merge111', issue=12)
        self.assertEqual(gate.parse_record(gate.record_body(r)), r)
        self.assertIsNone(gate.parse_record('an ordinary issue'))
        self.assertIsNone(gate.parse_record(gate.PENDING_MARK + '\n```json\n{"pr": "7"}\n```'))


class FinishedButOpen(unittest.TestCase):
    """Codex review of PR #243 at 965b8f6: a record whose close failed after it finished is only closed again."""

    def test_a_verified_record_whose_close_failed_is_closed_later_and_never_abandoned(self):
        for stage, merged in (('verified', MERGED), ('not-merged', None)):
            ops = FakeOps(merged=merged, verify_results=[[]])
            ops.close_ok = False
            self.assertEqual(gate.settle(record(), ops), stage)
            self.assertEqual(ops.closed, [])
            for n in range(gate.RESUME_LIMIT + 3):
                ops.clock += dt.timedelta(hours=3)
                self.assertEqual(gate.resume(ops), {'7': stage}, (stage, n))
            self.assertEqual(ops.alarms(), [])
            self.assertEqual(ops.records[50]['attempts'], 0)
            work = [c for c in ops.calls if c == 'dispatch' or c[0] in ('verify', 'revert')]
            self.assertEqual(len(work), 2 if stage == 'verified' else 0)   # the first run's dispatch and verify only
            ops.close_ok = True
            ops.clock += dt.timedelta(hours=3)
            self.assertEqual(gate.resume(ops), {'7': stage})
            self.assertEqual(ops.open_records(), [])

    def test_the_real_close_reports_a_failed_patch(self):
        ops = gate.GateOps()
        failed = subprocess.CompletedProcess([], 1, stdout='', stderr='boom')
        with unittest.mock.patch.object(ops, 'save'), unittest.mock.patch.object(ops, 'gh', return_value=failed), \
                unittest.mock.patch.object(gate.time, 'sleep'):
            self.assertFalse(ops.close({'issue': 5}))


class EditedRecordBody(unittest.TestCase):
    """Codex security review of PR #243 at 965b8f6: anyone with Write access can edit the record's body, so the body
    never decides a revert alone. The merge comes from GitHub, the grades from git, the revert from git, and a revert
    follows only a live check this run made."""

    def test_an_edited_reverting_stage_rechecks_live_and_does_not_revert_a_good_merge(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        forged = record('reverting', merge='merge111', expected_tiers={'kira/carry': 'D'}, expected_ranks=['gold', 'nonsense'])
        self.assertEqual(gate.settle(forged, ops), 'verified')
        self.assertIn(('verify', 'merge111', {'legion/carry': 'S'}, ['gold']), ops.calls)
        self.assertFalse([c for c in ops.calls if c[0] == 'revert'])

    def test_an_edited_reverting_stage_reverts_only_when_the_live_check_fails(self):
        ops = FakeOps(merged=MERGED, verify_results=[['gold carries old'], []])
        self.assertEqual(gate.settle(record('reverting', merge='merge111'), ops), 'revert-confirmed')
        calls = [c for c in ops.calls if c[0] in ('verify', 'revert')]
        self.assertEqual([c[0] for c in calls], ['verify', 'revert', 'verify'])

    def test_a_reverted_stage_with_no_revert_on_main_checks_the_merge_first(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        self.assertEqual(gate.settle(record('reverted', merge='merge111', revert='forged'), ops), 'verified')
        self.assertFalse([c for c in ops.calls if c[0] == 'revert'])

    def test_a_revert_the_gate_recorded_and_pushed_is_confirmed_not_repeated(self):
        for stage in ('reverting', 'reverted'):
            ops = FakeOps(merged=MERGED, verify_results=[[]])
            ops.main = {'revert222'}
            self.assertEqual(gate.settle(record(stage, merge='merge111', revert='revert222'), ops), 'revert-confirmed')
            self.assertIn(('verify', 'revert222', {}, ['gold', 'silver']), ops.calls)
            self.assertFalse([c for c in ops.calls if c[0] == 'revert'])

    def test_the_revert_commit_is_recorded_before_it_is_pushed(self):
        ops, seen = FakeOps(merged=MERGED, verify_results=[['bad']]), []

        class Stopped(BaseException):
            pass

        def revert(merge, pr, before_push):
            before_push('revert222'); seen.append(dict(ops.records[50])); raise Stopped
        ops.revert = revert
        with self.assertRaises(Stopped):
            gate.settle(record(issue=50), ops)
        self.assertEqual((seen[0]['stage'], seen[0]['revert']), ('reverting', 'revert222'))

    def test_main_that_cannot_be_read_keeps_the_recorded_revert(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        ops.main = gate.Unchecked('main could not be fetched')
        r = record('reverting', merge='merge111', revert='revert222', issue=50)
        self.assertEqual(gate.settle(r, ops), 'reverting')
        self.assertEqual(ops.records[50]['revert'], 'revert222')
        self.assertEqual(ops.alarms(), ['Review gate: merge merge111 could not be checked (PR #7)'])
        self.assertFalse([c for c in ops.calls if c[0] in ('verify', 'revert')])

    def test_merged_tiers_reads_the_grades_from_git(self):
        packets = {'m^1': {'grades': [{'hero': 'legion', 'role': 'carry', 'tier': 'A'}]},
                   'm': {'grades': [{'hero': 'legion', 'role': 'carry', 'tier': 'S'}, {'hero': 'kira', 'role': 'mid', 'tier': 'B'}]}}
        with unittest.mock.patch.object(gate, 'show_json', side_effect=lambda sha, path: packets[sha]), \
                unittest.mock.patch.object(gate, 'entries', side_effect=lambda packet, key: {(g['hero'], g['role']): g for g in packet[key]}):
            self.assertEqual(gate.merged_tiers('m'), {'legion/carry': 'S', 'kira/mid': 'B'})

    def test_ranks_are_kept_to_known_names(self):
        self.assertEqual(gate.trusted_ranks(['gold', 'x', 'silver']), ['gold', 'silver'])
        self.assertIsNone(gate.trusted_ranks('gold'))


@unittest.skipUnless(shutil.which('git'), 'needs git')
class RevertOnNewestMain(unittest.TestCase):
    """revert_on_main against a real repository whose main moves on while the revert is built."""

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = self.tmp / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.remote)], check=True)
        self.work = self.tmp / 'work'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(self.work)], check=True, capture_output=True)
        for k, v in (('user.name', 't'), ('user.email', 't@example.test'), ('commit.gpgsign', 'false')):
            self.git(self.work, 'config', k, v)
        self.git(self.work, 'checkout', '-q', '-b', 'main')
        (self.work / 'a.txt').write_text('base\n'); self.git(self.work, 'add', '.'); self.git(self.work, 'commit', '-qm', 'base')
        self.git(self.work, 'checkout', '-q', '-b', 'review')
        (self.work / 'review.json').write_text('{"tier": "S"}\n'); self.git(self.work, 'add', '.'); self.git(self.work, 'commit', '-qm', 'review')
        self.git(self.work, 'checkout', '-q', 'main')
        self.git(self.work, 'merge', '-q', '--no-ff', '-m', 'Merge review', 'review')
        self.merge = self.git(self.work, 'rev-parse', 'HEAD')
        self.git(self.work, 'push', '-q', 'origin', 'main')
        self.other = self.tmp / 'other'
        subprocess.run(['git', 'clone', '-q', str(self.remote), str(self.other)], check=True, capture_output=True)
        for k, v in (('user.name', 'o'), ('user.email', 'o@example.test'), ('commit.gpgsign', 'false')):
            self.git(self.other, 'config', k, v)

    def runner(self):
        return lambda *a: subprocess.run(['git', *a], cwd=self.work, capture_output=True, text=True)

    def advance_main(self, name):
        (self.other / name).write_text('later\n'); self.git(self.other, 'add', '.'); self.git(self.other, 'commit', '-qm', name)
        self.git(self.other, 'pull', '-q', '--rebase', 'origin', 'main'); self.git(self.other, 'push', '-q', 'origin', 'HEAD:main')

    def test_main_advancing_during_the_revert_is_retried_on_the_new_tip(self):
        moved = []

        def before_push(commit):
            if not moved:                         # another commit lands on main after this attempt fetched it
                self.advance_main('later.txt'); moved.append(1)

        revert = gate.revert_on_main(self.merge, 7, str(self.remote), git_run=self.runner(), sleep=lambda s: None, before_push=before_push)
        self.assertEqual(moved, [1])
        tip = self.git(self.remote, 'rev-parse', 'main')
        self.assertEqual(revert, tip)
        files = self.git(self.remote, 'ls-tree', '--name-only', 'main').split()
        self.assertIn('later.txt', files)         # the other commit is kept
        self.assertNotIn('review.json', files)    # and the merge is undone

    def test_a_push_that_arrived_but_looked_rejected_is_not_repeated(self):
        plain, pushed = self.runner(), []

        def run(*a):
            done = plain(*a)
            if 'push' in a:
                pushed.append(a); done.returncode, done.stderr = 1, 'connection lost'
            return done
        revert = gate.revert_on_main(self.merge, 7, str(self.remote), git_run=run, sleep=lambda s: None)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'main'), revert)

    def test_a_changed_main_stops_the_revert(self):
        """The check runs on every newly fetched main, so also when main moves on between two attempts."""
        checked = []

        def check():
            checked.append(self.git(self.work, 'rev-parse', 'origin/main'))
            if len(checked) == 2:
                raise gate.PacketChanged('newer')
        with self.assertRaises(gate.PacketChanged):
            gate.revert_on_main(self.merge, 7, str(self.remote), git_run=self.runner(), sleep=lambda s: None, check=check,
                                before_push=lambda commit: self.advance_main('later.txt'))
        self.assertEqual(checked[0], self.merge); self.assertNotEqual(checked[1], self.merge)
        self.assertIn('review.json', self.git(self.remote, 'ls-tree', '--name-only', 'main').split())

    def test_git_that_cannot_revert_raises(self):
        for broken in ('fetch', 'checkout', 'revert'):
            plain = self.runner()
            run = lambda *a: subprocess.CompletedProcess(a, 1, '', 'broken') if broken in a else plain(*a)
            with self.assertRaises(gate.RevertError):
                gate.revert_on_main(self.merge, 7, str(self.remote), git_run=run, sleep=lambda s: None)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'main'), self.merge)

    def test_a_push_that_keeps_failing_raises(self):
        with self.assertRaises(gate.RevertError):
            gate.revert_on_main(self.merge, 7, str(self.tmp / 'missing.git'), git_run=self.runner(), sleep=lambda s: None)


class ExpectedRanks(unittest.TestCase):
    def state(self, **fps):
        return {r: ({'problem': fp} if fp.startswith('bad') else {'fingerprint': fp, 'tiers': {}}) for r, fp in fps.items()}

    def test_the_pre_merge_live_set_is_what_a_merge_must_keep(self):
        self.assertEqual(gate.available_ranks(self.state(gold='old', silver='old', bronze='bad digest')), ['gold', 'silver'])

    def test_a_previously_live_rank_that_is_missing_or_stale_fails(self):
        self.assertEqual(gate.verified(self.state(gold='fp'), 'fp', {}, ['gold', 'silver']),
                         ['silver was live before the merge and is missing now'])
        self.assertEqual(gate.verified(self.state(gold='fp', silver='old'), 'fp', {}, ['gold', 'silver']), ['silver carries old, not fp'])

    def test_gold_is_required_even_when_nothing_was_live_before(self):
        self.assertEqual(gate.verified({}, 'fp', {}, []), ['gold was live before the merge and is missing now'])

    def test_a_rank_unavailable_before_the_merge_may_stay_unavailable(self):
        self.assertEqual(gate.verified(self.state(gold='fp', paragon='bad no bundle'), 'fp', {}, ['gold']), [])

    def test_an_empty_live_manifest_never_verifies(self):
        self.assertTrue(gate.verified({}, 'fp', {}, ['gold', 'silver']))
        self.assertTrue(gate.verified({}, 'fp', {}))


class VerifyLiveRetries(unittest.TestCase):
    def test_a_transient_non_json_answer_is_retried_within_the_window(self):
        answers = [json.JSONDecodeError('Expecting value', '<html>', 0), {'gold': {'fingerprint': 'fp', 'tiers': {}}}]

        def state():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        clock = iter(range(0, 10000, 60))
        with unittest.mock.patch.object(gate, 'fingerprint', return_value='fp'):
            self.assertEqual(gate.verify_live('deadbeef', {}, ['gold'], minutes=5, state=state, sleep=lambda s: None,
                                              clock=lambda: next(clock)), [])
        self.assertEqual(answers, [])


class SwitchFromCurrentMain(unittest.TestCase):
    """Audit #239 F7: the auto-merge switch is read from main as it is now, not from the PR event's base."""

    def test_the_newest_main_is_used_after_a_fetch(self):
        calls = []

        def git(*args, binary=False):
            calls.append(args[0])
            return 'c' * 40 + '\n' if args[0] == 'rev-parse' else ''
        with unittest.mock.patch.object(gate, 'git', side_effect=git):
            self.assertEqual(gate.current_main('a' * 40), 'c' * 40)
        self.assertEqual(calls, ['fetch', 'rev-parse'])

    def test_an_unreadable_main_falls_back_to_the_event_base(self):
        with unittest.mock.patch.object(gate, 'git', side_effect=subprocess.CalledProcessError(128, ['git'])):
            self.assertEqual(gate.current_main('a' * 40), 'a' * 40)

    def test_decide_reads_the_switch_from_current_main(self):
        text = Path(gate.__file__).read_text(encoding='utf-8')
        self.assertIn("show_json(current_main(args.base), 'free_hosting.json')", text)
        self.assertNotIn("show_json(args.base, 'free_hosting.json')", text)


class NightlyAge(unittest.TestCase):
    def runs(self, *hours):
        return [{'conclusion': 'success', 'createdAt': (T0 - dt.timedelta(hours=h)).isoformat().replace('+00:00', 'Z')} for h in hours]

    def test_two_recent_successes_pass(self):
        self.assertEqual(gate.nightly_conclusions(T0, self.runs(17, 41)), ['success', 'success'])

    def test_one_dropped_scheduled_run_is_tolerated(self):
        self.assertEqual(gate.nightly_conclusions(T0, self.runs(41, 65)), ['success', 'success'])

    def test_old_successes_expire(self):
        self.assertEqual(gate.nightly_conclusions(T0, self.runs(80, 104)), ['expired', 'expired'])
        self.assertEqual(gate.nightly_conclusions(T0, self.runs(20, 80)), ['success', 'expired'])

    def test_a_run_with_no_or_a_future_start_time_is_expired(self):
        self.assertEqual(gate.nightly_conclusions(T0, [{'conclusion': 'success'}, {'conclusion': 'success', 'createdAt': at(60)}]),
                         ['expired', 'expired'])

    def test_expired_runs_make_auto_merge_wait(self):
        self.assertNotEqual(list(gate.nightly_conclusions(T0, self.runs(80, 104))[:2]), ['success', 'success'])


class UnreadableAnswers(unittest.TestCase):
    """A cut-off or malformed answer never stops the gate between a merge and its revert (found while combining
    PRs #238 and #243)."""

    def test_a_cut_off_or_deeply_nested_answer_is_retried_until_the_deadline(self):
        for error in (http.client.IncompleteRead(b'x'), http.client.BadStatusLine(''), ConnectionResetError()):
            for answers in ([error, None], [error]):
                clock = iter(range(0, 10 ** 6, 600))

                def state():
                    answer = answers.pop(0) if len(answers) > 1 else answers[0]
                    if answer is None:
                        return {'gold': {'fingerprint': 'f', 'tiers': {}}}
                    raise answer
                expect_pass = len(answers) == 2
                with unittest.mock.patch.object(gate, 'fingerprint', return_value='f'):
                    check = lambda: gate.verify_live('m', {}, ['gold'], state=state, sleep=lambda s: None, clock=lambda: next(clock))
                    if expect_pass:
                        self.assertEqual(check(), [], error)
                    else:   # a site that never answered says nothing about the merge
                        self.assertRaises(gate.Unchecked, check)
        deep = b'[' * 200000
        with self.assertRaises(gate.LiveManifestError):
            gate.live_state('https://s/', fetch=lambda url: deep)
        cohort = {'url': 'b.json', 'sha256': gate.hashlib.sha256(deep).hexdigest()}
        self.assertIn('not JSON', gate.live_rank('https://s/', 'gold', cohort, lambda url: deep)['problem'])

    def test_a_status_update_github_refuses_does_not_stop_the_revert(self):
        ops = gate.GateOps()
        failed = subprocess.CompletedProcess([], 1, '', 'HTTP 502')
        with unittest.mock.patch.object(gate.subprocess, 'run', return_value=failed), unittest.mock.patch.object(gate.time, 'sleep'):
            self.assertEqual(ops.save(record(issue=50))['issue'], 50)
            with self.assertRaises(RuntimeError):   # but nothing may merge without a record
                ops.save(record())

    def test_a_late_merged_answer_is_waited_for(self):
        ops = gate.GateOps()
        answer = lambda **d: subprocess.CompletedProcess([], 0, json.dumps(d), '')
        yes = dict(merged=True, merge_commit_sha='m', head={'sha': 'h'}, base={'ref': 'main'}, merged_at=at(1))
        no = answer(merged=False, head={'sha': 'h'})
        with unittest.mock.patch.object(gate.time, 'sleep'):
            for first in (answer(merged=False), answer(**dict(yes, merge_commit_sha=None)), subprocess.CompletedProcess([], 1, '', '502')):
                with unittest.mock.patch.object(gate.subprocess, 'run', side_effect=[first, first, answer(**yes)]):
                    self.assertEqual(ops.merged(7)['sha'], 'm')
            for unusable in (answer(**dict(yes, merge_commit_sha=None)), answer(**dict(yes, merged_at=None)), answer(**dict(yes, merged='yes')), answer(merged=False), answer(message='x'), subprocess.CompletedProcess([], 0, '[]', '')):
                with unittest.mock.patch.object(gate.subprocess, 'run', return_value=unusable), self.assertRaises(RuntimeError):
                    ops.merged(7)   # no head to look for on main, or no answer at all, is never "not merged"
            asked = []
            run = lambda command, **kwargs: (subprocess.CompletedProcess([], 0, 'main000\n', '') if command[0] == 'git'
                                             else asked.append(1) or no)
            with unittest.mock.patch.object(gate.subprocess, 'run', side_effect=run):
                self.assertIsNone(ops.merged(7)); self.assertEqual(len(asked), gate.MERGE_ANSWERS)

    def test_a_merge_that_is_not_the_recorded_one_is_never_closed_silently(self):
        for merged in (dict(MERGED, head='other'), dict(MERGED, at=at(300)), dict(MERGED, sha=None)):
            ops = FakeOps(merged=merged)
            self.assertEqual(gate.settle(record(), ops), 'refused')
            self.assertEqual(ops.alarms(), ['Review gate: refused a pending record for PR #7'])
            ops = FakeOps(merged=merged); ops.alarm_ok = False
            gate.settle(record(), ops); self.assertEqual(ops.closed, [])

    def test_the_run_that_wrote_the_record_settles_without_finding_it_again(self):
        with tempfile.TemporaryDirectory() as temp:
            changes, out = Path(temp, 'changes.json'), Path(temp, 'pending.json')
            changes.write_text(json.dumps({'expected_ranks': ['gold'], 'expected_tiers': {}}))
            made = subprocess.CompletedProcess([], 0, json.dumps({'number': 50, 'created_at': at(0)}), '')
            with unittest.mock.patch.object(gate.subprocess, 'run', return_value=made):
                self.assertEqual(gate.main(['record', '--pr', '7', '--head', 'head999', '--changes', str(changes), '--out', str(out)]), 0)
            ops = FakeOps(merged=MERGED, verify_results=[[]])
            ops.open_records = lambda: self.fail('looked for the record again')
            with unittest.mock.patch.object(gate, 'GateOps', return_value=ops):
                self.assertEqual(gate.main(['settle', '--pr', '7', '--record', str(out)]), 0)
            self.assertEqual(ops.closed, [50])

    def test_a_brief_github_error_does_not_hide_the_merge(self):
        ops = gate.GateOps()
        good = subprocess.CompletedProcess([], 0, json.dumps({'merged': True, 'merge_commit_sha': 'm', 'head': {'sha': 'h'}, 'base': {'ref': 'main'}, 'merged_at': at(1)}), '')
        bad = subprocess.CompletedProcess([], 1, '', 'HTTP 502')
        with unittest.mock.patch.object(gate.time, 'sleep'):
            with unittest.mock.patch.object(gate.subprocess, 'run', side_effect=[bad, bad, good]):
                self.assertEqual(ops.merged(7), {'sha': 'm', 'head': 'h', 'at': at(1)})
            with unittest.mock.patch.object(gate.subprocess, 'run', return_value=bad), self.assertRaises(RuntimeError):
                ops.merged(7)
            for merged, head in ((False, None), (False, 'x'), (True, None)):   # a head that is no object is no crash
                odd = subprocess.CompletedProcess([], 0, json.dumps({'merged': merged, 'merge_commit_sha': 'm', 'head': head, 'base': head}), '')
                with unittest.mock.patch.object(gate.subprocess, 'run', return_value=odd):
                    self.assertRaises(RuntimeError, ops.merged, 7)

    def test_a_merge_into_another_branch_is_refused(self):
        answer = {'merged': True, 'merge_commit_sha': 'merge111', 'head': {'sha': 'head999'}, 'base': {'ref': 'other'}, 'merged_at': MERGED['at']}
        done = subprocess.CompletedProcess([], 0, json.dumps(answer), '')
        with unittest.mock.patch.object(gate.subprocess, 'run', return_value=done):
            ops = FakeOps(merged=gate.GateOps().merged(7))
        self.assertEqual(gate.settle(record(), ops), 'refused')
        self.assertEqual(ops.alarms(), ['Review gate: refused a pending record for PR #7'])


class NotThisMergesFault(unittest.TestCase):
    """Pre-review of the combined PR: a failed check that says nothing about the merge reverted a good one, and an
    unanswered merge told nobody."""

    def verify(self, fetches, fingerprints, live):
        """GateOps.verify against a fake git and site. Each argument is a list read once per poll; the last one repeats."""
        ops, clock = gate.GateOps(), iter(range(0, 10 ** 6, 60))
        nth = lambda values: values.pop(0) if len(values) > 1 else values[0]
        packet = {'guidance': {'meta_review': {'entries': [{'slug': 'legion', 'role': 'carry', 'tier': 'A'}]}}}
        current = {}

        def fetch():
            current.update(nth(fingerprints)); return nth(fetches)
        with unittest.mock.patch.object(ops, 'fetch_main', side_effect=fetch), unittest.mock.patch.object(gate, 'git', return_value='tip'), \
                unittest.mock.patch.object(gate, 'fingerprint', side_effect=lambda sha: current[sha]), \
                unittest.mock.patch.object(gate, 'show_json', return_value=packet), \
                unittest.mock.patch.object(gate.time, 'sleep'), unittest.mock.patch.object(gate.time, 'time', side_effect=lambda: next(clock)), \
                unittest.mock.patch.object(gate, 'live_state', side_effect=lambda: nth(live)):
            return ops.verify('m', {'legion/carry': 'S'}, ['gold'])

    def site(self, fp, tier):
        return {'gold': {'fingerprint': fp, 'tiers': {'legion/carry': tier}}}

    def test_a_git_outage_after_the_merge_is_waited_out(self):
        same = [{'m': 'new', 'tip': 'new'}]
        self.assertEqual(self.verify([False, False, True], same, [self.site('new', 'S')]), [])
        with self.assertRaises(gate.Unchecked):
            self.verify([False], same, [self.site('new', 'S')])
        # Git lost later: an earlier reading of main neither verifies the site nor condemns the merge (Codex verify, finding 4).
        for site in (self.site('new', 'S'), self.site('old', 'B')):
            with self.assertRaises(gate.Unchecked):
                self.verify([True, False], same, [self.site('old', 'B'), site])
        # A short outage at the deadline is waited out, in both directions.
        for site, good in ((self.site('new', 'S'), True), (self.site('old', 'B'), False)):
            problems = self.verify([True] + [False] * 31 + [True], same, [self.site('old', 'B'), site])
            self.assertEqual(not problems, good)

    def test_a_site_that_stops_answering_never_condemns_the_merge(self):
        def state():
            raise OSError('down')
        with self.assertRaises(gate.Unchecked), unittest.mock.patch.object(gate, 'fingerprint', return_value='f'):
            clock = iter(range(0, 10 ** 6, 60))
            gate.verify_live('m', {}, ['gold'], state=state, sleep=lambda s: None, clock=lambda: next(clock))
        with unittest.mock.patch.object(gate, 'fingerprint', return_value='f'):   # a broken publication is an answer
            clock = iter(range(0, 10 ** 6, 60))
            bad = lambda: gate.live_state('https://s/', fetch=lambda url: b'{}')
            self.assertIn('invalid', gate.verify_live('m', {}, ['gold'], state=bad, sleep=lambda s: None, clock=lambda: next(clock))[0])

    def test_a_packet_changed_after_the_merge_is_never_verified(self):
        """Second review of PR #285, F1: whichever packet the site carries, and also when main changes during the wait."""
        same, moved = {'m': 'new', 'tip': 'new'}, {'m': 'new', 'tip': 'later'}
        for site in (self.site('later', 'S'), self.site('new', 'S'), self.site('old', 'B')):
            with self.assertRaises(gate.PacketChanged):
                self.verify([True], [moved], [site])
        with self.assertRaises(gate.PacketChanged):
            self.verify([True], [same, moved], [self.site('old', 'B'), self.site('later', 'S')])

    def test_a_bad_merge_still_fails(self):
        self.assertTrue(self.verify([True], [{'m': 'new', 'tip': 'new'}], [self.site('old', 'B')]))
        self.assertTrue(self.verify([True], [{'m': 'new', 'tip': 'new'}], [self.site('new', 'B')]))

    def test_a_merge_the_check_cannot_judge_is_kept_pending_and_the_owner_is_told_once(self):
        ops = FakeOps(merged=MERGED, verify_results=[gate.Unchecked('git'), gate.Unchecked('git'), []])
        self.assertEqual(gate.settle(record(), ops), 'merged')
        self.assertEqual(ops.alarms(), ['Review gate: merge merge111 could not be checked (PR #7)'])
        for stage in ('merged', 'verified'):
            ops.clock += dt.timedelta(hours=3)
            self.assertEqual(gate.resume(ops), {'7': stage})
        self.assertEqual(len(ops.alarms()), 1)
        self.assertFalse([c for c in ops.calls if c[0] == 'revert'])
        ops = FakeOps(merged=MERGED, verify_results=[['bad'], gate.Unchecked('git')])
        self.assertEqual(gate.settle(record(), ops), 'reverted')
        self.assertEqual(ops.alarms(), ['Review gate: revert of merge111 not confirmed live (PR #7)'])

    def test_an_unanswered_merge_alarms_and_stays_pending(self):
        for error in (RuntimeError('HTTP 502'), json.JSONDecodeError('x', '', 0), OSError('gh')):
            ops = FakeOps()
            ops.merged = lambda pr: (_ for _ in ()).throw(error)
            with self.assertRaises(type(error)):
                gate.settle(record(issue=50), ops)
            self.assertEqual(ops.alarms(), ['Review gate: cannot tell whether PR #7 merged'])
            self.assertEqual((ops.closed, ops.records[50]['stage'], ops.records[50]['alarmed']), ([], 'merging', ['unanswered']))

    def test_not_merged_is_believed_only_when_git_says_main_does_not_hold_the_head(self):
        ops, answer = gate.GateOps(), subprocess.CompletedProcess([], 0, json.dumps({'merged': False, 'head': {'sha': 'h'}}), '')
        for code, listed, believed in ((0, 'a\nh\n', False), (0, 'a\nb\n', True), (128, '', False), (1, 'a\n', False), (0, '', False)):
            def run(command, **kwargs):
                return subprocess.CompletedProcess([], code, listed, '') if 'rev-list' in command else answer
            with unittest.mock.patch.object(gate.time, 'sleep'), unittest.mock.patch.object(gate.subprocess, 'run', side_effect=run):
                with unittest.mock.patch.object(ops, 'fetch_main', return_value=False), self.assertRaises(RuntimeError):
                    ops.merged(7)
                with unittest.mock.patch.object(ops, 'fetch_main', return_value=True):
                    if believed:
                        self.assertIsNone(ops.merged(7))
                    else:
                        self.assertRaises(RuntimeError, ops.merged, 7)

    def test_a_git_error_after_not_merged_keeps_the_record_and_alarms(self):
        """Codex verify of PR #285, finding 2, through the real merged() and settle()."""
        real, ops = gate.GateOps(), FakeOps()
        answer = subprocess.CompletedProcess([], 0, json.dumps({'merged': False, 'head': {'sha': 'h'}}), '')
        run = lambda command, **kwargs: subprocess.CompletedProcess([], 128, '', 'fatal') if command[0] == 'git' and 'fetch' not in command else answer
        ops.merged = real.merged
        with unittest.mock.patch.object(gate.time, 'sleep'), unittest.mock.patch.object(gate.subprocess, 'run', side_effect=run), \
                self.assertRaises(gate.Unchecked):
            gate.settle(record(issue=50), ops)
        self.assertEqual((ops.closed, ops.alarms()), ([], ['Review gate: cannot tell whether PR #7 merged']))

    def test_no_label_cancels_a_running_gate(self):
        text = (Path(gate.__file__).parent / '.github' / 'workflows' / 'review-gate.yml').read_text(encoding='utf-8')
        self.assertIn("github.event.action == 'labeled' && github.event.label.name != 'automated-review' && github.run_id ||", text)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request_target' && github.event.action != 'labeled' }}", text)
        self.assertIn("  workflow_run:\n    workflows: ['Daily data and patch-aware publication']", text)
        publish = (Path(gate.__file__).parent / '.github' / 'workflows' / 'publish.yml').read_text(encoding='utf-8')
        self.assertIn('name: Daily data and patch-aware publication\n', publish)


class WrongShapedRecords(unittest.TestCase):
    WRONG = (None, True, 5, -1, 1.5, 'x', [], [1, None], {}, {'a': [1]}, [[]])

    def test_no_wrong_value_in_any_field_stops_the_resume(self):
        for stage in ('merging', 'merged', 'reverting', 'reverted') + gate.FINISHED:
            for field in record():
                if field == 'pr':
                    continue
                for value in self.WRONG:
                    with self.subTest(stage=stage, field=field, value=value):
                        parsed = gate.parse_record(gate.record_body(dict(record(stage=stage, issue=50), **{field: value})))
                        parsed['issue'], parsed['created_at'] = 50, at(0)   # as open_records() sets them
                        ops = FakeOps(merged=MERGED, verify_results=[['x'], []], now=T0 + dt.timedelta(minutes=300))
                        ops.records[50] = parsed
                        self.assertNotIn('error', gate.resume(ops).values())

    def test_a_record_without_a_real_pr_number_or_nested_too_deeply_is_no_record(self):
        for value in (None, True, '7', 7.0, [7]):
            self.assertIsNone(gate.parse_record(gate.record_body(dict(record(), pr=value))))
        self.assertIsNone(gate.parse_record(gate.PENDING_MARK + '\n```json\n' + '[' * 200000 + '\n```\n'))

    def test_a_record_dated_in_the_future_is_still_resumed(self):
        rows = [record(updated_at=at(m)) for m in (4, 60 * 24 * 365)]
        self.assertEqual(gate.due_records(rows, now=T0), [rows[1]])

    def test_one_record_that_fails_does_not_hold_up_the_next(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]], now=T0 + dt.timedelta(minutes=300))
        ops.records = {50: record(issue=50, pr=8), 51: record(issue=51)}
        merged = ops.merged
        ops.merged = lambda pr: merged(pr) if pr == 7 else (_ for _ in ()).throw(RuntimeError('HTTP 502'))
        self.assertEqual(gate.resume(ops), {'8': 'error', '7': 'verified'})


class OnlyTheOwnersPushes(unittest.TestCase):
    """Codex security review of PR #285: a collaborator who can push to a review PR's branch must not reach main."""

    def run_command(self, pushes, head='head999'):
        answers = [json.dumps({'head': {'ref': 'review/recheck-1'}}), pushes if isinstance(pushes, str) else json.dumps(pushes)]
        ops = gate.GateOps(); ops.repo = 'owner/repo'
        with unittest.mock.patch.object(ops, 'gh', side_effect=[subprocess.CompletedProcess([], 0, a, '') for a in answers]) as asked, \
                unittest.mock.patch.object(gate, 'GateOps', return_value=ops):
            code = gate.main(['pushes', '--pr', '7', '--head', head])
        self.assertIn('activity?ref=refs%2Fheads%2Freview%2Frecheck-1&', asked.call_args.args[1])
        return code

    def test_every_push_to_the_branch_must_be_the_owners(self):
        push = lambda login, after: {'actor': {'login': login} if login else None, 'after': after, 'activity_type': 'push'}
        self.assertEqual(self.run_command([push('owner', 'head999'), push('owner', 'older')]), 0)
        for refused in ([push('someone', 'head999'), push('owner', 'older')], [push('owner', 'head999'), push('someone', 'older')],
                        [push(None, 'head999')], [push('owner', 'older')], [], [push('owner', 'head999')] * 100, '{"message": "x"}', 'null', ''):
            self.assertEqual(self.run_command(refused), 1, refused)


class PacketsInGit(unittest.TestCase):
    """Review of PR #285, F1 and F2, on a real repository: the packet a commit publishes, and a revert on main that must
    never pass for a newer packet."""

    SUPPORT = "PATH = Path(__file__).with_name('patch-9.json')\nADDITIONS_PATH = Path(__file__).with_name('more.json')\n"

    @unittest.skipUnless(shutil.which('git'), 'needs git')
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patcher = unittest.mock.patch.object(gate, 'ROOT', self.root); patcher.start(); self.addCleanup(patcher.stop)
        self.git('init', '-q', '-b', 'main'); self.git('config', 'user.name', 't'); self.git('config', 'user.email', 't@example.com')
        self.git('config', 'core.autocrlf', 'false')
        self.commit('start', **{'patch_support.py': self.SUPPORT, 'patch-9.json': '{}', 'more.json': '{}', 'reviewed_guidance.json': self.packet('A')})
        self.git('checkout', '-q', '-b', 'review'); self.commit('review', **{'reviewed_guidance.json': self.packet('S')})
        self.git('checkout', '-q', 'main'); self.git('merge', '-q', '--no-ff', '-m', 'Merge pull request #7', 'review')
        self.merge = self.git('rev-parse', 'HEAD')

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def packet(self, tier, note=''):
        return json.dumps({'note': note, 'guidance': {'meta_review': {'entries': [{'slug': 'legion', 'role': 'carry', 'tier': tier}]}}})

    def commit(self, message, **files):
        for name, text in files.items():
            (self.root / name).write_text(text, encoding='utf-8')
        self.git('add', '-A'); self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def check(self, tip, live):
        clock = iter(range(0, 10 ** 6, 600))
        state = lambda: {'gold': {'fingerprint': gate.fingerprint(live), 'tiers': {}}}
        return gate.verify_live(self.merge, {}, ['gold'], state=state, sleep=lambda s: None, clock=lambda: next(clock),
                                packet=lambda: gate.expected_packet(self.merge, {}, tip))

    def test_every_packet_file_counts(self):
        before = gate.fingerprint('HEAD')
        for name in ('reviewed_guidance.json', 'patch-9.json', 'more.json'):
            after = gate.fingerprint(self.commit(name, **{name: '{"changed": "%s"}' % name}))
            self.assertNotEqual(after, before, name); before = after
        with self.assertRaises(ValueError):
            gate.fingerprint(self.commit('renamed', **{'patch_support.py': 'PATH = 1\n'}))

    def test_any_packet_change_the_gate_did_not_make_goes_to_the_owner(self):
        by_git = lambda: (self.git('revert', '-m', '1', '--no-edit', self.merge), self.git('rev-parse', 'HEAD'))[1]
        by_hand = lambda: self.commit('Undo the review', **{'reviewed_guidance.json': self.packet('A')})
        reverted_with_more = lambda: self.commit('Undo and add', **{'reviewed_guidance.json': self.packet('A', 'more'), 'more.json': '{"x": 1}'})
        newer = lambda: self.commit('newer', **{'reviewed_guidance.json': self.packet('S', 'newer')})
        for make in (by_git, by_hand, reverted_with_more, newer):
            self.git('reset', '-q', '--hard', self.merge)
            tip = make()
            with self.assertRaises(gate.PacketChanged):
                self.check(tip, tip)

    def test_main_that_holds_the_merged_packet_is_checked_as_usual(self):
        other = self.commit('code only', **{'app.py': 'x = 1'})
        self.assertEqual(self.check(other, self.merge), [])
        self.git('revert', '-m', '1', '--no-edit', self.merge); revert = self.git('rev-parse', 'HEAD')
        self.git('revert', '--no-edit', revert); back = self.git('rev-parse', 'HEAD')
        self.assertEqual(self.check(back, back), [])       # the merged packet is on main again
        with self.assertRaises(gate.PacketChanged):         # and the gate's own revert is not confirmed
            gate.expected_packet(revert, {}, back)

    def test_a_missing_packet_file_is_not_judged(self):
        (self.root / 'more.json').unlink(); tip = self.commit('gone')
        with self.assertRaises(ValueError):
            gate.fingerprint(tip)
        with self.assertRaises(gate.PacketChanged):          # main lost it after the merge
            self.check(tip, self.merge)
        with self.assertRaises(gate.Unchecked) as caught:    # the commit itself never had it
            clock = iter(range(0, 10 ** 6, 600))
            gate.verify_live(tip, {}, ['gold'], state=dict, sleep=lambda s: None, clock=lambda: next(clock))
        self.assertNotIsInstance(caught.exception, gate.PacketChanged)

    def test_a_missing_file_and_a_failed_read_are_told_apart(self):
        self.assertIsNone(gate.show(self.merge, 'nothing.json'))
        with self.assertRaises(subprocess.CalledProcessError):
            gate.show('0' * 40, 'more.json')
        real = gate.git

        def broken(*args, **kwargs):
            if args[0] == 'show':
                raise subprocess.CalledProcessError(128, args)
            return real(*args, **kwargs)
        with unittest.mock.patch.object(gate, 'git', side_effect=broken), self.assertRaises(subprocess.CalledProcessError):
            gate.show(self.merge, 'more.json')

    def test_only_a_listing_of_main_says_that_a_commit_is_not_there(self):
        self.git('update-ref', 'refs/remotes/origin/main', self.merge)
        self.assertTrue(gate.main_holds(self.merge)); self.assertFalse(gate.main_holds('0' * 40))
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        with self.assertRaises(gate.Unchecked):
            gate.main_holds(self.merge)

    def test_the_real_ops_read_main_and_the_grades(self):
        ops = gate.GateOps()
        self.git('update-ref', 'refs/remotes/origin/main', self.merge)
        with unittest.mock.patch.object(ops, 'fetch_main', return_value=True):
            self.assertEqual(ops.tiers(self.merge), {'legion/carry': 'S'})
            self.assertIsNone(ops.tiers('0' * 40))          # unreadable, not "no grades changed"
            wrong = {'gold': {'fingerprint': gate.fingerprint(self.merge), 'tiers': {'legion/carry': 'B'}}}
            clock = iter(range(0, 10 ** 6, 600))
            with unittest.mock.patch.object(gate, 'live_state', return_value=wrong), unittest.mock.patch.object(gate.time, 'sleep'), \
                    unittest.mock.patch.object(gate.time, 'time', side_effect=lambda: next(clock)):
                self.assertIn('legion/carry', ' '.join(ops.verify(self.merge, None, ['gold'])))
            self.git('revert', '-m', '1', '--no-edit', self.merge); revert = self.git('rev-parse', 'HEAD')
            self.assertFalse(ops.on_main(revert))           # built, never pushed
            self.git('update-ref', 'refs/remotes/origin/main', revert)
            self.assertTrue(ops.on_main(revert)); self.assertFalse(ops.on_main('--all'))
            with unittest.mock.patch.dict(gate.os.environ, {'WRITER': 'secret'}), \
                    unittest.mock.patch.object(gate, 'revert_on_main', side_effect=lambda *a, check, **k: check()), \
                    self.assertRaises(gate.PacketChanged):  # the real check stops a revert of what main no longer holds
                ops.revert(self.merge, 7, None)
        with unittest.mock.patch.object(ops, 'fetch_main', return_value=False), self.assertRaises(gate.Unchecked):
            ops.on_main(revert)


class ActsOfOthers(unittest.TestCase):
    """Codex verify of PR #285, finding 3: a record someone else closed, renamed or unlabelled finished with no alarm."""

    def test_the_owner_is_told_before_the_record_closes(self):
        title = 'Review gate: someone changed the pending record of PR #7'
        for start in ('settle', 'resume'):
            for merged, stage in ((MERGED, 'verified'), (None, 'not-merged')):
                ops = FakeOps(merged=merged, verify_results=[[]])
                ops.acts, ops.alarm_ok = ['someone closed it'], False
                r = record(issue=50); ops.save(r); ops.clock += dt.timedelta(hours=3)
                self.assertEqual(gate.settle(r, ops) if start == 'settle' else gate.resume(ops)['7'], stage)
                self.assertEqual(ops.closed, [])                       # the alarm did not arrive
                ops.alarm_ok, ops.clock = True, ops.clock + dt.timedelta(hours=3)
                self.assertEqual(gate.resume(ops), {'7': stage}); self.assertEqual(ops.closed, [50])
                self.assertEqual(ops.records[50]['alarmed'], ['acts']); self.assertEqual(set(ops.alarms()), {title})

    def test_an_edit_while_the_run_settles_is_told_too(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        ops.editors = ['someone']
        self.assertEqual(gate.settle(record(), ops), 'verified')
        self.assertEqual((len(ops.alarms()), ops.closed), (1, [50]))

    def test_a_history_that_cannot_be_read_keeps_the_record_open_and_ends_with_the_owner(self):
        ops = FakeOps(merged=MERGED, verify_results=[[]])
        ops.acts = RuntimeError('HTTP 502')
        self.assertEqual(gate.settle(record(), ops), 'verified'); self.assertEqual(ops.closed, [])
        for n in range(gate.RESUME_LIMIT + 1):
            ops.clock += dt.timedelta(hours=3); gate.resume(ops)
        self.assertEqual(ops.alarms()[-1], 'Review gate: gave up on PR #7 at stage verified'); self.assertEqual(ops.closed, [50])

    def test_the_event_log_is_read_strictly_and_whole(self):
        ops, bot = gate.GateOps(), {'login': gate.RECORD_AUTHOR}
        event = lambda kind, actor, label=gate.PENDING_LABEL: {'event': kind, 'actor': actor, 'label': {'name': label}}
        quiet = [event('closed', bot), event('labeled', bot), event('unlabeled', {'login': 'x'}, 'other'), event('reopened', {'login': 'x'})]
        pages = {1: quiet * 25, 2: [event('closed', {'login': 'x'}), event('unlabeled', None), event('renamed', {'login': 'y'})]}

        def gh(*args, **kwargs):
            return subprocess.CompletedProcess([], 0, json.dumps(pages[int(args[1].rsplit('page=', 1)[1])]), '')
        with unittest.mock.patch.object(ops, 'gh', side_effect=gh):
            self.assertEqual(ops.others_acts(5), ['an unknown account took its label off', 'x closed it', 'y renamed it'])
            pages[1], pages[2] = [event('closed', bot)] * 100, [event('labeled', bot)]
            self.assertTrue(ops.began_as_record(5)); self.assertEqual(ops.others_acts(5), [])
            for odd in ({'message': 'x'}, None, ['x']):
                pages[1] = odd
                self.assertRaises(RuntimeError, ops.others_acts, 5)


class BeforeTheMerge(unittest.TestCase):
    def test_nothing_merges_without_a_clean_reading_of_the_live_ranks(self):
        good, absent = {'fingerprint': 'f', 'tiers': {}}, {'problem': 'master has no published bundle', 'absent': True}
        read = lambda *answers: gate.ranks_before_merge(state=lambda a=list(answers): a.pop(0)() if len(a) > 1 else a[0](), sleep=lambda s: None)
        clean = lambda: {'gold': good, 'silver': good, 'master': absent}
        odd = lambda: {'gold': good, 'silver': {'problem': 'silver bundle sha256 differs'}}
        def down():
            raise OSError('down')
        self.assertEqual(read(clean), ['gold', 'silver']); self.assertEqual(read(odd, down, clean), ['gold', 'silver'])
        for bad in (odd, down, dict):
            self.assertRaises(gate.Unchecked, read, bad)

    def test_only_a_rank_never_published_is_absent(self):
        for entry, absent in (({'status': 'unavailable'}, True), ({}, True), ({'status': 'available'}, None), ({'url': ''}, None), ([], None)):
            self.assertEqual(gate.live_rank('https://s/', 'silver', entry, None).get('absent'), absent, entry)


class ChangedByOthers(unittest.TestCase):
    def test_a_changed_packet_ends_with_one_notice_and_nothing_else(self):
        changed = gate.PacketChanged('newer')
        for results, revert, reverts in (([changed], 'revert222', 0), ([['bad'], changed], 'revert222', 1), ([['bad']], changed, 1)):
            ops = FakeOps(merged=MERGED, verify_results=results, revert_result=revert)
            self.assertEqual(gate.settle(record(), ops), 'changed')
            self.assertEqual(ops.alarms(), ["Review gate: main's packet changed after the merge of PR #7"])
            self.assertEqual(len([c for c in ops.calls if c[0] == 'revert']), reverts)
            self.assertFalse([c for c in ops.calls if c[0] == 'comment' and 'verified live:' in c[1]])
            self.assertEqual(ops.closed, [50])

    def test_the_notice_is_sent_again_until_it_arrives(self):
        ops = FakeOps(merged=MERGED, verify_results=[gate.PacketChanged('newer')])
        ops.alarm_ok = False
        self.assertEqual(gate.settle(record(), ops), 'changed'); self.assertEqual(ops.closed, [])
        ops.alarm_ok, ops.clock = True, ops.clock + dt.timedelta(hours=3)
        self.assertEqual(gate.resume(ops), {'7': 'changed'}); self.assertEqual(ops.closed, [50])
        self.assertEqual(len([c for c in ops.calls if c[0] == 'verify']), 1)


class NoTokenInPublicText(unittest.TestCase):
    def test_a_token_in_an_error_never_reaches_an_issue_or_a_comment(self):
        ops, sent = gate.GateOps(), []

        def gh(*args, **kwargs):
            sent.append(' '.join(args)); return subprocess.CompletedProcess([], 0, '{"number": 50, "created_at": "x"}', '')
        with unittest.mock.patch.dict(gate.os.environ, {'WRITER': 'tok-writer', 'GH_TOKEN': 'tok-job'}), \
                unittest.mock.patch.object(ops, 'gh', side_effect=gh):
            text = 'fatal: https://x-access-token:tok-writer@github.com/x tok-job'
            r = dict(record(), problems=[text], notice={'key': 'k', 'title': 't', 'body': text})
            ops.save(r); ops.save(r); ops.comment(7, text); self.assertTrue(ops.alarm('title', text))
        self.assertGreaterEqual(len([s for s in sent if '***' in s]), 5)
        self.assertNotIn('tok-', ' '.join(sent))


class EditedByOthers(unittest.TestCase):
    """Review of PR #285, F3 and F4: a record someone else edited, closed, unlabelled or buried never ends silently."""

    def later(self, r, **extra):
        ops = FakeOps(merged=MERGED, verify_results=[[]], now=T0 + dt.timedelta(minutes=300))
        ops.records = {50: dict(r, issue=50)}
        for name, value in extra.items():
            setattr(ops, name, value)
        return ops

    def test_nothing_in_an_edited_record_is_believed(self):
        for stage in ('merging', 'merged', 'reverting', 'reverted', 'unreadable') + gate.FINISHED:
            forged = record(stage, alarmed=['notice', 'reverted', 'unbound', 'abandoned', 'refused', 'edited', 'history'], expected_ranks=[])
            ops = self.later(forged, editors=['someone'])
            self.assertEqual(gate.resume(ops), {'7': 'refused'}, stage)
            self.assertEqual(ops.alarms(), ['Review gate: the pending record in issue #50 was edited'], stage)
            self.assertFalse([c for c in ops.calls if c == 'dispatch' or c[0] in ('verify', 'revert')], stage)
            self.assertEqual(ops.closed, [50])

    def test_an_edit_history_that_stays_unreadable_ends_with_the_owner(self):
        ops = self.later(record('verified', alarmed=['abandoned']), editors=RuntimeError('HTTP 502'))
        stages = []
        for n in range(gate.RESUME_LIMIT + 1):
            stages += gate.resume(ops).values(); ops.clock += dt.timedelta(hours=3)
        self.assertEqual(stages, ['verified'] * gate.RESUME_LIMIT + ['abandoned'])
        self.assertEqual(ops.alarms(), ['Review gate: cannot check the pending record for PR #7', 'Review gate: gave up on PR #7 at stage verified'])
        self.assertEqual(ops.closed, [50])

    def test_the_edit_history_is_read_strictly(self):
        ops = gate.GateOps()
        bot, person = {'__typename': 'Bot', 'login': 'github-actions'}, {'__typename': 'User', 'login': 'someone'}

        def answer(nodes, total=None):
            edits = {'totalCount': len(nodes) if total is None else total, 'nodes': [{'editor': e} for e in nodes]}
            return json.dumps({'data': {'repository': {'issue': {'userContentEdits': edits}}}})
        cases = ((answer([]), []), (answer([bot, bot]), []), (answer([bot, person, bot]), ['someone']),
                 (answer([None]), ['an unknown account']), (answer([dict(person, login='github-actions')]), ['github-actions']),
                 (answer([bot], 2), ['an unlisted account']))
        for text, expected in cases:
            with unittest.mock.patch.object(ops, 'gh', return_value=subprocess.CompletedProcess([], 0, text, '')) as asked:
                self.assertEqual(ops.other_editors(50), expected)
            self.assertIn('number=50', asked.call_args.args)
        for text in ('', '[]', '{"data": {"repository": {"issue": null}}}'):
            with unittest.mock.patch.object(ops, 'gh', return_value=subprocess.CompletedProcess([], 0, text, '')), self.assertRaises(RuntimeError):
                ops.other_editors(50)

    def listed(self, issues, events=None):
        ops, asked = gate.GateOps(), []

        def gh(*args, **kwargs):
            if '/events?' in args[1]:
                number = int(args[1].split('/issues/')[1].split('/')[0])
                return subprocess.CompletedProcess([], 0, json.dumps((events or {}).get(number, [])), '')
            asked.append(args[1]); page = int(args[1].rsplit('page=', 1)[1])
            return subprocess.CompletedProcess([], 0, json.dumps(issues[(page - 1) * 100:page * 100]), '')
        with unittest.mock.patch.object(ops, 'gh', side_effect=gh):
            return ops.open_records(), asked

    def issue(self, number, body='', state='open', by=None, **extra):
        return dict({'number': number, 'state': state, 'user': {'login': gate.RECORD_AUTHOR}, 'created_at': at(0), 'body': body,
                     'closed_by': {'login': by} if by else None, 'title': 'Watchdog', 'labels': []}, **extra)

    def test_no_number_of_other_issues_hides_a_record(self):
        found, asked = self.listed([self.issue(n) for n in range(200)] + [self.issue(300, gate.record_body(record()))])
        self.assertEqual([r['issue'] for r in found], [300])
        self.assertEqual(len(asked), 3)
        for url in asked:
            self.assertIn('creator=github-actions%5Bbot%5D', url); self.assertNotIn('labels=', url)

    def test_only_the_gate_can_close_a_record(self):
        body = gate.record_body(record('verified', closed_by_other=True))
        found, _ = self.listed([self.issue(1, body, 'closed', 'someone'), self.issue(2, body, 'closed'), self.issue(4, body),
                                self.issue(3, body, 'closed', gate.RECORD_AUTHOR),
                                self.issue(5, gate.record_body(record('merged')), 'closed', gate.RECORD_AUTHOR)])   # another workflow closed it
        self.assertEqual([(r['issue'], r.get('closed_by_other')) for r in found], [(1, True), (2, True), (4, None), (5, True)])
        ops, states = gate.GateOps(), []
        with unittest.mock.patch.object(ops, 'gh', side_effect=lambda *a, **k: states.append(a[-1][:12]) or subprocess.CompletedProcess([], 0, '', '')):
            self.assertTrue(ops.close(found[0]))
        self.assertEqual(states[-2:], ['state=open', 'state=closed'])

    def test_a_record_changed_until_it_cannot_be_read_is_still_found(self):
        def labeled(name, by=gate.RECORD_AUTHOR):
            return {'event': 'labeled', 'label': {'name': name}, 'actor': {'login': by}}
        began = [labeled(gate.PENDING_LABEL)]
        rows = [self.issue(1, 'gone', title=gate.RECORD_TITLE + '7 in progress'), self.issue(2, 'gone'), self.issue(3, 'gone', 'closed', 'someone'),
                self.issue(4, None), self.issue(5, gate.PENDING_MARK), self.issue(6, 'gone', labels=[{'name': gate.PENDING_LABEL}])]
        found, _ = self.listed(rows, {1: began, 2: began, 3: began, 5: [labeled('freshness-watchdog')], 6: [labeled(gate.PENDING_LABEL, 'someone')]})
        # Title, text and label all gone is still found; an issue that never was a record is no alarm, whatever it says now.
        self.assertEqual([(r['issue'], r['pr'], r['stage']) for r in found], [(1, 7, 'unreadable'), (2, 0, 'unreadable'), (3, 0, 'unreadable')])
        self.assertEqual(gate.due_records(found, now=T0), found)

    def test_an_edited_time_cannot_hold_a_record_back_for_more_than_a_day(self):
        r = record(updated_at=at(60 * 24))
        self.assertEqual(gate.due_records([r], now=T0 + dt.timedelta(hours=23, minutes=59)), [])
        self.assertEqual(gate.due_records([r], now=T0 + dt.timedelta(days=1)), [r])


if __name__ == '__main__':
    unittest.main()
