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


def _observer_problems(rows):
    """Keep valid observations, but never infer recovery from malformed evidence."""
    if not isinstance(rows, list):
        return {}, False
    problems, complete = {}, True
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
        problems[pid] = {'summary': ' '.join(summary.split()),
                         'next_attempt': ' '.join(attempt.split()) if isinstance(attempt, str) else None}
    return problems, complete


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
    m = manifest if isinstance(manifest, dict) else {}
    state = dict(previous or {})
    current = {p['id']: p for p in check(manifest, snapshot.get('review_index'), now)}
    observed, valid = _observer_problems(snapshot.get('observer_problems', []))
    current.update(observed)
    complete = snapshot.get('coverage_complete') is True and isinstance(manifest, dict) and valid

    pauses = m.get('source_pauses') or {}
    holds, hold_lines = _plan_holds(pauses, state.get('holds', {}), now, complete)
    if holds or 'holds' in state:
        state['holds'] = holds

    old = set(state.get('active') or [])
    # A held Pred.gg cohort ages by design. Other watchdog failures remain actionable.
    if 'pred' in pauses:
        current.pop('pred-age', None)
        old.discard('pred-age')
    active = set(current) | (old if not complete else set())
    last = utc(state.get('notified_at'))
    due = bool(active) and (last is None or now - last >= dt.timedelta(hours=24))
    report_problems = active != old or due
    if not report_problems and not hold_lines:
        return None, state

    lines = ['Private owner email preview; delivery is disabled.']
    state['active'] = sorted(active)
    if report_problems:
        state['notified_at'] = now.isoformat()
        if active:
            lines.append('Data needs attention: ' + ', '.join(sorted(active)) + '.')
        else:
            lines.append('The previously reported problems cleared in a complete check.')
        for pid in sorted(current):
            p = current[pid]
            lines += [p['summary'], p.get('next_attempt') or 'Next attempt unknown.']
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
    for ref in snapshot.get('references') or []:
        # Only explicit public GitHub run/issue references, never arbitrary URLs or raw errors.
        if isinstance(ref, str) and EVIDENCE.fullmatch(ref):
            lines.append('Evidence: ' + ref)
    lines.append('Owner action: inspect the linked failing run or issue; preserve source holds and access stops.')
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
