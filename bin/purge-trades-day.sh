#!/usr/bin/env bash
# Purge one verified UTC trade day by exchange event time.
#
# Refuses before connecting unless the trades manifest line and archive exist
# and the compressed file's sha256 and byte size match. The exact daily
# partition is locked, counted, revalidated, detached, and dropped in one
# transaction; missing or default-routed days are never purge targets.
set -euo pipefail
# A caller's `bash -x` must never trace DB_URL or PGPASSWORD assignments.
set +x

usage() {
  echo "usage: $0 YYYY-MM-DD" >&2
  exit 2
}

[[ $# -eq 1 ]] || usage
DAY=$1
[[ "$DAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || usage
[[ "$(date -u -d "$DAY" +%F 2>/dev/null)" == "$DAY" ]] || usage
NEXT=$(date -u -d "$DAY + 1 day" +%F)

ROOT=${SNAPPER_ARCHIVE_ROOT:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)}
MANIFEST=${TRADES_MANIFEST:-"$ROOT/TRADES-MANIFEST.tsv"}
# Bound implicit catalog and DDL lock waits. The explicit purge locks use NOWAIT.
PURGE_LOCK_TIMEOUT=${PURGE_LOCK_TIMEOUT-3s}
# How long to look for a moment in which nobody uses the parent. Every insert
# and every reader holds a lock on it, some of them for more than ten seconds.
PURGE_LOCK_WINDOW_S=${PURGE_LOCK_WINDOW_S-30}
LOCK_FILE=${TRADES_LOCK_FILE:-"$ROOT/.trades-archive.lock"}
SCHEMA=${TRADES_SCHEMA:-public}
DB_URL_FILE=${SNAPPER_ENV_FILE:-}
# Allow time for the exact count on a multi-GB leaf. The final DDL has its own
# short statement budget because it holds the parent exclusively.
PURGE_STATEMENT_TIMEOUT=${PURGE_STATEMENT_TIMEOUT:-15min}
EXPLAIN_STATEMENT_TIMEOUT=${EXPLAIN_STATEMENT_TIMEOUT:-30s}

[[ "$SCHEMA" =~ ^[a-z_][a-z0-9_]*$ ]] || {
  echo "ABORT $DAY: invalid TRADES_SCHEMA" >&2
  exit 2
}
[[ "$PURGE_LOCK_TIMEOUT" =~ ^[1-9][0-9]*(ms|s)$ ]] || {
  echo "ABORT $DAY: invalid PURGE_LOCK_TIMEOUT" >&2
  exit 2
}
[[ "$PURGE_LOCK_WINDOW_S" =~ ^[1-9][0-9]?$ ]] || {
  echo "ABORT $DAY: invalid PURGE_LOCK_WINDOW_S" >&2
  exit 2
}
[[ "$PURGE_STATEMENT_TIMEOUT" =~ ^[1-9][0-9]*(ms|s|min|h)$ ]] || {
  echo "ABORT $DAY: invalid PURGE_STATEMENT_TIMEOUT" >&2
  exit 2
}
[[ "$EXPLAIN_STATEMENT_TIMEOUT" =~ ^[1-9][0-9]*(ms|s|min|h)$ ]] || {
  echo "ABORT $DAY: invalid EXPLAIN_STATEMENT_TIMEOUT" >&2
  exit 2
}

mkdir -p "$(dirname "$LOCK_FILE")"
# shellcheck source-path=SCRIPTDIR source=_trades-lock.sh disable=SC1091
. "$(dirname -- "${BASH_SOURCE[0]}")/_trades-lock.sh"
lock_trades_archive "$LOCK_FILE" || {
  echo "REFUSE $DAY: another trades archive operation holds $LOCK_FILE" >&2
  exit 1
}

[[ -f "$MANIFEST" ]] || {
  echo "REFUSE $DAY: no trades manifest line" >&2
  exit 1
}

set +e
LINE=$(awk -F $'\t' -v d="$DAY" '
  $2 == d {
    if (NF != 8) malformed=1
    line=$0
    matches++
  }
  END {
    if (malformed) exit 43
    if (matches == 1) print line
    else if (matches > 1) exit 42
  }
' "$MANIFEST")
MANIFEST_STATUS=$?
set -e
case "$MANIFEST_STATUS" in
  0) ;;
  42)
    echo "REFUSE $DAY: duplicate trades manifest lines" >&2
    exit 1
    ;;
  43)
    echo "REFUSE $DAY: invalid trades manifest line" >&2
    exit 1
    ;;
  *)
    echo "ABORT $DAY: could not read trades manifest" >&2
    exit 1
    ;;
esac
[[ -n "$LINE" ]] || {
  echo "REFUSE $DAY: no trades manifest line" >&2
  exit 1
}

IFS=$'\t' read -r FILENAME MANIFEST_DAY LOWER UPPER ROWS BYTES SHA EXPORTED_AT <<<"$LINE"
EXPECTED_FILENAME="trades-$DAY.csv.zst"
EXPECTED_LOWER="${DAY}T00:00:00Z"
EXPECTED_UPPER="${NEXT}T00:00:00Z"
[[ "$FILENAME" == "$EXPECTED_FILENAME" &&
  "$MANIFEST_DAY" == "$DAY" &&
  "$LOWER" == "$EXPECTED_LOWER" &&
  "$UPPER" == "$EXPECTED_UPPER" &&
  "$ROWS" =~ ^[0-9]+$ &&
  "$BYTES" =~ ^[0-9]+$ &&
  "$SHA" =~ ^[0-9a-f]{64}$ &&
  "$EXPORTED_AT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || {
  echo "REFUSE $DAY: invalid trades manifest line" >&2
  exit 1
}

ARCHIVE="$ROOT/trades/$EXPECTED_FILENAME"
[[ -f "$ARCHIVE" ]] || {
  echo "REFUSE $DAY: archive file missing" >&2
  exit 1
}
ACTUAL_SHA=$(sha256sum "$ARCHIVE" | cut -d' ' -f1)
[[ "$ACTUAL_SHA" == "$SHA" ]] || {
  echo "REFUSE $DAY: sha mismatch" >&2
  exit 1
}
ACTUAL_BYTES=$(stat -c%s "$ARCHIVE")
[[ "$ACTUAL_BYTES" == "$BYTES" ]] || {
  echo "REFUSE $DAY: size mismatch" >&2
  exit 1
}

# This explicit acknowledgement makes an accidental standalone invocation
# harmless. A future gated retention driver must opt in deliberately.
if [[ "$SCHEMA" == "public" && "${ALLOW_PRODUCTION_TRADES_PURGE:-}" != "YES" ]]; then
  echo "REFUSE $DAY: production purge is not armed (set ALLOW_PRODUCTION_TRADES_PURGE=YES)" >&2
  exit 1
fi

load_db_config() {
  [[ -n "$DB_URL_FILE" ]] || {
    echo "ABORT $DAY: SNAPPER_ENV_FILE is required" >&2
    exit 1
  }
  [[ -r "$DB_URL_FILE" ]] || {
    echo "ABORT $DAY: cannot read DB_URL file $DB_URL_FILE" >&2
    exit 1
  }

  local raw scheme authority userinfo hostpath hostport dbpath
  raw=$(awk 'index($0, "DB_URL=") == 1 { sub(/^DB_URL=/, ""); print; exit }' "$DB_URL_FILE")
  [[ -n "$raw" && "$raw" == *"://"* ]] || {
    echo "ABORT $DAY: DB_URL is missing or malformed" >&2
    exit 1
  }

  scheme=${raw%%://*}
  scheme=${scheme/+asyncpg/}
  [[ "$scheme" == "postgresql" ]] || {
    echo "ABORT $DAY: DB_URL must use PostgreSQL" >&2
    exit 1
  }

  authority=${raw#*://}
  userinfo=${authority%%@*}
  hostpath=${authority#*@}
  [[ "$hostpath" != "$authority" && "$userinfo" == *:* && "$hostpath" == */* ]] || {
    echo "ABORT $DAY: DB_URL authority is malformed" >&2
    exit 1
  }

  DB_USER=${userinfo%%:*}
  export PGPASSWORD=${userinfo#*:}
  hostport=${hostpath%%/*}
  dbpath=${hostpath#*/}
  DB_NAME=${dbpath%%\?*}

  if [[ "$hostport" == *:* ]]; then
    DB_HOST=${hostport%%:*}
    DB_PORT=${hostport##*:}
  else
    DB_HOST=$hostport
    DB_PORT=5432
  fi
  [[ -n "${SNAPPER_DB_HOST_FROM:-}" ]] || {
    echo "ABORT $DAY: SNAPPER_DB_HOST_FROM is required" >&2
    exit 1
  }
  [[ -n "${SNAPPER_DB_HOST_TO:-}" ]] || {
    echo "ABORT $DAY: SNAPPER_DB_HOST_TO is required" >&2
    exit 1
  }
  [[ "$DB_HOST" == "$SNAPPER_DB_HOST_FROM" ]] && DB_HOST=$SNAPPER_DB_HOST_TO

  [[ -n "$DB_USER" && -n "$PGPASSWORD" && -n "$DB_HOST" && -n "$DB_NAME" ]] || {
    echo "ABORT $DAY: DB_URL components are incomplete" >&2
    exit 1
  }
  [[ "$DB_PORT" =~ ^[0-9]+$ ]] || {
    echo "ABORT $DAY: DB_URL port is invalid" >&2
    exit 1
  }

  unset raw authority userinfo hostpath hostport dbpath
}

load_db_config
PSQL=(
  nice -n19 ionice -c3
  psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME"
  -X -qAt -v ON_ERROR_STOP=1
)

RELATION="\"$SCHEMA\".\"trades\""

# Resolve the day's storage from PostgreSQL's partition catalog. Only one
# ordinary leaf with the exact UTC daily bound is eligible. A missing leaf may
# mean the day was already purged, is not yet created, or lies outside the
# attached range; DEFAULT remains a routing failure, never a purge target.
PARENT_STATE=$("${PSQL[@]}" -F $'\t' \
  -c "SET lock_timeout='$PURGE_LOCK_TIMEOUT'" \
  -c "SET statement_timeout='$EXPLAIN_STATEMENT_TIMEOUT'" \
  -c "
SELECT parent.oid, parent.relkind,
       EXISTS (
         SELECT 1
         FROM pg_catalog.pg_partitioned_table partitioned
         JOIN pg_catalog.pg_attribute key_column
           ON key_column.attrelid = partitioned.partrelid
          AND key_column.attnum = partitioned.partattrs[0]
         WHERE partitioned.partrelid = parent.oid
           AND partitioned.partstrat = 'r'
           AND partitioned.partnatts = 1
           AND partitioned.partexprs IS NULL
           AND key_column.attname = 'executed_at'
       )
FROM pg_catalog.pg_class parent
JOIN pg_catalog.pg_namespace parent_namespace
  ON parent_namespace.oid = parent.relnamespace
WHERE parent_namespace.nspname = '$SCHEMA'
  AND parent.relname = 'trades';") || {
  echo "ABORT $DAY: could not inspect trades partition catalog" >&2
  exit 1
}

[[ -n "$PARENT_STATE" && "$PARENT_STATE" != *$'\n'* ]] || {
  echo "ABORT $DAY: trades relation is missing or ambiguous" >&2
  exit 1
}
IFS=$'\t' read -r PARENT_OID PARENT_RELKIND PARTITION_KEY_OK <<<"$PARENT_STATE"
[[ "$PARENT_OID" =~ ^[0-9]+$ ]] || {
  echo "ABORT $DAY: invalid trades parent OID" >&2
  exit 1
}
case "$PARENT_RELKIND" in
  r)
    echo "REFUSE $DAY: $SCHEMA.trades has no daily partitions" >&2
    exit 1
    ;;
  p)
    [[ "$PARTITION_KEY_OK" == "t" ]] || {
      echo "ABORT $DAY: $SCHEMA.trades is not range-partitioned on executed_at" >&2
      exit 1
    }
    ;;
  *)
    echo "ABORT $DAY: unsupported $SCHEMA.trades relation kind" >&2
    exit 1
    ;;
esac

PARTITION_DECISION=$("${PSQL[@]}" -F $'\t' \
  -c "SET lock_timeout='$PURGE_LOCK_TIMEOUT'" \
  -c "SET statement_timeout='$EXPLAIN_STATEMENT_TIMEOUT'" \
  -c "SET TIME ZONE 'UTC'" \
  -c "
WITH children AS (
  SELECT child.oid,
         child_namespace.nspname,
         child.relname,
         child.relkind,
         pg_catalog.pg_get_expr(child.relpartbound, child.oid) AS bound
  FROM pg_catalog.pg_class parent
  JOIN pg_catalog.pg_namespace parent_namespace
    ON parent_namespace.oid = parent.relnamespace
  JOIN pg_catalog.pg_inherits inheritance
    ON inheritance.inhparent = parent.oid
  JOIN pg_catalog.pg_class child
    ON child.oid = inheritance.inhrelid
  JOIN pg_catalog.pg_namespace child_namespace
    ON child_namespace.oid = child.relnamespace
  WHERE parent.oid = $PARENT_OID
    AND parent_namespace.nspname = '$SCHEMA'
    AND parent.relname = 'trades'
), exact_partition AS (
  SELECT *
  FROM children
  WHERE bound = format(
    'FOR VALUES FROM (%L) TO (%L)',
    '$LOWER'::timestamptz,
    '$UPPER'::timestamptz
  )
), default_partition AS (
  SELECT *
  FROM children
  WHERE bound = 'DEFAULT'
), decisions AS (
  SELECT 1 AS priority, 'REFUSE'::text AS mode, ''::text AS target
  WHERE (SELECT count(*) FROM exact_partition) > 1
     OR EXISTS (SELECT 1 FROM exact_partition WHERE relkind <> 'r')

  UNION ALL

  SELECT 2, 'PARTITION', oid::text
  FROM exact_partition
  WHERE relkind = 'r'

  UNION ALL

  SELECT 3, 'DEFAULT', format('%I.%I', nspname, relname)
  FROM default_partition
  WHERE NOT EXISTS (SELECT 1 FROM exact_partition)

  UNION ALL

  SELECT 4, 'MISSING', ''::text
  WHERE NOT EXISTS (SELECT 1 FROM exact_partition)
    AND NOT EXISTS (SELECT 1 FROM default_partition)
)
SELECT mode, target
FROM decisions
ORDER BY priority
LIMIT 1;") || {
  echo "ABORT $DAY: could not resolve trades partition for target day" >&2
  exit 1
}

[[ -n "$PARTITION_DECISION" && "$PARTITION_DECISION" != *$'\n'* ]] || {
  echo "ABORT $DAY: ambiguous trades partition catalog result" >&2
  exit 1
}
IFS=$'\t' read -r PARTITION_STATE TARGET <<<"$PARTITION_DECISION"

case "$PARTITION_STATE" in
  PARTITION)
    TARGET_OID=$TARGET
    [[ "$TARGET_OID" =~ ^[0-9]+$ ]] || {
      echo "ABORT $DAY: invalid trades partition OID" >&2
      exit 1
    }
    ;;
  DEFAULT)
    echo "REFUSE $DAY: no exact trades partition (already purged, not yet created, or outside the partitioned range); default partition $TARGET is not a purge target" >&2
    exit 1
    ;;
  MISSING)
    echo "REFUSE $DAY: no exact trades partition (already purged, not yet created, or outside the partitioned range)" >&2
    exit 1
    ;;
  *)
    echo "REFUSE $DAY: target day does not have one safe purge mapping" >&2
    exit 1
    ;;
esac

# Resolve the same OID in each phase. Qualified names and post-lock checks
# prevent a concurrent replacement from rebinding a counted or locked table.
LEAF_LOOKUP="
  SELECT format('%I.%I', ns.nspname, child.relname) INTO STRICT leaf
  FROM pg_catalog.pg_class child
  JOIN pg_catalog.pg_namespace ns ON ns.oid = child.relnamespace
  WHERE child.oid = $TARGET_OID;"

# Keep the counted leaf immutable across all statements and across retries.
# Each phase has its own statement timeout: the count may take minutes, the
# search for a free moment some seconds, and the final DDL almost no time,
# because it holds the parent exclusively.
if ! "${PSQL[@]}" -v VERBOSITY=verbose \
  -c "BEGIN ISOLATION LEVEL READ COMMITTED" \
  -c "SET LOCAL statement_timeout='$PURGE_STATEMENT_TIMEOUT'" \
  -c "SET LOCAL lock_timeout='$PURGE_LOCK_TIMEOUT'" \
  -c "SET LOCAL TIME ZONE 'UTC'" \
  -c "
DO \$\$
DECLARE
  leaf text;
  n bigint;
BEGIN
  $LEAF_LOOKUP
  EXECUTE format('LOCK TABLE ONLY %s IN SHARE MODE NOWAIT', leaf);
  IF leaf::regclass::oid <> $TARGET_OID THEN
    RAISE EXCEPTION 'trades partition replaced before count';
  END IF;

  EXECUTE format('SELECT count(*) FROM ONLY %s', leaf) INTO n;
  IF n <> $ROWS THEN
    RAISE EXCEPTION 'purge mismatch for $DAY: partition rows % vs manifest $ROWS', n;
  END IF;
  RAISE NOTICE 'verified $DAY partition count: % rows', n;
END
\$\$;" \
  -c "SET LOCAL statement_timeout='$((PURGE_LOCK_WINDOW_S + 5))s'" \
  -c "SET LOCAL idle_in_transaction_session_timeout='2s'" \
  -c "
DO \$\$
DECLARE
  leaf text;
  attempts int := 0;
  give_up_at timestamptz := clock_timestamp() + interval '$PURGE_LOCK_WINDOW_S seconds';
BEGIN
  $LEAF_LOOKUP
  LOOP
    BEGIN
      LOCK TABLE ONLY $RELATION IN ACCESS EXCLUSIVE MODE NOWAIT;
      EXECUTE format('LOCK TABLE ONLY %s IN ACCESS EXCLUSIVE MODE NOWAIT', leaf);
      EXIT;
    EXCEPTION WHEN lock_not_available THEN
      -- This subtransaction has rolled back both lock requests. The leaf
      -- SHARE lock still protects the count, and the parent is free.
      attempts := attempts + 1;
      IF clock_timestamp() >= give_up_at THEN
        RAISE NOTICE 'gave up on $DAY after % attempts', attempts;
        RAISE;
      END IF;
      IF attempts = 1 THEN
        RAISE NOTICE 'purge contention for $DAY, trying for $PURGE_LOCK_WINDOW_S s: %', SQLERRM;
      END IF;
      PERFORM pg_sleep(0.1 + random() * 0.4);
    END;
  END LOOP;
END
\$\$;" \
  -c "SET LOCAL statement_timeout='5s'" \
  -c "
DO \$\$
DECLARE
  leaf text;
BEGIN
  $LEAF_LOOKUP
  IF NOT EXISTS (
    SELECT 1
    FROM pg_catalog.pg_partitioned_table partitioned
    JOIN pg_catalog.pg_attribute key_column
      ON key_column.attrelid = partitioned.partrelid
     AND key_column.attnum = partitioned.partattrs[0]
    JOIN pg_catalog.pg_inherits inheritance
      ON inheritance.inhparent = partitioned.partrelid
    JOIN pg_catalog.pg_class child
      ON child.oid = inheritance.inhrelid
    WHERE partitioned.partrelid = $PARENT_OID
      AND partitioned.partrelid = '$RELATION'::regclass
      AND child.oid = leaf::regclass::oid
      AND partitioned.partstrat = 'r'
      AND partitioned.partnatts = 1
      AND partitioned.partexprs IS NULL
      AND key_column.attname = 'executed_at'
      AND child.oid = $TARGET_OID
      AND NOT inheritance.inhdetachpending
      AND child.relispartition
      AND child.relkind = 'r'
      AND pg_catalog.pg_get_expr(child.relpartbound, child.oid) = format(
        'FOR VALUES FROM (%L) TO (%L)',
        '$LOWER'::timestamptz,
        '$UPPER'::timestamptz
      )
  ) THEN
    RAISE EXCEPTION 'exact trades partition changed before purge';
  END IF;

  EXECUTE format('ALTER TABLE %I.%I DETACH PARTITION %s', '$SCHEMA', 'trades', leaf);
  EXECUTE format('DROP TABLE %s', leaf);
END
\$\$;" \
  -c "COMMIT"; then
  echo "REFUSE $DAY: partition purge commit was not confirmed" >&2
  exit 1
fi

echo "PURGED $DAY rows=$ROWS"
