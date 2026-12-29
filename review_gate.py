"""Review auto-merge gate (freshness Phase 4, 2.47.0). Standard library only.

A review pull request from the scheduled reviewer (label `automated-review`) merges itself only when all of these hold
(STRATEGY-REVIEW-POLICY.md, "Current scheduling decision"):

- it touches guidance and review files only: reviewed_guidance.json, the same-patch supplement, docs/rechecks/
  (ledger and report) and SOURCE-MANIFEST.json entries for those files, its line endings unchanged; no code;
- the validators, the Python and Node tests and the browser suites pass on a preview built from live data (the
  workflow's checks job), and CI is green;
- every changed entry has a complete ledger record: verdict, reason, uncertainties, review date and dated sources;
- no grade moves more than one step;
- nothing unresolved supports a newly endorsed choice;
- the pass is logged in guidance.recheck_log.

It is held for the owner (DECISION NEEDED) for a hero's first grade, a removed grade or plan, a policy exception, a
validator or policy change, or a pass that would change more than 10 grades. Auto-merge is on only while
free_hosting.json `review_auto_merge` is true on main and the nightly live check has passed on main for the last two
runs. After a merge the live site must carry the merged packet within 30 minutes; otherwise the merge is reverted.

Commands (used by .github/workflows/review-gate.yml):
  scope   --base SHA --head SHA                 only review files changed? (reads git; executes nothing from the PR)
  decide  --base SHA --head SHA --out FILE      the merge, hold, wait or fail decision
  validate-live BUNDLE...                       the packet validates against each live rank bundle
  verify-live --merge SHA --changes FILE        the live site carries the merged packet (polls up to 30 minutes)
  ready   --pr N --head SHA --base SHA          right before the merge: PR, branch pushes, CI and main are still what was decided on
  record  --pr N --head SHA --changes FILE --out FILE   before the merge: a durable pending record (an issue) and its copy
  settle  --pr N --record FILE                  after the merge: publish, verify, else revert and confirm the revert
  pending                                       how many pending records a resume would pick up
  resume                                        finish pending records whose own run stopped (scheduled)
  comment FILE                                  the PR comment for a decision
  update-manifest                               refresh SOURCE-MANIFEST.json hashes of changed review files
"""
import argparse
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = 'https://gn45db4tjc-ship-it.github.io/predecessor-meta/'
# Every rank the site publishes (predecessor_meta.BRACKETS). The live check needs all of them: a manifest that lists
# fewer ranks, or none, is incomplete data, never a pass.
SHA = r'[0-9a-f]{40}'
RANKS = ('bronze', 'silver', 'gold', 'platinum', 'diamond', 'master', 'paragon')
ALLOWED = (r'reviewed_guidance\.json', r'patch-[0-9.]+\.json', r'docs/rechecks/[0-9A-Za-z._-]+\.(json|md)', r'SOURCE-MANIFEST\.json')
SUPPLEMENT = r'patch-[0-9.]+\.json'
HOLD_FILES = {'predecessor_meta.py': 'the validator would change', 'STRATEGY-REVIEW-POLICY.md': 'the review policy would change'}
ORDER = {'S': 0, 'A': 1, 'B': 2, 'C': 3}
VERDICTS = ('changed', 'checked and retained', 'unresolved')
PLAN_PARTS = ('core', 'finish', 'crest', 'augment', 'eternal', 'blessings', 'skill_priority', 'auto_recommend')
SUPPLEMENT_SECTIONS = ('heroes', 'perks', 'definitions', 'corrections', 'hero_context')
MAX_GRADE_CHANGES = 10
VERIFY_MINUTES = 30
# The nightly live check runs once a day (live-check.yml), and GitHub drops some scheduled runs. Its newest completed
# run must have started within NIGHTLY_HOURS, the one before within a day more; an older success reads "expired"
# (audit #239 F7), so two old passes cannot keep auto-merge open after the nightly check stops running.
NIGHTLY_HOURS = 50
# Pending merges (audit #239 F2). The gate writes a record before it merges and updates it at each stage. A record
# the decide job left behind (cancelled, timed out, runner lost) is resumed by the scheduled resume job, but only once
# the decide job's 150-minute limit has certainly passed, and at most RESUME_LIMIT times.
PENDING_LABEL = 'review-gate-pending'
PENDING_MARK = '<!-- review-gate-pending -->'
RESUME_AFTER_MINUTES = 160
RESUME_LIMIT = 3
LATE_READINGS = 5    # extra readings after the deadline while the last one could not be judged
MERGE_ANSWERS = 7   # readings 20 seconds apart, two minutes in all
NOT_MERGED_ANSWERS = 3   # how many of the last ones in a row must say "not merged"
MERGED_WITHIN_MINUTES = 20   # a merge long after the record was written was not the gate's
# Only issues the workflow's own GITHUB_TOKEN opened are records: a person with Triage access can open and label an
# issue, but not as this account, and cannot edit its body (Codex security review of PR #243).
RECORD_AUTHOR = 'github-actions[bot]'
RECORD_DAYS = 30      # how far back a record is looked for, open or closed
RECORD_TITLE = 'Review gate: merge of PR #'
# What a download or its JSON can raise. A cut-off answer is an HTTPException, not an OSError, and an answer nested too
# deeply is a RecursionError, not a ValueError; either would have ended the live check before its revert.
UNREADABLE = (OSError, http.client.HTTPException)
MALFORMED = (ValueError, RecursionError)
# Stages after which nothing is left but closing the record (and, for some, telling the owner).
FINISHED = ('verified', 'not-merged', 'revert-confirmed', 'abandoned', 'refused', 'changed')


def zoned(value):
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return False
    # Evidence from the future is a typing mistake, not a review (an hour allows for a clock that runs ahead).
    return parsed.tzinfo is not None and parsed <= dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)


def allowed(path):
    return any(re.fullmatch(p, path) for p in ALLOWED)


def scope(files):
    """(failures, holds) for the changed paths: anything outside review files fails, except the named holds."""
    failures, holds = [], []
    for path in files:
        if allowed(path):
            continue
        if path in HOLD_FILES:
            holds.append('DECISION NEEDED: %s (%s).' % (HOLD_FILES[path], path))
        else:
            failures.append('Touches a file outside guidance and review files: %s.' % path)
    return failures, holds


def manifest_scope(base, head):
    """SOURCE-MANIFEST.json may change only in the hashes of review files."""
    if base is None and head is None:
        return []
    if base is None or head is None:
        return ['SOURCE-MANIFEST.json is added or removed; a review may change only review-file hashes.']
    failures = []
    for key in set(base) | set(head):
        if key != 'files' and base.get(key) != head.get(key):
            failures.append('SOURCE-MANIFEST.json changes "%s"; a review may change only review-file hashes.' % key)
    files_b, files_h = base.get('files') or {}, head.get('files') or {}
    for path in set(files_b) | set(files_h):
        if files_b.get(path) != files_h.get(path) and not allowed(path):
            failures.append('SOURCE-MANIFEST.json changes the hash of %s.' % path)
    return failures


def line_endings(raw):
    crlf, lf = raw.count(b'\r\n'), raw.count(b'\n')
    return 'LF' if not crlf else 'CRLF' if crlf == lf else 'mixed'


def manifest_line_endings(base, head):
    """SOURCE-MANIFEST.json keeps the base's line endings: rewriting them is a whole-file diff that conflicts with other PRs."""
    if base is None or head is None:
        return []
    before, after = line_endings(base), line_endings(head)
    if before == after:
        return []
    return ['SOURCE-MANIFEST.json changes its line endings from %s to %s; keep them as on the base.' % (before, after)]


def entries(packet, key):
    guidance = (packet or {}).get('guidance') or {}
    rows = (guidance.get('meta_review') or {}).get('entries') if key == 'grades' else guidance.get('builds')
    return {(r.get('slug'), r.get('role')): r for r in rows or []}


def supplement_items(supplement):
    """Every reviewable item of a same-patch supplement, by (kind, key)."""
    items = {}
    for row in (supplement or {}).get('plans') or []:
        items[('plan', row.get('slug'), row.get('role'))] = row
    for section in SUPPLEMENT_SECTIONS:
        value = (supplement or {}).get(section)
        rows = value.items() if isinstance(value, dict) else ((r.get('id'), r) for r in value or [] if isinstance(r, dict))
        for key, row in rows:
            items[('mechanics', section, str(key))] = row
    return items


def repeated(name, rows):
    """Failures for rows that share a hero and role: only one of them would be compared, and the other published unseen."""
    keys = [(r.get('slug'), r.get('role')) for r in rows or []]
    return ['%s lists %s/%s more than once.' % ((name,) + key) for key in sorted({k for k in keys if keys.count(k) > 1}, key=str)]


def ledger_records(ledgers, failures):
    """Ledger entries by (kind, a, b): ('grade', slug, role), ('plan', slug, role) or ('mechanics', section, key). A second
    entry for the same thing is added to `failures`: it could contradict the first."""
    records = {}
    for path, ledger in ledgers.items():
        for row in (ledger or {}).get('entries') or []:
            kind = row.get('kind', 'grade')
            key = (kind, row.get('section'), str(row.get('key'))) if kind == 'mechanics' else (kind, row.get('slug'), row.get('role'))
            if key in records:
                failures.append('More than one ledger record for %s %s/%s.' % key)
            records[key] = dict(row, ledger=path)
    return records


def incomplete(record):
    """What a ledger record lacks, or '' when it is complete."""
    missing = []
    if record.get('verdict') not in VERDICTS:
        missing.append('a verdict (%s)' % ', '.join(VERDICTS))
    for field, label in (('reason', 'a reason'), ('limitation', 'its uncertainties (limitation)')):
        if not isinstance(record.get(field), str) or not record[field].strip():
            missing.append(label)
    if not zoned(record.get('reviewed_at')):
        missing.append('a zoned review date')
    sources = record.get('sources') or []
    if not sources or not all(isinstance(s, dict) and re.fullmatch(r'https://[\w-]+(\.[\w-]+)+([/?#]\S*)?', str(s.get('url'))) and zoned(s.get('fetched_at')) for s in sources):
        missing.append('dated https sources')
    return ', '.join(missing)


def evaluate(base, head, files, ledgers, supplements=(None, None), manifests=(None, None), nightly=(), auto_merge=False,
             manifest_bytes=(None, None)):
    """The gate's decision on one review PR. base/head: reviewed_guidance.json; ledgers: changed docs/rechecks/*.json."""
    failures, holds = scope(files)
    failures += manifest_scope(*manifests)
    failures += manifest_line_endings(*manifest_bytes)
    if sum(bool(re.fullmatch(SUPPLEMENT, path)) for path in files) > 1:
        failures.append('Changes more than one patch supplement; the gate compares one.')
    log_b = (base or {}).get('guidance', {}).get('recheck_log') or []
    new_log = [r for r in (head or {}).get('guidance', {}).get('recheck_log') or [] if r not in log_b]
    if not new_log:
        failures.append('The pass is not logged in guidance.recheck_log.')
    for row in new_log:
        if row.get('ledger') not in ledgers:
            failures.append('The logged pass cites %s, which this PR does not add or change.' % row.get('ledger'))
        elif ledgers[row['ledger']] is None:
            failures.append('The logged pass cites %s, which this PR removes.' % row['ledger'])
    # Only the ledger a logged pass cites is evidence for it.
    records = ledger_records({path: ledgers[path] for path in {row.get('ledger') for row in new_log} & set(ledgers)}, failures)
    head_guidance = (head or {}).get('guidance') or {}
    failures += repeated('The packet\'s grades', (head_guidance.get('meta_review') or {}).get('entries'))
    failures += repeated('The packet\'s build plans', head_guidance.get('builds')) + repeated('The supplement', (supplements[1] or {}).get('plans'))

    def require(key, label):
        record = records.get(key)
        if record is None:
            failures.append('No ledger record for %s.' % label)
            return None
        missing = incomplete(record)
        if missing:
            failures.append('The ledger record for %s lacks %s.' % (label, missing))
        if record.get('policy_exception'):
            holds.append('DECISION NEEDED: %s needs a policy exception: %s' % (label, record.get('policy_exception')))
        return record

    grades_b, grades_h = entries(base, 'grades'), entries(head, 'grades')
    moved = 0
    for key in sorted(set(grades_b) - set(grades_h)):
        holds.append('DECISION NEEDED: the grade for %s/%s would be removed.' % key)
    for key, entry in sorted(grades_h.items()):
        old = grades_b.get(key)
        if old == entry:
            continue
        label = 'the %s/%s grade' % key
        record = require(('grade',) + key, label)
        if old is None:
            holds.append('DECISION NEEDED: %s/%s would get its first grade (%s).' % (key + (entry.get('tier'),)))
            continue
        if entry.get('tier') != old.get('tier'):
            moved += 1
            if entry.get('tier') not in ORDER or old.get('tier') not in ORDER or abs(ORDER[entry['tier']] - ORDER[old['tier']]) > 1:
                failures.append('%s moves more than one step (%s to %s).' % (label.capitalize(), old.get('tier'), entry.get('tier')))
            if record and (record.get('old_tier'), record.get('tier')) != (old.get('tier'), entry.get('tier')):
                failures.append('The ledger for %s does not record the move %s to %s.' % (label, old.get('tier'), entry.get('tier')))
            raised = entry.get('tier') in ORDER and old.get('tier') in ORDER and ORDER[entry['tier']] < ORDER[old['tier']]
            if record and record.get('verdict') == 'unresolved' and raised:
                failures.append('An unresolved review supports raising %s.' % label)
    if moved > MAX_GRADE_CHANGES:
        holds.append('DECISION NEEDED: %d grades would change (more than %d).' % (moved, MAX_GRADE_CHANGES))

    plans_b, plans_h = entries(base, 'plans'), entries(head, 'plans')
    supp_b, supp_h = supplement_items(supplements[0]), supplement_items(supplements[1])
    # The packet and the supplement can each hold a plan for the same hero and role, and which one the publisher uses depends
    # on the patch (patch_support.enrich), so a change in either is a change.
    extra_b, extra_h = ({key[1:]: row for key, row in items.items() if key[0] == 'plan'} for items in (supp_b, supp_h))
    # A plan that leaves one file and stays as it was in the other is removed too, not moved (review of PR #285).
    gone = {k for k in set(plans_b) - set(plans_h) if extra_h.get(k) in (None, extra_b.get(k))}
    gone |= {k for k in set(extra_b) - set(extra_h) if plans_h.get(k) in (None, plans_b.get(k))}
    for key in sorted(gone):
        holds.append('DECISION NEEDED: the %s/%s build plan would be removed.' % key)
    for key, plan, old in sorted([(k, p, plans_b.get(k, extra_b.get(k))) for k, p in plans_h.items()]
                                 + [(k, p, extra_b.get(k, plans_b.get(k))) for k, p in extra_h.items()], key=lambda row: row[0]):
        if old == plan:
            continue
        label = 'the %s/%s plan' % key
        record = require(('plan',) + key, label)
        endorsed = old is None or any(old.get(p) != plan.get(p) for p in PLAN_PARTS)
        result = ((plan.get('patch_review') or plan.get('maintenance_review') or {}).get('result'))
        if endorsed and (result == 'unresolved' or (record or {}).get('verdict') == 'unresolved'):
            failures.append('An unresolved review supports a newly endorsed choice in %s.' % label)
    for key in sorted(k for k in set(supp_b) | set(supp_h) if k[0] == 'mechanics' and supp_b.get(k) != supp_h.get(k)):
        require(key, 'the supplement %s "%s"' % (key[1], key[2]))   # a removed one too

    if failures:
        decision = 'fail'
    elif holds:
        decision = 'hold'
    elif not auto_merge:
        decision, holds = 'wait', ['Auto-merge is off (free_hosting.json review_auto_merge on main), or main could not be read.']
    elif list(nightly[:2]) != ['success', 'success']:
        decision, holds = 'wait', ['Auto-merge waits for two consecutive passing nightly live checks on main (last: %s).'
                                   % (', '.join(nightly[:2]) or 'none')]
    else:
        decision = 'merge'
    return {'decision': decision, 'failures': failures, 'holds': holds, 'grades_moved': moved,
            'changed_grades': sorted('%s/%s' % k for k, e in grades_h.items() if grades_b.get(k) != e),
            'expected_tiers': {'%s/%s' % k: e.get('tier') for k, e in grades_h.items() if grades_b.get(k) != e}}


def comment_text(result):
    """The PR comment for a decision."""
    head = {'merge': 'The review gate passed; merging, publishing and verifying the live site.',
            'hold': '**DECISION NEEDED.** The review gate holds this PR for the owner.',
            'wait': 'The review gate passed, but it may not merge now, so this PR waits for the owner.',
            'fail': 'The review gate failed; this PR cannot merge as it is.'}[result['decision']]
    lines = [head, '']
    lines += ['- ' + f for f in result.get('failures') or []] + ['- ' + h for h in result.get('holds') or []]
    if result.get('changed_grades'):
        lines += ['', 'Changed grades: ' + ', '.join(result['changed_grades']) + '.']
    lines += ['', 'Decided by `review_gate.py` (`.github/workflows/review-gate.yml`); the rules are in STRATEGY-REVIEW-POLICY.md.']
    return '\n'.join(lines)


# ---- git, GitHub and the live site ----

def git(*args, binary=False):
    out = subprocess.run(['git', *args], cwd=ROOT, capture_output=True, check=True).stdout
    return out if binary else out.decode('utf-8')


def show(sha, path):
    """A file at a commit. None only when git says the commit has no such file; any other failure is raised."""
    try:
        return git('show', '%s:%s' % (sha, path), binary=True)
    except subprocess.CalledProcessError:
        if git('ls-tree', '--name-only', sha, '--', path).strip():
            raise
        return None


def main_holds(commit, git_run=None):
    """Whether the fetched main holds `commit`: a yes or a no only when git listed main's commits. `merge-base` gives an
    error for a commit it does not have, which is not the same as "no" (Codex verify of PR #285)."""
    git_run = git_run or (lambda *a: subprocess.run(['git', *a], cwd=ROOT, capture_output=True, text=True))
    listed = git_run('rev-list', 'origin/main')
    if listed.returncode or not listed.stdout.strip():
        raise Unchecked("git could not list main's commits")
    return commit in listed.stdout.split()


def show_json(sha, path):
    """A JSON file at a commit, or None when the commit has no such file. Every file the gate reads holds an object."""
    raw = show(sha, path)
    if raw is None:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('%s at %s is not a JSON object' % (path, sha))
    return value


def changed_files(base, head):
    """Every path the head changes, both sides of a rename included: the old name alone can be a file outside a review."""
    fields = git('diff', '--raw', '--no-renames', '-z', '%s...%s' % (base, head)).split('\0')
    for row, path in zip(fields[::2], fields[1::2]):
        if row.split()[1] not in ('100644', '000000'):
            raise ValueError('%s would not be an ordinary file (mode %s)' % (path, row.split()[1]))
    return fields[1::2]


def nightly_conclusions(now=None, runs=None):
    """Conclusions of the latest completed nightly live checks on main, newest first; "expired" for a run that started
    too long ago (NIGHTLY_HOURS for the newest, a day more for the one before) or has no readable start time."""
    if runs is None:
        out = subprocess.run(['gh', 'run', 'list', '--workflow', 'live-check.yml', '--branch', 'main', '--status', 'completed',
                              '--limit', '2', '--json', 'databaseId,conclusion,createdAt'], capture_output=True, check=True, text=True).stdout
        runs = json.loads(out)
    now = now or dt.datetime.now(dt.timezone.utc)
    conclusions, seen = [], set()
    for i, run in enumerate(runs):
        if type(run.get('databaseId')) is not int or run['databaseId'] in seen:
            conclusions.append('unknown')   # one run listed twice is not two passes
            continue
        seen.add(run['databaseId'])
        started = parse_time(run.get('createdAt'))
        fresh = started is not None and dt.timedelta(0) <= now - started <= dt.timedelta(hours=NIGHTLY_HOURS + 24 * i)
        conclusions.append(run.get('conclusion') if fresh else 'expired')
    return conclusions


def parse_time(value):
    """An ISO time with a zone, or None."""
    try:
        moment = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def fetch_bytes(url):
    request = urllib.request.Request(url + ('&' if '?' in url else '?') + 'gate=%d' % time.time(),
                                     headers={'User-Agent': 'predecessor-meta-review-gate', 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def fetch_json(url):
    return json.loads(fetch_bytes(url))


def auto_merge_on():
    """The auto-merge switch on main as it is now. Off unless main was fetched now and says exactly `true`: an older copy
    can still say so after the owner turned it off (Codex diagnosis of PR #285)."""
    try:
        git('fetch', '-q', 'origin', 'main')
        return (show_json(git('rev-parse', '--verify', '-q', 'origin/main').strip(), 'free_hosting.json') or {}).get('review_auto_merge') is True
    except (subprocess.CalledProcessError, OSError) + MALFORMED as error:
        print('The auto-merge switch could not be read: %r' % error, file=sys.stderr)
        return False


def packet_files(sha):
    """The files guidance_fingerprint() hashes at a commit, in its order: the packet, then the supplement and the official
    additions as that commit's patch_support.py names them. Leaving one out reverts every good merge (review of PR #285)."""
    source = (show(sha, 'patch_support.py') or b'').decode('utf-8')
    names = [re.search(r"^%s = Path\(__file__\)\.with_name\('([^']+)'\)" % name, source, re.M) for name in ('PATH', 'ADDITIONS_PATH')]
    if not all(names):
        raise ValueError('patch_support.py at %s does not name the packet files' % sha)
    return ['reviewed_guidance.json'] + [match.group(1) for match in names]


def fingerprint(sha):
    """guidance_fingerprint() of a commit, from the same bytes the cloud publisher reads."""
    digest = hashlib.sha256()
    for path in packet_files(sha):
        raw = show(sha, path)
        if raw is None:
            raise ValueError('%s has no %s' % (sha, path))   # a guess here would condemn a good merge
        digest.update(raw)
    return digest.hexdigest()[:16]


class LiveManifestError(ValueError):
    """The live manifest itself cannot be read as a publication: no rank on it can be trusted."""


def whole_grade(entry):
    return isinstance(entry, dict) and isinstance(entry.get('slug'), str) and isinstance(entry.get('role'), str) and str(entry.get('tier')) in ORDER


def live_rank(site, rank, cohort, fetch):
    """One manifest entry: its bundle's packet fingerprint and gold tiers, or why it can't be trusted.
    The bundle must be on this site, its bytes must match the sha256 the manifest declares (PRED-M11 F1), and it must be
    a publication of this very rank (Codex verify of PR #285). "absent" marks a rank that was never published."""
    if not isinstance(cohort, dict):
        return {'problem': '%s entry is not an object' % rank}
    url, declared = cohort.get('url'), cohort.get('sha256')
    if cohort.get('status') != 'available':   # the site itself does not open such a rank, whatever else the entry says
        return {'problem': '%s has no published bundle' % rank, 'absent': True}
    if not isinstance(url, str) or not url:
        return {'problem': '%s has no usable bundle address' % rank}
    if not isinstance(declared, str) or not re.fullmatch(r'[0-9a-f]{64}', declared):
        return {'problem': '%s declares no valid sha256' % rank}
    target = urllib.parse.urljoin(site, url)
    if not target.startswith(site):
        return {'problem': '%s bundle is not on %s' % (rank, site)}
    try:
        raw = fetch(target)
    except urllib.error.HTTPError as error:
        if error.code not in (404, 410):
            raise
        return {'problem': '%s bundle is missing from the site (HTTP %d)' % (rank, error.code)}   # an answer, not an outage
    digest = hashlib.sha256(raw).hexdigest()
    if digest != declared:
        return {'problem': '%s bundle sha256 %s does not match the manifest %s' % (rank, digest[:12], declared[:12])}
    try:
        bundle = json.loads(raw)
    except MALFORMED:
        return {'problem': '%s bundle is not JSON' % rank}
    if not isinstance(bundle, dict):
        return {'problem': '%s bundle is not an object' % rank}
    def part(owner, key, kind):
        value = owner.get(key)
        return value if isinstance(value, kind) and value else None
    segment = (part(bundle, 'bracket', dict) or {}).get('segment')
    if segment != rank:
        return {'problem': '%s bundle is for rank %r' % (rank, segment)}
    entries = part(part(part(bundle, 'guidance', dict) or {}, 'meta_review', dict) or {}, 'entries', list)
    try:   # the publisher's own rule, exceptions such as a discontinued source included (Codex verify of PR #285)
        import static_publish
        static_publish.validate_publication_bundle(bundle, rank)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return {'problem': '%s bundle is not one the publisher would publish (%s)' % (rank, str(error)[:200])}
    if not (part(bundle, 'heroes', dict) and isinstance(bundle.get('tier_list'), list) and part(bundle, 'guidance_fingerprint', str)
            and entries and all(whole_grade(e) for e in entries) and all(isinstance(h, dict) and h for h in bundle['heroes'].values())):
        return {'problem': '%s bundle lacks its heroes, tier rows or reviewed packet' % rank}
    return {'fingerprint': bundle['guidance_fingerprint'], 'tiers': {'%s/%s' % (e.get('slug'), e.get('role')): e.get('tier') for e in entries}}


def live_state(site=SITE, fetch=None):
    """Every rank the live manifest lists. A network error propagates (OSError) so verify-live retries;
    a manifest that is not a publication raises LiveManifestError, which verify-live also retries until its deadline."""
    fetch = fetch or fetch_bytes
    try:
        manifest = json.loads(fetch(site + 'manifest.json'))
    except MALFORMED as error:
        raise LiveManifestError('manifest.json is not JSON: %s' % error) from error
    cohorts = manifest.get('cohorts') if isinstance(manifest, dict) else None
    if not isinstance(cohorts, dict):
        raise LiveManifestError('manifest.json has no cohorts object')
    return {rank: live_rank(site, rank, cohort, fetch) for rank, cohort in cohorts.items()}


def available_ranks(ranks):
    """The ranks a live_state() reading shows with a trusted packet: the set a merge must keep (audit #239 F1)."""
    return sorted(r for r, s in ranks.items() if not s.get('problem') and s.get('fingerprint'))


def ranks_before_merge(state=None, sleep=None):
    """The ranks a merge must keep. A rank that is published but can't be trusted now is not "not live": without a clean
    reading nothing may merge, because the check afterwards would not know what to require."""
    state, sleep, why = state or live_state, sleep or time.sleep, ''
    for left in reversed(range(3)):
        try:
            ranks = state()
            problems = [s['problem'] for s in ranks.values() if s.get('problem') and not s.get('absent')]
            problems += ['%s is not in the live manifest' % rank for rank in RANKS if rank not in ranks]
            live = available_ranks(ranks)
            if 'gold' not in live and not problems:   # verified() always requires Gold+, so a good merge would be reverted
                problems = ['gold has no published bundle']
            if not problems:
                return live
            why = '; '.join(problems)
        except UNREADABLE + MALFORMED as error:
            why = str(error) or type(error).__name__
        if left:
            sleep(20)
    raise Unchecked(why)


def verified(ranks, expected_fp, expected_tiers, required=None):
    """Problems with the live site against the merged packet: every rank carries it, and the gold grades match.
    With `required` (the ranks live before the merge, recorded by decide), Gold+ and each of those ranks must be
    present and carry the packet; a rank that was not live before may stay unavailable (audit #239 F1). Without it
    every rank the site publishes must."""
    if required is not None:
        required = set(required) | {'gold'}
        problems = ['%s was live before the merge and is missing now' % r for r in sorted(required) if r not in ranks]
        # A rank that was not live may stay so. One that is published now is checked like any other.
        ranks = {r: s for r, s in ranks.items() if r in required or not s.get('absent')}
    else:
        problems = ['%s is missing from the live manifest' % r for r in RANKS if r not in ranks]
    problems += [s['problem'] for r, s in ranks.items() if s.get('problem')]
    problems += ['%s carries %s, not %s' % (r, s.get('fingerprint'), expected_fp) for r, s in ranks.items()
                 if not s.get('problem') and s.get('fingerprint') != expected_fp]
    gold = (ranks.get('gold') or {}).get('tiers') or {}
    problems += ['gold %s is %s, not %s' % (k, gold.get(k), t) for k, t in expected_tiers.items() if gold.get(k) != t]
    return problems


class Unchecked(RuntimeError):
    """The live check could not judge this merge, so it is neither verified nor a reason to revert."""


class PacketChanged(Unchecked):
    """Main's reviewed packet is no longer the one this gate put there. Whether that is a revert, a newer review or both is
    not guessed: the gate stops, and the owner decides (second review of PR #285)."""


def expected_packet(sha, tiers, tip=None):
    """What the live site must carry once `sha` is published: (fingerprint, gold grades). Raises PacketChanged when main,
    at `tip`, holds any other packet."""
    packet = fingerprint(sha)
    try:
        now = fingerprint(tip) if tip else packet
    except ValueError as error:   # main lost a packet file: that is a change too
        now = str(error)
    if now != packet:
        raise PacketChanged('main at %s holds reviewed packet %s, not %s, which %s left there' % (tip, now, packet, sha))
    return packet, tiers


def verify_live(sha, tiers, required, minutes=VERIFY_MINUTES, state=None, sleep=None, clock=None, packet=None):
    """Poll the live site until it carries the packet of `sha` (and the gold grades in `tiers`), or `minutes` pass.
    Returns the last problems, empty when verified. `packet` says what the site should carry (expected_packet by default).
    Every reading stands alone: it reads the site and then main, and only a reading that got both answers verifies or
    condemns `sha`. When the last reading, or LATE_READINGS more, got no such answer, Unchecked is raised. PacketChanged
    (main's packet is not the one of `sha` any more) ends the check at once (Codex verify of PR #285)."""
    state, sleep, clock = state or live_state, sleep or time.sleep, clock or time.time
    packet = packet or (lambda: expected_packet(sha, tiers))
    deadline = clock() + minutes * 60
    problems, unknown, extra = [], 'nothing was read', 0
    while True:
        late = clock() >= deadline
        if late and (not unknown or extra >= LATE_READINGS):
            break
        extra += late
        ranks, broken, unknown = None, None, None
        try:
            ranks = state()
        except LiveManifestError as error:
            broken = ['live manifest invalid: %s' % error]
        except UNREADABLE + MALFORMED as error:
            unknown = 'live site unreadable: %r' % error
        try:
            fp, grades = packet()   # after the site, so that a change on main during the download counts
        except (subprocess.CalledProcessError, OSError) + MALFORMED as error:
            unknown = 'git could not be read: %s' % error
        if not unknown:
            problems = broken or verified(ranks, fp, grades, required)
            if not problems:
                print('Live site carries packet %s on every %srank; %d changed gold grades match.'
                      % (fp, 'previously live ' if required is not None else '', len(grades)))
                return []
        sleep(60)
    print('Live verification failed after %d minutes: %s' % (minutes, unknown or '; '.join(problems)))
    if unknown:
        raise Unchecked('what the live site carries for %s is unknown: %s' % (sha, unknown))
    return problems


def whole_no(data):
    """Whether an answer of GitHub that says "not merged" is a whole one and says nothing else (Codex verify of PR #285)."""
    head, base = data.get('head'), data.get('base')
    return data.get('state') in ('open', 'closed') and 'merged_at' in data and data['merged_at'] is None \
        and isinstance(head, dict) and bool(re.fullmatch(SHA, str(head.get('sha')))) and isinstance(base, dict) and bool(base.get('ref'))


class RevertError(RuntimeError):
    """The merge could not be reverted on main."""


def revert_on_main(merge, pr, push_url, git_run=None, attempts=3, sleep=None, before_push=None, check=None):
    """Revert `merge` on the newest main and push it; a push that main outran is retried from the new tip. `check` runs on
    each newly fetched main and may stop the revert. `before_push` is given each revert commit before it is pushed, so
    that a run that stops right after the push can still be finished (audit #239 F2)."""
    git_run = git_run or (lambda *a: subprocess.run(['git', *a], cwd=ROOT, capture_output=True, text=True))
    sleep = sleep or time.sleep
    last, commit = '', None
    for attempt in range(attempts + 1):   # the last round only looks whether the last push arrived after all
        fetched = git_run('fetch', '-q', 'origin', 'main')
        if fetched.returncode:
            last = 'fetch failed: ' + fetched.stderr.strip()
            sleep(10)
            continue
        if not main_holds(merge, git_run):
            raise RevertError('merge %s is not on main any more' % merge)
        if commit and main_holds(commit, git_run):
            return commit   # the push that looked rejected had arrived
        if attempt == attempts:
            break
        if check:
            check()
        ready = git_run('checkout', '-q', '-B', 'revert-review-%s' % pr, 'origin/main')
        if ready.returncode:
            raise RevertError('git checkout of main failed: %s' % ready.stderr.strip())
        reverted = git_run('revert', '-m', '1', '--no-edit', merge)
        if reverted.returncode:
            git_run('revert', '--abort')
            raise RevertError('git revert of %s failed on main: %s' % (merge, (reverted.stderr or reverted.stdout).strip()))
        made = git_run('rev-parse', '--verify', 'HEAD')
        if made.returncode or not re.fullmatch(SHA, made.stdout.strip()):
            raise RevertError('git did not name the revert it made of %s' % merge)   # never push what can't be recorded
        commit = made.stdout.strip()
        if before_push:
            before_push(commit)
        pushed = git_run('-c', 'http.https://github.com/.extraheader=', 'push', '-q', push_url, 'HEAD:main')
        if not pushed.returncode:
            return commit
        last = 'push rejected: ' + pushed.stderr.strip()
        sleep(10)
    raise RevertError('could not push a revert of %s after %d attempts (%s)' % (merge, attempts, last))


class GateOps:
    """GitHub and git for the settle and resume commands (the gh CLI with GH_TOKEN; git pushes with WRITER)."""

    def __init__(self):
        self.repo = os.environ.get('GITHUB_REPOSITORY', 'gn45db4tjc-ship-it/predecessor-meta')
        self.run_url = '%s/%s/actions/runs/%s' % (os.environ.get('GITHUB_SERVER_URL', 'https://github.com'), self.repo,
                                                  os.environ.get('GITHUB_RUN_ID', 'local'))

    def gh(self, *args, check=True):
        done = subprocess.run(['gh', *args], capture_output=True, text=True)
        if check and done.returncode:
            raise RuntimeError('gh %s failed: %s' % (args[0], done.stderr.strip()))
        return done

    def scrub(self, text):
        """`text` without the tokens: git can quote the address it pushed to, and issues and comments here are public."""
        for name in ('WRITER', 'GH_TOKEN'):
            if os.environ.get(name):
                text = text.replace(os.environ[name], '***')
        return text

    def now(self):
        return dt.datetime.now(dt.timezone.utc)

    def not_ready(self, pr, head, main):
        """Why PR `pr` may not be merged at `head` onto `main` now, or None. Asked right before the merge, which goes past
        main's required checks: everything that admitted the PR is asked again, and any answer that is not a clear yes stops
        the merge (Codex security review and diagnosis of PR #285)."""
        ask = lambda path: json.loads(self.gh('api', 'repos/%s/%s' % (self.repo, path)).stdout)
        owner = self.repo.split('/', 1)[0]
        pull = lambda: ask('pulls/%d' % pr)
        # Who pushed to the branch: GitHub's own record of each push decides, never a commit's author. It must be the whole
        # history of this very branch, newest first and without a gap, back to its creation.
        ref = 'refs/heads/' + pull()['head']['ref']
        pushes = ask('activity?ref=%s&per_page=100' % urllib.parse.quote(ref, safe=''))
        others = sorted({(p.get('actor') or {}).get('login') or 'an unknown account' for p in pushes} - {owner})
        if others:
            return '%s changed its branch, not only %s' % (', '.join(others), owner)
        chain = [head] + [p.get('before') for p in pushes]
        if not all(re.fullmatch(SHA, str(sha)) for sha in chain + [p.get('after') for p in pushes]):   # two missing links look alike
            return 'GitHub does not show who pushed %s' % head
        if not pushes or len(pushes) >= 100 or any(p.get('ref') != ref for p in pushes) or [p.get('after') for p in pushes] != chain[:-1] or chain[-1] != '0' * 40:
            return 'GitHub does not show who pushed %s' % head
        checks = ask('commits/%s/check-runs?check_name=verify&per_page=100' % head)
        runs = [r for r in checks['check_runs'] if r['name'] == 'verify']
        if checks['total_count'] != len(runs) or not any(r['app']['slug'] == 'github-actions' for r in runs) \
                or any((r['status'], r['conclusion'], r['head_sha']) != ('completed', 'success', head) for r in runs):
            return 'CI is not green on %s any more' % head
        now = pull()
        if (now['number'], now['base']['ref'], now['head']['sha'], 'refs/heads/' + now['head']['ref']) != (pr, 'main', head, ref):
            return 'this review PR no longer targets main at the head the gate checked'
        if now['draft'] is not False or (now['state'], now['user']['login'], now['head']['repo']['full_name']) != ('open', owner, self.repo) \
                or 'automated-review' not in [label['name'] for label in now['labels']]:
            return 'it is not an open automated-review PR of %s any more' % owner
        compared = ask('compare/%s...%s' % (main, head))
        if ask('git/ref/heads/main')['object']['sha'] != main or compared['base_commit']['sha'] != main \
                or type(compared['behind_by']) is not int or compared['behind_by']:
            return 'main moved on, or this review PR is behind it. Update the branch and the gate decides again'
        return None

    def dispatch_publish(self):
        for attempt in range(3):
            if not self.gh('workflow', 'run', 'publish.yml', '--ref', 'main', check=False).returncode:
                return True
            time.sleep(20)
        return False

    def fetch_main(self):
        """The merge happens on GitHub, so its commit (and a revert pushed elsewhere) must be fetched before its
        packet can be fingerprinted (Codex review of PR #243)."""
        for attempt in range(3):
            if not subprocess.run(['git', 'fetch', '-q', 'origin', 'main'], cwd=ROOT, capture_output=True).returncode:
                return True
            time.sleep(10)
        return False

    def verify(self, sha, tiers, required):
        """`tiers` is None when git could not be read for them yet: they are read again here, never skipped."""
        def packet():
            # Fetched before every reading: a short git outage right after the merge clears, and main can move on.
            if not self.fetch_main():
                raise OSError('git fetch of main failed')
            grades = merged_tiers(sha) if tiers is None else tiers
            return expected_packet(sha, grades, git('rev-parse', 'origin/main').strip())
        return verify_live(sha, tiers, required, packet=packet)

    def tiers(self, merge):
        """The gold grades `merge` changed, read from git against its first parent, never from the record body. None when
        git can't be read now: verify() then reads them before it judges the site."""
        self.fetch_main()
        try:
            return merged_tiers(merge)
        except (subprocess.CalledProcessError, OSError, ValueError):
            return None

    def on_main(self, commit, merge):
        """Whether main holds the gate's own revert of `merge`, as the record saved it before the push. Any other commit on
        main, the merge itself included, is no revert."""
        if not re.fullmatch(SHA, str(commit)):
            return False
        if not self.fetch_main():
            raise Unchecked('main could not be fetched')
        if not main_holds(commit):
            return False
        try:
            return 'This reverts commit %s' % merge in git('show', '-s', '--format=%B', commit)
        except (subprocess.CalledProcessError, OSError) as error:
            raise Unchecked('git could not read %s: %s' % (commit, error)) from error

    def merged(self, pr, head):
        """How GitHub merged PR `pr`: its merge commit, head and time, or None when it did not merge `head`. Right after a
        merge command GitHub can fail to answer or still say "not merged", and settle closes a record whose PR was not
        merged. So "not merged" needs the last NOT_MERGED_ANSWERS answers to say so, none to have said "merged", and a main
        that does not hold the recorded head. "Merged" needs a whole answer that git confirms. Anything else raises."""
        no, yes, why = 0, False, 'no usable answer'
        for left in reversed(range(MERGE_ANSWERS)):
            done = self.gh('api', 'repos/%s/pulls/%s' % (self.repo, pr), check=False)
            try:
                data = json.loads(done.stdout) if not done.returncode else None
            except MALFORMED:
                data = None
            answer = data.get('merged') if isinstance(data, dict) and data.get('number') == pr else None
            no = no + 1 if answer is False and whole_no(data) else 0
            # An answer that names a merge time says it merged, whatever `merged` reads.
            yes = yes or (answer is False and data.get('merged_at') is not None)
            if answer is True:
                yes = True
                try:
                    return self.merge_of(data)
                except (Unchecked, subprocess.CalledProcessError, OSError, ValueError) as error:
                    why = 'it is merged, but %s' % error
            if left:
                time.sleep(20)
        if yes or no < NOT_MERGED_ANSWERS or not re.fullmatch(SHA, str(head)):
            raise RuntimeError('GitHub does not show whether PR #%s merged: %s' % (pr, why))
        if not self.fetch_main():
            raise RuntimeError('GitHub says PR #%s is not merged, and main could not be fetched to confirm it' % pr)
        if main_holds(head):
            raise RuntimeError('GitHub says PR #%s is not merged, but main holds its head %s' % (pr, head))
        return None

    def merge_of(self, data):
        """The merge a whole "merged" answer describes. Its head is None, so that it is refused and the owner told, when it
        went into another branch or is not a merge commit of that head. Raises when the answer or git can't say."""
        head, base = (data.get(k) if isinstance(data.get(k), dict) else {} for k in ('head', 'base'))
        sha, head, branch = data.get('merge_commit_sha'), head.get('sha'), base.get('ref')
        if not (re.fullmatch(SHA, str(sha)) and re.fullmatch(SHA, str(head)) and isinstance(branch, str) and branch and parse_time(data.get('merged_at'))):
            raise ValueError('GitHub does not say how')
        if branch == 'main':
            if not self.fetch_main():
                raise OSError('main could not be fetched')
            if not main_holds(sha):
                raise Unchecked('main does not hold %s' % sha)
            parents = git('rev-list', '--parents', '-n', '1', sha).split()[1:]
        return {'sha': sha, 'head': head if branch == 'main' and len(parents) == 2 and parents[1] == head else None, 'at': data['merged_at']}

    def revert(self, merge, pr, before_push):
        writer = os.environ.get('WRITER')
        if not writer:
            raise RevertError('no WRITER token to push the revert')
        try:
            return revert_on_main(merge, pr, 'https://x-access-token:%s@github.com/%s' % (writer, self.repo), before_push=before_push,
                                  check=lambda: expected_packet(merge, {}, git('rev-parse', 'origin/main').strip()))
        except (subprocess.CalledProcessError, ValueError) as error:
            raise RevertError('git could not show whether main still holds the packet of %s: %s' % (merge, error)) from error

    def comment(self, pr, text):
        self.gh('pr', 'comment', str(pr), '--body', self.scrub(text), check=False)

    def alarm(self, title, body):
        """Open an issue for the owner. True only when GitHub created it."""
        self.gh('label', 'create', 'freshness-watchdog', '--force', '--color', 'b60205', check=False)
        for attempt in range(3):
            if not self.gh('issue', 'create', '--label', 'freshness-watchdog', '--title', title, '--body',
                           self.scrub(body) + ' Run: ' + self.run_url, check=False).returncode:
                return True
            time.sleep(10)
        return False

    def save(self, record):
        """Creating the record must succeed: without it nothing may merge. A later update that GitHub refuses three
        times is only reported, because stopping there would leave a bad merge on main; a resume from the older
        stage repeats finished steps safely."""
        record['updated_at'] = self.now().isoformat()
        body = self.scrub(record_body(record))
        if record.get('issue'):
            for attempt in range(3):
                if not self.gh('api', '-X', 'PATCH', 'repos/%s/issues/%s' % (self.repo, record['issue']), '-f', 'body=' + body,
                               check=False).returncode:
                    return record
                time.sleep(10)
            print('Issue #%s could not be updated to stage %s; continuing.' % (record['issue'], record.get('stage')), file=sys.stderr)
            return record
        self.gh('label', 'create', PENDING_LABEL, '--force', '--color', 'fbca04', check=False)
        issue = 'repos/%s/issues' % self.repo
        made = json.loads(self.gh('api', issue, '-f', 'title=%s%s in progress' % (RECORD_TITLE, record['pr']),
                                  '-f', 'body=' + body, '-f', 'labels[]=' + PENDING_LABEL).stdout)
        record['issue'], record['created_at'] = made['number'], made.get('created_at')
        stored = json.loads(self.gh('api', '-X', 'PATCH', '%s/%s' % (issue, record['issue']), '-f', 'body=' + self.scrub(record_body(record))).stdout)
        # What GitHub now holds must be what a resume looks for and settles from, or nothing may merge.
        found = parse_record(stored.get('body')) or {}
        if not (type(record['issue']) is int and stored.get('number') == record['issue'] and stored.get('state') == 'open' and parse_time(record['created_at'])
                and (stored.get('user') or {}).get('login') == RECORD_AUTHOR and PENDING_LABEL in [l.get('name') for l in stored.get('labels') or []]
                and all(found.get(k) == record[k] for k in ('pr', 'head', 'issue', 'stage', 'expected_ranks'))):
            raise RuntimeError('GitHub did not store the pending record of PR #%s as it was written' % record['pr'])
        return record

    def close(self, record):
        """True only when GitHub closed the issue. A record left open keeps its finished stage, and the next resume
        only retries the close (Codex review of PR #243)."""
        self.save(record)
        if record.pop('closed_by_other', None):
            # Reopened first, so that GitHub shows the gate closed it and later resumes leave it alone.
            self.gh('api', '-X', 'PATCH', 'repos/%s/issues/%s' % (self.repo, record['issue']), '-f', 'state=open', check=False)
        for attempt in range(3):
            if not self.gh('api', '-X', 'PATCH', 'repos/%s/issues/%s' % (self.repo, record['issue']), '-f', 'state=closed',
                           check=False).returncode:
                return True
            time.sleep(10)
        return False

    def open_records(self):
        """Every record this gate has not closed itself. A person with Triage access can open, label, unlabel and close
        issues, so neither the label nor the state is trusted, and GitHub is asked for the workflow's own issues only:
        others' issues can't push a record off the page (review of PR #285)."""
        since = (self.now() - dt.timedelta(days=RECORD_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ')
        query = 'repos/%s/issues?creator=%s&state=all&since=%s&per_page=100&page=' % (
            self.repo, urllib.parse.quote(RECORD_AUTHOR), since)
        issues, page = [], 1
        while True:
            found = json.loads(self.gh('api', query + str(page)).stdout)
            if not isinstance(found, list):
                raise RuntimeError('GitHub did not list the issues')
            issues += found
            if len(found) < 100:
                break
            page += 1
        records = []
        for issue in issues:
            if (issue.get('user') or {}).get('login') != RECORD_AUTHOR or issue.get('pull_request'):
                continue
            closed = issue.get('state') == 'closed'
            record = parse_record(issue.get('body'))
            if closed and (issue.get('closed_by') or {}).get('login') == RECORD_AUTHOR and (record is None or record.get('stage') in FINISHED):
                continue   # closed by this gate, which saves the finished stage first; any other close does not finish it
            if record is None and self.began_as_record(issue['number']):
                # A record whose text was changed until it can't be read is still a merge nobody has finished checking.
                number = re.match(re.escape(RECORD_TITLE) + r'(\d{1,9})', str(issue.get('title') or ''))
                record = dict(new_record(int(number.group(1)) if number else 0, None, {}, None), stage='unreadable', updated_at=None)
            if record is not None:
                record['issue'] = issue['number']
                # The time comes from GitHub, never from the body.
                record['created_at'] = issue.get('created_at')
                record.pop('closed_by_other', None)
                if closed:
                    record['closed_by_other'] = True
                records.append(record)
        return records

    def events(self, issue):
        """An issue's whole event log, which nobody can edit, or an exception."""
        found, page = [], 1
        while True:
            events = json.loads(self.gh('api', 'repos/%s/issues/%s/events?per_page=100&page=%d' % (self.repo, issue, page)).stdout)
            if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
                raise RuntimeError('the event log of issue #%s is not readable' % issue)
            found += events
            if len(events) < 100:
                return found
            page += 1

    def began_as_record(self, issue):
        """Whether the workflow itself put the pending label on this issue. Its text, title and labels can all be edited, but
        not its event log (second review of PR #285)."""
        return any(e.get('event') == 'labeled' and (e.get('label') or {}).get('name') == PENDING_LABEL
                   and (e.get('actor') or {}).get('login') == RECORD_AUTHOR for e in self.events(issue))

    def others_acts(self, issue):
        """What anyone but the workflow did to this issue: closed it, renamed it or took the pending label off."""
        verbs = {'closed': 'closed it', 'renamed': 'renamed it', 'unlabeled': 'took its label off'}
        return sorted({'%s %s' % ((e.get('actor') or {}).get('login') or 'an unknown account', verbs[e['event']]) for e in self.events(issue)
                       if e.get('event') in verbs and (e.get('actor') or {}).get('login') != RECORD_AUTHOR
                       and (e['event'] != 'unlabeled' or (e.get('label') or {}).get('name') == PENDING_LABEL)})

    def other_editors(self, issue):
        """Who besides the workflow edited the issue's text, from GitHub's own edit history. Raises when it can't be read."""
        owner, name = self.repo.split('/', 1)
        done = self.gh('api', 'graphql', '-f', 'query=' + EDITS, '-f', 'owner=' + owner, '-f', 'name=' + name, '-F', 'number=%d' % issue)
        try:
            edits = json.loads(done.stdout)['data']['repository']['issue']['userContentEdits']
            nodes, total = edits['nodes'], edits['totalCount']
            if not isinstance(nodes, list) or type(total) is not int:
                raise TypeError('no list of edits')
            # GraphQL names a bot without the "[bot]" that REST adds, so its type is checked as well.
            others = {(e['editor'] or {}).get('login') or 'an unknown account' for e in nodes
                      if ((e['editor'] or {}).get('__typename'), (e['editor'] or {}).get('login')) != ('Bot', 'github-actions')}
        except (KeyError, TypeError, AttributeError) + MALFORMED as error:
            raise RuntimeError('the edit history of issue #%s is not readable: %r' % (issue, error)) from error
        return sorted(others | ({'an unlisted account'} if total != len(nodes) else set()))


# A record holds only a few edits, one per stage; a longer history than one page is treated as edited by someone else.
EDITS = ('query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { issue(number: $number) '
         '{ userContentEdits(first: 100) { totalCount nodes { editor { __typename login } } } } } }')


def merged_tiers(merge):
    """The gold grades a merge changed (its packet against its first parent's), as evaluate() records them."""
    packets = [show_json(sha, 'reviewed_guidance.json') for sha in (merge + '^1', merge)]
    for packet in packets:   # a packet without whole grades is unreadable, never "no grade changed"
        guidance = packet.get('guidance') if packet else None
        review = guidance.get('meta_review') if isinstance(guidance, dict) else None
        rows = review.get('entries') if isinstance(review, dict) else None
        if not (isinstance(rows, list) and rows and all(whole_grade(r) for r in rows)
                and len({(r['slug'], r['role']) for r in rows}) == len(rows)):
            raise ValueError('the reviewed grades of %s could not be read' % merge)
    base, head = (entries(packet, 'grades') for packet in packets)
    return {'%s/%s' % k: e.get('tier') for k, e in head.items() if base.get(k) != e}


def trusted_ranks(value):
    """The recorded pre-merge ranks, kept to known rank names. None (unreadable before the merge) requires every rank."""
    return sorted(r for r in value if r in RANKS) if isinstance(value, list) else None


def new_record(pr, head, changes, run_url, now=None):
    now = (now or dt.datetime.now(dt.timezone.utc)).isoformat()
    return {'pr': pr, 'head': head, 'stage': 'merging', 'expected_ranks': changes.get('expected_ranks'),
            'expected_tiers': changes.get('expected_tiers') or {}, 'merge': None, 'revert': None, 'problems': [],
            'attempts': 0, 'alarmed': [], 'created_at': now, 'updated_at': now, 'run_url': run_url}


def record_body(record):
    return ('%s\nThe review gate is merging PR #%s and has not finished: stage **%s**. It closes this issue when the live '
            'site is verified or the merge is reverted and the revert is live. If its run stops first, the scheduled '
            'resume finishes the job.\n\n```json\n%s\n```\n' % (PENDING_MARK, record.get('pr'), record.get('stage'),
                                                               json.dumps(record, indent=1, sort_keys=True)))


def parse_record(body):
    if not isinstance(body, str) or PENDING_MARK not in body:
        return None
    match = re.search(r'```json\n(.*?)\n```', body, re.S)
    try:
        record = json.loads(match.group(1)) if match else None
    except MALFORMED:
        return None
    if not isinstance(record, dict) or type(record.get('pr')) is not int:
        return None
    # Anyone with Write access can edit the body, so each field the resume uses has its own shape or its empty value.
    texts = lambda value: [v for v in value if isinstance(v, str)] if isinstance(value, list) else []
    record['problems'], record['alarmed'] = texts(record.get('problems')), texts(record.get('alarmed'))
    record['attempts'] = record['attempts'] if type(record.get('attempts')) is int and record['attempts'] >= 0 else 0
    if 'notice' in record:
        notice = record['notice'] if isinstance(record['notice'], dict) else {}
        record['notice'] = {k: v for k, v in notice.items() if k in ('key', 'title', 'body') and isinstance(v, str)}
    return record


def alarm_once(record, ops, key, title, body):
    """One alarm per record and problem, however often a resume retries it. An alarm GitHub did not create is not
    counted, so the next resume sends it again. Returns whether the owner has been told."""
    if key in record.setdefault('alarmed', []):
        return True
    if ops.alarm(title, body):
        record['alarmed'].append(key)
        return True
    return False


def bound(record, merged):
    """The record matches what GitHub says about its PR: merged at the recorded head, soon after the record was
    written, and (once known) as the recorded merge commit. Anything else is never verified, reverted or pushed."""
    created, at = parse_time(record.get('created_at')), parse_time((merged or {}).get('at'))
    return bool(merged and merged.get('sha') and merged.get('head') and merged['head'] == record.get('head') and created and at
                and dt.timedelta(0) <= at - created <= dt.timedelta(minutes=MERGED_WITHIN_MINUTES)
                and (record.get('merge') is None or record.get('merge') == merged.get('sha')))


def settle(record, ops):
    """Finish a pending merge from its recorded stage (audit #239 F2): merging -> merged -> verified, or
    merged -> reverting -> reverted -> revert-confirmed. Each stage is saved before the next starts, so a run that
    stops anywhere leaves a record a later resume continues from. Returns the stage it ended on."""
    pr = record['pr']
    if record['stage'] in ('revert-confirmed', 'abandoned', 'refused', 'changed'):
        # Finished, but the owner's notice was not delivered: send it, and close only once it is.
        return finish_with_notice(record, ops)
    if record['stage'] in ('verified', 'not-merged'):
        # Finished, but the close did not reach GitHub: close it, and redo nothing (Codex review of PR #243).
        close_record(record, ops)
        return record['stage']
    if record['stage'] not in ('merging', 'merged', 'reverting', 'reverted'):
        return record['stage']
    try:
        merged = ops.merged(pr, record.get('head'))
    except (RuntimeError, OSError) + MALFORMED as error:
        # Main may hold the merge and nothing has checked it, so the owner is told now, not only once a resume gives up.
        alarm_once(record, ops, 'unanswered', 'Review gate: cannot tell whether PR #%s merged' % pr,
                   'GitHub did not answer after the merge command (%s). If main holds the merge, it is neither published nor '
                   'checked yet. The scheduled resume tries again.' % error)
        ops.save(record)
        raise
    if not bound(record, merged):
        if record['stage'] == 'merging' and not merged:
            # GitHub kept saying the PR is not merged: nothing to verify or revert.
            record['stage'] = 'not-merged'
            close_record(record, ops)
            return record['stage']
        # A later stage that GitHub does not back, or a merge that is not the recorded one, is refused outright: no
        # verify, revert or push. The owner is told, because main may hold a merge this gate has not checked.
        record['notice'] = {'key': 'unbound', 'title': 'Review gate: refused a pending record for PR #%s' % pr,
                            'body': 'Issue #%s claims stage %s with merge %s, but GitHub does not show PR #%s merged at head %s '
                                    'as that commit within %d minutes of the record. Nothing was verified, reverted or pushed: if the PR is '
                                    'merged, check main and the live site by hand.'
                                    % (record.get('issue'), record['stage'], record.get('merge'), pr, record.get('head'),
                                       MERGED_WITHIN_MINUTES)}
        record['stage'] = 'refused'
        return finish_with_notice(record, ops)
    # The issue body can be edited by anyone with Write access (Codex security review of PR #243), so nothing in it
    # decides a revert on its own: the merge commit comes from GitHub, the expected grades from git, the ranks are
    # kept to known names, and a revert happens only after this run has seen the live site fail to verify.
    record['merge'] = merged['sha']
    record['expected_tiers'] = ops.tiers(record['merge'])
    record['expected_ranks'] = trusted_ranks(record.get('expected_ranks'))
    # The gate saves its own revert commit before it pushes it, so a run that stopped right after the push is confirmed
    # from there. Without that commit on main, the merge is checked live (again). Any other change to main's packet, a
    # revert by someone else included, ends in PacketChanged and goes to the owner.
    try:
        record['revert'] = record['revert'] if record.get('revert') and ops.on_main(record['revert'], record['merge']) else None
    except Unchecked as error:
        return not_judged(record, ops, error)
    record['stage'] = 'reverted' if record['revert'] else 'merged'
    ops.save(record)
    if record['stage'] == 'merged':
        dispatched = ops.dispatch_publish()
        # Verify even when the dispatch failed: the hourly publication may still carry the merge. A failure
        # leads to the revert, never to an early exit with main merged and unverified.
        try:
            problems = ops.verify(record['merge'], record['expected_tiers'], record['expected_ranks'])
        except PacketChanged as error:
            return hand_over(record, ops, error)
        except Unchecked as error:
            return not_judged(record, ops, error)
        if not problems:
            ops.comment(pr, 'Merged as %s, published, and verified live: every rank carries the merged packet, and the '
                            'changed Gold+ grades match.' % record['merge'])
            record['stage'] = 'verified'
            close_record(record, ops)
            return record['stage']
        record['problems'] = ([] if dispatched else ['publish.yml could not be dispatched']) + list(problems)
        record['stage'] = 'reverting'
        ops.save(record)
    if record['stage'] == 'reverting':
        try:
            def about_to_push(commit):
                record['revert'] = commit
                ops.save(record)
            record['revert'] = ops.revert(record['merge'], pr, about_to_push)
        except PacketChanged as error:
            return hand_over(record, ops, error)
        except (RevertError, RuntimeError, OSError) as error:
            why = '; '.join(record.get('problems') or []) or 'not verified'
            record['problems'] = [why, 'revert failed: %s' % error]
            alarm_once(record, ops, 'not-reverted', 'Review gate: merge %s NOT reverted (PR #%s)' % (record['merge'], pr),
                       'Merge %s was not verified live (%s), and its revert failed: %s. main still holds it: revert it by '
                       'hand, or wait for the scheduled resume to try again.' % (record['merge'], why, error))
            ops.save(record)
            return record['stage']
        record['stage'] = 'reverted'
        ops.save(record)
        ops.comment(pr, 'The merged packet was not published and verified live within %d minutes, so merge %s was '
                        'reverted as %s. See the review gate run for the diagnosis.' % (VERIFY_MINUTES, record['merge'], record['revert']))
    if record['stage'] == 'reverted':
        ops.dispatch_publish()
        # Confirm the reverted packet on every rank that was live before the merge; the merged grades are not expected.
        try:
            problems = ops.verify(record['revert'], {}, record['expected_ranks'])
        except PacketChanged as error:
            return hand_over(record, ops, error)
        except Unchecked as error:
            problems = [str(error)]
        if not problems:
            record['stage'] = 'revert-confirmed'
            record['notice'] = {'key': 'reverted', 'title': 'Review gate reverted PR #%s' % pr,
                                'body': 'Merge %s did not verify on the live site and was reverted as %s; the live site '
                                        'carries the reverted packet again.' % (record['merge'], record['revert'])}
            return finish_with_notice(record, ops)
        record['problems'] = list(problems)
        alarm_once(record, ops, 'revert-not-live', 'Review gate: revert of %s not confirmed live (PR #%s)' % (record['merge'], pr),
                   'Merge %s did not verify and was reverted as %s on main, but the live site did not carry the reverted '
                   'packet (%s). The scheduled resume checks again.' % (record['merge'], record['revert'], '; '.join(problems)))
        ops.save(record)
    return record['stage']


def not_judged(record, ops, error):
    """Nothing shows this merge is bad, so it is not reverted; nothing shows it is good, so the record stays open."""
    record['problems'] = [str(error)]
    alarm_once(record, ops, 'unchecked', 'Review gate: merge %s could not be checked (PR #%s)' % (record['merge'], record['pr']),
               'The live check of merge %s could not judge it: %s. Nothing was reverted for that reason. The scheduled resume '
               'checks again. If the live site looks wrong, revert it by hand.' % (record['merge'], error))
    ops.save(record)
    return record['stage']


def hand_over(record, ops, error):
    """Main's packet changed after this gate's own commit. The gate neither verifies nor reverts anything: the owner decides."""
    record['problems'] = [str(error)]
    record['notice'] = {'key': 'changed', 'title': "Review gate: main's packet changed after the merge of PR #%s" % record['pr'],
                        'body': 'Merge %s%s was not confirmed live before a later commit changed the reviewed packet: %s. That can be '
                                'a revert or a newer review, so the gate did not verify, revert or push anything more. Check main '
                                'and the live site by hand.'
                                % (record['merge'], ', reverted as %s,' % record['revert'] if record.get('revert') else '', error)}
    record['stage'] = 'changed'
    return finish_with_notice(record, ops)


def tell_of_acts(record, ops, acts):
    """Tell the owner once what someone else did to a record's issue. Returns whether the owner knows."""
    return not acts or alarm_once(record, ops, 'acts', "Review gate: someone changed the pending record of PR #%s" % record['pr'],
                                  'Issue #%s records a merge by the review gate, and its history shows: %s. The gate finishes the '
                                  'record from its own data; it now stands at stage %s.' % (record.get('issue'), ', '.join(acts), record['stage']))


def close_record(record, ops):
    """Close a finished record, but only once its history was read and the owner knows of anything someone else did to the
    issue (Codex verify of PR #285). Otherwise it stays open and the next resume tries again."""
    ops.save(record)   # the finished stage first, so that a stop here is only a missing close
    known = record['stage'] == 'abandoned' or 'edited' in record.get('alarmed', [])   # the owner has it already
    if not known:
        try:
            known = tell_of_acts(record, ops, ['%s edited it' % who for who in ops.other_editors(record['issue'])] + ops.others_acts(record['issue']))
        except (RuntimeError, OSError) + MALFORMED as error:
            print('Issue #%s stays open: %s' % (record['issue'], error), file=sys.stderr)
    if not known:
        ops.save(record)
        return False
    return ops.close(record)


def finish_with_notice(record, ops):
    """Close a finished record once its notice reached the owner; otherwise keep it open for the next resume."""
    notice = record.get('notice') or {}
    if alarm_once(record, ops, notice.get('key', 'notice'), notice.get('title', 'Review gate: PR #%s' % record['pr']),
                  notice.get('body', 'The review gate finished PR #%s at stage %s.' % (record['pr'], record['stage']))):
        close_record(record, ops)
    else:
        ops.save(record)
    return record['stage']


def due_records(records, now=None):
    """Records whose writing run has certainly stopped (its job limit passed since the last update)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    due = []
    for record in records:
        updated = parse_time(record.get('updated_at'))
        created = parse_time(record.get('created_at'))
        # A time still to come was not written by a run, and no run lasts a day, so neither may hide the record.
        if created and now - created >= dt.timedelta(days=1) or updated is None or updated - now > dt.timedelta(minutes=5) or now - updated >= dt.timedelta(minutes=RESUME_AFTER_MINUTES):
            due.append(record)
    return due


def resume(ops, now=None):
    """Continue each stopped pending record; after RESUME_LIMIT tries it is handed to the owner and closed."""
    outcomes = {}
    for record in due_records(ops.open_records(), now or ops.now()):
        try:
            outcomes[str(record['pr'])] = resume_one(record, ops)
        except Exception as error:   # one record that cannot be finished must not hold up the others
            print('PR #%s could not be resumed: %r' % (record['pr'], error), file=sys.stderr)
            outcomes[str(record['pr'])] = 'error'
    return outcomes


def resume_one(record, ops):
    """Continue one stopped record and return the stage it ended on. Nothing in a record someone else edited is believed,
    not even that it is finished: the owner is told, and nothing is verified, reverted or pushed on its word."""
    try:
        editors, acts, unread = ops.other_editors(record['issue']), ops.others_acts(record['issue']), None
    except (RuntimeError, OSError) + MALFORMED as error:
        editors, acts, unread = [], [], error
    if editors:
        record['stage'], record['alarmed'] = 'refused', []
        record['notice'] = {'key': 'edited', 'title': 'Review gate: the pending record in issue #%s was edited' % record['issue'],
                            'body': 'Issue #%s records a merge by the review gate, and %s edited it, so the gate no longer trusts '
                                    'it. It names PR #%s (0: not readable any more). Nothing was verified, reverted or pushed: check the latest review '
                                    'merges on main and the live site by hand.' % (record['issue'], ', '.join(editors), record['pr'])}
        return finish_with_notice(record, ops)
    if unread:
        record['attempts'] += 1
        if record['attempts'] <= RESUME_LIMIT:
            alarm_once(record, ops, 'history', 'Review gate: cannot check the pending record for PR #%s' % record['pr'],
                       'GitHub did not show who edited issue #%s (%s), so the gate did not act on it. If main holds the merge, '
                       'it may be unchecked. The scheduled resume tries again.' % (record['issue'], unread))
            ops.save(record)
            return record['stage']
        record['alarmed'] = []
        return give_up(record, ops)
    tell_of_acts(record, ops, acts)   # told first; an alarm that fails is sent again before the record closes
    if record.get('stage') in FINISHED:
        # Only a close or a notice is left: retried every time, never counted toward giving up.
        return settle(record, ops)
    record['attempts'] = int(record.get('attempts') or 0) + 1
    if record['attempts'] > RESUME_LIMIT:
        return give_up(record, ops)
    ops.save(record)
    return settle(record, ops)


def give_up(record, ops):
    """Hand a record that could not be finished to the owner."""
    stage = record.get('stage')
    record['stage'] = 'abandoned'
    record['notice'] = {'key': 'abandoned', 'title': 'Review gate: gave up on PR #%s at stage %s' % (record['pr'], stage),
                        'body': 'The review gate could not finish PR #%s after %d resumes (stage %s, merge %s, revert %s, '
                                'last problems: %s). Check main and the live site by hand.'
                                % (record['pr'], RESUME_LIMIT, stage, record.get('merge'), record.get('revert'),
                                   '; '.join(record.get('problems') or []) or 'none')}
    return finish_with_notice(record, ops)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('command', choices=['scope', 'decide', 'comment', 'validate-live', 'verify-live', 'update-manifest',
                                            'ready', 'record', 'settle', 'pending', 'resume'])
    parser.add_argument('paths', nargs='*')
    parser.add_argument('--base'); parser.add_argument('--head'); parser.add_argument('--merge'); parser.add_argument('--pr')
    parser.add_argument('--out', type=Path); parser.add_argument('--changes', type=Path)
    parser.add_argument('--record', type=Path)
    parser.add_argument('--minutes', type=int, default=VERIFY_MINUTES)
    args = parser.parse_args(argv)

    if args.command == 'scope':
        files = changed_files(args.base, args.head)
        failures, holds = scope(files)
        print('\n'.join(failures + holds) or 'Only review files changed: ' + ', '.join(files))
        return 1 if failures else 0

    if args.command == 'decide':
        files = changed_files(args.base, args.head)
        ledgers = {p: show_json(args.head, p) for p in files if re.fullmatch(r'docs/rechecks/[0-9A-Za-z._-]+\.json', p)}
        supplement = next((p for p in files if re.fullmatch(SUPPLEMENT, p)), None)
        # The auto-merge switch is read from main as it is now, not from the PR event's base, which can be an hour old
        # by the time CI finishes (audit #239 F7).
        result = evaluate(show_json(args.base, 'reviewed_guidance.json'), show_json(args.head, 'reviewed_guidance.json'), files, ledgers,
                          supplements=(show_json(args.base, supplement), show_json(args.head, supplement)) if supplement else (None, None),
                          manifests=(show_json(args.base, 'SOURCE-MANIFEST.json'), show_json(args.head, 'SOURCE-MANIFEST.json'))
                          if 'SOURCE-MANIFEST.json' in files else (None, None),
                          manifest_bytes=(show(args.base, 'SOURCE-MANIFEST.json'), show(args.head, 'SOURCE-MANIFEST.json'))
                          if 'SOURCE-MANIFEST.json' in files else (None, None),
                          nightly=nightly_conclusions(), auto_merge=auto_merge_on())
        result['files'] = files
        # The ranks live before the merge, so verification afterwards requires each of them (audit #239 F1).
        result['expected_ranks'] = None
        if result['decision'] == 'merge':
            try:
                result['expected_ranks'] = ranks_before_merge()
            except Unchecked as error:
                result['decision'] = 'wait'
                result['holds'].append('The live site could not be read before the merge (%s), so the check after it would not know what to require.' % error)
        if args.out:
            args.out.write_text(json.dumps(result, indent=1) + '\n', encoding='utf-8')
        print(json.dumps(result, indent=1))
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a', encoding='utf-8') as stream:
                stream.write('decision=%s\n' % result['decision'])
        return 0

    if args.command == 'comment':
        print(comment_text(json.loads(Path(args.paths[0]).read_text(encoding='utf-8'))))
        return 0

    if args.command == 'validate-live':
        sys.path.insert(0, str(ROOT))
        import predecessor_meta as app
        packet = json.loads((ROOT / 'reviewed_guidance.json').read_text(encoding='utf-8'))
        for path in args.paths:
            app.validate_guidance_packet(json.loads(json.dumps(packet)), json.loads(Path(path).read_text(encoding='utf-8')))
            print('valid against ' + path)
        return 0

    if args.command == 'verify-live':
        changes = json.loads(args.changes.read_text(encoding='utf-8')) if args.changes else {}
        try:
            problems = verify_live(args.merge, changes.get('expected_tiers') or {}, changes.get('expected_ranks'), args.minutes)
        except Unchecked as error:
            problems = [str(error)]
            print('Not judged: %s' % error)
        return 1 if problems else 0

    if args.command == 'ready':
        try:
            problem = GateOps().not_ready(int(args.pr), args.head, args.base)
        except (RuntimeError, OSError, KeyError, TypeError, AttributeError) + MALFORMED as error:
            problem = 'GitHub did not clearly show that it may merge (%r)' % error
        print(GateOps().scrub(problem or '') or 'Ready to merge.')
        return 1 if problem else 0

    if args.command == 'record':
        ops = GateOps()
        changes = json.loads(args.changes.read_text(encoding='utf-8'))
        record = new_record(int(args.pr), args.head, changes, ops.run_url)
        ops.save(record)
        if args.out:
            args.out.write_text(json.dumps(record), encoding='utf-8')
        print('Pending record for PR #%s: issue #%s' % (args.pr, record['issue']))
        return 0

    if args.command == 'settle':
        ops = GateOps()
        # The run that wrote the record settles from its own copy: finding the new issue again could fail, or not list it
        # yet, and leave the merge unverified until the scheduled resume.
        if args.record:
            return 0 if settle(json.loads(args.record.read_text(encoding='utf-8')), ops) == 'verified' else 1
        record = next((r for r in ops.open_records() if r.get('pr') == int(args.pr)), None)
        if record is None:
            print('No pending record for PR #%s.' % args.pr)
            return 1
        return 0 if resume_one(record, ops) == 'verified' else 1

    if args.command == 'pending':
        due = due_records(GateOps().open_records())
        print('%d pending record(s) to resume' % len(due))
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a', encoding='utf-8') as stream:
                stream.write('count=%d\n' % len(due))
        return 0

    if args.command == 'resume':
        outcomes = resume(GateOps())
        print(json.dumps(outcomes))
        return 1 if 'error' in outcomes.values() else 0

    if args.command == 'update-manifest':
        path = ROOT / 'SOURCE-MANIFEST.json'
        manifest = json.loads(path.read_text(encoding='utf-8'))
        for name in sorted(set(manifest['files']) | {str(p.relative_to(ROOT)).replace('\\', '/') for p in (ROOT / 'docs' / 'rechecks').glob('*')}):
            if allowed(name) and (ROOT / name).is_file():
                manifest['files'][name] = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        # Bytes, not text mode: on Windows text mode writes CRLF and rewrites every line (PR #131).
        path.write_bytes((json.dumps(manifest, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))
        print('SOURCE-MANIFEST.json review-file hashes refreshed')
        return 0
    return 2


if __name__ == '__main__':
    sys.exit(main())
