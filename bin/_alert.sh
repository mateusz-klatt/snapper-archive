#!/usr/bin/env bash
# Shared failure alerting for the scheduled jobs. Source it, do not execute it.
#
# WHY THIS IS NEEDED AT ALL: every scheduled script here runs
# `exec >>"$LOG" 2>&1` on startup, so from that line onward cron receives no
# output and MAILTO can mail nothing. A job could therefore fail every night in
# complete silence — and one did, for two weeks, until its partitions nearly ran
# out. MAILTO remains useful, but only for the class of failure that happens
# BEFORE the redirect: a missing file, a syntax error, a failed exec, an OOM
# kill. Everything after it has to be reported by the script itself.
#
# The mail destination comes from SNAPPER_ALERT_EMAIL in the crontab
# environment, never from this file. Pointing it at "root" and letting
# /etc/aliases resolve it keeps the real address in exactly one place on the
# host. On this host `mail` to that alias exits 1, so the mail attempt is not
# the record anyone actually sees.
#
# Every failure is therefore also appended to $ROOT/ALERTS.pending, one line:
# UTC time, job, exit code, log path. The coordinator reads that file. The line
# carries nothing else — no mail body, no database URL, no address.

# Append the one-line failure record. Never changes the caller's decision to
# keep going: a missing directory is logged and swallowed, same as a dead mail
# channel, but it is not silent.
snapper_record_pending() {
  local job="$1" exit_code="$2" logfile="$3"
  local root="${ROOT:-${SNAPPER_ARCHIVE_ROOT:-}}"
  if [ -z "$root" ]; then
    echo "ALERT-PENDING-UNWRITTEN (no archive root) job=$job rc=$exit_code"
    return 0
  fi
  case "$logfile" in
    *$'\n'*) logfile="${logfile%%$'\n'*}" ;;
  esac
  mkdir -p -- "$root" || {
    echo "ALERT-PENDING-UNWRITTEN (mkdir failed) job=$job rc=$exit_code"
    return 0
  }
  printf '%s %s %s %s\n' "$(date -u +%FT%TZ)" "$job" "$exit_code" "$logfile" \
    >>"$root/ALERTS.pending" || {
    echo "ALERT-PENDING-UNWRITTEN (append failed) job=$job rc=$exit_code"
    return 0
  }
}

# Mail one failure summary. Body is the CURRENT run's operational lines only.
#
# Filtering is not cosmetic. The first alert this repo ever sent was a raw
# `tail -60`, which came through as forty lines of application startup banners
# with the actual refusal buried in the middle — unreadable on a phone, which is
# where an overnight alert is actually read.
#
#   $1  subject
#   $2  log file to summarise
#   $3  optional regex marking the start of a run (default: a `=== ` banner)
#   $4  optional job token for the pending record (derived from the subject)
#   $5  optional exit code for the pending record (derived from the subject)
snapper_alert() {
  local subject="$1" logfile="$2" marker="${3:-^=== }"
  local job="${4:-}" exit_code="${5:-}"
  if [ -z "$job" ]; then
    job=$(printf '%s' "$subject" | awk '{print $2}')
  fi
  case "$job" in
    ''|*[!A-Za-z0-9_-]*) job="unknown" ;;
  esac
  if [ -z "$exit_code" ]; then
    if [[ "$subject" =~ exit[[:space:]]([0-9]+) ]]; then
      exit_code="${BASH_REMATCH[1]}"
    elif [[ "$subject" =~ rc=([0-9]+) ]]; then
      exit_code="${BASH_REMATCH[1]}"
    else
      exit_code="?"
    fi
  fi
  case "$exit_code" in
    ''|*[!0-9]*) exit_code="?" ;;
  esac
  # The file record comes first, and it is written even when mail is unconfigured
  # or the mail binary is missing. Those used to return before anyone was told.
  snapper_record_pending "$job" "$exit_code" "$logfile"

  [ -n "${SNAPPER_ALERT_EMAIL:-}" ] || return 0
  command -v mail >/dev/null 2>&1 || return 0
  local body rc=0
  if [ -r "$logfile" ]; then
    body=$(awk -v m="$marker" '$0 ~ m { buf = "" } { buf = buf $0 "\n" } END { printf "%s", buf }' "$logfile" \
      | grep -E '^(===|==|--|OK|WARN|ABORT|REFUSE|SKIP|Snapper|refused:|FILE ROWCOUNT|purge mismatch)' \
      | tail -n 40) || body=""
  fi
  [ -n "$body" ] || body="$subject"

  # NEVER swallow a delivery failure. An alerting path that fails quietly is
  # strictly worse than none: it converts "nobody was told" into "we believe
  # somebody was told". Observed for real — msmtp's OAuth2 token refresh dies
  # when it cannot re-encrypt the token, so delivery works for about an hour
  # after a manual refresh and then stops, with `mail` reporting only a generic
  # non-zero exit. The `|| true` keeps a dead channel from taking the job down
  # with it, but the log now says so plainly.
  printf '%s\n' "$body" | mail -s "$subject" "$SNAPPER_ALERT_EMAIL" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ALERT-UNDELIVERED (mail rc=$rc) subject: $subject"
  fi
  return 0
}

# Install an EXIT trap that reports only when the script actually failed.
#
# Deliberately EXIT and not ERR. A lock-contention skip is a legitimate
# `exit 0`, and ERR cannot tell that apart from a failure — it would page
# someone every time two runs overlapped. An EXIT trap reads the real status.
#
# Install it AFTER the flock check, so a skip is never reported, and after the
# log redirect, so there is a log to summarise.
#
#   $1  job name used in the subject and the pending record
#   $2  log file to summarise
#   $3  optional run-start regex, passed through to snapper_alert
snapper_alert_on_failure() {
  local job="$1" logfile="$2" marker="${3:-^=== }"
  # shellcheck disable=SC2064
  trap "rc=\$?; if [ \$rc -ne 0 ]; then snapper_alert \"Snapper ${job} FAILED (exit \$rc)\" \"${logfile}\" \"${marker}\" \"${job}\" \"\$rc\"; fi" EXIT
}
