"""Automated tests for monitor.py.

Run from the project folder with:
    python -m unittest discover -s tests -v

Every test uses temporary files and databases, so real files such as
backup.log and system_health.db are never touched. System metrics are
mocked so results do not depend on the computer running the tests.
"""

import os
import socket
import sqlite3
import json
import csv
import io
import logging
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

# Make monitor.py (in the parent folder) importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import monitor  # noqa: E402

# Keep expected error log messages out of the test output.
logging.disable(logging.CRITICAL)


def make_metrics(cpu=20.0, memory=50.0, disk=50.0, errors=None):
    """Build a fake metrics dictionary like collect_system_metrics returns."""
    return {
        "timestamp": datetime(2026, 10, 11, 23, 15, 42, tzinfo=timezone.utc),
        "hostname": "TEST-SERVER-01",
        "disk_path": "/",
        "cpu_usage": cpu,
        "memory_usage": memory,
        "memory_available": 8 * 1024 ** 3,
        "disk_usage": disk,
        "disk_free": 100 * 1024 ** 3,
        "errors": errors or [],
    }


SUCCESS_BACKUP = {"status": "SUCCESS", "timestamp": datetime(2026, 10, 11, 23, 0), "detail": ""}


class TempDirTestCase(unittest.TestCase):
    """Gives each test its own temporary folder, deleted afterwards."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def locked_folder(self):
        """Return a folder that this account is not allowed to look into."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions and an ordinary account")
        folder = self.tmp / "locked"
        folder.mkdir()
        folder.chmod(0)
        return folder

    def write_log(self, content, mode="w"):
        path = self.tmp / "backup.log"
        if mode == "wb":
            path.write_bytes(content)
        else:
            # Written as bytes so line endings are kept exactly as given.
            path.write_bytes(content.encode("utf-8"))
        return path


class BackupLogTests(TempDirTestCase):

    def test_multiblock_entry_after_invalid_bytes_with_long_blank_tail(self):
        entry = "2026-12-19 08:00:00 SUCCESS " + "caf\u00e9" * 400
        path = self.write_log(b"\xff\r" + entry.encode() + b"\r\n" + b" \t\r\n" * 3000, "wb")
        for size in (1, 7, 4096):
            with self.subTest(size=size):
                self.assertEqual(monitor.read_last_non_empty_line(path, size), entry)

    def test_unicode_whitespace_does_not_hide_the_last_backup(self):
        entry = "2026-10-11 23:00:00 SUCCESS Daily backup"
        path = self.write_log(entry + "\r\n\u00a0\u3000\r\n")
        self.assertEqual(monitor.read_last_non_empty_line(path, block_size=3), entry)
        self.assertEqual(monitor.check_backup_log(path)["status"], "SUCCESS")

    def test_invalid_block_sizes_fail_before_reading(self):
        path = self.write_log("backup")
        for size in (0, -1):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "block_size"):
                monitor.read_last_non_empty_line(path, block_size=size)

    def test_successful_backup_detected(self):
        path = self.write_log(
            "2026-10-10 23:00:00 FAILED Backup interrupted\n"
            "2026-10-11 23:00:00 SUCCESS Daily backup completed\n"
        )
        result = monitor.check_backup_log(path)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["timestamp"], datetime(2026, 10, 11, 23, 0, 0))

    def test_failed_backup_detected(self):
        path = self.write_log(
            "2026-10-11 23:00:00 SUCCESS Daily backup completed\n"
            "2026-10-12 23:00:00 FAILED Backup interrupted\n"
        )
        self.assertEqual(monitor.check_backup_log(path)["status"], "FAILED")

    def test_missing_log(self):
        result = monitor.check_backup_log(self.tmp / "does_not_exist.log")
        self.assertEqual(result["status"], "LOG_MISSING")

    def test_empty_log(self):
        path = self.write_log("")
        self.assertEqual(monitor.check_backup_log(path)["status"], "LOG_EMPTY")

    def test_whitespace_only_log_is_empty(self):
        path = self.write_log("\n   \n\t\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "LOG_EMPTY")

    def test_malformed_input_is_not_copied_to_warnings(self):
        for line in ("private-marker", "bad date FAILED private-marker",
                     "2026-12-19 08:00:00 private-marker"):
            with self.subTest(line=line):
                backup = monitor.check_backup_log(self.write_log(line))
                status, warnings = monitor.evaluate_health(make_metrics(), backup)
                self.assertEqual(status, monitor.STATUS_WARNING)
                self.assertIn("UNKNOWN", warnings[0])
                self.assertNotIn("private-marker", warnings[0])

    def test_malformed_entry_is_unknown(self):
        path = self.write_log("this is not a log entry\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_invalid_timestamp_is_unknown(self):
        path = self.write_log("2026-13-45 99:00:00 SUCCESS Daily backup completed\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_unrecognised_status_is_unknown(self):
        path = self.write_log("2026-10-11 23:00:00 PARTIAL Some files skipped\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_status_word_inside_message_is_not_trusted(self):
        # "SUCCESS" appears only in the message, not in the status field.
        path = self.write_log("2026-10-11 23:00:00 INFO previous SUCCESS was slow\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_lowercase_status_is_unknown(self):
        path = self.write_log("2026-10-11 23:00:00 success Daily backup completed\n")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_trailing_blank_lines_and_windows_line_endings(self):
        path = self.write_log(
            "2026-10-11 23:00:00 FAILED Backup interrupted\r\n"
            "2026-10-12 23:00:00 SUCCESS Daily backup completed\r\n\r\n   \r\n"
        )
        self.assertEqual(monitor.check_backup_log(path)["status"], "SUCCESS")

    def test_large_file_read_in_blocks(self):
        lines = ["2026-10-11 23:00:00 FAILED Backup interrupted"] * 5000
        lines.append("2026-10-12 23:00:00 SUCCESS " + "x" * 300)
        path = self.write_log("\n".join(lines) + "\n")
        # A small block size forces several backwards reads, including a
        # final line longer than one block.
        line = monitor.read_last_non_empty_line(path, block_size=64)
        self.assertTrue(line.startswith("2026-10-12 23:00:00 SUCCESS"))
        self.assertTrue(line.endswith("x" * 300))

    def test_invalid_utf8_is_unknown(self):
        path = self.write_log(b"2026-10-11 23:00:00 SUCCESS \xff\xfe bad bytes\n", mode="wb")
        self.assertEqual(monitor.check_backup_log(path)["status"], "UNKNOWN")

    def test_unreadable_log_is_reported(self):
        path = self.write_log("2026-10-11 23:00:00 SUCCESS ok\n")
        with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
            result = monitor.check_backup_log(path)
        self.assertEqual(result["status"], "LOG_UNREADABLE")
        self.assertIn("denied", result["detail"])

    def test_log_in_a_folder_without_access_is_unreadable_not_missing(self):
        result = monitor.check_backup_log(self.locked_folder() / "backup.log")
        self.assertEqual(result["status"], "LOG_UNREADABLE")


class HealthEvaluationTests(unittest.TestCase):

    def test_normal_status_is_ok(self):
        status, warnings = monitor.evaluate_health(make_metrics(), SUCCESS_BACKUP)
        self.assertEqual(status, "OK")
        self.assertEqual(warnings, [])

    def test_memory_threshold_warning(self):
        status, warnings = monitor.evaluate_health(make_metrics(memory=94.2), SUCCESS_BACKUP)
        self.assertEqual(status, "WARNING")
        self.assertIn("Memory usage is 94.2%, exceeding the 90% threshold.", warnings)

    def test_disk_threshold_warning(self):
        status, warnings = monitor.evaluate_health(make_metrics(disk=91.0), SUCCESS_BACKUP)
        self.assertEqual(status, "WARNING")
        self.assertIn("Disk usage is 91.0%, exceeding the 85% threshold.", warnings)

    def test_values_exactly_at_threshold_do_not_warn(self):
        status, warnings = monitor.evaluate_health(
            make_metrics(memory=90.0, disk=85.0), SUCCESS_BACKUP
        )
        self.assertEqual(status, "OK")
        self.assertEqual(warnings, [])

    def test_values_just_above_threshold_warn(self):
        status, warnings = monitor.evaluate_health(
            make_metrics(memory=90.1, disk=85.1), SUCCESS_BACKUP
        )
        self.assertEqual(status, "WARNING")
        self.assertEqual(len(warnings), 2)

    def test_high_cpu_does_not_warn_in_version_1(self):
        status, _ = monitor.evaluate_health(make_metrics(cpu=100.0), SUCCESS_BACKUP)
        self.assertEqual(status, "OK")

    def test_failed_backup_warns(self):
        backup = {"status": "FAILED", "timestamp": None, "detail": "Backup interrupted"}
        status, warnings = monitor.evaluate_health(make_metrics(), backup)
        self.assertEqual(status, "WARNING")
        self.assertTrue(warnings[0].startswith("Latest backup status is FAILED."))

    def test_non_success_backup_statuses_warn(self):
        for code in ("LOG_MISSING", "LOG_EMPTY", "LOG_UNREADABLE", "UNKNOWN"):
            with self.subTest(code=code):
                backup = {"status": code, "timestamp": None, "detail": ""}
                status, _ = monitor.evaluate_health(make_metrics(), backup)
                self.assertEqual(status, "WARNING")

    def test_missing_metric_is_never_reported_healthy(self):
        status, warnings = monitor.evaluate_health(
            make_metrics(memory=None, disk=None), SUCCESS_BACKUP
        )
        self.assertEqual(status, "WARNING")
        self.assertEqual(len(warnings), 2)

    def test_missing_cpu_is_never_reported_healthy(self):
        status, warnings = monitor.evaluate_health(make_metrics(cpu=None), SUCCESS_BACKUP)
        self.assertEqual(status, "WARNING")
        self.assertIn("CPU usage could not be collected.", warnings)

    def test_custom_thresholds(self):
        status, _ = monitor.evaluate_health(
            make_metrics(disk=75.0), SUCCESS_BACKUP, disk_threshold=70
        )
        self.assertEqual(status, "WARNING")

    def test_future_backup_cannot_pass_the_freshness_check(self):
        now = datetime(2026, 10, 11, 22, 59)
        status, warnings = monitor.evaluate_health(
            make_metrics(), SUCCESS_BACKUP, max_backup_age_hours=24, now=now
        )
        self.assertEqual(status, "WARNING")
        self.assertIn("future", warnings[0])
        self.assertEqual(monitor.evaluate_health(make_metrics(), SUCCESS_BACKUP, now=now)[0], "OK")

    def test_stale_backup_warns_only_when_enabled(self):
        now = datetime(2026, 10, 13, 12, 0)  # 37 hours after the backup
        status, _ = monitor.evaluate_health(make_metrics(), SUCCESS_BACKUP, now=now)
        self.assertEqual(status, "OK")
        status, warnings = monitor.evaluate_health(
            make_metrics(), SUCCESS_BACKUP, max_backup_age_hours=26, now=now
        )
        self.assertEqual(status, "WARNING")
        self.assertIn("37.0 hours old", warnings[0])


class MetricCollectionTests(unittest.TestCase):

    def fake_memory(self):
        return mock.Mock(percent=67.34, available=4 * 1024 ** 3)

    def fake_disk(self):
        return mock.Mock(percent=74.25, free=50 * 1024 ** 3)

    def test_invalid_percentages_become_missing_before_rounding(self):
        with mock.patch.object(monitor.psutil, "cpu_percent", return_value=float("nan")), \
                mock.patch.object(monitor.psutil, "virtual_memory", return_value=mock.Mock(percent=-0.01)), \
                mock.patch.object(monitor.psutil, "disk_usage", return_value=mock.Mock(percent=100.01)):
            metrics = monitor.collect_system_metrics("/")
        for _, key in monitor.RESOURCE_FIELDS:
            self.assertIsNone(metrics[key])
        status, warnings = monitor.evaluate_health(metrics, SUCCESS_BACKUP)
        self.assertEqual(status, monitor.STATUS_WARNING)
        self.assertEqual(len(warnings), 3)

    def test_metrics_collected_and_rounded(self):
        with mock.patch.object(monitor.psutil, "cpu_percent", return_value=22.54) as cpu, \
             mock.patch.object(monitor.psutil, "virtual_memory", return_value=self.fake_memory()), \
             mock.patch.object(monitor.psutil, "disk_usage", return_value=self.fake_disk()):
            metrics = monitor.collect_system_metrics("/", cpu_interval=0.5)
        cpu.assert_called_once_with(interval=0.5)  # a real sampling interval
        self.assertEqual(metrics["cpu_usage"], 22.5)
        self.assertEqual(metrics["memory_usage"], 67.3)
        self.assertEqual(metrics["disk_usage"], 74.2)
        self.assertEqual(metrics["errors"], [])
        self.assertIsNotNone(metrics["timestamp"].tzinfo)

    def test_disk_failure_recorded_and_others_still_collected(self):
        with mock.patch.object(monitor.psutil, "cpu_percent", return_value=10.0), \
             mock.patch.object(monitor.psutil, "virtual_memory", return_value=self.fake_memory()), \
             mock.patch.object(monitor.psutil, "disk_usage",
                               side_effect=OSError("drive not ready")), \
             redirect_stderr(io.StringIO()):
            metrics = monitor.collect_system_metrics("Z:\\", cpu_interval=0.1)
        self.assertIsNone(metrics["disk_usage"])
        self.assertEqual(metrics["memory_usage"], 67.3)
        self.assertEqual(len(metrics["errors"]), 1)
        self.assertIn("drive not ready", metrics["errors"][0])


class DatabaseTests(TempDirTestCase):

    def record(self, overall="OK", warnings=""):
        return {
            "timestamp": "2026-10-11T23:15:42+00:00",
            "hostname": "TEST-SERVER-01",
            "cpu_usage": 22.5,
            "memory_usage": 67.3,
            "disk_usage": 74.2,
            "backup_status": "SUCCESS",
            "overall_status": overall,
            "warning_details": warnings,
        }

    def test_retention_only_prunes_the_current_host(self):
        db = self.tmp / "checks.db"
        monitor.init_database(db)
        for host in ("A", "B", "A", "B"):
            monitor.save_health_check(db, dict(self.record(), hostname=host))
        self.assertEqual(len(monitor.get_recent_checks(db, 10)), 4)
        monitor.save_health_check(db, dict(self.record(), hostname="A"), keep_last=2)
        self.assertEqual([r["id"] for r in monitor.get_recent_checks(db, 10)], [5, 4, 3, 2])
        with self.assertRaises(ValueError):
            monitor.save_health_check(db, self.record(), keep_last=0)

    def test_retention_requires_positive_limit_and_live_mode(self):
        for args in (["--keep-last", "0"], ["--keep-last", "1", "--history", "2"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(args)

    def test_history_reads_never_create_a_missing_database(self):
        db = self.tmp / "checks #1.db"
        with self.assertRaises(sqlite3.OperationalError):
            monitor.get_recent_checks(db, 1)
        self.assertFalse(db.exists())
        monitor.init_database(db)
        self.assertEqual(monitor.get_recent_checks(db, 1), [])

    def test_warning_filter_precedes_the_history_limit(self):
        db = self.tmp / "warnings.db"
        monitor.init_database(db)
        monitor.save_health_check(db, self.record("WARNING", "Disk full"))
        monitor.save_health_check(db, self.record())
        records = monitor.get_recent_checks(db, 1, warnings_only=True)
        self.assertEqual([row["warning_details"] for row in records], ["Disk full"])

    def test_insert_and_retrieve(self):
        db = self.tmp / "test.db"
        monitor.init_database(db)
        monitor.save_health_check(db, self.record())
        monitor.save_health_check(db, self.record("WARNING", "Disk usage is 91.0%"))
        rows = monitor.get_recent_checks(db, 10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["overall_status"], "WARNING")  # newest first
        self.assertEqual(rows[1]["memory_usage"], 67.3)

    def test_history_limit(self):
        db = self.tmp / "test.db"
        monitor.init_database(db)
        for _ in range(5):
            monitor.save_health_check(db, self.record())
        self.assertEqual(len(monitor.get_recent_checks(db, 3)), 3)

    def test_init_is_safe_to_repeat(self):
        db = self.tmp / "test.db"
        monitor.init_database(db)
        monitor.save_health_check(db, self.record())
        monitor.init_database(db)  # must not drop or recreate the table
        self.assertEqual(len(monitor.get_recent_checks(db, 10)), 1)

    def test_parameterised_insert_stores_quotes_safely(self):
        db = self.tmp / "test.db"
        monitor.init_database(db)
        tricky = "x'); DROP TABLE health_checks; --"
        monitor.save_health_check(db, self.record(warnings=tricky))
        self.assertEqual(monitor.get_recent_checks(db, 1)[0]["warning_details"], tricky)

    def test_history_opens_a_database_on_a_windows_network_path(self):
        # What as_uri() returns for \\server\share\health.db. SQLite accepts the
        # server name only as part of the path, after an empty authority.
        db = mock.Mock(**{"resolve.return_value.as_uri.return_value":
                          "file://server/share/health.db"})
        with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError) as connect, \
                self.assertRaises(sqlite3.OperationalError):
            monitor.get_recent_checks(db, 1)
        self.assertEqual(connect.call_args[0][0], "file:////server/share/health.db?mode=ro")


class CommandLineTests(TempDirTestCase):

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = monitor.main(argv)
        return code, out.getvalue()

    def test_diagnostics_rotate_and_close(self):
        args = ["--log-dir", str(self.tmp), "--log-kib", "1", "--log-copies", "1"]
        original = monitor.logger.handlers[:]

        def emit(_):
            for marker in ("first", "second", "third"):
                monitor.logger.handle(logging.makeLogRecord(
                    {"msg": marker + "x" * 750, "levelno": logging.ERROR}))
            return 0

        with mock.patch.object(monitor, "run_monitor", side_effect=emit):
            self.assertEqual(self.run_main(args)[0], 0)
        self.assertEqual(monitor.logger.handlers, original)
        self.assertIn("third", (self.tmp / "monitor.log").read_text())
        self.assertIn("second", (self.tmp / "monitor.log.1").read_text())
        self.assertFalse((self.tmp / "monitor.log.2").exists())

    def test_diagnostic_rotation_protects_inputs_and_database(self):
        path = self.tmp / "monitor.log.1"
        path.write_text("keep")
        for option in ("--database", "--backup-log"):
            args = ["--log-dir", str(self.tmp), option, str(path), "--history", "1"]
            self.assertEqual(self.run_main(args)[0], monitor.EXIT_ERROR)
        self.assertEqual(path.read_text(), "keep")
        self.assertFalse((self.tmp / "monitor.log").exists())

    def test_invalid_history_value_rejected(self):
        for bad in ("0", "-5", "abc", "5000"):
            with self.subTest(value=bad), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    monitor.parse_arguments(["--history", bad])
                self.assertEqual(ctx.exception.code, 2)

    def test_invalid_disk_path_rejected(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            monitor.parse_arguments(["--disk-path", str(self.tmp / "missing")])
        self.assertEqual(ctx.exception.code, 2)

    def test_disk_path_without_access_is_rejected(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            monitor.parse_arguments(["--disk-path", str(self.locked_folder() / "data")])
        self.assertEqual(ctx.exception.code, 2)

    def test_history_without_access_to_the_database_is_an_error(self):
        db = self.locked_folder() / "health.db"
        code, output = self.run_main(["--database", str(db), "--history", "3"])
        self.assertEqual(code, monitor.EXIT_ERROR)
        self.assertIn("Could not read monitoring history", output)

    def test_text_the_output_cannot_show_does_not_lose_the_check(self):
        # Windows gives redirected output an old code page such as cp1252.
        db = self.tmp / "health.db"
        run = subprocess.run(
            [sys.executable, monitor.__file__, "--cpu-interval", "0.1", "--database", str(db),
             "--backup-log", str(self.tmp / "Wait\u0101kere.log")],
            env=dict(os.environ, PYTHONIOENCODING="cp1252"), capture_output=True, timeout=60)
        self.assertIn(b"Monitoring record saved successfully.", run.stdout, run.stderr)
        self.assertEqual(monitor.get_recent_checks(db, 1)[0]["backup_status"], "LOG_MISSING")

    def test_script_runs_in_idle(self):
        # IDLE replaces stdout with an object that, like StringIO, has no reconfigure().
        argv = [monitor.__file__, "--history", "1", "--database", str(self.tmp / "none.db")]
        with mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output, \
                self.assertRaises(SystemExit) as ctx:
            runpy.run_path(monitor.__file__, run_name="__main__")
        self.assertEqual(ctx.exception.code, monitor.EXIT_OK)
        self.assertIn("No monitoring records found", output.getvalue())

    def test_full_run_ok_then_warning_then_history(self):
        db = self.tmp / "health.db"
        log = self.write_log("2026-10-11 23:00:00 SUCCESS Daily backup completed\n")
        args = ["--database", str(db), "--backup-log", str(log), "--disk-path", str(self.tmp)]

        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics()):
            code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("Overall Health : OK", output)
        self.assertIn("Monitoring record saved successfully.", output)

        self.write_log("2026-10-12 23:00:00 FAILED Backup interrupted\n")
        with mock.patch.object(monitor, "collect_system_metrics",
                               return_value=make_metrics(memory=94.2)):
            code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertIn("WARNING: Memory usage is 94.2%, exceeding the 90% threshold.", output)
        self.assertIn("WARNING: Latest backup status is FAILED.", output)

        code, output = self.run_main(["--database", str(db), "--history", "5"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("FAILED", output)
        self.assertEqual(len(monitor.get_recent_checks(db, 10)), 2)

    def test_database_failure_returns_error_code(self):
        log = self.write_log("2026-10-11 23:00:00 SUCCESS ok\n")
        bad_db = self.tmp / "no_such_folder" / "health.db"
        args = ["--database", str(bad_db), "--backup-log", str(log), "--disk-path", str(self.tmp)]
        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics()):
            code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_ERROR)
        self.assertIn("could NOT be saved", output)

    def test_cpu_collection_failure_gives_warning_exit_code(self):
        # Regression test (v1.0.1): a CPU collection error used to be printed
        # as a warning while the run was still saved and exited as OK.
        db = self.tmp / "health.db"
        log = self.write_log("2026-10-11 23:00:00 SUCCESS ok\n")
        args = ["--database", str(db), "--backup-log", str(log), "--disk-path", str(self.tmp)]
        with mock.patch.object(monitor.psutil, "cpu_percent", side_effect=OSError("sensor gone")), \
             mock.patch.object(monitor.psutil, "virtual_memory",
                               return_value=mock.Mock(percent=50.0, available=4 * 1024 ** 3)), \
             mock.patch.object(monitor.psutil, "disk_usage",
                               return_value=mock.Mock(percent=50.0, free=50 * 1024 ** 3)):
            code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertIn("Overall Health : WARNING", output)
        self.assertEqual(monitor.get_recent_checks(db, 1)[0]["overall_status"], "WARNING")

    def test_missing_psutil_returns_error_code(self):
        with mock.patch.object(monitor, "psutil", None):
            code, _ = self.run_main(["--disk-path", str(self.tmp)])
        self.assertEqual(code, monitor.EXIT_ERROR)

    def test_cpu_limit_is_optional_and_only_warns_above_threshold(self):
        db = self.tmp / "cpu.db"
        log = self.write_log("2026-10-11 23:00:00 SUCCESS")
        args = ["--database", str(db), "--backup-log", str(log), "--disk-path", str(self.tmp)]
        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics(cpu=87)):
            self.assertEqual(self.run_main(args)[0], monitor.EXIT_OK)
            self.assertEqual(self.run_main(args + ["--cpu-threshold", "87"])[0], monitor.EXIT_OK)
            code, output = self.run_main(args + ["--cpu-threshold", "86"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertIn("CPU usage is 87.0%", output)
        self.assertEqual(monitor.get_recent_checks(db, 1)[0]["overall_status"], "WARNING")

    def test_live_json_matches_saved_warning_and_exit_code(self):
        db = self.tmp / "live.db"
        log = self.write_log("2026-10-11 23:00:00 FAILED")
        args = ["--json", "--disk-path", str(self.tmp), "--database", str(db),
                "--backup-log", str(log)]
        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics()):
            code, output = self.run_main(args)
            failed, failed_output = self.run_main(args + ["--database", str(self.tmp)])
        self.assertEqual(code, monitor.EXIT_WARNING)
        saved = monitor.get_recent_checks(db, 1)[0]
        saved.pop("id")
        self.assertEqual(json.loads(output), saved)
        self.assertEqual((failed, failed_output), (monitor.EXIT_ERROR, ""))

    def test_hostname_filter_combines_with_warnings_before_limiting(self):
        db = self.tmp / "hosts.db"
        monitor.init_database(db)
        record = DatabaseTests().record("WARNING", "Backup missing")
        host = "alpha' OR 1=1 --"
        monitor.save_health_check(db, dict(record, hostname=host))
        monitor.save_health_check(db, dict(record, hostname=host, overall_status="OK"))
        monitor.save_health_check(db, record)
        code, output = self.run_main(["--database", str(db), "--history", "1",
                                      "--hostname", host, "--warnings-only", "--json"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertEqual([row["id"] for row in json.loads(output)], [1])

    def test_json_history_is_parseable_when_empty_and_filtered(self):
        db = self.tmp / "history.db"
        args = ["--database", str(db), "--history", "2", "--json"]
        self.assertEqual(json.loads(self.run_main(args)[1]), [])
        monitor.init_database(db)
        record = DatabaseTests().record("WARNING", "First line\nSecond line")
        monitor.save_health_check(db, record)
        code, output = self.run_main(args + ["--warnings-only"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertEqual(json.loads(output), [dict(record, id=1)])

    def test_html_report_filters_and_escapes_stored_text(self):
        db = self.tmp / "checks.db"
        report = self.tmp / "report.html"
        monitor.init_database(db)
        host = "<web>&" + chr(233)
        row = dict(DatabaseTests().record("WARNING", "<script>alert(1)</script>"),
                   hostname=host, cpu_usage=None)
        monitor.save_health_check(db, dict(row, warning_details="old"))
        monitor.save_health_check(db, row)
        monitor.save_health_check(db, dict(row, hostname="other"))
        monitor.save_health_check(db, dict(row, overall_status="OK"))
        args = ["--database", str(db), "--history", "1", "--hostname", host,
                "--warnings-only", "--html", str(report)]
        self.assertEqual(self.run_main(args), (monitor.EXIT_OK, ""))
        text = report.read_text(encoding="utf-8")
        self.assertIn("Checks: 1 &middot; Warnings: 1", text)
        self.assertIn("&lt;web&gt;&amp;" + chr(233), text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertNotIn("<script>", text)
        self.assertIn("<td>N/A</td>", text)
        self.assertIn("<td>67.3%</td>", text)

    def test_empty_report_does_not_create_database_or_replace_files(self):
        db = self.tmp / "missing.db"
        report = self.tmp / "report.html"
        args = ["--database", str(db), "--history", "10", "--html", str(report)]
        self.assertEqual(self.run_main(args)[0], monitor.EXIT_OK)
        self.assertIn("No matching checks", report.read_text(encoding="utf-8"))
        self.assertFalse(db.exists())
        report.write_text("keep me")
        self.assertEqual(self.run_main(args)[0], monitor.EXIT_ERROR)
        self.assertEqual(report.read_text(), "keep me")

    def test_html_requires_history_and_a_separate_report(self):
        for extra in ([], ["--history", "1", "--json"], ["--history", "1", "--summary"],
                      ["--history", "1", "--csv"], ["--history", "1", "--database", "out.html"]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(["--html", "out.html", *extra])

    def test_unreadable_database_does_not_create_report(self):
        db = self.tmp / "invalid.db"
        db.write_text("not a database")
        report = self.tmp / "report.html"
        args = ["--database", str(db), "--history", "10", "--html", str(report)]
        self.assertEqual(self.run_main(args), (monitor.EXIT_ERROR, ""))
        self.assertFalse(report.exists())

    def test_invalid_saved_metrics_are_null_in_json(self):
        db = self.tmp / "checks.db"
        monitor.init_database(db)
        row = dict(DatabaseTests().record(), cpu_usage=float("inf"), disk_usage="bad", memory_usage=0)
        monitor.save_health_check(db, row)
        code, output = self.run_main(["--database", str(db), "--history", "1", "--json"])
        self.assertEqual(code, monitor.EXIT_OK)
        record = json.loads(output)[0]
        self.assertIsNone(record["cpu_usage"])
        self.assertIsNone(record["disk_usage"])
        self.assertEqual(record["memory_usage"], 0)

    def test_history_filters_backup_status_before_limit(self):
        db = self.tmp / "history.db"
        monitor.init_database(db)
        row = dict(DatabaseTests().record("WARNING"), hostname="web", backup_status="FAILED")
        monitor.save_health_check(db, row)
        monitor.save_health_check(db, dict(row, hostname="other"))
        monitor.save_health_check(db, dict(row, backup_status="SUCCESS"))
        args = ["--database", str(db), "--history", "1", "--backup-status", "failed",
                "--hostname", "web", "--warnings-only"]
        code, output = self.run_main(args + ["--json"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertEqual(json.loads(output), [dict(row, id=1)])
        self.assertIn("Checks: 1", self.run_main(args + ["--summary"])[1])

    def test_backup_filter_requires_history_and_a_known_status(self):
        for args in (["--backup-status", "FAILED"], ["--history", "1", "--backup-status", "OK"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(args)

    def test_utc_date_range_filters_before_limit(self):
        db = self.tmp / "checks.db"
        monitor.init_database(db)
        for stamp in ("2024-02-28T23:59:59Z", "2024-02-29T00:00:00Z",
                      "2024-03-01T00:59:59+01:00", "2024-03-01T00:00:00Z"):
            monitor.save_health_check(db, dict(DatabaseTests().record(), timestamp=stamp))
        args = ["--database", str(db), "--history", "2", "--json",
                "--since", "2024-02-29", "--until", "2024-02-29"]
        self.assertEqual([r["id"] for r in json.loads(self.run_main(args)[1])], [3, 2])
        self.assertEqual([r["id"] for r in json.loads(self.run_main(args[:-2])[1])], [4, 3])

    def test_invalid_history_ranges(self):
        for args in (["--since", "2024-01-01"], ["--history", "2", "--until", "2025-02-29"],
                     ["--history", "2", "--since", "2024-02-01", "--until", "2024-01-01"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(args)

    def test_trend_json_handles_short_history_and_missing_readings(self):
        db = self.tmp / "history.db"
        args = ["--database", str(db), "--trend-json", "--history", "1"]
        self.assertEqual(json.loads(self.run_main(args)[1]),
                         {"window_size": 1, "matched": 0, "metrics": {}})
        monitor.init_database(db)
        for cpu in (40, 10):
            monitor.save_health_check(db, dict(DatabaseTests().record(), cpu_usage=cpu, disk_usage=None))
        code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_OK)
        metrics = json.loads(output)["metrics"]
        self.assertEqual(metrics["cpu_usage"]["change_points"], -30)
        self.assertIsNone(metrics["disk_usage"]["change_points"])
        self.assertEqual(metrics["disk_usage"]["latest_count"], 0)

    def test_trend_uses_adjacent_filtered_groups_and_ignores_missing_values(self):
        db = self.tmp / "history.db"
        monitor.init_database(db)
        for cpu in (99, 0, 20, None, 30):
            row = dict(DatabaseTests().record(), hostname="web", cpu_usage=cpu, disk_usage=None)
            monitor.save_health_check(db, row)
        monitor.save_health_check(db, dict(row, hostname="other", cpu_usage=100))
        args = ["--database", str(db), "--history", "2", "--trend", "--hostname", "web"]
        code, text = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("CPU: 10.0% -> 30.0% (+20.0 percentage points, readings 2 -> 1)", text)
        self.assertIn("Disk: N/A -> N/A (N/A", text)
        self.assertIn("Need 4 matching checks", self.run_main(args[:-1] + ["other"])[1])

    def test_trend_requires_history_and_excludes_json(self):
        for args in (["--trend"], ["--trend", "--history", "1", "--json"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(args)

    def test_summary_p95_uses_nearest_rank_and_skips_missing_readings(self):
        db = self.tmp / "checks.db"
        monitor.init_database(db)
        for cpu in [None, 100, *range(19)]:
            row = dict(DatabaseTests().record(), cpu_usage=cpu, disk_usage=None)
            monitor.save_health_check(db, row)
        code, text = self.run_main(["--database", str(db), "--history", "21", "--summary"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("peak 100.0% (20 readings) | P95: 18.0%", text)
        self.assertIn("0 readings) | P95: N/A", text)

    def test_summary_uses_filtered_window_and_ignores_missing_metrics(self):
        db = self.tmp / "checks.db"
        monitor.init_database(db)
        row = dict(DatabaseTests().record("WARNING"), hostname="web", disk_usage=None)
        for cpu, memory in [(99, 99), (0, 20), (50, None)]:
            monitor.save_health_check(db, dict(row, cpu_usage=cpu, memory_usage=memory))
        monitor.save_health_check(db, dict(row, hostname="other"))
        monitor.save_health_check(db, dict(row, overall_status="OK"))
        code, text = self.run_main(["--database", str(db), "--history", "2", "--summary",
                                    "--hostname", "web", "--warnings-only"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("Checks: 2 | Warnings: 2", text)
        self.assertIn("CPU: average 25.0%, peak 50.0% (2 readings)", text)
        self.assertIn("Memory: average 20.0%, peak 20.0% (1 reading)", text)
        self.assertIn("Disk: average N/A, peak N/A (0 readings)", text)

    def test_summary_compares_valid_samples_to_current_limits(self):
        db = self.tmp / "limits.db"
        monitor.init_database(db)
        for cpu in (None, 50, 51):
            monitor.save_health_check(db, dict(DatabaseTests().record("OK"), cpu_usage=cpu))
        code, text = self.run_main(["--database", str(db), "--history", "3",
                                    "--summary", "--cpu-threshold", "50"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("Above current 50%: 1/2", text)

    def test_summary_warning_rates_use_each_hosts_selected_checks(self):
        db = self.tmp / "hosts.db"
        monitor.init_database(db)
        for host, status in [("api", "OK"), ("web", "OK"), ("web", "WARNING"), ("api", "WARNING")]:
            monitor.save_health_check(db, dict(DatabaseTests().record(status), hostname=host))
        code, text = self.run_main(["--database", str(db), "--history", "3", "--summary"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("Host 'api': 1/1 warnings (100.0%)", text)
        self.assertIn("Host 'web': 1/2 warnings (50.0%)", text)

    def test_missing_counts_include_unavailable_but_not_zero(self):
        db = self.tmp / "missing.db"
        monitor.init_database(db)
        for cpu in (0, None):
            monitor.save_health_check(db, dict(DatabaseTests().record("OK"), cpu_usage=cpu))
        code, text = self.run_main(["--database", str(db), "--history", "2", "--summary"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertRegex(text, r"CPU: .*Missing: 1/2")

    def test_summary_freshness_uses_newest_aware_timestamp_per_host(self):
        now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        rows = [{"hostname": host, "timestamp": stamp} for host, stamp in [
            ("api", "2026-01-01T11:00:00+00:00"), ("api", "2026-01-01T08:00:00+00:00"),
            ("db", "2026-01-01T10:59:59+00:00"), ("bad", "broken"),
            ("future", "2026-01-01T13:00:00+00:00")]]
        self.assertEqual(monitor.sample_freshness(rows, 1, now), {
            "api": "Fresh", "db": "Stale", "bad": "Unknown", "future": "Future timestamp"})
        db = self.tmp / "age.db"
        monitor.init_database(db)
        monitor.save_health_check(db, dict(DatabaseTests().record(), timestamp="2000-01-01T00:00:00+00:00"))
        code, text = self.run_main(["--database", str(db), "--history", "1",
                                    "--summary", "--max-check-age-hours", "1"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn(": Stale", text)

    def test_disk_migration_keeps_old_rows_and_blocks_mixed_forecasts(self):
        import sqlite3
        from contextlib import closing

        db = self.tmp / "legacy.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(monitor.CREATE_TABLE_SQL)
        monitor.init_database(db)
        monitor.init_database(db)
        row = DatabaseTests().record()
        monitor.save_health_check(db, row)
        monitor.save_health_check(db, dict(row, disk_path="/data"))
        rows = monitor.get_recent_checks(db, 2)
        self.assertEqual(rows[0]["disk_path"], "/data")
        self.assertNotIn("disk_path", rows[1])
        self.assertIn("mixed", monitor.disk_forecast(rows))
        rows[1]["disk_path"] = "/other"
        self.assertIn("mixed", monitor.disk_forecast(rows))

    def test_disk_forecast_requires_single_host_and_valid_growth(self):
        db = self.tmp / "forecast.db"
        monitor.init_database(db)
        rows = []
        for day, usage in enumerate((70, None, 80), 1):
            row = dict(DatabaseTests().record(), hostname="web", disk_usage=usage,
                       timestamp=f"2026-01-0{day}T00:00:00+00:00")
            monitor.save_health_check(db, row)
            rows.append(row)
        args = ["--history", "3", "--summary", "--forecast-same-disk"]
        with self.assertRaises(SystemExit):
            monitor.parse_arguments(args)
        code, text = self.run_main(["--database", str(db), "--hostname", "web", *args])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("4.00 days from last reading", text)
        self.assertIn("duplicate", monitor.disk_forecast([rows[0], rows[0]]))
        rows[-1]["disk_usage"] = 60
        self.assertEqual(monitor.disk_forecast(rows), "No net growth")
        self.assertIn("Unavailable", monitor.disk_forecast(rows[:2]))

    def test_json_summary_filters_missing_and_optional_metrics(self):
        db = self.tmp / "summary.db"
        args = ["--database", str(db), "--history", "5", "--summary-json", "--hostname", "web",
                "--max-check-age-hours", "2", "--forecast-same-disk"]
        self.assertEqual(json.loads(self.run_main(args)[1])["checks"], 0)
        monitor.init_database(db)
        for host in ("web", "other"):
            monitor.save_health_check(db, dict(DatabaseTests().record("WARNING"),
                                               hostname=host, disk_usage=None))
        code, text = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_OK)
        report = json.loads(text)
        self.assertEqual(report["checks"], 1)
        self.assertEqual(report["hosts"]["web"]["warning_rate"], 1)
        self.assertEqual(report["resources"]["disk_usage"]["missing"], 1)
        self.assertIsNone(report["resources"]["disk_usage"]["average"])
        self.assertIn("web", report["freshness"])
        self.assertIn("Unavailable", report["disk_forecast"])

    def test_empty_summary_is_read_only(self):
        db = self.tmp / "missing.db"
        code, text = self.run_main(["--database", str(db), "--history", "5", "--summary"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("Checks: 0 | Warnings: 0", text)
        self.assertFalse(db.exists())

    def test_summary_requires_history_and_excludes_exports(self):
        for extra in ([], ["--history", "1", "--csv"], ["--history", "1", "--json"]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(["--summary", *extra])

    def test_csv_history_quotes_multiline_details_and_protects_formula_cells(self):
        db = self.tmp / "csv.db"
        args = ["--history", "5", "--database", str(db), "--csv"]
        self.assertIn("hostname", self.run_main(args)[1])
        monitor.init_database(db)
        record = DatabaseTests().record("WARNING", "Disk, low\nCheck space")
        monitor.save_health_check(db, dict(record, hostname=" =1+1"))
        code, output = self.run_main(args)
        self.assertEqual(code, monitor.EXIT_OK)
        row, = csv.DictReader(io.StringIO(output))
        self.assertEqual(row["hostname"], "' =1+1")
        self.assertEqual(row["warning_details"], record["warning_details"])

    def run_service(self, extra):
        args = ["--database", str(self.tmp / "service.db"), "--disk-path", str(self.tmp)]
        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics()), \
                mock.patch.object(monitor, "check_backup_log", return_value=SUCCESS_BACKUP):
            return self.run_main(args + extra)

    def test_maintenance_skips_only_http_and_resumes_at_end(self):
        args = ["--http-health", "https://example.org", "--json", "--http-maintenance"]
        with mock.patch.object(monitor, "check_http", return_value="204") as probe:
            paused = json.loads(self.run_service(args + ["23:15-01:00"])[1])
            self.assertEqual(paused["http_skipped"], "maintenance")
            self.assertIn("backup_status", paused)
            self.assertNotIn("http_status", paused)
            probe.assert_not_called()
            active = json.loads(self.run_service(args + ["20:00-23:15"])[1])
            self.assertEqual(active["http_status"], "204")
            probe.assert_called_once()
        midnight = make_metrics()["timestamp"].replace(hour=0)
        self.assertTrue(monitor.maintenance_active("23:15-01:00", midnight))

    def test_endpoint_aliases_separate_services_without_storing_urls(self):
        with mock.patch.object(monitor, "check_http", side_effect=["204", "503", "200"]):
            for label in ["api", "web", "api"]:
                self.run_service(["--http-health", "https://example.org/private/" + label,
                                  "--http-label", label, "--json"])
        db = self.tmp / "service.db"
        summary = self.run_main(["--database", str(db), "--history", "10", "--summary-json"])[1]
        endpoints = json.loads(summary)["http_endpoints"]
        self.assertEqual(next(iter(endpoints["api"].values()))["checks"], 2)
        self.assertEqual(next(iter(endpoints["web"].values()))["percent"], 0)
        self.assertNotIn(b"/private/", db.read_bytes())

    def test_sampled_uptime_excludes_legacy_rows_and_groups_hosts(self):
        db = self.tmp / "uptime.db"
        monitor.init_database(db)
        for host, status in [("api", None), ("api", "204"), ("api", "unavailable"),
                             ("api", "302"), ("web", "200")]:
            monitor.save_health_check(db, dict(DatabaseTests().record(), hostname=host, http_status=status))
        args = ["--database", str(db), "--history", "10"]
        data = json.loads(self.run_main(args + ["--summary-json"])[1])
        self.assertEqual(data["http_uptime"]["api"], {"successful": 1, "checks": 3, "percent": 33.33})
        self.assertEqual(data["http_uptime"]["web"]["percent"], 100)
        self.assertIn("33.33% (1/3 checks)", self.run_main(args + ["--summary", "--hostname", "api"])[1])

    def test_corrupt_http_samples_do_not_break_json_or_distort_uptime(self):
        db = self.tmp / "invalid-http.db"
        monitor.init_database(db)
        for status in ("200", "unavailable", "999", "\u00b2", b"200"):
            monitor.save_health_check(db, dict(DatabaseTests().record(), hostname="api",
                                               http_status=status, http_elapsed_ms=float("inf")))
        args = ["--database", str(db), "--history", "10"]
        output = self.run_main(args + ["--json"])[1]
        self.assertNotIn("Infinity", output)
        self.assertEqual(len(json.loads(output)), 5)
        report = json.loads(self.run_main(args + ["--summary-json"])[1])
        self.assertEqual(report["http_uptime"]["api"]["percent"], 50)
        self.assertEqual(report["http_latency"], {})

    def test_http_p95_uses_nearest_rank_without_failed_connections(self):
        rows = [dict(hostname="web", http_status="204", http_elapsed_ms=n) for n in range(20, 0, -1)]
        rows.append(dict(hostname="web", http_status="unavailable", http_elapsed_ms=5000))
        self.assertEqual(monitor.http_latency(rows)["web"]["p95_ms"], 19)

    def test_minimum_uptime_distinguishes_missing_equal_and_below(self):
        db = self.tmp / "threshold.db"
        args = ["--database", str(db), "--history", "10", "--summary-json", "--min-uptime"]
        code, output = self.run_main(args + ["99"])
        self.assertEqual(code, monitor.EXIT_ERROR)
        self.assertFalse(json.loads(output)["uptime_target"]["has_samples"])
        monitor.init_database(db)
        for status in ["200", "503"]:
            monitor.save_health_check(db, dict(DatabaseTests().record(), hostname="h",
                                               http_label="api", http_status=status))
        self.assertEqual(self.run_main(args + ["50"])[0], monitor.EXIT_OK)
        code, output = self.run_main(args + ["50.001"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(json.loads(output)["uptime_target"]["below_target"],
                         [{"endpoint": "api", "hostname": "h"}])

    def test_endpoint_csv_preserves_missing_times_and_guards_formulas(self):
        db = self.tmp / "report.db"
        monitor.init_database(db)
        for label, status, ms in [("api", "200", 25), ("web", "unavailable", None)]:
            monitor.save_health_check(db, dict(DatabaseTests().record(), hostname="=host",
                                               http_label=label, http_status=status, http_elapsed_ms=ms))
        output = self.run_main(["--database", str(db), "--history", "10", "--endpoint-csv"])[1]
        api, web = list(csv.DictReader(io.StringIO(output)))
        self.assertEqual((api["hostname"], float(api["p95_ms"])), ("'=host", 25))
        self.assertEqual((web["responses"], web["average_ms"]), ("0", ""))

    def test_alias_latency_is_scoped_to_endpoint_and_host(self):
        rows = [dict(hostname=host, http_label=label, http_status=status, http_elapsed_ms=ms)
                for host, label, status, ms in [
                    ("a", "api", "200", 10), ("a", "api", "503", 20),
                    ("a", "api", "unavailable", 900), ("b", "api", "200", 50),
                    ("a", "web", "unavailable", 500), ("a", None, "200", 100)]]
        endpoints = monitor.endpoint_uptime(rows)
        self.assertEqual(endpoints["api"]["a"]["latency"],
                         {"average_ms": 15, "p95_ms": 20, "peak_ms": 20, "responses": 2})
        self.assertEqual(endpoints["api"]["b"]["latency"]["average_ms"], 50)
        self.assertNotIn("latency", endpoints["web"]["a"])
        self.assertNotIn(None, endpoints)

    def test_latency_summary_counts_only_responses_and_separates_hosts(self):
        db = self.tmp / "latency.db"
        monitor.init_database(db)
        for host, status, elapsed in [("app", "200", 0), ("app", "503", 51),
                                      ("app", "unavailable", 5000), ("api", "204", 10)]:
            monitor.save_health_check(db, dict(DatabaseTests().record(), hostname=host,
                                               http_status=status, http_elapsed_ms=elapsed))
        args = ["--database", str(db), "--history", "10"]
        times = json.loads(self.run_main(args + ["--summary-json"])[1])["http_latency"]
        self.assertEqual(times["app"], {"responses": 2, "average_ms": 25.5, "peak_ms": 51, "p95_ms": 51})
        self.assertEqual(times["api"]["average_ms"], 10)
        self.assertIn("average 25.50 ms, peak 51.00 ms", self.run_main(args + ["--summary"])[1])

    def test_http_warning_is_opt_in_and_strictly_above_limit(self):
        for extra, expected in [([], 0), (["--http-warn-ms", "125"], 0), (["--http-warn-ms", "124"], 1)]:
            with mock.patch.object(monitor, "check_http", return_value="204"), \
                    mock.patch("monitor.time.perf_counter", side_effect=[1, 1.125]):
                code, output = self.run_service(["--http-health", "https://example.org/", "--json", *extra])
            self.assertEqual(code, expected)
            self.assertEqual("HTTP response took" in json.loads(output)["warning_details"], bool(expected))
        self.assertIn("125.00 ms", monitor.get_recent_checks(self.tmp / "service.db", 1)[0]["warning_details"])

    def test_http_elapsed_time_is_saved_without_the_url(self):
        with mock.patch.object(monitor, "check_http", return_value="503"), \
                mock.patch("monitor.time.perf_counter", side_effect=[2, 2.125]):
            code, output = self.run_service(["--http-health", "https://example.org/private", "--json"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(json.loads(output)["http_elapsed_ms"], 125)
        row = monitor.get_recent_checks(self.tmp / "service.db", 1)[0]
        self.assertEqual((row["http_status"], row["http_elapsed_ms"]), ("503", 125))
        self.assertNotIn("private", str(row))

    def test_http_timeout_reaches_connection_and_requires_live_url(self):
        for scheme, client, flags, seconds in [
            ("http", "HTTPConnection", [], 5.0),
            ("https", "HTTPSConnection", ["--http-timeout", "0.25"], 0.25),
        ]:
            with mock.patch.object(monitor.http.client, client, side_effect=socket.timeout) as connect:
                code, _ = self.run_service(["--http-health", scheme + "://example.org/", *flags])
            connect.assert_called_once_with("example.org", None, timeout=seconds)
            self.assertEqual(code, monitor.EXIT_WARNING)
        for flags in [[], ["--http-health", "https://example.org/", "--http-timeout", "31"]]:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(["--http-timeout", "2", *flags])

    def test_http_health_uses_get_and_refuses_redirects(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204 if self.path == "/health" else 302)
                self.send_header("Location", "/health")
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                for path, status, expected in [("/health", "204", 0), ("/private", "302", 1)]:
                    url = f"http://127.0.0.1:{server.server_port}{path}"
                    code, output = self.run_service(["--http-health", url, "--json"])
                    self.assertEqual(code, expected)
                    self.assertEqual(json.loads(output)["http_status"], status)
                    self.assertNotIn(url, output)
            finally:
                server.shutdown()
                worker.join()

    def test_http_health_rejects_credentials_and_handles_connection_errors(self):
        with self.assertRaises(SystemExit):
            monitor.parse_arguments(["--http-health", "https://user@example.org/"])
        with mock.patch("monitor.http.client.HTTPSConnection.request", side_effect=OSError):
            code, output = self.run_service(["--http-health", "https://example.org/", "--json"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(json.loads(output)["http_status"], "unavailable")

    def test_tcp_connects_and_closes_without_sending_data(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(3)
            port = listener.getsockname()[1]
            code, output = self.run_service(["--tcp", "127.0.0.1", str(port), "--json"])
            self.assertEqual(code, monitor.EXIT_OK)
            self.assertEqual(json.loads(output)["tcp"],
                             {"address": "127.0.0.1", "port": port, "status": "connected"})
            client, _ = listener.accept()
            with client:
                client.settimeout(3)
                self.assertEqual(client.recv(1), b"")

    def test_tcp_timeout_is_a_persisted_warning(self):
        with mock.patch.object(socket, "create_connection", side_effect=TimeoutError) as connect:
            code, output = self.run_service(["--tcp", "::1", "8080", "--tcp-timeout", "0.5", "--json"])
        connect.assert_called_once_with(("::1", 8080), timeout=0.5)
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(json.loads(output)["tcp"]["status"], "timed out")
        saved = monitor.get_recent_checks(self.tmp / "service.db", 1, warnings_only=True)
        self.assertEqual(saved[0]["warning_details"], "TCP service [::1]:8080: timed out.")

    def test_socket_timeout_counts_as_a_timeout(self):
        # Before Python 3.10, socket.timeout was not a TimeoutError.
        with mock.patch.object(socket, "create_connection", side_effect=socket.timeout):
            self.assertEqual(monitor.check_tcp(("127.0.0.1", 80), 0.5), "timed out")

    def test_tcp_failure_does_not_stop_repeated_checks(self):
        with mock.patch.object(socket, "create_connection",
                               side_effect=[ConnectionRefusedError, OSError]) as connect, \
                mock.patch.object(monitor.time, "sleep"):
            code, output = self.run_service(["--tcp", "127.0.0.1", "80", "--interval", "1", "--count", "2"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(connect.call_count, 2)
        connect.assert_called_with(("127.0.0.1", 80), timeout=2.0)
        self.assertIn("connection refused", output)
        self.assertIn("unreachable", output)

    def test_http_alert_rearms_after_success_and_preserves_each_failure(self):
        outcomes = ["503", "unavailable", "302", "204", "404", "500"]
        with mock.patch.object(monitor, "check_http", side_effect=outcomes), \
                mock.patch.object(monitor.time, "sleep"), mock.patch.object(monitor.logger, "warning") as log:
            code, output = self.run_service(["--http-health", "https://example.org/private", "--interval", "1",
                                             "--count", "6", "--http-alert-after", "2", "--json"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(log.call_args_list, [mock.call("HTTP alert after %d consecutive failures", 2)] * 2)
        self.assertEqual([json.loads(line)["http_status"] for line in output.splitlines()], outcomes)
        self.assertEqual(len(monitor.get_recent_checks(self.tmp / "service.db", 6, warnings_only=True)), 5)

    def test_http_alert_requires_repeated_http_checks(self):
        for flags in (["--interval", "1"], ["--http-health", "https://example.org/"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments([*flags, "--http-alert-after", "2"])

    def test_tcp_alert_once_per_streak_and_rearm_on_recovery(self):
        outcomes = ["timed out"] * 3 + ["connected", "unreachable", "connection refused"]
        with mock.patch.object(monitor, "check_tcp", side_effect=outcomes), \
                mock.patch.object(monitor.time, "sleep"), mock.patch.object(monitor.logger, "warning") as log:
            code, output = self.run_service(["--tcp", "127.0.0.1", "80", "--interval", "1",
                                             "--count", "6", "--tcp-alert-after", "2", "--json"])
        self.assertEqual(code, monitor.EXIT_WARNING)
        self.assertEqual(log.call_count, 2)
        self.assertEqual([json.loads(line)["overall_status"] for line in output.splitlines()],
                         ["WARNING"] * 3 + ["OK", "WARNING", "WARNING"])

    def test_tcp_alert_requires_repeated_service_checks(self):
        for flags in (["--interval", "1"], ["--tcp", "127.0.0.1", "80"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments([*flags, "--tcp-alert-after", "2"])

    def test_tcp_default_is_disabled(self):
        with mock.patch.object(socket, "create_connection") as connect:
            code, output = self.run_service(["--json"])
        connect.assert_not_called()
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertNotIn("tcp", json.loads(output))

    def test_invalid_service_arguments(self):
        valid = ["--tcp", "127.0.0.1", "80"]
        invalid = [["--tcp", "bad", "80"], ["--tcp", "::", "80"], ["--tcp-timeout", "2"],
                   valid + ["--history", "1"]]
        invalid.extend([*valid[:2], port] for port in ("0", "65536", "bad"))
        invalid.extend(valid + ["--tcp-timeout", value] for value in ("0", "nan", "31"))
        for args in invalid:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(args)

    def test_interrupt_during_sampling_writes_no_partial_check(self):
        db = self.tmp / "checks.db"
        args = ["--database", str(db), "--interval", "2", "--json"]
        with mock.patch.object(monitor, "collect_system_metrics", side_effect=KeyboardInterrupt), \
                mock.patch.object(monitor.time, "sleep") as sleep:
            self.assertEqual(self.run_main(args), (130, ""))
        sleep.assert_not_called()
        self.assertFalse(db.exists())

    def test_interrupt_between_checks_keeps_one_committed_result(self):
        db = self.tmp / "checks.db"
        args = ["--database", str(db), "--interval", "2", "--json"]
        with mock.patch.object(monitor, "collect_system_metrics", return_value=make_metrics()) as collect, \
                mock.patch.object(monitor, "check_backup_log", return_value=SUCCESS_BACKUP), \
                mock.patch.object(monitor.time, "sleep", side_effect=KeyboardInterrupt):
            code, output = self.run_main(args)
        self.assertEqual(code, 130)
        collect.assert_called_once()
        self.assertEqual([dict(json.loads(output), id=1)], monitor.get_recent_checks(db, 10))

    def test_repeat_preserves_warnings_and_stops_on_storage_errors(self):
        args = ["--disk-path", str(self.tmp), "--interval", "2", "--count", "2"]
        with mock.patch.object(monitor, "run_check", side_effect=[1, 0, 3]), \
                mock.patch.object(monitor.time, "sleep") as sleep:
            self.assertEqual(self.run_main(args)[0], monitor.EXIT_WARNING)
            self.assertEqual(self.run_main(args)[0], monitor.EXIT_ERROR)
        sleep.assert_called_once_with(2)

    def test_rotation_config_resolves_relative_directory_and_allows_overrides(self):
        path = self.tmp / "monitor.json"
        path.write_text(json.dumps({"log_dir": "logs", "log_kib": 40, "log_copies": 2}))
        args = monitor.parse_arguments(["--config", str(path), "--log-kib", "80"])
        self.assertEqual(args.log_dir, self.tmp / "logs")
        self.assertEqual((args.log_kib, args.log_copies), (80, 2))
        for bad in ({"log_kib": 10}, {"log_dir": ".", "log_copies": 0},
                    {"log_dir": ".", "log_kib": True}, {"log_dir": ""}):
            path.write_text(json.dumps(bad))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(["--config", str(path)])

    def test_config_paths_thresholds_and_cli_precedence(self):
        path = self.tmp / "local.json"
        path.write_text(json.dumps({"database": "checks.db", "cpu_threshold": 70,
                                    "memory_threshold": 90, "disk_path": "."}))
        args = monitor.parse_arguments(["--config", str(path), "--cpu-threshold", "85"])
        self.assertEqual(args.database, self.tmp / "checks.db")
        self.assertEqual((args.cpu_threshold, args.memory_threshold), (85, 90))
        for invalid in ({"cpu_threshold": 120}, {"memory_threshold": False}, {"typo": 1}):
            path.write_text(json.dumps(invalid))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                monitor.parse_arguments(["--config", str(path), "--history", "1"])

    def test_history_without_database(self):
        code, output = self.run_main(["--database", str(self.tmp / "none.db"), "--history", "3"])
        self.assertEqual(code, monitor.EXIT_OK)
        self.assertIn("No monitoring records found", output)
        self.assertFalse((self.tmp / "none.db").exists())


if __name__ == "__main__":
    unittest.main()
