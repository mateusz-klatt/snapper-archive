#!/usr/bin/env bash
# Sweep closed (SCD2 superseded) candle versions out of the production database.
# Active candles are never eligible: `--closed-only` restricts to rows whose
# known_to has already been moved off the sentinel by upsert_candles.
#
# The archive CLI bounds open_at, not the moment a version was closed. A bar
# opened in 2023 and closed yesterday still lives in the 2023 partition, so a
# watermark that advances --from would leave it in the database. There is also
# no closing-time flag, and public.candles has no index on known_to — only the
# active-row unique key and (instrument_public_id, open_at). Asking the database
# "what closed since last week" is a sequential scan of every daily partition.
#
# The cheapest correct script-only shape is still that full open_at range, run
# so it stops pinning the host:
#   - Sunday cron stays weekly, so a failed cycle is retried seven days later.
#   - A new cycle starts only when the last full success is at least 28 days
#     old, or has never been recorded. Elapsed time, not the calendar month:
#     a success on the last Sunday must not start again on the first Sunday.
#   - The cycle pins --from and --to in $ROOT/.candles-sweep.state before the
#     first archive and records each timeframe as it succeeds. A retry skips
#     those timeframes and keeps the pinned end date.
#   - Each archive runs under `nice -n19 ionice -c3`, like the other heavy jobs.
#
# Delete .candles-sweep.state to force a new cycle. An incomplete cycle is
# resumed even inside the 28-day interval.
set -euo pipefail
set +x

ROOT=${SNAPPER_ARCHIVE_ROOT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)}
LOG="$ROOT/logs/candles-sweep-$(date -u +%Y-%m).log"
STATE="$ROOT/.candles-sweep.state"
TIMEFRAMES=(1m 5m 15m 30m 1h 4h 1d)
MIN_INTERVAL_DAYS=28
mkdir -p "$ROOT/logs"

exec 9>"$ROOT/.candles.lock"
flock -n 9 || { echo "$(date -u +%FT%TZ) SKIP: another candle sweep holds the lock" >>"$LOG"; exit 0; }
exec >>"$LOG" 2>&1

# Failure alerting. Sourced AFTER the flock check so a legitimate skip never
# pages anyone, and after the redirect so there is a log to summarise. A missing
# helper is fatal on purpose: this job's failures would otherwise go nowhere,
# and cron's MAILTO still catches an abort at this point.
. "$(dirname -- "${BASH_SOURCE[0]}")/_alert.sh"
snapper_alert_on_failure "candles-sweep" "$LOG"

# FROM and TO stay untouched here. A set-but-empty value must not become the
# default before the fresh-run check below, and a pinned resume replaces both
# from the state file without looking at the environment.
LAST_FULL_SUCCESS=
CYCLE_FROM=
CYCLE_TO=
DONE=
DONE_LIST=()

state_field() {
  local key="$1"
  [ -f "$STATE" ] || return 0
  awk -F= -v key="$key" 'index($0, key "=") == 1 { print substr($0, length(key) + 2); exit }' "$STATE"
}

write_state() {
  local tmp
  tmp=$(mktemp "$ROOT/.candles-sweep.state.tmp.XXXXXX")
  {
    printf 'last_full_success=%s\n' "$LAST_FULL_SUCCESS"
    printf 'cycle_from=%s\n' "$CYCLE_FROM"
    printf 'cycle_to=%s\n' "$CYCLE_TO"
    printf 'done=%s\n' "$DONE"
  } >"$tmp"
  mv -f -- "$tmp" "$STATE"
}

valid_day() {
  local day="$1"
  [[ "$day" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || return 1
  [ "$(date -u -d "$day" +%F 2>/dev/null || true)" = "$day" ]
}

valid_stamp() {
  local stamp="$1"
  [[ "$stamp" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
  date -u -d "$stamp" +%s >/dev/null 2>&1
}

# ISO dates sort by their UTC epoch. An inverted or blank range makes the
# archive export nothing and exit 0, which would otherwise be stored as a
# 28-day success and hide every closed candle for the next month.
ordered_days() {
  local from_s to_s
  from_s=$(date -u -d "$1" +%s) || return 1
  to_s=$(date -u -d "$2" +%s) || return 1
  [ "$from_s" -le "$to_s" ]
}

range_is_runnable() {
  valid_day "$FROM" && valid_day "$TO" && ordered_days "$FROM" "$TO"
}

refuse_bad_range() {
  echo "ABORT: candle sweep range must be ISO dates with FROM <= TO ($FROM..$TO)"
  exit 1
}

tf_known() {
  local token="$1" candidate
  for candidate in "${TIMEFRAMES[@]}"; do
    [ "$token" = "$candidate" ] && return 0
  done
  return 1
}

tf_done() {
  local token="$1" seen
  for seen in "${DONE_LIST[@]}"; do
    [ "$token" = "$seen" ] && return 0
  done
  return 1
}

sweep_is_recent() {
  [ -n "$LAST_FULL_SUCCESS" ] || return 1
  local then now
  then=$(date -u -d "$LAST_FULL_SUCCESS" +%s)
  now=$(date -u +%s)
  (( now - then < MIN_INTERVAL_DAYS * 86400 ))
}

mark_tf_done() {
  local tf="$1" candidate remaining=0
  DONE_LIST+=("$tf")
  DONE="${DONE_LIST[*]}"
  for candidate in "${TIMEFRAMES[@]}"; do
    tf_done "$candidate" || remaining=1
  done
  if (( remaining == 0 )); then
    if ! range_is_runnable; then
      echo "ABORT: refusing to record a successful cycle for range $FROM..$TO"
      exit 1
    fi
    LAST_FULL_SUCCESS=$(date -u +%FT%TZ)
    CYCLE_FROM=
    CYCLE_TO=
    DONE=
    DONE_LIST=()
  fi
  write_state
}

LAST_FULL_SUCCESS=$(state_field last_full_success)
CYCLE_FROM=$(state_field cycle_from)
CYCLE_TO=$(state_field cycle_to)
DONE=$(state_field done)
if [ -n "$DONE" ]; then
  read -r -a DONE_LIST <<< "$DONE"
fi

if [ -n "$LAST_FULL_SUCCESS" ] && ! valid_stamp "$LAST_FULL_SUCCESS"; then
  echo "WARN: ignoring unreadable last_full_success in $STATE"
  LAST_FULL_SUCCESS=
fi
for token in "${DONE_LIST[@]}"; do
  if ! tf_known "$token"; then
    echo "ABORT: candles sweep state has unknown timeframe '$token'"
    exit 1
  fi
done

if [ -n "$CYCLE_FROM" ] || [ -n "$CYCLE_TO" ] || [ "${#DONE_LIST[@]}" -gt 0 ]; then
  FROM=$CYCLE_FROM
  TO=$CYCLE_TO
  range_is_runnable || refuse_bad_range
  echo "=== candles sweep $(date -u +%FT%TZ) range=$FROM..$TO ==="
  echo "RESUME: pinned range=$FROM..$TO done=[${DONE}]"
else
  # ${var:-default} cannot tell unset from empty. An explicit blank must abort
  # before write_state, or the default range would be pinned for 28 days.
  # Unset still means the default. Resume never reaches this branch.
  if [ "${FROM+x}" = x ] && [ -z "$FROM" ]; then
    echo "ABORT: candle sweep FROM is set but empty"
    exit 1
  fi
  if [ "${TO+x}" = x ] && [ -z "$TO" ]; then
    echo "ABORT: candle sweep TO is set but empty"
    exit 1
  fi
  FROM=${FROM:-2023-01-01}
  TO=${TO:-$(date -u -d "today - 7 days" +%F)}
  if sweep_is_recent; then
    echo "=== candles sweep $(date -u +%FT%TZ) range=$FROM..$TO ==="
    echo "SKIP: last full success ${LAST_FULL_SUCCESS} is within ${MIN_INTERVAL_DAYS}d"
    exit 0
  fi
  range_is_runnable || refuse_bad_range
  CYCLE_FROM=$FROM
  CYCLE_TO=$TO
  DONE=
  DONE_LIST=()
  write_state
  echo "=== candles sweep $(date -u +%FT%TZ) range=$FROM..$TO ==="
fi

FREE_GB=$(df -BG --output=avail "$ROOT" | tail -1 | tr -dc '0-9')
(( FREE_GB >= 20 )) || { echo "ABORT: archive disk ${FREE_GB}G free"; exit 1; }

REPO=${SNAPPER_APP_ROOT:?set SNAPPER_APP_ROOT to the Snapper application checkout}
cd "$REPO"
# Connecting over the bridge address makes the server see a different source
# address, which pg_hba.conf rejects. Rewrite the URL host to the allowed address.
ENV_FILE=${SNAPPER_ENV_FILE:?set SNAPPER_ENV_FILE to the .env file containing DB_URL}
DB_HOST_FROM=${SNAPPER_DB_HOST_FROM:?set SNAPPER_DB_HOST_FROM to the host written in DB_URL}
DB_HOST_TO=${SNAPPER_DB_HOST_TO:?set SNAPPER_DB_HOST_TO to the database host reachable from this host}
RAW=$(grep -E '^DB_URL=' "$ENV_FILE" | cut -d= -f2-)
export DB_URL="${RAW//$DB_HOST_FROM/$DB_HOST_TO}"

for TF in "${TIMEFRAMES[@]}"; do
  if tf_done "$TF"; then
    echo "SKIP: timeframe=$TF already swept in this cycle range=$FROM..$TO"
    continue
  fi
  echo "== $TF $(date -u +%T)"
  if nice -n19 ionice -c3 .venv/bin/snapper archive --table candles-audit --closed-only --timeframe "$TF" \
    --from "$FROM" --to "$TO" --output-dir "$ROOT" --purge; then
    mark_tf_done "$TF"
    echo "OK: timeframe=$TF rc=0 range=$FROM..$TO"
  else
    rc=$?
    # A full log makes this write fail. Under set -e that failure would become
    # the job status and hide the archive's own code. Report rc, then exit it.
    echo "ABORT: timeframe=$TF rc=$rc range=$FROM..$TO" || true
    exit "$rc"
  fi
done

echo "=== candles sweep done $(date -u +%FT%TZ) ==="
