"""Exercise Polygon's daily failure reporting with offline command stubs."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"


class PolygonDailyTest(unittest.TestCase):
    """Capture the cron result, log and alert without reaching real services."""

    def run_daily(
        self, load_status: int, repository: Path | None = None
    ) -> tuple[int, str, list[str], str]:
        """Run the actual daily script with a synthetic app and captured mail.

        With a ``repository`` the script works on this data repository with the real git.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / "bin"
            app = root / "app"
            cli = app / ".venv" / "bin" / "snapper"
            commands = root / "commands"
            calls = root / "calls"
            mail = root / "mail"
            scripts.mkdir()
            commands.mkdir()
            cli.parent.mkdir(parents=True)
            if repository is None:
                (app / "data" / "polygon" / "cache").mkdir(parents=True)
            else:
                (app / "data").mkdir()
                (app / "data" / "polygon").symlink_to(repository)
            for name in ("polygon-daily.sh", "_alert.sh"):
                shutil.copy2(BIN / name, scripts / name)

            stubs = {
                cli: """#!/bin/bash
printf '%s\n' "$1" >>"$TEST_CALLS"
case "$1" in
  polygon-load-csv) exit "$TEST_LOAD_STATUS" ;;
  polygon-backfill-aggregates|polygon-backfill-grouped|daily-partitions|backfill-synthesized-candles) exit 0 ;;
  *) exit 90 ;;
esac
""",
                scripts / "polygon-publish-gitlink.sh": """#!/bin/bash
printf '%s\n' gitlink >>"$TEST_CALLS"
""",
                commands / "git": """#!/bin/bash
case "$*" in
  '-C '*'/data/polygon log -1 --format=%ct') date -u +%s ;;
  'add -A'|'diff --cached --quiet') exit 0 ;;
  *) exit 91 ;;
esac
""",
                commands / "mail": """#!/bin/bash
printf '%s\n' "$2" >"$TEST_MAIL"
cat >>"$TEST_MAIL"
""",
            }
            if repository is not None:
                del stubs[commands / "git"]
            for path, body in stubs.items():
                path.write_text(body, encoding="utf-8")
                path.chmod(0o755)

            env_file = root / ".env"
            env_file.write_text("DB_URL=offline-fixture\n", encoding="utf-8")
            env = {
                "HOME": str(root),
                "PATH": f"{commands}{os.pathsep}{os.defpath}",
                "SNAPPER_ARCHIVE_ROOT": str(root),
                "SNAPPER_APP_ROOT": str(app),
                "SNAPPER_GITLINK_REMOTES": "offline",
                "SNAPPER_ENV_FILE": str(env_file),
                "SNAPPER_DB_HOST_FROM": "offline",
                "SNAPPER_DB_HOST_TO": "stub",
                "SNAPPER_ALERT_EMAIL": "alerts@example.invalid",
                "GROUPED_MARKETS": "crypto",
                "MIN_FREE_GB": "0",
                "TEST_LOAD_STATUS": str(load_status),
                "TEST_CALLS": str(calls),
                "TEST_MAIL": str(mail),
            }
            result = subprocess.run(
                ["bash", str(scripts / "polygon-daily.sh")],
                env=env,
                capture_output=True,
                check=False,
                text=True,
                timeout=20,
            )
            log = next((root / "logs").glob("polygon-*.log")).read_text(encoding="utf-8")
            alert = mail.read_text(encoding="utf-8") if mail.exists() else ""
            return result.returncode, log, calls.read_text(encoding="utf-8").splitlines(), alert

    def test_successful_load_finishes_without_notification(self) -> None:
        status, log, calls, alert = self.run_daily(0)
        self.assertEqual(status, 0, log)
        self.assertEqual(calls[-3:], ["polygon-load-csv", "backfill-synthesized-candles", "gitlink"])
        self.assertIn("load rc=0", log)
        self.assertEqual(alert, "")

    def test_failed_load_preserves_later_phases_and_reports_exit_code(self) -> None:
        status, log, calls, alert = self.run_daily(23)
        self.assertEqual(calls[-3:], ["polygon-load-csv", "backfill-synthesized-candles", "gitlink"])
        self.assertEqual(status, 1, log)
        self.assertIn("load rc=23", log)
        self.assertIn("Snapper polygon-daily FAILED (exit 1)", alert)
        self.assertIn("WARN: polygon-load-csv failed (rc=23)", alert)

    def git(self, repository: Path, *arguments: str) -> str:
        """Run git without the user's settings and return its output."""
        env = {"HOME": str(repository), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"}
        command = ["git", "-C", str(repository), *arguments]
        return subprocess.run(command, env=env, capture_output=True, check=True, text=True).stdout.strip()

    def data_repository(self, *subjects: str) -> Path:
        """Create a data repository and its remote. A subject that starts with Merge becomes a merge commit."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repository = Path(temporary.name) / "polygon"
        remote = Path(temporary.name) / "remote.git"
        repository.mkdir()
        remote.mkdir()
        self.git(remote, "init", "-q", "--bare", "-b", "master")
        self.git(repository, "init", "-q", "-b", "master")
        self.git(repository, "config", "user.name", "Test")
        self.git(repository, "config", "user.email", "test@example.invalid")
        self.git(repository, "remote", "add", "origin", str(remote))
        (repository / "cache").mkdir()
        self.git(repository, "commit", "-q", "--allow-empty", "-m", "first")
        for number, subject in enumerate(subjects):
            if subject.startswith("Merge"):
                self.git(repository, "switch", "-q", "-c", f"side-{number}")
            (repository / "cache" / f"file-{number}").write_text(subject, encoding="utf-8")
            self.git(repository, "add", "-A")
            self.git(repository, "commit", "-q", "-m", subject)
            if subject.startswith("Merge"):
                self.git(repository, "switch", "-q", "master")
                self.git(repository, "merge", "-q", "--no-ff", "-m", subject, f"side-{number}")
        self.git(repository, "push", "-q", "-u", "origin", "master")
        return repository

    def test_monthly_commit_starts_anew_or_is_amended(self) -> None:
        merge = "Merge pull request #9 from owner/branch"
        for subjects, day, expected, starts in (
            (("2026-12",), "2026-12-30", "2026-12", False),
            (("2026-12",), "2027-01-04", "2027-01", True),
            (("2026-12", "2027-01"), "2026-12-31", "2027-01", False),
            (("2026-12", merge), "2026-12-30", "2026-12", True),
            (("2026-12", merge), "2027-01-04", "2027-01", True),
        ):
            with self.subTest(last=subjects[-1], day=day):
                repository = self.data_repository(*subjects)
                before = self.git(repository, "rev-parse", "HEAD")
                parent = self.git(repository, "rev-parse", "HEAD^")
                (repository / "cache" / f"{day}.csv").write_text("row\n", encoding="utf-8")
                status, log, _, _ = self.run_daily(0, repository)
                self.assertEqual(status, 0, log)
                self.assertEqual(self.git(repository, "log", "-1", "--format=%s"), expected, log)
                self.assertEqual(self.git(repository, "rev-parse", "HEAD^"), before if starts else parent, log)
                self.assertIn("commit: new" if starts else "commit: amended", log)
                self.assertEqual(self.git(repository, "status", "--porcelain"), "")
                self.assertEqual(
                    self.git(repository, "ls-remote", "origin", "refs/heads/master").split()[0],
                    self.git(repository, "rev-parse", "HEAD"),
                    log,
                )
