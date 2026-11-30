#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Archive and purge a bounded batch of expired UTC trades partitions.
set -euo pipefail
set +x

BIN=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
ROOT=${SNAPPER_ARCHIVE_ROOT:-${BIN%/bin}}
MANIFEST=${TRADES_MANIFEST:-"$ROOT/TRADES-MANIFEST.tsv"}
LOCK_FILE=${TRADES_LOCK_FILE:-"$ROOT/.trades-archive.lock"}
RETRIES="$ROOT/.trades-horizon-retries"
HORIZON_DAYS=${HORIZON_DAYS-30}
MAX_DAYS_PER_RUN=${MAX_DAYS_PER_RUN-3}
DRY_RUN=${DRY_RUN-0}
LOAD_CEILING=${LOAD_CEILING-3.0}

if (( $# != 0 )) || [[ ! $DRY_RUN =~ ^[01]$ ]]; then
  echo "usage: [DRY_RUN=0|1] $0" >&2
  exit 2
fi

# shellcheck source=_trades-lock.sh disable=SC1091
. "$BIN/_trades-lock.sh"
TRADES_HORIZON_LOCK_FD='' lock_trades_archive "$LOCK_FILE" || {
  rc=$?
  (( rc == 75 )) && exit 0
  exit "$rc"
}
if [[ $DRY_RUN == 0 ]]; then
  LOG="$ROOT/logs/trades-horizon-$(date -u +%Y-%m).log"
  mkdir -p "$ROOT/logs"
  exec >>"$LOG" 2>&1
  # shellcheck source=_alert.sh disable=SC1091
  . "$BIN/_alert.sh"
  snapper_alert_on_failure "trades-horizon" "$LOG"
fi

echo "=== trades-horizon $(date -u +%FT%TZ) dry_run=$DRY_RUN ==="
if [[ ! $HORIZON_DAYS =~ ^[1-9][0-9]*$ || ! $MAX_DAYS_PER_RUN =~ ^[1-9][0-9]*$ ]]; then
  echo "ABORT: HORIZON_DAYS and MAX_DAYS_PER_RUN must be positive integers" >&2
  exit 2
fi
if [[ ! $LOAD_CEILING =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  echo "ABORT: LOAD_CEILING must be a nonnegative number" >&2
  exit 2
fi

cutoff=$(date -u -d "today - $HORIZON_DAYS days" +%F)
echo "Eligible UTC days before $cutoff (limit $MAX_DAYS_PER_RUN)"
retry_days=
if [[ -f $RETRIES ]]; then
  retry_days=$(<"$RETRIES")
fi

# Untried leaves get first claim on the budget. Fill spare slots in retry
# queue order, then process the selected batch chronologically.
days=$(PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=30s' \
  psql -XwqAt -v ON_ERROR_STOP=1 -h "${SNAPPER_DB_HOST_TO:?set SNAPPER_DB_HOST_TO}" \
    -U snapper_ro -d snapper -v cutoff="$cutoff" -v cap="$MAX_DAYS_PER_RUN" \
    -v retries="$retry_days" <<'SQL'
WITH leaves AS (
  SELECT DISTINCT to_date(substring(c.relname FROM '^trades_d?([0-9]{8})$'), 'YYYYMMDD') AS leaf_day
  FROM pg_catalog.pg_inherits i
  JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
  WHERE i.inhparent = 'public.trades'::regclass
    AND NOT i.inhdetachpending
    AND c.relispartition AND c.relkind = 'r'
), eligible AS (
  SELECT to_char(leaf_day, 'YYYY-MM-DD') AS day
  FROM leaves WHERE leaf_day < :'cutoff'::date
)
SELECT day FROM (
  SELECT day FROM eligible
  ORDER BY array_position(string_to_array(:'retries', E'\n'), day) NULLS FIRST, day
  LIMIT :'cap'::bigint
) AS batch ORDER BY day;
SQL
) || { echo "ABORT: could not list trades partitions" >&2; exit 1; }

if [[ -z $days ]]; then
  echo "No eligible trades partitions."
  exit 0
fi
if [[ $DRY_RUN == 1 ]]; then
  while IFS= read -r day; do
    echo "PLAN $day: export if absent from manifest, then verify archive and purge if counts match"
  done <<<"$days"
  exit 0
fi

# Only the process holding the archive lock updates this queue. A crash
# before rename leaves the previous order available to the next run.
update_retries() {
  local day=$1 outcome=$2
  awk -v d="$day" 'NF && $0 != d' <<<"$retry_days" >"$RETRIES.tmp"
  if [[ $outcome == mismatch ]]; then
    echo "$day" >>"$RETRIES.tmp"
  fi
  mv -f -- "$RETRIES.tmp" "$RETRIES"
  retry_days=$(<"$RETRIES")
}

export TRADES_HORIZON_LOCK_FD=9 TRADES_SCHEMA=public
cpus=$(nproc)
while IFS= read -r day; do
  read -r load _ </proc/loadavg
  per_cpu=$(LC_ALL=C awk -v l="$load" -v c="$cpus" 'BEGIN {printf "%.2f", l/c}')
  if LC_ALL=C awk -v p="$per_cpu" -v limit="$LOAD_CEILING" 'BEGIN {exit !(p > limit)}'; then
    echo "SKIP $day and remaining days: load ${per_cpu}/cpu exceeds $LOAD_CEILING"
    break
  fi

  archived=
  if [[ -f $MANIFEST ]]; then
    archived=$(awk -F '\t' -v d="$day" '$2 == d {print "yes"; exit}' "$MANIFEST")
  fi
  if [[ $archived == yes ]]; then
    echo "-- $day already in manifest"
  else
    echo "-- exporting $day"
    nice -n19 ionice -c3 "$BIN/export-trades-day.sh" "$day" || {
      rc=$?
      echo "ABORT $day: export failed (exit $rc)"
      exit "$rc"
    }
  fi

  echo "-- verifying archive and purging $day"
  if output=$(ALLOW_PRODUCTION_TRADES_PURGE=YES nice -n19 ionice -c3 "$BIN/purge-trades-day.sh" "$day" 2>&1); then
    echo "$output"
    if [[ $'\n'$retry_days$'\n' == *$'\n'"$day"$'\n'* ]]; then
      update_retries "$day" purged
    fi
  else
    rc=$?
    echo "$output"
    if [[ $output =~ "purge mismatch for $day: partition rows "[0-9]+" vs manifest "[0-9]+ ]]; then
      echo "SKIP $day: row count differs from manifest, deferring retry"
      update_retries "$day" mismatch
    else
      echo "ABORT $day: purge failed (exit $rc)"
      exit "$rc"
    fi
  fi
done <<<"$days"
