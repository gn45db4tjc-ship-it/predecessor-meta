# Collector build reporting (PRED-M17)

At the 17 Dec 2026 read, GitHub's releases collection was empty (and latest
release returned 404). Main is `4042643`, app version 2.59.0; #259 and #263
changed the source readers without establishing an installed build. The saved
`data-updates/collector.json` receipt has check and full-attempt timestamps but
no build identity. The installed collector remains unknown; no PC was inspected.

The self-reported reader identity contains a schema, the app version and a
digest of the four inputs in `collector_build.FILES`. The importer rejects missing,
malformed or extra fields. A match cannot prove which code ran. A difference
cannot establish age or whether a particular fix is missing.

A separate `collection_sha256` covers `static_publish.py`, `local_updater.py` and the
public collection settings listed in `collector_build.COLLECTION_KEYS` from
`free_hosting.json`. These include the schedule, retries, rank selection, pauses,
Pred.gg access and API approval. A code change in either file conservatively
invalidates the rules match. Line endings, JSON formatting, budget notes and
review settings do not affect it. The receipt contains only the digest for
these inputs. No machine identifiers, local paths or credentials are needed.

The publication manifest and freshness text show this diagnosis independently
of check-in time and each rank's collection result/source dates. A current
check-in does not assert a successful full collection. Only a recent check-in
with matching readers and collection rules qualifies for the existing daily
grace period. The watchdog rechecks both before deferring a refresh. A restored
build diagnosis alone cannot suppress the published pause or workflow flags.

Valid Windows data keeps its source dates, provenance and per-rank results
even when the build is unknown or different. Only a matching reader identity
and a matching rules digest can advance the cloud's full-attempt time and
duration. Missing or unreadable rules are unknown. Each replay compares the
incoming receipt afresh. The existing checks for newer
times, accepted bundles, checksums, source dates and patches still apply.
The cloud stays on schedule when the PC is absent or the build cannot be matched.

The watchdog reports an unknown or different build separately from a quiet
collector. A reader warning takes priority over a rules warning. The warning
does not request a refresh. An unchanged condition stays quiet across
heartbeats and daily reminders. Loss of the manifest or collector record
does not clear the warning. The owner email path remains a preview only.

Run the synthetic regressions with the following command.

```sh
python -B -m unittest discover -s tests -p 'test_static_collector*.py' -v
```

No installer, self-update, owner-PC run or executable release is included.
Installing this source in a collector still needs Will's separate approval.
