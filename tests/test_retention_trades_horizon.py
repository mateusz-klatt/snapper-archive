"""Exercise the nightly trades driver with offline catalog and day helpers."""

import fcntl
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
FIRST = "2025-07-01"
SECOND = "2025-09-16"
THIRD = "2025-09-18"

# Each stub takes the same lock as the day helpers. An independent open must
# contend throughout the batch, even while control passes to a helper.
TAKE_DAY_LOCK = """
lock="$SNAPPER_ARCHIVE_ROOT/.trades-archive.lock"
. "$SNAPPER_ARCHIVE_ROOT/bin/_trades-lock.sh"
if flock -n "$lock" true; then echo "driver released its lock" >&2; exit 71; fi
lock_trades_archive "$lock"
"""


class TradesHorizonTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.driver = self.bin / "retention-trades-horizon.sh"
        for name in (self.driver.name, "_alert.sh", "_trades-lock.sh"):
            shutil.copy2(BIN / name, self.bin / name)
        self.env = {
            "PATH": f"{self.bin}:{os.defpath}", "HOME": str(self.root),
            "TMPDIR": str(self.root), "LC_ALL": "C",
            "SNAPPER_ARCHIVE_ROOT": str(self.root), "SNAPPER_DB_HOST_TO": "fixture.invalid",
            "LOAD_CEILING": "100000", "PURGE_LOCK_TIMEOUT": "250ms",
            "PURGE_STATEMENT_TIMEOUT": "7min",
            "MOCK_DAYS": f"{FIRST}\n{SECOND}\n{THIRD}",
        }
        self.stub("psql", r"""
printf '%s\n' "$@" >catalog-query
cat >>catalog-query
printf '%s\n' "$MOCK_DAYS"
""")
        self.stub("export-trades-day.sh", TAKE_DAY_LOCK + r"""
echo "export $1" >>calls
if [ "${FAIL_EXPORT:-}" = "$1" ]; then exit 23; fi
if [ -f TRADES-MANIFEST.tsv ] && cut -f2 TRADES-MANIFEST.tsv | grep -Fxq "$1"; then
  echo "REFUSE $1: trades manifest line already exists" >&2
  exit 1
fi
""")
        self.stub("purge-trades-day.sh", TAKE_DAY_LOCK + r"""
echo "purge $1 ${ALLOW_PRODUCTION_TRADES_PURGE:-unset} $PURGE_LOCK_TIMEOUT $PURGE_STATEMENT_TIMEOUT" >>calls
if [ "${FAIL_PURGE:-}" = "$1" ]; then
  echo "REFUSE $1: sha mismatch" >&2
  exit 1
fi
if [ "${REFUSE_PURGE:-}" = "$1" ]; then
  echo "ERROR:  purge mismatch for $1: partition rows 0 vs manifest 10" >&2
  echo "REFUSE $1: partition purge transaction did not commit" >&2
  exit 1
fi
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)

    def run_driver(self, **settings):
        return subprocess.run(
            ["bash", self.driver], env={**self.env, **settings}, cwd=self.root,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )

    def calls(self):
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def planned_days(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line.split()[1].rstrip(":") for line in result.stdout.splitlines()
                if line.startswith("PLAN ")]

    def test_dry_run_plans_catalog_days_without_running_helpers(self):
        result = self.run_driver(DRY_RUN="1")
        self.assertEqual(self.planned_days(result), [FIRST, SECOND, THIRD])
        self.assertIn("export", result.stdout.lower())
        self.assertIn("purge", result.stdout.lower())
        self.assertIn("pg_inherits", (self.root / "catalog-query").read_text().lower())
        self.assertEqual(self.calls(), [])

    def test_manifested_refusal_does_not_hide_the_next_export(self):
        (self.root / "TRADES-MANIFEST.tsv").write_text(
            f"trades-{FIRST}.csv.zst\t{FIRST}\t{FIRST}T00:00:00Z\t2025-07-02T00:00:00Z"
            f"\t10\t120\t{'0'*64}\t2025-07-03T00:00:00Z\n"
        )
        result = self.run_driver(REFUSE_PURGE=FIRST)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [
            f"purge {FIRST} YES 250ms 7min",
            f"export {SECOND}", f"purge {SECOND} YES 250ms 7min",
            f"export {THIRD}", f"purge {THIRD} YES 250ms 7min",
        ])
        log = next((self.root / "logs").glob("*.log")).read_text()
        self.assertIn(f"purge mismatch for {FIRST}", log)
        self.assertFalse((self.root / "ALERTS.pending").exists())

    def test_export_failure_alerts_without_purging_that_day(self):
        result = self.run_driver(FAIL_EXPORT=SECOND)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"export {SECOND}", self.calls())
        self.assertFalse(any(line.startswith(f"purge {SECOND}") for line in self.calls()))
        self.assertTrue((self.root / "ALERTS.pending").read_text().strip())
        self.assertIn(SECOND, next((self.root / "logs").glob("*.log")).read_text())

    def test_archive_integrity_failure_alerts(self):
        result = self.run_driver(FAIL_PURGE=FIRST)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / "ALERTS.pending").read_text().strip())
        self.assertIn("sha mismatch", next((self.root / "logs").glob("*.log")).read_text())

    def test_shared_archive_lock_contention_is_a_quiet_skip(self):
        with (self.root / ".trades-archive.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_driver()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(result.stdout + result.stderr, "")
        self.assertFalse((self.root / "ALERTS.pending").exists())

    def test_rising_load_stops_before_the_next_day(self):
        # Supply a deterministic /proc/loadavg sample for the shell's read,
        # leaving the production per-CPU calculation and comparison intact.
        load_fixture = self.root / "load-fixture.sh"
        load_fixture.write_text("""
read() {
  if [[ /proc/loadavg -ef /proc/self/fd/0 ]]; then
    if [[ -e calls ]]; then builtin read "$@" <<<"8.0"; else builtin read "$@" <<<"1.0"; fi
  else
    builtin read "$@"
  fi
}
""")
        self.stub("nproc", "echo 2\n")
        result = self.run_driver(BASH_ENV=str(load_fixture), LOAD_CEILING="3.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [f"export {FIRST}", f"purge {FIRST} YES 250ms 7min"])
        self.assertFalse((self.root / "ALERTS.pending").exists())

    def test_invalid_limits_fail_before_work(self):
        for key in ("HORIZON_DAYS", "MAX_DAYS_PER_RUN"):
            for value in ("0", "-1", "2+1"):
                with self.subTest(key=key, value=value):
                    result = self.run_driver(**{key: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((self.root / "catalog-query").exists())
                    self.assertEqual(self.calls(), [])

    def test_catalog_cutoff_cap_and_progress_past_persistent_mismatches(self):
        if os.getuid() == 0 or not shutil.which("pg_config"):
            self.skipTest("local PostgreSQL server tools and a non-root user required")
        pg = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
        if not (pg / "initdb").is_file():
            self.skipTest("local PostgreSQL server tools required")
        data = self.root / "pgdata"
        subprocess.run([pg / "initdb", "-A", "trust", "-U", "catalog_owner", "-D", data],
                       stdout=subprocess.DEVNULL, check=True)
        ctl = [pg / "pg_ctl", "-D", data, "-w"]
        port = "54833"
        subprocess.run([*ctl, "-l", self.root / "postgres.log", "-o",
                        f"-c listen_addresses='' -k {shlex.quote(str(self.root))} -p {port}",
                        "start"], stdout=subprocess.DEVNULL, check=True)
        self.addCleanup(subprocess.run, [*ctl, "-m", "immediate", "stop"],
                        stdout=subprocess.DEVNULL, check=True)

        today = datetime.now(timezone.utc).date()
        eligible = [today - timedelta(days=n) for n in (60, 42, 36, 31)]
        recent = [today - timedelta(days=n) for n in (30, 29)]
        ddl = ["CREATE ROLE snapper_ro LOGIN",
               "ALTER ROLE snapper_ro SET default_transaction_read_only = on",
               "CREATE SCHEMA historical",
               "CREATE TABLE trades (executed_at date) PARTITION BY RANGE (executed_at)"]
        for day in reversed(eligible + recent):
            schema = "historical" if day == eligible[0] else "public"
            prefix = "trades_d" if day == eligible[1] else "trades_"
            ddl.append(f"CREATE TABLE {schema}.{prefix}{day:%Y%m%d} PARTITION OF trades "
                       f"FOR VALUES FROM ('{day}') TO ('{day + timedelta(days=1)}')")
        ddl.extend(["CREATE TABLE trades_default PARTITION OF trades DEFAULT",
                    "CREATE TABLE other (ts date) PARTITION BY RANGE (ts)",
                    "CREATE TABLE trades_20000101 PARTITION OF other "
                    "FOR VALUES FROM ('2000-01-01') TO ('2000-01-02')"])
        connect = ["-h", self.root, "-p", port, "-U", "catalog_owner"]
        subprocess.run([pg / "createdb", *connect, "snapper"], check=True)
        subprocess.run([pg / "psql", "-Xq", "-v", "ON_ERROR_STOP=1", *connect, "-d", "snapper"],
                       input=";\n".join(ddl) + ";\n", text=True, check=True)
        (self.bin / "psql").unlink()
        (self.bin / "psql").symlink_to(pg / "psql")
        self.env.update(SNAPPER_DB_HOST_TO=str(self.root), PGPORT=port)

        plan = self.run_driver(DRY_RUN="1")
        self.assertEqual(self.planned_days(plan), [str(d) for d in eligible[:3]])

        refused = self.run_driver(MAX_DAYS_PER_RUN="1", REFUSE_PURGE=str(eligible[0]))
        self.assertEqual(refused.returncode, 0, refused.stderr)
        all_days = self.run_driver(DRY_RUN="1", MAX_DAYS_PER_RUN="10")
        self.assertEqual(self.planned_days(all_days), [str(d) for d in eligible])

        # Exhaust the untried days, then refuse the oldest queued day again.
        for day in [*eligible[1:], eligible[0]]:
            retry = self.run_driver(DRY_RUN="1", MAX_DAYS_PER_RUN="1")
            self.assertEqual(self.planned_days(retry), [str(day)])
            refused = self.run_driver(MAX_DAYS_PER_RUN="1", REFUSE_PURGE=str(day))
            self.assertEqual(refused.returncode, 0, refused.stderr)
        rotated = self.run_driver(DRY_RUN="1", MAX_DAYS_PER_RUN="1")
        self.assertEqual(self.planned_days(rotated), [str(eligible[1])])
