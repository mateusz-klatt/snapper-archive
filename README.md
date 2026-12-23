# snapper-archive

Operational tooling that moves market data out of the Snapper production
database and into the configured archive root, and the retention jobs that then
remove it.

**This repository versions the scripts, never the data.** The archive payload —
tens of gigabytes of `.csv.zst` under `archive/`, `ticks/` and `trades/`, plus the
`MANIFEST` ledgers — is deliberately excluded. Its integrity is guaranteed by
the sha256 and row counts recorded in the manifests, which is a stronger
guarantee than git could offer for files of that size, and versioning
append-only ledgers would conflict on every run.

## Why this exists as a repository at all

These scripts delete production data. `purge-ticks-day.sh` and
`purge-trades-day.sh` detach and drop only the exact daily partition for a day
whose manifest and archive they verify first. Until 2026-07-29 the scripts lived
on one disk with no history, so a bad edit had no way back and no way to review.
That is the gap this closes.

## The safety contract every script here honours

- **The production host also carries latency-sensitive network traffic.** Every
  heavy operation runs under `nice -n19 ionice -c3`, and the backfill driver
  parks itself when load per CPU rises above its ceiling rather than competing.
- **Purges refuse unless the export is proven.** Row count and sha256 must match
  the manifest, and `purge-trades-day.sh` additionally requires
  `ALLOW_PRODUCTION_TRADES_PURGE=YES` before it will touch `public`.
- **Exports refuse a bad query plan.** `export-trades-day.sh` aborts if `EXPLAIN`
  does not show an index in the catalog-attached `executed_at` index family; a
  sequential scan of the production table is an outage, not a slow job.
- **The password is never echoed**, including under `bash -x`.
- **Column order is pinned and immutable.** The restorer consumes the first three
  fields positionally, so `SELECT *` is unsafe — physical column order does not
  match the restore contract.

## Layout

    bin/                 the scripts (versioned)
    archive/, ticks/     exported payload (ignored)
    trades/              daily trade exports (ignored)
    MANIFEST.tsv         ticks ledger, keyed by day (ignored)
    TRADES-MANIFEST.tsv  trades ledger, keyed by day (ignored)
    logs/                run logs (ignored)

## Partition renewal needs two anchors, and the tool's own count lies

`partitions-daily.sh` keeps the forward window of daily leaves alive. Two things
about it are counter-intuitive enough to be worth stating before someone
"simplifies" them.

**Two `ensure` calls per table is not redundant.** The tool's window is
`anchor .. anchor+13` — a total span, not "N days back plus fourteen forward".
Anchoring in the past therefore buys backward coverage *out of* forward headroom
rather than adding to it. Measured against a live database: `--anchor today`
planned two new leaves at the forward edge, while `--anchor today-4` planned
exactly one backward leaf and nothing forward at all.

**Never report headroom from the tool's "future daily leaves".** It counts
leaves at or after the *anchor*, so a past anchor over-reports by the width of
the backward window — the same database that genuinely had eleven days of
forward cover reported sixteen. The script computes headroom itself, as
contiguous daily leaves starting at today, in UTC.

**The backward buffer is per table.** Partition renewal looks back six days for
ticks and 30 days for event-time trades and candles by default. It checks the
tick and trade manifests before planning repairs because recreating an archived
day could let late rows land in a partition whose export is already complete.

**A nonzero exit is not an alert by itself.** Every script here redirects its own output to
a monthly log on startup, so cron has nothing to mail and `MAILTO` would change
nothing. Failures are mailed explicitly via `SNAPPER_ALERT_EMAIL`, and the same
failure is appended to `ALERTS.pending` in the archive root (UTC time, job,
exit code, log path) so a report still lands when `mail` cannot deliver.
A run that only ever skips on a held lock is caught by a last-success stamp — a skip
exits zero by design and is otherwise indistinguishable from a quiet healthy day.

**Planner statistics are swept after renewal, because a crash erases them.**
Crash recovery discards PostgreSQL's cumulative statistics. A closed daily leaf
never changes again, so autoanalyze never revisits it, and autovacuum never
analyzes partitioned parents. After one unclean restart nearly every closed
candle leaf had no statistics, and 15 ms reads took up to 39 s. Each run
therefore ends with `snapper daily-partitions analyze --stale --apply` (capped
by `ANALYZE_STALE_LIMIT`, default 200). It analyzes only relations whose
analyze timestamps are both NULL, one per short `SKIP_LOCKED` transaction, and
never recurses into a parent. A failed sweep is mailed but does not withhold the
renewal success stamp.

**DDL goes through the application CLI, never hand-written SQL.** A bare
`CREATE TABLE ... PARTITION OF` inherits the parent's indexes but silently omits
the leaf-local primary key and the active-`public_id` unique index. Two leaves
created by hand this way carried no primary key at all until it was noticed.

## Day-slicing differs by table, and it matters

Ticks are sliced by **bus time** and bracketed by binary search on `id`, which is
valid only because tick `id` is monotonic with arrival. Trades are sliced by
**event time** (`executed_at`), which is *not* monotonic with `id` — a trade
executed in May can arrive in June and carry a high id. The trades exporter
therefore uses an indexed range predicate, never a binary search. Copying the
ticks approach onto trades would silently file late arrivals under the wrong day.

## Daily trades retention

`bin/retention-trades-horizon.sh` keeps a rolling 30-day horizon in
`public.trades`. It reads `pg_inherits` for attached daily leaves named
`trades_dYYYYMMDD` (the production spelling) or `trades_YYYYMMDD`.
A day is eligible when it is strictly earlier than today's UTC date minus `HORIZON_DAYS`
(default 30). The cutoff day and `trades_default` stay in Postgres.
Each run processes at most `MAX_DAYS_PER_RUN` days (default 3). Both settings
take positive integers. The cron user connects to `SNAPPER_DB_HOST_TO` as
`snapper_ro` for this catalog read, using its `~/.pgpass`.

To print the plan to stdout, set `SNAPPER_DB_HOST_TO` to the cron host's
configured database address and run this from the archive checkout.

```bash
DRY_RUN=1 bin/retention-trades-horizon.sh
```

The job processes the selected days oldest first. Before each day it checks
the one-minute load divided by the CPU count. When that exceeds `LOAD_CEILING`
(default 3.0), the run ends and the remaining days stay eligible.
For a day missing from `TRADES-MANIFEST.tsv`, the job calls
`export-trades-day.sh` to write the compressed CSV and manifest entry.
Days already in the manifest go straight to verification. The job calls
`purge-trades-day.sh` with
`ALLOW_PRODUCTION_TRADES_PURGE=YES` for that invocation. The purge verifies
the archive and counts the exact leaf under a SHARE lock, allowing readers
while preventing changes to the count. It then tries to lock the parent and
leaf exclusively without waiting. Contention rolls back the exclusive locks,
and the purge tries again after a short random pause, for up to
`PURGE_LOCK_WINDOW_S` seconds (default 30). Only the old leaf stays locked in
that time, and only against writers. The final DDL has a separate five-second
statement limit and a two-second idle transaction limit, while
`PURGE_STATEMENT_TIMEOUT` bounds the count.

A manifest row-count mismatch leaves the leaf in Postgres. The job logs the
refusal and records the day in `.trades-horizon-retries` under the archive root.
Future runs select other eligible leaves first and fill spare slots with the
least recently refused days. This lets new days progress even when old empty
partitions repeatedly fail verification. Export errors and other purge failures
trigger the shared `ALERTS.pending` and configured mail alert. See
`logs/trades-horizon-YYYY-MM.log` for the affected day and reason. Contention
on `.trades-archive.lock` is a quiet skip.

The suggested cron start is 02:47 Europe/Warsaw, ahead of the 03:17 tick
retention, Sunday 04:30 candle sweep, 05:00 Polygon ingest and 12:17 partition
renewal. Use the archive root from [crontab.example.txt](crontab.example.txt).

```cron
47 2 * * * "${SNAPPER_ARCHIVE_ROOT}/bin/retention-trades-horizon.sh"
```

## Polygon publication respects the protected application branch

`polygon-daily.sh` preserves its existing fetch, load, synthesis and monthly
Polygon snapshot phases. Its final phase calls `polygon-publish-gitlink.sh` to
publish the application's `data/polygon` pointer through a pull request.

The data repository gets one commit per month, with a subject like `2026-12`, and
each run amends it. A new month starts a new commit. So does the first run after
somebody merged a pull request there, because that merge commit isn't a month.

The standalone publisher uses the existing `SNAPPER_APP_ROOT`,
`SNAPPER_ARCHIVE_ROOT` and `SNAPPER_GITLINK_REMOTES` configuration. It introduces
no new required environment settings. The cron user must have GitHub CLI (`gh`)
in its normal path and an authenticated account that may create branches and
pull requests and read Actions check results in the application's canonical
`origin` repository. GitHub branch protection and required reviews apply.

Every GitHub PR command is explicitly bound with `--repo` to the canonical
`github.com/owner/repository` identity parsed from the raw Git
`remote.origin.url`. The GraphQL check query uses that same host, owner and repository.
Git's transport rewrites do not change that logical identity.
The helper ignores `gh repo set-default`, `GH_REPO` and `GH_HOST`. It supports
GitHub.com SCP-style SSH URLs, `ssh://git@github.com/` URLs and HTTPS URLs.
HTTPS user information, query strings and fragments are discarded in shell
memory; raw origin URLs are never passed to GitHub CLI or printed. Unsupported
hosts, paths and multiple origin URLs fail before publication instead of
selecting another repository. No additional configuration variable can redirect
this repository binding.

Publication follows these rules:

- The selected Polygon checkout must be initialized and its `HEAD` must exactly
  match the data repository's fetched `origin/master`. A local-only commit or a
  stale checkout is refused. Monthly snapshot amendment makes raw commit equality
  more useful here than an ancestry assumption.
- A temporary Git index starts from freshly fetched application `origin/master`
  and changes only `data/polygon`. The shared checkout's `HEAD`, index, staged
  files and untracked work are not changed. Per-run fetch refs are isolated and
  removed afterwards; another process's `FETCH_HEAD` is not used or overwritten.
- The stable `automation/polygon-gitlink` branch has a managed provenance marker.
  Pending updates append commits whose parents retain both the latest canonical
  master and previous automation head when necessary. Pushes are ordinary fast
  forwards. Unknown history, non-gitlink changes and concurrent branch advances
  fail safely instead of being overwritten.
- One managed PR is reused. Its exact head must have a successful GitHub Actions
  `build-test` from the pull-request run of `.github/workflows/ci.yml`. Missing or
  unfinished checks and outstanding merge requirements are rechecked every
  three minutes. The default 26 attempts give the daily build 75 minutes.
  `SNAPPER_GITLINK_CHECK_ATTEMPTS=1` makes a single observation. At timeout the
  PR stays `PENDING` and a later invocation can resume it. Failed checks are
  reported immediately. After a branch update, the publisher waits if GitHub
  still shows the verified previous head of that PR. A competing SHA fails
  immediately. Each check read has a 45-second timeout. Three consecutive API
  read failures, or an unreadable final attempt, trigger the existing alert.
  Once the head
  is eligible, the publisher requests an ordinary merge fenced to that commit.
  The pending-state stamp
  retains the PR's first observed queue time across updates and logs a reminder
  after a day. Inspect a persistently pending PR's checks and reviews. `MERGED` means a subsequent canonical fetch
  contains the selected pointer; `CURRENT` means it already did. A stale managed
  PR is closed when canonical master already contains that snapshot so it cannot
  later restore an older pointer.
- Other configured remotes receive only the fetched, approved `origin/master`,
  never the pending PR branch. Mirror pushes are ordinary fast forwards. A
  divergent mirror is reported as a failure and requires a separately reviewed
  repair; the publisher never force-resets it or imports its history.

A separate `.polygon-gitlink.lock` covers publication, PR handling and mirrors.
An already-running publisher is a normal lock skip. The first real publication
or mirror error increments `.polygon-gitlink-fails` and returns nonzero. The daily
wrapper records that failure for its existing alert path on the first failed
run. Successful current, merged or accepted-pending publication clears the
failure counter only after approved-master mirror synchronization succeeds.
Locks, counters and isolated index workspaces are runtime state and are ignored
by Git.

## Offline checks

Run the archive repository's own gate with:

```bash
make check-all
```

It checks every shell script's syntax and runs standard-library Python tests
with local Git repositories and mock cron helpers. When PostgreSQL server tools
are available to a non-root user, the trades tests start disposable clusters
on private Unix sockets. The same gate runs in this repository's GitHub Actions
workflow.
