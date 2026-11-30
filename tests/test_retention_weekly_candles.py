"""Exercise the weekly candle sweep with offline Snapper and mail stubs."""

import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SWEEP = Path(__file__).resolve().parents[1] / "bin" / "retention-weekly-candles.sh"

# bash echo flushes through __overflow. Redirecting only that flush onto
# /dev/full makes the ABORT diagnostic's write fail with ENOSPC, which is the
# status set -e would otherwise keep. Earlier lines do not contain "ABORT:".
_ABORT_ENOSPC_C = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int __overflow(FILE *fp, int ch) {
    static int (*real_ov)(FILE *, int) = NULL;
    static int guard = 0;
    if (!real_ov)
        real_ov = dlsym(RTLD_NEXT, "__overflow");
    if (!real_ov || fp == NULL)
        return EOF;
    if (!guard && fp->_IO_write_base && fp->_IO_write_ptr > fp->_IO_write_base) {
        size_t n = (size_t)(fp->_IO_write_ptr - fp->_IO_write_base);
        if (memmem(fp->_IO_write_base, n, "ABORT:", 6) != NULL) {
            int fd = fileno(fp);
            int saved = dup(fd);
            int full = open("/dev/full", O_WRONLY);
            if (saved >= 0 && full >= 0 && dup2(full, fd) >= 0) {
                guard = 1;
                int rc = real_ov(fp, ch);
                guard = 0;
                dup2(saved, fd);
                close(saved);
                close(full);
                return rc;
            }
            if (saved >= 0)
                close(saved);
            if (full >= 0)
                close(full);
        }
    }
    return real_ov(fp, ch);
}
"""


def _compile_abort_enospc(directory: Path) -> Path:
    """Build the preload that fails a bash echo of an ABORT line."""
    source = directory / "abort_enospc.c"
    library = directory / "abort_enospc.so"
    source.write_text(_ABORT_ENOSPC_C, encoding="utf-8")
    compiled = subprocess.run(
        ["gcc", "-shared", "-fPIC", "-o", str(library), str(source), "-ldl"],
        capture_output=True,
        text=True,
        check=False,
    )
    if compiled.returncode != 0:
        raise AssertionError(compiled.stderr)
    return library


def _write_stub(path: Path, script: str) -> None:
    """Create an executable shell stub inside the test workspace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
    path.chmod(0o755)


class WeeklyCandleSweepTest(unittest.TestCase):
    """Verify that the failing interval and the alert failure remain distinct."""

    def test_aborts_after_first_failed_interval_even_if_mail_fails(self) -> None:
        """Report the failed timeframe and stop with Snapper's original status."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "archive"
            app = root / "app"
            stubs = root / "bin"
            env_file = root / "snapper.env"
            calls = root / "snapper-calls"
            mail_args = root / "mail-args"
            mail_body = root / "mail-body"
            env_file.write_text("DB_URL=postgresql://test@source.invalid/snapper\n", encoding="utf-8")
            _write_stub(stubs / "df", "printf 'Avail\\n  100G\\n'\n")
            _write_stub(
                app / ".venv" / "bin" / "snapper",
                'printf \'%s\\n\' "$*" >>"$MOCK_SNAPPER_CALLS"\n'
                'case "$6" in\n'
                "  1m) exit 0 ;;\n"
                "  5m) exit 17 ;;\n"
                "  *) exit 99 ;;\n"
                "esac\n",
            )
            _write_stub(
                stubs / "mail",
                'printf \'%s\\n\' "$@" >"$MOCK_MAIL_ARGS"\n'
                'cat >"$MOCK_MAIL_BODY"\n'
                "exit 1\n",
            )
            env = {
                "PATH": f"{stubs}{os.pathsep}{os.defpath}",
                "HOME": str(root),
                "LC_ALL": "C",
                "SNAPPER_ARCHIVE_ROOT": str(archive),
                "SNAPPER_APP_ROOT": str(app),
                "SNAPPER_ENV_FILE": str(env_file),
                "SNAPPER_DB_HOST_FROM": "source.invalid",
                "SNAPPER_DB_HOST_TO": "target.invalid",
                "SNAPPER_ALERT_EMAIL": "offline@example.invalid",
                "FROM": "2023-01-01",
                "TO": "2026-11-19",
                "MOCK_SNAPPER_CALLS": str(calls),
                "MOCK_MAIL_ARGS": str(mail_args),
                "MOCK_MAIL_BODY": str(mail_body),
            }

            result = subprocess.run(
                ["bash", str(SWEEP)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(
                calls.read_text(encoding="utf-8").splitlines(),
                [
                    f"archive --table candles-audit --closed-only --timeframe {timeframe} "
                    f"--from 2023-01-01 --to 2026-11-19 --output-dir {archive} --purge"
                    for timeframe in ("1m", "5m")
                ],
            )
            subject = "Snapper candles-sweep FAILED (exit 17)"
            self.assertEqual(
                mail_args.read_text(encoding="utf-8").splitlines(),
                ["-s", subject, "offline@example.invalid"],
            )
            (logfile,) = (archive / "logs").glob("candles-sweep-*.log")
            log = logfile.read_text(encoding="utf-8").splitlines()
            alert = mail_body.read_text(encoding="utf-8").splitlines()
            abort = "ABORT: timeframe=5m rc=17 range=2023-01-01..2026-11-19"
            completed = "OK: timeframe=1m rc=0 range=2023-01-01..2026-11-19"
            self.assertIn(abort, alert)
            self.assertIn(completed, alert)
            self.assertIn(abort, log)
            self.assertIn(completed, log)
            self.assertIn(f"ALERT-UNDELIVERED (mail rc=1) subject: {subject}", log)
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            self.assertNotIn("postgresql", pending)
            self.assertNotIn("offline@example.invalid", pending)
            self.assertNotIn("DB_URL", pending)
            recorded_at, job, exit_code, recorded_log = pending.splitlines()[0].split(" ", 3)
            self.assertRegex(recorded_at, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertEqual(job, "candles-sweep")
            self.assertEqual(exit_code, "17")
            self.assertEqual(recorded_log, str(logfile))


def _prepare(root: Path, snapper: str, mail: str, *, free_gb: str = "100G") -> dict[str, str]:
    """Lay out an offline archive root, app checkout, and command stubs."""
    archive = root / "archive dir"
    app = root / "app"
    stubs = root / "bin"
    env_file = root / "snapper.env"
    env_file.write_text("DB_URL=postgresql://test@source.invalid/snapper\n", encoding="utf-8")
    _write_stub(stubs / "df", f"printf 'Avail\\n  {free_gb}\\n'\n")
    _write_stub(app / ".venv" / "bin" / "snapper", snapper)
    _write_stub(stubs / "mail", mail)
    return {
        "PATH": f"{stubs}{os.pathsep}{os.defpath}",
        "HOME": str(root),
        "LC_ALL": "C",
        "SNAPPER_ARCHIVE_ROOT": str(archive),
        "SNAPPER_APP_ROOT": str(app),
        "SNAPPER_ENV_FILE": str(env_file),
        "SNAPPER_DB_HOST_FROM": "source.invalid",
        "SNAPPER_DB_HOST_TO": "target.invalid",
        "SNAPPER_ALERT_EMAIL": "offline@example.invalid",
        "MOCK_SNAPPER_CALLS": str(root / "snapper-calls"),
        "MOCK_MAIL_ARGS": str(root / "mail-args"),
        "MOCK_MAIL_BODY": str(root / "mail-body"),
    }


def _run(env: dict[str, str], root: Path) -> subprocess.CompletedProcess[str]:
    """Run the sweep the way cron does, against the temporary root."""
    return subprocess.run(
        ["bash", str(SWEEP)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


class WeeklyCandleSweepScheduleTest(unittest.TestCase):
    """The full history stays, but a finished cycle is not repeated for 28 days."""

    def test_recent_success_skips_without_archive_or_alert(self) -> None:
        """A cycle that finished inside the interval does not touch Snapper."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(
                root,
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 99\n",
                "exit 1\n",
            )
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            stamp = subprocess.check_output(["date", "-u", "+%FT%TZ"], text=True).strip()
            (archive / ".candles-sweep.state").parent.mkdir(parents=True)
            (archive / ".candles-sweep.state").write_text(
                f"last_full_success={stamp}\ncycle_from=\ncycle_to=\ndone=\n",
                encoding="utf-8",
            )
            env.pop("SNAPPER_APP_ROOT")

            result = _run(env, root)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            self.assertFalse((archive / "ALERTS.pending").exists())
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertIn(f"SKIP: last full success {stamp} is within 28d", log)

    def test_stale_success_runs_under_nice_and_records_completion(self) -> None:
        """After 28 days the full range runs once, politely, then the next Sunday skips."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(
                root,
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\n"
                "ni=$(ps -o nice= -p $$ | tr -d ' ')\n"
                "io=$(ionice -p $$)\n"
                "printf 'sched nice=%s ionice=%s\\n' \"$ni\" \"$io\" >>\"$MOCK_SNAPPER_CALLS\"\n"
                "exit 0\n",
                "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
            )
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            old = subprocess.check_output(["date", "-u", "-d", "40 days ago", "+%FT%TZ"], text=True).strip()
            archive.mkdir(parents=True)
            (archive / ".candles-sweep.state").write_text(
                f"last_full_success={old}\ncycle_from=\ncycle_to=\ndone=\n",
                encoding="utf-8",
            )
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"

            first = _run(env, root)
            calls = (root / "snapper-calls").read_text(encoding="utf-8").splitlines()

            self.assertEqual(first.returncode, 0, first.stderr)
            expected = [
                f"archive --table candles-audit --closed-only --timeframe {timeframe} "
                f"--from 2023-01-01 --to 2026-11-19 --output-dir {archive} --purge"
                for timeframe in ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
            ]
            self.assertEqual([line for line in calls if line.startswith("archive ")], expected)
            self.assertEqual(
                [line for line in calls if line.startswith("sched ")],
                ["sched nice=19 ionice=idle"] * 7,
            )
            state = (archive / ".candles-sweep.state").read_text(encoding="utf-8")
            self.assertRegex(state, r"(?m)^last_full_success=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertIn("cycle_from=\n", state)
            self.assertIn("cycle_to=\n", state)
            self.assertIn("done=\n", state)
            self.assertNotIn(old, state)
            self.assertFalse((archive / "ALERTS.pending").exists())
            self.assertFalse((root / "mail-args").exists())

            second = _run(env, root)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual((root / "snapper-calls").read_text(encoding="utf-8").splitlines(), calls)

    def test_incomplete_cycle_resumes_pinned_range_inside_the_interval(self) -> None:
        """A failed timeframe is retried next week without repeating finished ones."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(
                root,
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\n"
                'case "$6" in\n'
                "  5m) exit 17 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
                "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
            )
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            stamp = subprocess.check_output(["date", "-u", "+%FT%TZ"], text=True).strip()
            archive.mkdir(parents=True)
            (archive / ".candles-sweep.state").write_text(
                "last_full_success=" + stamp + "\n"
                "cycle_from=2024-02-02\n"
                "cycle_to=2024-03-03\n"
                "done=1m\n",
                encoding="utf-8",
            )
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"

            result = _run(env, root)

            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(
                (root / "snapper-calls").read_text(encoding="utf-8").splitlines(),
                [
                    "archive --table candles-audit --closed-only --timeframe 5m "
                    f"--from 2024-02-02 --to 2024-03-03 --output-dir {archive} --purge"
                ],
            )
            state = (archive / ".candles-sweep.state").read_text(encoding="utf-8")
            self.assertIn("cycle_from=2024-02-02\n", state)
            self.assertIn("cycle_to=2024-03-03\n", state)
            self.assertIn("done=1m\n", state)
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            self.assertNotIn("postgresql", pending)
            logfile = next((archive / "logs").glob("candles-sweep-*.log"))
            _when, job, exit_code, recorded_log = pending.splitlines()[-1].split(" ", 3)
            self.assertEqual((job, exit_code, recorded_log), ("candles-sweep", "17", str(logfile)))
            self.assertFalse((root / "mail-body").read_text(encoding="utf-8").startswith("ALERT"))
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertNotIn("ALERT-UNDELIVERED", log)
            self.assertIn("RESUME: pinned range=2024-02-02..2024-03-03 done=[1m]", log)

    def test_corrupt_watermark_aborts_before_archive(self) -> None:
        """An unknown timeframe must not be treated as a fresh full sweep."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n", "exit 1\n")
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            archive.mkdir(parents=True)
            (archive / ".candles-sweep.state").write_text("done=nope\n", encoding="utf-8")

            result = _run(env, root)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            logfile = next((archive / "logs").glob("candles-sweep-*.log"))
            _when, job, exit_code, recorded_log = pending.splitlines()[0].split(" ", 3)
            self.assertEqual((job, exit_code), ("candles-sweep", "1"))
            self.assertEqual(recorded_log, str(logfile))
            self.assertIn("postgresql", Path(env["SNAPPER_ENV_FILE"]).read_text(encoding="utf-8"))
            self.assertNotIn("postgresql", pending)

    def test_low_disk_aborts_after_the_cycle_is_pinned(self) -> None:
        """A disk refusal leaves a cycle to resume, and does not call the archive."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n", "exit 1\n", free_gb="1G")
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            result = _run(env, root)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            state = (archive / ".candles-sweep.state").read_text(encoding="utf-8")
            self.assertIn("cycle_from=2023-01-01\n", state)
            self.assertIn("cycle_to=2026-11-19\n", state)
            self.assertIn("done=\n", state)
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertIn("ABORT: archive disk 1G free", log)

    def test_pending_record_is_written_when_mail_is_unconfigured(self) -> None:
        """An empty alert address still leaves a line the coordinator can read."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "exit 4\n", "printf mailed >>\"$MOCK_MAIL_ARGS\"\nexit 0\n")
            env["SNAPPER_ALERT_EMAIL"] = ""
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            result = _run(env, root)

            self.assertEqual(result.returncode, 4, result.stderr)
            self.assertFalse((root / "mail-args").exists())
            _when, job, exit_code, _log = (archive / "ALERTS.pending").read_text(encoding="utf-8").split(" ", 3)
            self.assertEqual((job, exit_code), ("candles-sweep", "4"))
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertNotIn("ALERT-UNDELIVERED", log)

    def test_pending_record_appends_a_second_failure(self) -> None:
        """A later failure adds a line and leaves the earlier record in place."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(
                root,
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 9\n",
                "exit 1\n",
            )
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            first = _run(env, root)
            second = _run(env, root)

            self.assertEqual(first.returncode, 9, first.stderr)
            self.assertEqual(second.returncode, 9, second.stderr)
            rows = [
                line.split(" ", 3)
                for line in (archive / "ALERTS.pending").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row[1] == "candles-sweep" and row[2] == "9" for row in rows))
            self.assertNotEqual(rows[0][3], "")
            self.assertEqual(rows[0][3], rows[1][3])

    def test_unwritable_alert_sinks_keep_the_job_exit_code(self) -> None:
        """A failed pending append and an unwritable log must not replace status 17."""
        helper = SWEEP.parent / "_alert.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "ALERTS.pending").mkdir()
            probe = root / "probe.sh"
            probe.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "ROOT=$1\n"
                "LOG=$2\n"
                "HELPER=$3\n"
                "exec >>/dev/full 2>&1\n"
                ". \"$HELPER\"\n"
                "snapper_alert_on_failure \"candles-sweep\" \"$LOG\"\n"
                "exit 17\n",
                encoding="utf-8",
            )
            probe.chmod(0o755)
            result = subprocess.run(
                ["bash", str(probe), str(root), str(root / "job.log"), str(helper)],
                cwd=root,
                env={"PATH": os.defpath, "HOME": str(root), "LC_ALL": "C"},
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 17, result.stderr)

    def test_log_path_metacharacters_stay_literal(self) -> None:
        """Spaces, dollars, backticks and quotes in the log path are not evaluated."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'a b $NOT_A_VAR `touch sentinel` "quoted"'
            app = root / "app"
            stubs = root / "bin"
            env_file = root / "snapper.env"
            env_file.write_text("DB_URL=postgresql://test@source.invalid/snapper\n", encoding="utf-8")
            _write_stub(stubs / "df", "printf 'Avail\\n  100G\\n'\n")
            _write_stub(
                app / ".venv" / "bin" / "snapper",
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 17\n",
            )
            _write_stub(
                stubs / "mail",
                "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
            )
            env = {
                "PATH": f"{stubs}{os.pathsep}{os.defpath}",
                "HOME": str(root),
                "LC_ALL": "C",
                "SNAPPER_ARCHIVE_ROOT": str(archive),
                "SNAPPER_APP_ROOT": str(app),
                "SNAPPER_ENV_FILE": str(env_file),
                "SNAPPER_DB_HOST_FROM": "source.invalid",
                "SNAPPER_DB_HOST_TO": "target.invalid",
                "SNAPPER_ALERT_EMAIL": "offline@example.invalid",
                "FROM": "2023-01-01",
                "TO": "2026-11-19",
                "MOCK_SNAPPER_CALLS": str(root / "snapper-calls"),
                "MOCK_MAIL_ARGS": str(root / "mail-args"),
                "MOCK_MAIL_BODY": str(root / "mail-body"),
            }

            result = _run(env, root)

            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(list(root.rglob("sentinel")), [])
            logfile = next((archive / "logs").glob("candles-sweep-*.log"))
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            _when, job, exit_code, recorded_log = pending.splitlines()[-1].split(" ", 3)
            self.assertEqual((job, exit_code, recorded_log), ("candles-sweep", "17", str(logfile)))
            self.assertIn("$NOT_A_VAR", recorded_log)
            self.assertIn("`touch sentinel`", recorded_log)
            self.assertIn('"quoted"', recorded_log)
            self.assertIn(" ", recorded_log)
            self.assertEqual(
                (root / "mail-args").read_text(encoding="utf-8").splitlines()[1],
                "Snapper candles-sweep FAILED (exit 17)",
            )

    def test_inverted_range_is_refused_before_it_can_count_as_success(self) -> None:
        """FROM > TO must alert and must not stamp a 28-day success."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n", "exit 0\n")
            env["FROM"] = "2026-11-19"
            env["TO"] = "2023-01-01"
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            fresh = _run(env, root)

            self.assertEqual(fresh.returncode, 1, fresh.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            self.assertFalse((archive / ".candles-sweep.state").exists())
            self.assertEqual(list(archive.glob(".candles-sweep.state.tmp.*")), [])
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            self.assertIn(" candles-sweep 1 ", f" {pending.splitlines()[-1]} ")
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertIn("ABORT: candle sweep range must be ISO dates with FROM <= TO (2026-11-19..2023-01-01)", log)
            self.assertNotIn("last_full_success=", log)

            pinned = (
                "last_full_success=\n"
                "cycle_from=2026-11-19\n"
                "cycle_to=2023-01-01\n"
                "done=1m\n"
            )
            archive.mkdir(parents=True, exist_ok=True)
            (archive / ".candles-sweep.state").write_text(pinned, encoding="utf-8")
            resumed = _run(env, root)
            self.assertEqual(resumed.returncode, 1, resumed.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            self.assertEqual((archive / ".candles-sweep.state").read_text(encoding="utf-8"), pinned)

    def test_empty_pinned_range_is_refused_and_not_recorded(self) -> None:
        """A pin with no dates is not an empty export and not a successful cycle."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n", "exit 0\n")
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            pinned = "last_full_success=\ncycle_from=\ncycle_to=\ndone=1m\n"
            archive.mkdir(parents=True)
            (archive / ".candles-sweep.state").write_text(pinned, encoding="utf-8")

            result = _run(env, root)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            self.assertEqual((archive / ".candles-sweep.state").read_text(encoding="utf-8"), pinned)
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertIn("ABORT: candle sweep range must be ISO dates with FROM <= TO (..)", log)

    def test_equal_endpoints_are_a_valid_one_day_range(self) -> None:
        """FROM == TO is a real day, not an inverted range."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 17\n", "exit 0\n")
            env["FROM"] = "2024-06-01"
            env["TO"] = "2024-06-01"
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            result = _run(env, root)

            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertIn(
                "--from 2024-06-01 --to 2024-06-01",
                (root / "snapper-calls").read_text(encoding="utf-8"),
            )
            state = (archive / ".candles-sweep.state").read_text(encoding="utf-8")
            self.assertIn("cycle_from=2024-06-01\n", state)
            self.assertIn("cycle_to=2024-06-01\n", state)
            self.assertIn("last_full_success=\n", state)

    def test_locked_first_run_skips_without_writing_state(self) -> None:
        """Another holder of .candles.lock on a fresh root is a skip, not a cycle."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = _prepare(root, "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n", "exit 1\n")
            env.pop("SNAPPER_APP_ROOT")
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
            archive.mkdir(parents=True)
            lock = archive / ".candles.lock"
            holder = subprocess.Popen(
                ["flock", str(lock), "sleep", "30"],
                start_new_session=True,
            )
            try:
                acquired = False
                for _ in range(50):
                    probe = subprocess.run(
                        ["flock", "-n", str(lock), "true"],
                        check=False,
                    )
                    if probe.returncode != 0:
                        acquired = True
                        break
                    time.sleep(0.05)
                self.assertTrue(acquired, "lock holder did not acquire .candles.lock")

                result = _run(env, root)
            finally:
                os.killpg(holder.pid, signal.SIGTERM)
                holder.wait(timeout=5)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "snapper-calls").exists())
            self.assertFalse((archive / ".candles-sweep.state").exists())
            self.assertEqual(list(archive.glob(".candles-sweep.state.tmp.*")), [])
            self.assertFalse((archive / "ALERTS.pending").exists())
            log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
            self.assertIn("SKIP: another candle sweep holds the lock", log)

    def test_failed_archive_keeps_its_status_when_the_abort_line_cannot_be_written(self) -> None:
        """A full log must not turn the archive exit 17 into the echo's exit 1."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            library = _compile_abort_enospc(root)
            env = _prepare(
                root,
                "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 17\n",
                "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
            )
            env["FROM"] = "2023-01-01"
            env["TO"] = "2026-11-19"
            env["LD_PRELOAD"] = str(library)
            archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

            result = _run(env, root)

            self.assertEqual(result.returncode, 17, result.stderr)
            logfile = next((archive / "logs").glob("candles-sweep-*.log"))
            log = logfile.read_text(encoding="utf-8")
            self.assertIn("No space left on device", log)
            calls = (root / "snapper-calls").read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                calls,
                [
                    "archive --table candles-audit --closed-only --timeframe 1m "
                    f"--from 2023-01-01 --to 2026-11-19 --output-dir {archive} --purge"
                ],
            )
            pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
            self.assertNotIn("postgresql", pending)
            self.assertNotIn("offline@example.invalid", pending)
            _when, job, exit_code, recorded_log = pending.splitlines()[-1].split(" ", 3)
            self.assertEqual((job, exit_code, recorded_log), ("candles-sweep", "17", str(logfile)))
            self.assertEqual(
                (root / "mail-args").read_text(encoding="utf-8").splitlines()[1],
                "Snapper candles-sweep FAILED (exit 17)",
            )

    def test_set_but_empty_from_or_to_aborts_before_state_write(self) -> None:
        """A blank FROM or TO is not a request for the default range."""
        cases = (
            ("FROM", {"FROM": "", "TO": "2026-11-19"}),
            ("TO", {"FROM": "2023-01-01", "TO": ""}),
        )
        for name, overrides in cases:
            with self.subTest(bound=name):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    env = _prepare(
                        root,
                        "printf called >>\"$MOCK_SNAPPER_CALLS\"\nexit 0\n",
                        "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
                    )
                    env.update(overrides)
                    archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

                    result = _run(env, root)

                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertFalse((root / "snapper-calls").exists())
                    self.assertFalse((archive / ".candles-sweep.state").exists())
                    self.assertEqual(list(archive.glob(".candles-sweep.state.tmp.*")), [])
                    log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
                    self.assertIn(f"ABORT: candle sweep {name} is set but empty", log)
                    pending = (archive / "ALERTS.pending").read_text(encoding="utf-8")
                    self.assertNotIn("postgresql", pending)
                    self.assertNotIn("offline@example.invalid", pending)
                    _when, job, exit_code, _recorded = pending.splitlines()[-1].split(" ", 3)
                    self.assertEqual((job, exit_code), ("candles-sweep", "1"))
                    self.assertIn(
                        "Snapper candles-sweep FAILED (exit 1)",
                        (root / "mail-args").read_text(encoding="utf-8"),
                    )

        with self.subTest(bound="unset"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = _prepare(
                    root,
                    "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 17\n",
                    "exit 0\n",
                )
                env["TO"] = "2026-11-19"
                archive = Path(env["SNAPPER_ARCHIVE_ROOT"])

                result = _run(env, root)

                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertIn(
                    "--from 2023-01-01 --to 2026-11-19",
                    (root / "snapper-calls").read_text(encoding="utf-8"),
                )
                state = (archive / ".candles-sweep.state").read_text(encoding="utf-8")
                self.assertIn("cycle_from=2023-01-01\n", state)

        with self.subTest(bound="resume"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = _prepare(
                    root,
                    "printf '%s\\n' \"$*\" >>\"$MOCK_SNAPPER_CALLS\"\nexit 17\n",
                    "exit 0\n",
                )
                env["FROM"] = ""
                env["TO"] = ""
                archive = Path(env["SNAPPER_ARCHIVE_ROOT"])
                archive.mkdir(parents=True)
                (archive / ".candles-sweep.state").write_text(
                    "last_full_success=\n"
                    "cycle_from=2024-02-02\n"
                    "cycle_to=2024-03-03\n"
                    "done=\n",
                    encoding="utf-8",
                )

                result = _run(env, root)

                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertIn(
                    "--from 2024-02-02 --to 2024-03-03",
                    (root / "snapper-calls").read_text(encoding="utf-8"),
                )
                log = next((archive / "logs").glob("candles-sweep-*.log")).read_text(encoding="utf-8")
                self.assertNotIn("set but empty", log)

    def test_missing_or_unreadable_log_still_mails_and_records_pending(self) -> None:
        """Mail is still attempted when the log cannot be read."""
        helper = SWEEP.parent / "_alert.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stubs = root / "bin"
            mail_args = root / "mail-args"
            mail_body = root / "mail-body"
            _write_stub(
                stubs / "mail",
                "printf '%s\\n' \"$@\" >\"$MOCK_MAIL_ARGS\"\ncat >\"$MOCK_MAIL_BODY\"\nexit 0\n",
            )
            driver = root / "drive.sh"
            driver.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "ROOT=$1\n"
                "LOG=$2\n"
                "HELPER=$3\n"
                ". \"$HELPER\"\n"
                "snapper_alert "
                "\"Snapper candles-sweep FAILED (exit 17)\" "
                "\"$LOG\" '^=== ' candles-sweep 17\n",
                encoding="utf-8",
            )
            driver.chmod(0o755)
            missing = root / "no such" / "candles-sweep.log"
            unreadable = root / "secret.log"
            unreadable.write_text("DB_URL=postgresql://hidden\n", encoding="utf-8")
            unreadable.chmod(0o000)
            env = {
                "PATH": f"{stubs}{os.pathsep}{os.defpath}",
                "HOME": str(root),
                "LC_ALL": "C",
                "SNAPPER_ALERT_EMAIL": "offline@example.invalid",
                "MOCK_MAIL_ARGS": str(mail_args),
                "MOCK_MAIL_BODY": str(mail_body),
            }
            try:
                for label, logfile in (("missing", missing), ("unreadable", unreadable)):
                    with self.subTest(log=label):
                        if mail_args.exists():
                            mail_args.unlink()
                        if mail_body.exists():
                            mail_body.unlink()
                        pending = root / "ALERTS.pending"
                        if pending.exists():
                            pending.unlink()
                        result = subprocess.run(
                            ["bash", str(driver), str(root), str(logfile), str(helper)],
                            cwd=root,
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        body = mail_body.read_text(encoding="utf-8")
                        self.assertIn("job=candles-sweep", body)
                        self.assertIn("rc=17", body)
                        self.assertIn(str(logfile), body)
                        self.assertNotIn("postgresql", body)
                        self.assertNotIn("offline@example.invalid", body)
                        self.assertEqual(
                            mail_args.read_text(encoding="utf-8").splitlines(),
                            ["-s", "Snapper candles-sweep FAILED (exit 17)", "offline@example.invalid"],
                        )
                        recorded = pending.read_text(encoding="utf-8")
                        self.assertNotIn("postgresql", recorded)
                        self.assertNotIn("offline@example.invalid", recorded)
                        _when, job, exit_code, recorded_log = recorded.splitlines()[-1].split(" ", 3)
                        self.assertEqual(
                            (job, exit_code, recorded_log),
                            ("candles-sweep", "17", str(logfile)),
                        )
            finally:
                unreadable.chmod(0o600)
