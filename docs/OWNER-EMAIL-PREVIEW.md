# Owner email path (PRED-M16, delivery disabled)

The current path is `watchdog.check` → saved watchdog problems → GitHub issues.
`publication_activity.py` records attempts, not delivery. GitHub workflow failure
notifications depend on Will's account settings and do not prove receipt. No
existing private mail transport is configured in this repository.

PRED-M12 #242 and agent-hq PR #75 own the outside observer (missed publication
runs and manifest checks). They remain separate open work. `owner_alerts.py`
consumes saved observer problems alongside the existing watchdog diagnosis; it
does not poll GitHub, add a service, modify collection, or replace that observer.
The watchdog's 24-hour statistics threshold and 3-hour publication threshold stay
unchanged. Optional holds, pending retries and missing runs remain distinct.

The proposed private owner path formats one email to Will, with no Slack or chat
fallback. Unknown or different Windows collector builds have their own warning.
The preview reports a new reader or collection-rule condition once and suppresses
repeats until the condition changes. A complete check showing a matching build
resets the warning quietly. Missing evidence cannot reset it. The quiet-collector
alert remains independent.

Unchanged data problems get a reminder every 24 hours. Each intentional
source hold gets one notice when first observed and one reminder only if it
continues for more than seven days. A hold covers the matching source age
(`<source>-age`), including `stats-age` for Statz and `pred-age` for Pred.gg.
Unrelated problems keep their daily reminder schedule. A hold with damaged
timing history stays quiet until its history is repaired or a complete check
confirms the hold ended. A later hold can then start a new schedule.

A complete check retires holds that have ended. A green workflow alone cannot
establish source recovery. Replay the proposed state even after a quiet check
so a later hold starts fresh. If a future private sender has a notice to send,
it must save the proposed state only after successful delivery.
Raw source errors are excluded from the email. Source dates and patch identities
come from each saved cohort; absent patch identity says unknown.

Demonstrate the entry point with synthetic JSON only:

```sh
python -B owner_alerts.py --snapshot synthetic.json --now 2026-10-03T18:41:00Z --recipient will@example.invalid
python -B -m unittest discover -s tests -p 'test_static_owner_alerts.py'
```

Snapshot fields: `manifest`, `review_index`, `coverage_complete` (explicit boolean),
`observer_problems` (existing observer's id/summary/next_attempt), `references`
(GitHub Actions run or issue links for this repository, without whitespace).
Supply `observer_problems: []` when a completed observer check found no problems.
Omitting the field or supplying malformed records leaves coverage incomplete.
The planner retains usable incident IDs and can still report new problems.
An overdue review queue needs a review index to confirm recovery. A valid
`rechecks` list takes precedence, even when empty. If that list is unusable,
legacy `packets` can still reveal an overdue review.

Each field stays on one line in the preview. If the watchdog and observer
share an ID, each distinct diagnosis appears once. Losing a second diagnosis
updates the saved state quietly and keeps the original reminder time. The
email asks the owner to inspect a link only when it includes an accepted
reference.

Replay the proposed state with `--state`. Tests use a fake mail adapter only.
The CLI accepts one synthetic `@example.invalid` address with a local part
of up to 64 ASCII letters, digits, underscores, plus signs or hyphens, with
optional dots between segments. The preview has no mail transport, credentials,
network access, schedule or activation option. Live integration and delivery
require separate work and approval.
