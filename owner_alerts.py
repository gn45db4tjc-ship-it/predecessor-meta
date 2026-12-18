"""Offline owner-email preview from existing watchdog/observer signals. No transport."""
import argparse
import datetime as dt
import json
import re
from pathlib import Path

from watchdog import check, utc, when_text


EVIDENCE = re.compile(
    r'https://github\.com/gn45db4tjc-ship-it/predecessor-meta/'
    r'(?:actions/runs/[0-9]+(?:/(?:job|attempts)/[0-9]+)?|issues/[0-9]+)/?(?:[?#]\S*)?'
)


def _records(value):
    """Keep usable records and flag malformed containers, including empty lists."""
    if not isinstance(value, dict):
        return {}, False
    records = {key: row for key, row in value.items() if isinstance(row, dict)}
    return records, len(records) == len(value)


def _checked_manifest(manifest):
    """Validate shared inputs before both the watchdog and the email read them."""
    if not isinstance(manifest, dict):
        return {}, False
    m = manifest.copy()
    m['cohorts'], valid = _records(m.get('cohorts'))
    for field in ('required_retry', 'source_pauses'):
        if field in m and not isinstance(m[field], dict):
            m[field] = {}
            valid = False
    return m, valid


def _review_index(index):
    """The watchdog uses rechecks or, for older indexes, the latest packet."""
    if not isinstance(index, dict):
        return None
    rows = index.get('rechecks', index.get('packets'))
    if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
        return index
    return None


def _observer_problems(rows):
    """Keep valid observations, but never infer recovery from malformed evidence."""
    if not isinstance(rows, list):
        return [], False
    problems, complete = [], True
    for row in rows:
        pid = row.get('id') if isinstance(row, dict) else None
        if not isinstance(pid, str) or not re.fullmatch(r'\S+', pid):
            complete = False
            continue
        summary = row.get('summary')
        if not isinstance(summary, str) or not summary.strip():
            complete = False
            continue
        attempt = row.get('next_attempt')
        problems.append({'id': pid, 'summary': ' '.join(summary.split()),
                         'next_attempt': ' '.join(attempt.split()) if isinstance(attempt, str) else None})
    return problems, complete


def _held_age_ids(holds):
    """Match source-age observations and the watchdog's names for published cohorts."""
    ids = {source + '-age' for source in holds}
    if holds.keys() & {'statz', 'statz_hero_pages', 'core_statistics'}:
        ids.add('stats-age')
    if 'pred_scoped' in holds:
        ids.add('pred-age')
    return ids


def _diagnoses(problems, held):
    """One incident per ID, with every distinct diagnosis in input order."""
    current = {}
    for problem in problems:
        pid = problem['id']
        if pid in held:
            continue
        detail = (problem['summary'], problem.get('next_attempt') or 'Next attempt unknown.')
        entries = current.setdefault(pid, [])
        if detail not in entries:
            entries.append(detail)
    return current


def _plan_holds(pauses, previous, now, complete):
    """Each source gets a start notice and at most one reminder per continuous hold."""
    holds = {} if complete else dict(previous)
    lines = []
    for source, reason in sorted(pauses.items()):
        saved = previous.get(source, {})
        started = utc(saved.get('started_at'))
        if started is None:
            holds[source] = {'started_at': now.isoformat(), 'reminded': False}
            timing = 'One reminder if the hold lasts more than 7 days.'
        elif not saved.get('reminded') and now - started > dt.timedelta(days=7):
            holds[source] = dict(saved, reminded=True)
            timing = 'Reminder: this hold has lasted more than 7 days.'
        else:
            holds[source] = saved
            continue
        lines.append('Intentional source hold: %s (%s); source recovery is not claimed. %s'
                     % (source, reason, timing))
    return holds, lines


def plan(snapshot, previous, now):
    """Return one email preview and proposed memory; never collect, dispatch or persist.

    The caller supplies saved records from the existing reporting path. Incomplete
    coverage may report trouble, but cannot clear a previously reported problem.
    A future sender must commit notice state only after successful delivery.
    A quiet complete check can retire a hold without a notice.
    """
    manifest = snapshot.get('manifest')
    m, manifest_valid = _checked_manifest(manifest)
    state_valid = previous is None or isinstance(previous, dict)
    state = dict(previous or {}) if state_valid else {}
    saved, holds_valid = _records(state.get('holds', {}))
    old = set(state.get('active') or [])
    # Only an explicit empty list says the observer checked and found no problems.
    observed, observer_valid = _observer_problems(snapshot.get('observer_problems'))
    review = _review_index(snapshot.get('review_index'))
    queue_checked = 'queue-overdue' not in old or review is not None
    complete = (snapshot.get('coverage_complete') is True and manifest_valid and state_valid
                and observer_valid and holds_valid and queue_checked)

    holds, hold_lines = _plan_holds(m.get('source_pauses', {}), saved, now, complete)
    if holds or 'holds' in state:
        state['holds'] = holds

    problems = check(m if isinstance(manifest, dict) else None, review, now)
    held = _held_age_ids(holds)
    current = _diagnoses(problems + observed, held)
    old -= held
    active = set(current) | (old if not complete else set())
    # A second diagnosis may arrive after the first notice. Tracking only the IDs
    # avoids fresh notices when the age in a summary changes.
    old_multiple = set(state.get('multiple') or []) - held
    multiple = {pid for pid, entries in current.items() if len(entries) > 1}
    if not complete:
        multiple |= old_multiple
    last = utc(state.get('notified_at'))
    due = bool(active) and (last is None or now - last >= dt.timedelta(hours=24))
    report_problems = active != old or multiple != old_multiple or due
    if not report_problems and not hold_lines:
        return None, state

    lines = ['Private owner email preview; delivery is disabled.']
    state['active'] = sorted(active)
    state['multiple'] = sorted(multiple)
    if report_problems:
        state['notified_at'] = now.isoformat()
        if active:
            lines.append('Data needs attention: ' + ', '.join(sorted(active)) + '.')
        else:
            lines.append('The previously reported problems cleared in a complete check.')
        for pid in sorted(current):
            for summary, attempt in current[pid]:
                lines.extend((summary, attempt))
    if not complete:
        lines.append('Coverage incomplete; recovery is unverified.')
    lines.extend(hold_lines)
    for rank, cohort in sorted((m.get('cohorts') or {}).items()):
        core = (cohort.get('health') or {}).get('core_statistics') or {}
        lines.append('%s: last good patch %s; statistics %s; source %s.' % (
            cohort.get('label') or rank, cohort.get('patch') or 'unknown',
            when_text(core.get('updated_at')), core.get('source') or 'unknown'))
    retry = m.get('required_retry') or {}
    if retry.get('pending'):
        lines.append('Temporary retry pending at %s; this is not source recovery.' % when_text(retry.get('next_at')))
    lines.append('A data delay does not establish a site outage; a green run does not establish source recovery.')
    evidence = [ref for ref in snapshot.get('references') or []
                if isinstance(ref, str) and EVIDENCE.fullmatch(ref)]
    lines.extend('Evidence: ' + ref for ref in evidence)
    if evidence:
        lines.append('Owner action: inspect the linked failing run or issue and preserve source holds and access stops.')
    else:
        lines.append('Owner action: preserve source holds and access stops.')
    if report_problems and active:
        subject = 'data needs attention'
        lines.append('No notice per retry; unchanged problems outside intentional holds get a reminder after 24 hours.')
    elif hold_lines:
        subject = 'intentional source hold'
    else:
        subject = 'reported problems cleared'
    notice = {'channel': 'email', 'delivery_enabled': False,
              'subject': 'Predecessor: ' + subject, 'body': '\n'.join(lines)}
    return notice, state


def preview(snapshot, previous, now, recipient):
    """Restrict the demonstration to reserved synthetic recipients. No send method."""
    if not recipient.endswith('@example.invalid') or any(c in recipient for c in '\r\n,; '):
        raise ValueError('Use one synthetic @example.invalid recipient; delivery is disabled')
    notice, state = plan(snapshot, previous, now)
    if notice:
        notice['to'] = recipient
    return {'email_preview': notice, 'proposed_state': state}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True, type=Path)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--now', required=True, help='fixture UTC time')
    parser.add_argument('--recipient', default='will@example.invalid')
    args = parser.parse_args(argv)
    now = utc(args.now)
    if now is None:
        parser.error('--now must be an ISO timestamp')
    result = preview(json.loads(args.snapshot.read_text()),
                     json.loads(args.state.read_text()) if args.state else {}, now, args.recipient)
    print(json.dumps(result, indent=2))
    return result


if __name__ == '__main__':
    main()
