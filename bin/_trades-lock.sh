# shellcheck shell=bash
# Share the horizon driver's lock with its sequential export/purge children.
# A fresh open of the same inode would contend with the driver's own flock.
# Even for an inherited fd, check its inode and acquire the lock on that fd.
lock_trades_archive() {
  local path=$1
  if [[ ${TRADES_HORIZON_LOCK_FD:-} != 9 || ! /proc/self/fd/9 -ef "$path" ]]; then
    exec 9>>"$path" || return
  fi
  flock -n -E 75 9
}
