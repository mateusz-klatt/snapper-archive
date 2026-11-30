"""Exercise the archive scripts against a disposable, Unix-socket-only cluster."""

import csv
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"
DAY = "2025-01-02"
LEAF = 'storage."Day 02"'
BOUND = "FOR VALUES FROM ('2025-01-02') TO ('2025-01-03')"
GROW = f"INSERT INTO {LEAF} (executed_at, id) SELECT '{DAY}', i FROM generate_series(1, 50000) i"
REPLACE = f"""
    ALTER TABLE trades DETACH PARTITION {LEAF};
    ALTER TABLE {LEAF} RENAME TO old_day;
    CREATE TABLE {LEAF} PARTITION OF trades {BOUND};
"""


class PurgeTimeoutTest(unittest.TestCase):
    def test_invalid_lock_timeouts_abort_before_archive_or_database_access(self):
        for value in ("", "0", "0ms", "1", "-3s", "2min", "3s'; SELECT 1; --"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(
                    ["bash", BIN / "purge-trades-day.sh", DAY],
                    env={"PATH": os.defpath, "SNAPPER_ARCHIVE_ROOT": tmp, "PURGE_LOCK_TIMEOUT": value},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("invalid PURGE_LOCK_TIMEOUT", result.stderr)
                self.assertEqual(list(Path(tmp).iterdir()), [])


class TradesGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.getuid() == 0 or not all(shutil.which(tool) for tool in ("pg_config", "zstd")):
            raise unittest.SkipTest("local PostgreSQL server tools, zstd and a non-root user required")
        pg = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
        if not (pg / "initdb").is_file():
            raise unittest.SkipTest("local PostgreSQL server tools required")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.cluster = Path(temp.name)
        data = cls.cluster / "data"
        cls.psql = [pg / "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-h", cls.cluster,
                    "-p", "54832", "-U", "archive_test", "-d", "postgres"]
        subprocess.run([pg / "initdb", "-A", "trust", "-U", "archive_test", "-D", data],
                       stdout=subprocess.DEVNULL, check=True)
        ctl = [pg / "pg_ctl", "-D", data, "-w"]
        subprocess.run([*ctl, "-l", cls.cluster / "server.log", "-o",
                        f"-c listen_addresses='' -k '{cls.cluster}' -p 54832 -c timezone=UTC -c log_statement=all", "start"],
                       stdout=subprocess.DEVNULL, check=True)
        cls.addClassCleanup(subprocess.run, [*ctl, "-m", "immediate", "stop"],
                            stdout=subprocess.DEVNULL, check=True)

    def sql(self, query):
        return subprocess.check_output([*self.psql, "-c", query], text=True).strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "TRADES-MANIFEST.tsv"
        config = self.root / "snapper.env"
        config.write_text("DB_URL=postgresql://archive_test:test@fixture:54832/postgres\n")
        self.env = {
            "PATH": f"{self.root}:{os.defpath}", "LC_ALL": "C", "PGTZ": "UTC",
            "SNAPPER_ARCHIVE_ROOT": str(self.root), "SNAPPER_ENV_FILE": str(config),
            "SNAPPER_DB_HOST_FROM": "fixture", "SNAPPER_DB_HOST_TO": str(self.cluster),
            "ALLOW_PRODUCTION_TRADES_PURGE": "YES", "PURGE_LOCK_TIMEOUT": "150ms",
        }
        self.sql(f"""
            DROP TABLE IF EXISTS trades CASCADE;
            DROP SCHEMA IF EXISTS storage CASCADE;
            CREATE SCHEMA storage;
            CREATE TABLE trades (public_id int, "timestamp" timestamptz, known_to int,
                session_id int, sequence_id int, instrument_public_id int, trade_id int,
                executed_at timestamptz, price int, size int, side int, id int)
                PARTITION BY RANGE (executed_at);
            CREATE TABLE {LEAF} PARTITION OF trades {BOUND};
            CREATE TABLE trades_default PARTITION OF trades DEFAULT;
            INSERT INTO trades (executed_at, id) VALUES ('{DAY}', 2), ('{DAY}', 1);
        """)

    def script(self, operation):
        return subprocess.run(["bash", BIN / f"{operation}-trades-day.sh", DAY], env=self.env,
                              capture_output=True, text=True, timeout=15, check=False)

    def after_preflight(self, match, sql):
        # Interpose a second connection after the chosen psql preflight exits.
        wrapper = self.root / "psql"
        wrapper.write_text(
            '#!/bin/bash\nset -eu\n"$REAL_PSQL" "$@"\n'
            'if [[ "$*" == *"$MATCH"* ]]; then\n'
            '  "$REAL_PSQL" -Xq -v ON_ERROR_STOP=1 -c "$RACE_SQL" >/dev/null\nfi\n'
        )
        wrapper.chmod(0o755)
        self.env.update(REAL_PSQL=str(self.psql[0]), MATCH=match, RACE_SQL=sql,
                        PGHOST=str(self.cluster), PGPORT="54832", PGUSER="archive_test",
                        PGDATABASE="postgres")

    def assert_export_refused(self):
        result = self.script("export")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.manifest.exists())
        self.assertEqual(list((self.root / "trades").iterdir()), [])
        return result

    def test_small_export_and_purge_under_parent_contention(self):
        log = self.cluster / "server.log"
        offset = log.stat().st_size
        result = self.script("export")
        self.assertEqual(result.returncode, 0, result.stderr)
        with log.open() as stream:
            stream.seek(offset)
            statements = stream.read()
        self.assertIn('LOCK TABLE ONLY "storage"."Day 02" IN SHARE MODE', statements)
        self.assertIn('FROM ONLY "storage"."Day 02"', statements)
        archive = self.root / "trades" / f"trades-{DAY}.csv.zst"
        rows = csv.DictReader(subprocess.check_output(["zstdcat", archive], text=True).splitlines())
        self.assertEqual([r["id"] for r in rows], ["1", "2"])
        self.sql(f"INSERT INTO trades (executed_at, id) VALUES ('{DAY}', 3)")
        with subprocess.Popen(self.psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as locker:
            try:
                locker.stdin.write("BEGIN; LOCK ONLY trades IN ACCESS SHARE MODE; SELECT 'ready';\n")
                locker.stdin.flush()
                self.assertEqual(locker.stdout.readline().strip(), "ready")
                mismatch = self.script("purge")
                self.assertNotEqual(mismatch.returncode, 0)
                self.assertIn("purge mismatch", mismatch.stderr)
                self.sql(f"DELETE FROM {LEAF} WHERE id = 3")
                blocked = self.script("purge")
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn("lock timeout", blocked.stderr)
                self.env.update(PURGE_STATEMENT_TIMEOUT="100ms", PURGE_LOCK_TIMEOUT="3s")
                capped = self.script("purge")
                self.assertNotEqual(capped.returncode, 0)
                self.assertIn("statement timeout", capped.stderr)
                del self.env["PURGE_STATEMENT_TIMEOUT"]
                self.assertEqual(self.sql(f"SELECT count(*) FROM {LEAF}"), "2")
            finally:
                locker.stdin.close()
        result = self.script("purge")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sql(f"SELECT to_regclass('{LEAF}') IS NULL"), "t")

    def test_export_refuses_replacement(self):
        self.after_preflight("SELECT pg_catalog.pg_relation_size(", REPLACE)
        self.assertIn("partition verification", self.assert_export_refused().stderr)

    def test_export_rechecks_size_and_requires_index_for_large_leaf(self):
        self.after_preflight("SELECT pg_catalog.pg_relation_size(", GROW)
        self.assertIn("partition verification", self.assert_export_refused().stderr)
        (self.root / "psql").unlink()
        self.assertIn("EXPLAIN did not use", self.assert_export_refused().stderr)
        self.sql("CREATE INDEX ON trades (executed_at)")
        self.env["PGOPTIONS"] = "-c enable_seqscan=off"
        result = self.script("export")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest.read_text().split("\t")[4], "50002")

    def test_purge_refuses_replacement_even_when_count_matches(self):
        result = self.script("export")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.after_preflight("FROM decisions", REPLACE)
        result = self.script("purge")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exact trades partition changed", result.stderr)
        self.assertEqual(self.sql("SELECT count(*) FROM storage.old_day"), "2")
        self.assertEqual(self.sql(f"SELECT to_regclass('{LEAF}') IS NOT NULL"), "t")
