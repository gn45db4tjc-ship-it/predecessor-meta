"""Freshness Phase 4 (2.47.0): the review auto-merge gate (review_gate.py).

A review PR merges itself only when it touches review files alone, every changed entry has a complete ledger record,
no grade moves more than one step, nothing unresolved supports a newly endorsed choice and the pass is logged; it is
held for the owner for a first grade, a removal, a policy exception, a validator or policy change or more than 10
grade changes; and auto-merge waits for its switch and two passing nightly checks. Probe first: on main 55d11e4 no
gate exists, so nothing could merge a review PR safely, and nothing would stop an unsafe one."""
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import review_gate as gate

ROOT = Path(__file__).resolve().parents[1]
BASE = json.loads((ROOT / 'reviewed_guidance.json').read_text(encoding='utf-8'))
LEDGER = 'docs/rechecks/2026-10-03-ledger.json'
SOURCE = {'url': 'https://pred.gg/heroes?versions=168&role=JUNGLE', 'fetched_at': '2026-10-03T13:20:00-05:00'}


def grade(packet, slug, role):
    return next(e for e in packet['guidance']['meta_review']['entries'] if e['slug'] == slug and e['role'] == role)


def record(slug, role, old, new, verdict='changed', **extra):
    return dict({'kind': 'grade', 'slug': slug, 'role': role, 'verdict': verdict, 'old_tier': old, 'tier': new,
                 'reason': 'Kit reason and evidence agree.', 'limitation': 'Five days of data.', 'reviewed_at': '2026-10-03T20:00:00+00:00',
                 'sources': [SOURCE]}, **extra)


def logged(head, items=('grade-moved:adele/offlane',)):
    head['guidance'].setdefault('recheck_log', []).append({'kind': 'triggered', 'reviewed_at': '2026-10-03T20:00:00+00:00',
                                                          'items': list(items), 'scope': 'Withheld grades.', 'ledger': LEDGER})
    return head


class Fixture(unittest.TestCase):
    def setUp(self):
        self.base = copy.deepcopy(BASE)
        self.head = copy.deepcopy(BASE)
        self.target = self.head['guidance']['meta_review']['entries'][0]
        self.slug, self.role, self.old = self.target['slug'], self.target['role'], self.target['tier']
        self.new = {'S': 'A', 'A': 'B', 'B': 'C', 'C': 'B'}[self.old]

    def move(self, to=None):
        self.target['tier'] = to or self.new
        self.target['rechecked_at'] = '2026-10-03T20:00:00+00:00'
        self.target['previous_tier'] = self.old
        return logged(self.head, ['grade-moved:%s/%s' % (self.slug, self.role)])

    def decide(self, ledger_rows=None, files=None, **kw):
        ledgers = {LEDGER: {'entries': ledger_rows if ledger_rows is not None else [record(self.slug, self.role, self.old, self.target['tier'])]}}
        kw.setdefault('auto_merge', True); kw.setdefault('nightly', ['success', 'success'])
        return gate.evaluate(self.base, self.head, files or ['reviewed_guidance.json', LEDGER, 'docs/rechecks/2026-10-03.md'], ledgers, **kw)


class Merge(Fixture):
    def test_a_one_step_move_with_a_complete_ledger_merges(self):
        self.move()
        result = self.decide()
        self.assertEqual(result['decision'], 'merge', result)
        self.assertEqual(result['grades_moved'], 1)
        self.assertEqual(result['expected_tiers'], {'%s/%s' % (self.slug, self.role): self.new})

    def test_a_retained_recheck_merges(self):
        self.target['rechecked_at'] = '2026-10-03T20:00:00+00:00'
        logged(self.head)
        self.assertEqual(self.decide([record(self.slug, self.role, self.old, self.old, 'checked and retained')])['decision'], 'merge')


class Fail(Fixture):
    def test_two_steps(self):
        far = {'S': 'B', 'A': 'C', 'B': 'S', 'C': 'A'}[self.old]
        self.move(far)
        result = self.decide()
        self.assertEqual(result['decision'], 'fail'); self.assertIn('more than one step', ' '.join(result['failures']))

    def test_missing_or_incomplete_ledger(self):
        self.move()
        self.assertIn('No ledger record', ' '.join(self.decide([])['failures']))
        bare = record(self.slug, self.role, self.old, self.new, sources=[], limitation='')
        failures = ' '.join(self.decide([bare])['failures'])
        self.assertIn('dated https sources', failures); self.assertIn('uncertainties', failures)
        wrong = record(self.slug, self.role, self.old, self.old)
        self.assertIn('does not record the move', ' '.join(self.decide([wrong])['failures']))

    def test_unresolved_cannot_support_a_raise_or_a_new_plan(self):
        up = {'S': None, 'A': 'S', 'B': 'A', 'C': 'B'}[self.old]
        if up:
            self.move(up)
            result = self.decide([record(self.slug, self.role, self.old, up, 'unresolved')])
            self.assertIn('unresolved review supports raising', ' '.join(result['failures']))
        self.setUp()
        plan = self.head['guidance']['builds'][0]
        plan['core'] = list(reversed(plan['core']))
        (plan.get('patch_review') or plan.setdefault('maintenance_review', {}))['result'] = 'unresolved'
        logged(self.head)
        rows = [dict(record(plan['slug'], plan['role'], None, None), kind='plan')]
        self.assertIn('newly endorsed choice', ' '.join(self.decide(rows)['failures']))

    def test_code_or_unlogged_passes_fail(self):
        self.move()
        self.assertIn('outside guidance and review files', ' '.join(self.decide(files=['reviewed_guidance.json', LEDGER, 'engine.js'])['failures']))
        self.setUp(); self.target['tier'] = self.new
        self.assertIn('not logged', ' '.join(self.decide()['failures']))
        self.setUp(); self.move()
        self.head['guidance']['recheck_log'][-1]['ledger'] = 'docs/rechecks/elsewhere.json'
        self.assertIn('does not add or change', ' '.join(self.decide()['failures']))

    def test_manifest_may_change_only_review_file_hashes(self):
        self.move()
        manifest = json.loads((ROOT / 'SOURCE-MANIFEST.json').read_text(encoding='utf-8'))
        ok = copy.deepcopy(manifest); ok['files']['reviewed_guidance.json'] = '0' * 64; ok['files'][LEDGER] = '1' * 64
        files = ['reviewed_guidance.json', LEDGER, 'SOURCE-MANIFEST.json']
        self.assertEqual(self.decide(files=files, manifests=(manifest, ok))['decision'], 'merge')
        bad = copy.deepcopy(ok); bad['files']['engine.js'] = '2' * 64; bad['version'] = '9.9.9'
        failures = ' '.join(self.decide(files=files, manifests=(manifest, bad))['failures'])
        self.assertIn('engine.js', failures); self.assertIn('"version"', failures)

    def test_manifest_line_endings_stay_as_on_the_base(self):
        # 0fbe4f3 (PR #131) rewrote all 304 LF lines with CRLF; the parsed manifests agreed, so the gate merged it.
        self.move()
        manifest = json.loads((ROOT / 'SOURCE-MANIFEST.json').read_text(encoding='utf-8'))
        ok = copy.deepcopy(manifest); ok['files']['reviewed_guidance.json'] = '0' * 64
        files = ['reviewed_guidance.json', LEDGER, 'SOURCE-MANIFEST.json']
        lf = tuple((json.dumps(m, indent=2) + '\n').encode('utf-8') for m in (manifest, ok))
        self.assertEqual(self.decide(files=files, manifests=(manifest, ok), manifest_bytes=lf)['decision'], 'merge')
        result = self.decide(files=files, manifests=(manifest, ok), manifest_bytes=(lf[0], lf[1].replace(b'\n', b'\r\n')))
        self.assertEqual(result['decision'], 'fail'); self.assertIn('line endings', ' '.join(result['failures']))

    def test_supplement_mechanics_need_their_own_ledger_record(self):
        supplement = json.loads((ROOT / 'patch-1.17.json').read_text(encoding='utf-8'))
        changed = copy.deepcopy(supplement)
        changed['corrections'][0]['after'] = 'Rechecked text.'
        key = str(changed['corrections'][0]['id'])
        logged(self.head)
        files = ['patch-1.17.json', LEDGER]
        result = self.decide([], files=files, supplements=(supplement, changed))
        self.assertIn('supplement corrections', ' '.join(result['failures']))
        row = dict(record(None, None, None, None), kind='mechanics', section='corrections', key=key)
        self.assertEqual(self.decide([row], files=files, supplements=(supplement, changed))['decision'], 'merge')


class Hold(Fixture):
    def test_first_grade_removal_policy_and_validator(self):
        new = copy.deepcopy(self.target); new['role'] = 'experimental-role'
        self.head['guidance']['meta_review']['entries'].append(new); logged(self.head)
        result = self.decide([record(new['slug'], new['role'], None, new['tier'])])
        self.assertEqual(result['decision'], 'hold'); self.assertIn('first grade', ' '.join(result['holds']))
        self.setUp(); self.head['guidance']['meta_review']['entries'].pop(0); logged(self.head)
        self.assertIn('would be removed', ' '.join(self.decide([])['holds']))
        self.setUp(); self.move()
        result = self.decide([record(self.slug, self.role, self.old, self.new, policy_exception='The drop rule without a kit reason')])
        self.assertEqual(result['decision'], 'hold'); self.assertIn('policy exception', ' '.join(result['holds']))
        for path, word in (('predecessor_meta.py', 'validator'), ('STRATEGY-REVIEW-POLICY.md', 'policy')):
            result = self.decide(files=['reviewed_guidance.json', LEDGER, path])
            self.assertEqual(result['decision'], 'hold'); self.assertIn(word, ' '.join(result['holds']))

    def test_more_than_ten_grade_changes(self):
        rows = []
        for entry in self.head['guidance']['meta_review']['entries'][:11]:
            old = entry['tier']; entry['tier'] = {'S': 'A', 'A': 'B', 'B': 'C', 'C': 'B'}[old]
            rows.append(record(entry['slug'], entry['role'], old, entry['tier']))
        logged(self.head)
        result = self.decide(rows)
        self.assertEqual(result['decision'], 'hold'); self.assertIn('11 grades', ' '.join(result['holds']))


class Wait(Fixture):
    def test_switch_and_nightly_prerequisite(self):
        self.move()
        self.assertEqual(self.decide(auto_merge=False)['decision'], 'wait')
        result = self.decide(nightly=['success', 'failure'])
        self.assertEqual(result['decision'], 'wait'); self.assertIn('nightly', ' '.join(result['holds']))
        self.assertEqual(self.decide(nightly=['success'])['decision'], 'wait')


class LiveVerification(unittest.TestCase):
    def test_every_rank_must_carry_the_merged_packet_and_its_grades(self):
        ranks = {r: {'fingerprint': 'abc', 'tiers': {'adele/offlane': 'B'}} for r in gate.RANKS}
        self.assertEqual(gate.verified(ranks, 'abc', {'adele/offlane': 'B'}), [])
        ranks['silver']['fingerprint'] = 'old'
        self.assertIn('silver', ' '.join(gate.verified(ranks, 'abc', {})))
        self.assertIn('adele/offlane', ' '.join(gate.verified({'gold': {'fingerprint': 'abc', 'tiers': {'adele/offlane': 'C'}}}, 'abc', {'adele/offlane': 'B'})))

    def test_a_manifest_with_missing_ranks_is_never_verified(self):
        # PRED-M10 audit: an empty or partial manifest used to verify, since only the ranks it listed were checked.
        self.assertIn('gold is missing', ' '.join(gate.verified({}, 'abc', {})))
        ranks = {r: {'fingerprint': 'abc', 'tiers': {}} for r in gate.RANKS if r != 'paragon'}
        self.assertEqual(gate.verified(ranks, 'abc', {}), ['paragon is missing from the live manifest'])

    def site(self, bundles, **override):
        """A fake live site: a manifest whose entries declare each bundle's real sha256, then any overrides."""
        files, cohorts = {}, {}
        for rank, bundle in bundles.items():
            raw = json.dumps(bundle).encode('utf8')
            files[gate.SITE + 'data/%s.json' % rank] = raw
            cohorts[rank] = {'url': 'data/%s.json' % rank, 'sha256': hashlib.sha256(raw).hexdigest()}
        for rank, entry in override.items():
            cohorts[rank] = entry
        files[gate.SITE + 'manifest.json'] = json.dumps({'cohorts': cohorts}).encode('utf8')
        return lambda url: files[url]

    def bundles(self, fingerprint='abc'):
        return {r: {'bracket': {'segment': r}, 'heroes': {'adele': {}}, 'tier_list': [], 'guidance_fingerprint': fingerprint, 'guidance': {'meta_review': {'entries': [
            {'slug': 'adele', 'role': 'offlane', 'tier': 'B'}]}}} for r in gate.RANKS}

    def test_a_live_site_whose_bundles_match_their_digests_verifies(self):
        ranks = gate.live_state(fetch=self.site(self.bundles()))
        self.assertEqual(gate.verified(ranks, 'abc', {'adele/offlane': 'B'}), [])

    def test_a_bundle_that_does_not_match_its_declared_digest_is_never_verified(self):
        # PRED-M11 F1: the bundle bytes were never compared with the manifest's sha256.
        fetch = self.site(self.bundles())
        served = lambda url: (b'{"guidance_fingerprint": "abc"} ' if url.endswith('silver.json') else fetch(url))
        problems = gate.verified(gate.live_state(fetch=served), 'abc', {})
        self.assertEqual(len(problems), 1); self.assertIn('silver bundle sha256', problems[0])

    def test_a_bundle_that_is_not_a_publication_of_its_own_rank_is_never_verified(self):
        # Codex verify of PR #285: Gold's bytes under Silver's address verified, and so did a fingerprint with nothing around it.
        good = self.bundles()['silver']
        packet = lambda entries: dict(good, guidance={'meta_review': {'entries': entries}})
        wrong = [self.bundles()['gold'], {'guidance_fingerprint': 'abc', 'bracket': [], 'guidance': []}, [good],
                 dict(good, bracket='silver'), dict(good, heroes={}), dict(good, tier_list=None), dict(good, guidance=None),
                 dict(good, guidance_fingerprint=['abc']), packet([]), packet({'a': 1}), packet(['a'])]
        for bundle in wrong:
            ranks = gate.live_state(fetch=self.site(dict(self.bundles(), silver=bundle)))
            problems = gate.verified(ranks, 'abc', {}, ['gold', 'silver'])
            self.assertEqual(len(problems), 1, bundle); self.assertIn('silver', problems[0])

    def test_the_publishers_own_bundle_is_accepted_for_its_rank_only(self):
        import gzip, static_publish
        seed = json.loads(gzip.decompress((ROOT / 'public-seed-gold.json.gz').read_bytes()))
        raw = json.dumps(dict(static_publish.public_bundle(seed), guidance_fingerprint='abc')).encode()
        entry = {'url': 'g.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'status': 'available'}
        self.assertEqual(gate.live_rank('https://s/', 'gold', entry, lambda url: raw).get('fingerprint'), 'abc')
        self.assertIn("for rank 'gold'", gate.live_rank('https://s/', 'silver', entry, lambda url: raw)['problem'])

    def test_a_rank_entry_without_a_usable_url_or_digest_is_never_verified(self):
        bundles = self.bundles()
        cases = {'bronze': {'url': 'data/bronze.json'}, 'silver': {'url': 'data/silver.json', 'sha256': 'ABC'},
                 'platinum': {'sha256': '0' * 64, 'status': 'available'}, 'diamond': 'data/diamond.json',
                 'master': {'url': 'https://example.com/master.json', 'sha256': '0' * 64}}
        problems = ' '.join(gate.verified(gate.live_state(fetch=self.site(bundles, **cases)), 'abc', {}))
        for rank in cases:
            self.assertIn(rank, problems)
        self.assertNotIn('gold', problems); self.assertNotIn('paragon', problems)

    def test_a_manifest_that_is_not_a_publication_is_never_verified(self):
        for body in (b'<html>', b'[]', b'{"cohorts": []}', b'{}'):
            with self.assertRaises(gate.LiveManifestError):
                gate.live_state(fetch=lambda url, body=body: body)

    @unittest.skipUnless(shutil.which('git') and (ROOT / '.git').exists(), 'reads the committed files')
    def test_the_gate_and_the_publisher_name_the_packet_alike(self):
        # The gate left out official-additions.json, so no live site could ever match a merge (review of PR #285, F1).
        import predecessor_meta, patch_support
        self.assertEqual(gate.packet_files('HEAD'), [predecessor_meta.guidance_packet_path().name, patch_support.PATH.name, patch_support.ADDITIONS_PATH.name])
        committed = {name: gate.show('HEAD', name) for name in gate.packet_files('HEAD')}
        with tempfile.TemporaryDirectory() as temp:
            for name, raw in committed.items():
                Path(temp, name).write_bytes(raw)
            with mock.patch.object(predecessor_meta, 'guidance_packet_path', return_value=Path(temp, 'reviewed_guidance.json')), \
                    mock.patch.object(patch_support, 'PATH', Path(temp, patch_support.PATH.name)), \
                    mock.patch.object(patch_support, 'ADDITIONS_PATH', Path(temp, patch_support.ADDITIONS_PATH.name)):
                self.assertEqual(gate.fingerprint('HEAD'), predecessor_meta.guidance_fingerprint())

    def test_the_gate_knows_every_published_rank(self):
        import predecessor_meta
        self.assertEqual(list(gate.RANKS), predecessor_meta.BRACKETS)


SHIM = r"""#!/usr/bin/env python3
import os, subprocess, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
scene = os.environ['SCENE'].split(',')
with open(os.environ['CALLS'], 'a') as log:
    log.write(name + ' ' + ' '.join(args) + '\n')
line = ' '.join(args)
if name == 'sleep':
    sys.exit(0)
if name == 'gh':
    if args[:1] == ['api'] and '.base.ref' in line:
        print({'retargeted': 'release/9 ', 'new-head': 'main x'}.get(scene[0], 'main ') + os.environ['HEAD'])
    elif args[:1] == ['api'] and 'select(.merged)' in line:
        print('' if 'no-merge-sha' in scene else 'merge111')
    elif args[:1] == ['api'] and 'compare/' in line:
        print('2' if 'behind' in scene else '0')
    elif args[:2] == ['pr', 'merge']:
        sys.exit(1 if 'merge-fails' in scene else 0)
    elif args[:2] == ['workflow', 'run']:
        runs = open(os.environ['CALLS']).read().count('gh workflow run')
        sys.exit(1 if 'publish-fails' in scene or ('first-publish-fails' in scene and runs == 1) else 0)
    sys.exit(0)
if name == 'git':
    if args[:2] == ['rev-parse', 'origin/main']:
        print('main000')
    elif args[:2] == ['rev-parse', 'HEAD']:
        print('revert222')
    elif 'push' in args:
        sys.exit(1 if 'push-fails' in scene else 0)
    sys.exit(0)
if name == 'python':
    if '-c' in args:
        sys.exit(subprocess.call([sys.executable] + args))
    if 'decide' in args:
        open('gate-now.json', 'w').write('{"decision": "%s"}' % ('hold' if 'now-holds' in scene else 'merge'))
        sys.exit(0)
    if 'pushes' in args:
        print('someone changed its branch' if 'foreign-push' in scene else 'Only the repository owner pushed to this branch.')
        sys.exit(1 if 'foreign-push' in scene else 0)
    if 'record' in args:
        sys.exit(1 if 'record-fails' in scene else 0)
    if 'settle' in args:
        sys.exit(0 if 'settle-verifies' in scene else 1)
sys.exit(0)
"""


@unittest.skipIf(os.name == 'nt' or not shutil.which('bash'), 'runs the workflow step under bash')
class MergeStepOutcomes(unittest.TestCase):
    """The merge step itself, run under bash -e with gh, git and python stubbed. Since PRED-M12 (audit #239 F2) the
    step writes a durable pending record before the merge and hands everything after the merge to
    `review_gate.py settle`, whose outcomes are tested in test_static_review_gate_settle.py."""

    def run_step(self, *scene):
        text = (ROOT / '.github' / 'workflows' / 'review-gate.yml').read_text(encoding='utf-8')
        body = text.split('- name: Merge, publish and verify', 1)[1].split('run: |\n', 1)[1].split('\n  resume:\n', 1)[0]
        script = '\n'.join(line[10:] for line in body.splitlines())
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'bin').mkdir()
            (root / 'bin' / 'shim').write_bytes(SHIM.replace(chr(13), '').encode('utf-8'))
            (root / 'bin' / 'shim').chmod(0o755)
            for name in ('gh', 'git', 'python', 'sleep'):
                (root / 'bin' / name).symlink_to(root / 'bin' / 'shim')
            (root / 'step.sh').write_text(script, encoding='utf-8')
            env = dict(os.environ, PATH=str(root / 'bin') + os.pathsep + os.environ['PATH'], SCENE=','.join(scene),
                       CALLS=str(root / 'calls'), PR='7', HEAD='head999', GITHUB_REPOSITORY='o/r', WRITER='token',
                       GITHUB_SERVER_URL='https://github.com', GITHUB_RUN_ID='1')
            code = subprocess.run(['bash', '-e', str(root / 'step.sh')], cwd=temp, env=env, capture_output=True).returncode
            return code, (root / 'calls').read_text(encoding='utf-8')

    def test_the_record_comes_before_the_merge_and_settle_after_it(self):
        code, calls = self.run_step('settle-verifies')
        self.assertEqual(code, 0)
        record, merge, settle = (calls.index(x) for x in ('python -B review_gate.py record --pr 7 --head head999 --changes gate-now.json',
                                                          'gh pr merge 7 --admin --merge', 'python -B review_gate.py settle --pr 7'))
        self.assertLess(record, merge); self.assertLess(merge, settle)

    def test_the_step_fails_when_settle_does(self):
        code, calls = self.run_step()
        self.assertEqual(code, 1); self.assertIn('review_gate.py settle --pr 7', calls)

    def test_no_merge_without_a_pending_record(self):
        code, calls = self.run_step('record-fails', 'settle-verifies')
        self.assertEqual(code, 1); self.assertNotIn('pr merge', calls); self.assertNotIn('settle', calls)

    def test_a_pr_that_changed_since_the_decision_is_not_merged(self):
        for scene in ('retargeted', 'new-head', 'now-holds', 'behind', 'foreign-push'):
            code, calls = self.run_step(scene, 'settle-verifies')
            self.assertEqual(code, 1, scene); self.assertIn('--body Not merged:', calls, scene)
            for step in ('pr merge', 'review_gate.py record', 'review_gate.py settle'):
                self.assertNotIn(step, calls, scene)

    def test_a_failed_merge_command_is_still_settled(self):
        # gh can time out after GitHub merged (pre-review of the combined PR). settle asks GitHub, and its answer decides.
        for scene, expected in ((('merge-fails', 'settle-verifies'), 0), (('merge-fails',), 1)):
            code, calls = self.run_step(*scene)
            self.assertEqual(code, expected); self.assertIn('review_gate.py settle --pr 7 --record pending.json', calls)


class ManifestRefresh(unittest.TestCase):
    def test_update_manifest_keeps_lf_and_changes_only_review_hashes(self):
        """The runner's `update-manifest` on Windows wrote CRLF (0fbe4f3, PR #131): Path.write_text turns each '\\n' into
        '\\r\\n' there. The patch replays that translation, so the probe fails on any platform, CI included."""
        write_text = Path.write_text

        def windows_write_text(path, data, encoding=None, errors=None, newline=None):
            if newline is None:
                data, newline = data.replace('\n', '\r\n'), '\n'
            return write_text(path, data, encoding=encoding, errors=errors, newline=newline)

        with tempfile.TemporaryDirectory() as temp, mock.patch.object(gate, 'ROOT', Path(temp)), \
                mock.patch.object(Path, 'write_text', windows_write_text), contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            (root / 'reviewed_guidance.json').write_bytes(b'{}\n')
            manifest = {'version': '0.0.0', 'files': {'engine.js': '0' * 64, 'reviewed_guidance.json': '0' * 64}}
            (root / 'SOURCE-MANIFEST.json').write_bytes((json.dumps(manifest, indent=2) + '\n').encode('utf-8'))
            self.assertEqual(gate.main(['update-manifest']), 0)
            manifest['files']['reviewed_guidance.json'] = hashlib.sha256(b'{}\n').hexdigest()
            self.assertEqual((root / 'SOURCE-MANIFEST.json').read_bytes(), (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))



class WorkflowContract(unittest.TestCase):
    def test_scope_first_then_checks_then_a_scoped_decision(self):
        text = (ROOT / '.github' / 'workflows' / 'review-gate.yml').read_text(encoding='utf-8')
        jobs = text.split('\njobs:\n', 1)[1]
        scope, rest = jobs.split('\n  checks:\n', 1)
        checks, decide = rest.split('\n  decide:\n', 1)
        self.assertIn('pull_request_target:', text)                     # the base branch's definition decides
        self.assertIn("contains(github.event.pull_request.labels.*.name, 'automated-review')", scope)
        self.assertIn('github.event.pull_request.user.login == github.repository_owner', scope)
        self.assertIn('ref: ${{ github.event.pull_request.base.sha }}', scope)
        self.assertNotIn('ref: ${{ github.event.pull_request.head.sha }}', scope)   # no PR code is checked out before scope
        self.assertIn('needs: scope', checks); self.assertIn('needs: checks', decide)
        self.assertNotIn('write', scope + checks)                          # read-only until the decision
        self.assertIn('validate-live', checks); self.assertIn('browser_static.cjs', checks); self.assertIn('browser_design.cjs', checks)
        self.assertIn('select(.name == "verify")', decide)                # CI must be green
        self.assertIn('--match-head-commit "$HEAD"', decide)
        merge = decide.index('gh pr merge')
        self.assertIn('gh pr merge "$PR" --admin --merge', decide)       # gh's pre-check refuses the App's bypass without it
        guard = decide.index('compare/main...$HEAD')                       # the bypass skips the up-to-date rule, so the gate keeps it
        self.assertLess(guard, merge); self.assertIn('if [ "$behind" != 0 ]', decide[guard:merge])
        target = decide.index('.base.ref + " " + .head.sha')                # a retargeted base cannot slip code past scope
        self.assertIn('check-runs?check_name=verify&per_page=100', decide)
        self.assertIn('map(select(. != "completed:success")) | first // "completed:success"', decide)   # every run, not only the first listed
        redecide = decide.index('review_gate.py decide --base "$(git rev-parse origin/main)" --head "$HEAD" --out gate-now.json')
        pushes = decide.index('review_gate.py pushes --pr "$PR" --head "$HEAD"')   # nobody but the owner pushed to the branch
        # The whole decision, not only scope, runs again; the PR's base and "behind main" are asked last, right before the merge.
        self.assertLess(redecide, pushes); self.assertLess(pushes, target); self.assertLess(target, guard)
        self.assertIn('if ! pushes=$(python -B review_gate.py pushes', decide); self.assertIn('exit 1', decide[pushes:target])
        self.assertIn('if [ "$target" != "main $HEAD" ]', decide[target:merge])
        self.assertIn('if [ "$now" != merge ]', decide[redecide:merge])
        record = decide.index('review_gate.py record --pr "$PR" --head "$HEAD" --changes gate-now.json')
        self.assertLess(guard, record); self.assertLess(record, merge)   # a durable record before main changes (F2)
        self.assertIn('review_gate.py settle --pr "$PR"', decide[merge:])
        resume = text.split('\n  resume:\n', 1)[1]
        self.assertIn("github.event_name == 'schedule' || github.event_name == 'workflow_run' || github.event_name == 'workflow_dispatch'", resume)
        self.assertIn('review_gate.py resume', resume)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request_target' && github.event.action != 'labeled' }}", text)   # a resume is never cancelled
        for use in [l.split('uses:')[1].strip() for l in text.splitlines() if 'uses:' in l]:
            self.assertRegex(use, r'@[0-9a-f]{40}', use)


if __name__ == '__main__':
    unittest.main()
