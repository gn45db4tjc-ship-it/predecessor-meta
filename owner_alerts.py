"""Offline owner-email preview from existing watchdog/observer signals. No transport."""
import argparse
import datetime as dt
import json
import re
from pathlib import Path

from watchdog import check, local_collector, utc, when_text


EVIDENCE = re.compile(
    r'https://github\.com/gn45db4tjc-ship-it/predecessor-meta/'
    r'(?:actions/runs/[0-9]+(?:/(?:job|attempts)/[0-9]+)?|issues/[0-9]+)/?(?:[?#]\S*)?'
)
RECIPIENT = re.compile(r'[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@example\.invalid')


def _one_line(text):
    return re.sub(r'[\s\x00-\x1f\x7f-\x9f]+', ' ', text).strip()


def _valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[^\s\x00-\x1f\x7f-\x9f]+', value))


def _saved_ids(value):
    if not isinstance(value, list):
        return set(), False
    ids = [pid for pid in value if _valid_id(pid)]
    return set(ids), len(ids) == len(value)


def _timestamp(value):
    try:
        return utc(value)
    except OverflowError:
        # Converting a boundary date and offset to UTC can overflow.
        return None


def _checked_manifest(manifest):
    """Give the watchdog and renderer the same usable records, without editing the snapshot."""
    if not isinstance(manifest, dict):
        return {}, False
    valid = True

    def record(value):
        nonlocal valid
        if isinstance(value, dict):
            return value.copy()
        valid = False
        return {}

    m = manifest.copy()
    for field in ('app', 'patch_check', 'local_collector', 'required_retry', 'source_pauses'):
        # The publisher uses null when the local collector has never checked in.
        if field == 'local_collector' and m.get(field) is None:
            continue
        m[field] = record(m.get(field, {}))

    m['cohorts'] = record(m.get('cohorts'))
    for rank, raw in m['cohorts'].items():
        cohort = record(raw)
        m['cohorts'][rank] = cohort
        if not isinstance(cohort.get('label', ''), str):
            valid = False
            cohort.pop('label')
        for field, parts in (('health', ('core_statistics',)),
                             ('source_dates', ('statz_hero_pages', 'pred_scoped'))):
            section = record(cohort.get(field, {}))
            for part in parts:
                section[part] = record(section.get(part, {}))
            cohort[field] = section
        attempt = record(cohort.get('last_attempt', {}))
        if not isinstance(attempt.get('errors', []), list):
            valid = False
            attempt.pop('errors')
        cohort['last_attempt'] = attempt
    return m, valid


def _review_index(index):
    """Prefer rechecks, including an empty list. Legacy packets can still show trouble."""
    if index is None:
        return None, True
    if not isinstance(index, dict):
        return None, False
    valid = True
    for key, date in (('rechecks', 'first_queued_at'), ('packets', 'generated_at')):
        if key not in index:
            continue
        rows = index[key]
        if isinstance(rows, list):
            usable = [row for row in rows if isinstance(row, dict) and _timestamp(row.get(date))]
            if usable or not rows:
                return {key: usable}, valid and len(usable) == len(rows)
        valid = False
    return None, False


def _observer_problems(rows):
    """Keep valid observations, but never infer recovery from malformed evidence."""
    if not isinstance(rows, list):
        return [], False
    problems, complete = [], True
    for row in rows:
        pid = row.get('id') if isinstance(row, dict) else None
        if not _valid_id(pid):
            complete = False
            continue
        summary = row.get('summary')
        if not isinstance(summary, str) or not summary.strip():
            complete = False
            continue
        attempt = row.get('next_attempt')
        problems.append({'id': pid, 'summary': _one_line(summary),
                         'next_attempt': _one_line(attempt) if isinstance(attempt, str) else None})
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
    if not isinstance(previous, dict):
        # Lost history cannot establish that a currently paused source is new.
        previous = {source: {} for source in pauses}
        complete = False
    holds = dict(previous)
    lines = []
    for source, reason in sorted(pauses.items()):
        if source not in previous:
            holds[source] = {'started_at': now.isoformat(), 'reminded': False}
            timing = 'One reminder if the hold lasts more than 7 days.'
        else:
            saved = previous[source] if isinstance(previous[source], dict) else {}
            started = _timestamp(saved.get('started_at'))
            if started is None or started > now or not isinstance(saved.get('reminded'), bool):
                # An existing hold with unknown timing must never restart its clock.
                complete = False
                continue
            if saved['reminded'] or now - started <= dt.timedelta(days=7):
                continue
            holds[source] = dict(saved, reminded=True)
            timing = 'Reminder: this hold has lasted more than 7 days.'
        lines.append('Intentional source hold: %s (%s); source recovery is not claimed. %s'
                     % (source, reason, timing))
    if complete:
        holds = {source: holds[source] for source in pauses}
    return holds, lines, complete


def plan(snapshot, previous, now):
    """Return one email preview and proposed memory; never collect, dispatch or persist.

    The caller supplies saved records from the existing reporting path. Incomplete
    coverage may report trouble, but cannot clear a previously reported problem.
    A future sender must commit notice state only after successful delivery.
    A quiet complete check can retire a hold without a notice.
    """
    if not isinstance(snapshot, dict):
        snapshot = {}
    manifest = snapshot.get('manifest')
    m, manifest_valid = _checked_manifest(manifest)
    state_valid = previous is None or isinstance(previous, dict)
    state = dict(previous or {}) if state_valid else {}
    old, active_valid = _saved_ids(state.get('active', []))
    old_multiple, multiple_valid = _saved_ids(state.get('multiple', []))
    # Only an explicit empty list says the observer checked and found no problems.
    observed, observer_valid = _observer_problems(snapshot.get('observer_problems'))
    review, review_valid = _review_index(snapshot.get('review_index'))
    queue_checked = 'queue-overdue' not in old or review is not None
    references = snapshot.get('references', [])
    complete = (snapshot.get('coverage_complete') is True and manifest_valid and state_valid
                and active_valid and multiple_valid and old_multiple <= old
                and observer_valid and review_valid and queue_checked and isinstance(references, list))

    holds, hold_lines, complete = _plan_holds(
        m.get('source_pauses', {}), state.get('holds', {}), now, complete)
    if holds or 'holds' in state:
        state['holds'] = holds

    problems = check(m if isinstance(manifest, dict) else None, review, now)
    # A build warning is independent of availability. Remember its condition outside
    # the 24-hour reminders, including when another problem triggers a notice.
    warning = next((p for p in problems if p['id'] == 'collector-build'), None)
    build_lines = []
    if warning:
        if state.get('collector_warning') != warning['condition']:
            state['collector_warning'] = warning['condition']
            build_lines = [warning['summary'], *warning['details'], warning['next_attempt']]
        problems.remove(warning)
    elif complete and local_collector(m):
        state.pop('collector_warning', None)

    held = _held_age_ids(holds)
    current = _diagnoses(problems + observed, held)
    old -= held
    active = set(current) | (old if not complete else set())
    # A second diagnosis may arrive after the first notice. Tracking only the IDs
    # avoids fresh notices when the age in a summary changes.
    old_multiple &= old
    multiple = {pid for pid, entries in current.items() if len(entries) > 1}
    if not complete:
        multiple |= old_multiple
    last = _timestamp(state.get('notified_at'))
    due = bool(active) and (last is None or now - last >= dt.timedelta(hours=24))
    report_problems = active != old or bool(multiple - old_multiple) or due
    # Remember the loss of a diagnosis without resetting the reminder clock.
    state['active'] = sorted(active)
    state['multiple'] = sorted(multiple)
    if not report_problems and not hold_lines and not build_lines:
        return None, state

    lines = ['Private owner email preview; delivery is disabled.']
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
    lines.extend(build_lines)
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
    evidence = [ref for ref in (references if isinstance(references, list) else [])
                if isinstance(ref, str) and EVIDENCE.fullmatch(ref) and _one_line(ref) == ref]
    lines.extend('Evidence: ' + ref for ref in evidence)
    if evidence:
        lines.append('Owner action: inspect the linked failing run or issue and preserve source holds and access stops.')
    else:
        lines.append('Owner action: preserve source holds and access stops.')
    if report_problems and active:
        subject = 'data needs attention'
        lines.append('Unchanged data problems get a reminder after 24 hours. Retries do not trigger notices.')
    elif build_lines:
        subject = 'Windows collector build warning'
    elif hold_lines:
        subject = 'intentional source hold'
    else:
        subject = 'reported problems cleared'
    notice = {'channel': 'email', 'delivery_enabled': False,
              'subject': 'Predecessor: ' + subject, 'body': '\n'.join(_one_line(line) for line in lines)}
    return notice, state


def preview(snapshot, previous, now, recipient):
    """Restrict the demonstration to reserved synthetic recipients. No send method."""
    if (not isinstance(recipient, str) or len(recipient) > 64 + len('@example.invalid')
            or not RECIPIENT.fullmatch(recipient)):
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
