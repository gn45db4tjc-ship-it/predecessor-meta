# Held recheck preparation (PRED-M19, offline only)

The current broad stop is instructional: `docs/RECHECK-RUNNER.md` step 2 and
its cloud lock section stop on any open `automated-review` PR. The default
`review_queue.cjs` path publishes the queue and does not check PRs. The 17 Dec
GitHub snapshot has no open automated-review PR; #246 is historical evidence,
not a current reservation. This draft does not edit the routine instructions,
live routine, lock, schedule, reviewer, gate or publication path.

The opt-in saved-snapshot mode in the existing queue CLI prepares one item's
evidence for inspection. It does not author review records, set a verdict, log
a pass, change the queue, create a reviewer worker or PR, update a held branch,
or grant any permission to merge. It only prints JSON. A snapshot names exact
main and reference-bundle identities, complete open-PR and active-branch lists,
and every held PR's exact head, explicit decision, item IDs and complete review
file list. Unknown coverage, unfinished work, a nonheld open pass, unknown held
scope or files outside the existing review scope stops preparation.

Grades, plans and new heroes reserve the whole hero, including other roles.
Weekly, patch-wide and mechanics-conflict items conservatively overlap every
held item. Changed evidence never clears a PR hold. Unknown queue kinds stay
blocked. At most one disjoint item is selected, grades first. Held PR records
and decisions are returned unchanged, alongside the exact saved identities.

The two-item synthetic example holds Alpha Jungle's first grade in PR 9001 at
head `3333333333333333333333333333333333333333`. Beta Support's plan can prepare
its evidence while Alpha stays blocked. Changing Beta to Alpha Support blocks
it too. Replay the example through the existing entry point:

```sh
node review_queue.cjs --prepare-snapshot tests/fixtures/held-rechecks-offline.json
node --test tests/held_rechecks.test.cjs tests/recheck_queue.test.cjs
```

Several items ultimately share `reviewed_guidance.json`, its recheck log and
SOURCE-MANIFEST. This mode grants no write to those files: semantic independence
only permits offline evidence preparation. Turning preparation into review
edits or another PR would require fresh main, publication and PR-head reads,
rechecking all item and file scopes, and the existing review/merge rules. The
live routine's broad stop remains in effect until a separately approved change.

#245's `review_auto_merge: false` is preserved. #237/#238 and #242/#243 keep
ownership of gate merge/recovery. No gate relaxation, live scheduling change,
raw-data publishing change, external receipt or issue comment is included.
