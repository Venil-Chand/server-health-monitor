"""Automated Server Health & Backup Log Monitor.

Runs a single health check of the machine it is executed on:

* CPU, memory and disk utilisation (collected with psutil)
* the status of the most recent entry in a backup log file

Results are evaluated against warning thresholds, printed as a terminal
dashboard and saved to a local SQLite database. By default the script runs once and
exits, so it can be scheduled with Windows Task Scheduler or Linux cron.

Exit codes (useful for schedulers and other automation):
    0  OK       - every check passed
    1  WARNING  - the monitored system needs attention
    2  USAGE    - invalid command-line arguments
    3  ERROR    - the monitoring tool itself failed (e.g. database error,
                  missing dependency)
"""

from __future__ import annotations

import csv
import json
import argparse
from logging.handlers import RotatingFileHandler
import logging
import http.client
from urllib.parse import urlsplit
import math
import os
import re
import platform
import time
import socket
import sqlite3
import sys
from contextlib import closing
from ipaddress import ip_address
from html import escape
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

try:
    import psutil
except ImportError:  # Reported clearly in main() instead of crashing on import.
    psutil = None  # type: ignore[assignment]

__version__ = "1.0.1"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Default files live next to this script, NOT in the current working
# directory. Task Scheduler and cron often start programs in a different
# folder (e.g. C:\Windows\System32 or the user's home directory).
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_BACKUP_LOG = SCRIPT_DIR / "backup.log"
DEFAULT_DATABASE = SCRIPT_DIR / "system_health.db"

DEFAULT_DISK_THRESHOLD = 85.0    # Warn when disk usage is GREATER than this.
DEFAULT_MEMORY_THRESHOLD = 90.0  # Warn when memory usage is GREATER than this.
DEFAULT_CPU_INTERVAL = 1.0       # Seconds to sample CPU usage over.

EXIT_OK = 0
EXIT_WARNING = 1
EXIT_USAGE = 2
EXIT_ERROR = 3

STATUS_OK = "OK"
STATUS_WARNING = "WARNING"

# Backup status values returned by check_backup_log().
BACKUP_SUCCESS = "SUCCESS"
BACKUP_FAILED = "FAILED"
BACKUP_LOG_MISSING = "LOG_MISSING"
BACKUP_LOG_EMPTY = "LOG_EMPTY"
BACKUP_LOG_UNREADABLE = "LOG_UNREADABLE"
BACKUP_UNKNOWN = "UNKNOWN"
RECOGNISED_LOG_STATUSES = {BACKUP_SUCCESS, BACKUP_FAILED}

LOG_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_HISTORY = 1000
SEPARATOR = "=" * 40

logger = logging.getLogger("server_health_monitor")


# ---------------------------------------------------------------------------
# 1. System metrics
# ---------------------------------------------------------------------------

def default_disk_path() -> str:
    """Return the system drive on Windows (usually C:\\) or / elsewhere."""
    if platform.system() == "Windows":
        return os.environ.get("SystemDrive", "C:") + "\\"
    return "/"


def _percentage(value):
    """Treat nonnumeric, nonfinite and impossible readings as missing."""
    return value if type(value) in (int, float) and 0 <= value <= 100 else None


def _sample(value):
    valid = _percentage(value)
    return round(valid, 1) if valid is not None else None


def collect_system_metrics(
    disk_path: str, cpu_interval: float = DEFAULT_CPU_INTERVAL
) -> dict[str, Any]:
    """Collect CPU, memory and disk metrics for this machine.

    Each metric is collected independently: if one fails, its value is
    ``None``, a message is added to ``errors`` and collection continues.
    Percentages are rounded to one decimal place so that the value shown
    on screen is exactly the value compared against thresholds.
    """
    metrics: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc),
        "hostname": socket.gethostname(),
        "disk_path": disk_path,
        "cpu_usage": None,
        "memory_usage": None,
        "memory_available": None,
        "disk_usage": None,
        "disk_free": None,
        "errors": [],
    }

    # cpu_percent(interval=...) measures over a real time window. Calling it
    # with no interval the first time always returns a meaningless 0.0.
    try:
        metrics["cpu_usage"] = _sample(psutil.cpu_percent(interval=cpu_interval))
    except (psutil.Error, OSError) as exc:
        metrics["errors"].append(f"CPU usage could not be collected: {exc}")

    try:
        memory = psutil.virtual_memory()
        metrics["memory_usage"] = _sample(memory.percent)
        metrics["memory_available"] = memory.available
    except (psutil.Error, OSError) as exc:
        metrics["errors"].append(f"Memory usage could not be collected: {exc}")

    try:
        disk = psutil.disk_usage(disk_path)
        metrics["disk_usage"] = _sample(disk.percent)
        metrics["disk_free"] = disk.free
    except (psutil.Error, OSError) as exc:
        metrics["errors"].append(
            f"Disk usage for {disk_path} could not be collected: {exc}"
        )

    for message in metrics["errors"]:
        logger.error(message)
    return metrics


# ---------------------------------------------------------------------------
# 2. Backup log
# ---------------------------------------------------------------------------

def read_last_non_empty_line(path: Path, block_size: int = 4096) -> Optional[str]:
    """Return the last non-blank line of a file, or None if there is none.

    The file is read backwards in small blocks, so a multi-gigabyte log
    does not have to be loaded into memory just to find its final entry.
    Raises OSError if the file cannot be read and UnicodeDecodeError if
    the line is not valid UTF-8.
    """
    if block_size <= 0:
        raise ValueError("block_size must be positive")
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        fragments = []
        while position > 0:
            read_size = min(block_size, position)
            position -= read_size
            handle.seek(position)
            # CRLF becomes two separators, which is harmless for a nonblank search.
            lines = handle.read(read_size).replace(b"\r", b"\n").split(b"\n")
            for index in range(len(lines) - 1, -1, -1):
                fragments.append(lines[index])
                if index == 0 and position:
                    break  # Only this unfinished line crosses into the preceding block.
                line = b"".join(reversed(fragments))
                fragments.clear()
                if line.strip():
                    text = line.decode("utf-8").lstrip("\ufeff").strip()
                    if text:
                        return text
    return None


def parse_backup_line(line: str) -> tuple[str, Optional[datetime], str]:
    """Parse one log line into (status, timestamp, explanation).

    Expected format: ``YYYY-MM-DD HH:MM:SS STATUS message``.
    The status must be the third whitespace-separated field, so a message
    such as "INFO previous SUCCESS was slow" is not mistaken for SUCCESS.
    """
    parts = line.split(maxsplit=3)
    if len(parts) < 3:
        return BACKUP_UNKNOWN, None, "Malformed log entry"

    try:
        timestamp = datetime.strptime(f"{parts[0]} {parts[1]}", LOG_TIMESTAMP_FORMAT)
    except ValueError:
        return BACKUP_UNKNOWN, None, "Invalid timestamp in log entry"

    status = parts[2]
    if status not in RECOGNISED_LOG_STATUSES:
        return BACKUP_UNKNOWN, timestamp, "Unrecognised status in log entry"

    message = parts[3] if len(parts) > 3 else ""
    return status, timestamp, message


def check_backup_log(path: Path) -> dict[str, Any]:
    """Determine the status of the most recent backup recorded in ``path``.

    Returns a dictionary with ``status``, ``timestamp`` (naive local time
    as written in the log, or None) and ``detail`` (human-readable text).
    """
    result: dict[str, Any] = {"status": BACKUP_UNKNOWN, "timestamp": None, "detail": ""}

    try:
        line = read_last_non_empty_line(path)
    except (FileNotFoundError, NotADirectoryError):
        result.update(status=BACKUP_LOG_MISSING, detail=f"Backup log not found: {path}")
        return result
    except UnicodeDecodeError:
        result["detail"] = "Latest log entry is not valid UTF-8 text"
        logger.error("Could not decode %s: latest entry is not valid UTF-8", path)
        return result
    except OSError as exc:  # PermissionError, IsADirectoryError, etc.
        result.update(
            status=BACKUP_LOG_UNREADABLE, detail=f"Backup log could not be read: {exc}"
        )
        logger.error("Could not read backup log %s: %s", path, exc)
        return result

    if line is None:
        result.update(status=BACKUP_LOG_EMPTY, detail="Backup log contains no entries")
        return result

    status, timestamp, detail = parse_backup_line(line)
    result.update(status=status, timestamp=timestamp, detail=detail)
    return result


# ---------------------------------------------------------------------------
# 3. Health evaluation
# ---------------------------------------------------------------------------

def evaluate_health(
    metrics: dict[str, Any],
    backup: dict[str, Any],
    disk_threshold: float = DEFAULT_DISK_THRESHOLD,
    memory_threshold: float = DEFAULT_MEMORY_THRESHOLD,
    max_backup_age_hours: Optional[float] = None,
    now: Optional[datetime] = None,
    cpu_threshold: Optional[float] = None,
) -> tuple[str, list[str]]:
    """Compare metrics with thresholds and return (overall_status, warnings).

    A value exactly equal to a threshold does NOT trigger a warning; only a
    value greater than the threshold does. A metric that could not be
    collected always produces a warning, so the system is never reported
    healthy on the basis of missing data. CPU thresholds are optional.
    """
    warnings: list[str] = []

    cpu = metrics.get("cpu_usage")
    if cpu is None:
        warnings.append("CPU usage could not be collected.")
    elif cpu_threshold is not None and cpu > cpu_threshold:
        warnings.append(f"CPU usage is {cpu:.1f}%, exceeding the {cpu_threshold:g}% threshold.")

    memory = metrics.get("memory_usage")
    if memory is None:
        warnings.append("Memory usage could not be collected.")
    elif memory > memory_threshold:
        warnings.append(
            f"Memory usage is {memory:.1f}%, exceeding the {memory_threshold:g}% threshold."
        )

    disk = metrics.get("disk_usage")
    if disk is None:
        warnings.append(
            f"Disk usage for {metrics.get('disk_path', 'the selected path')} "
            "could not be collected."
        )
    elif disk > disk_threshold:
        warnings.append(
            f"Disk usage is {disk:.1f}%, exceeding the {disk_threshold:g}% threshold."
        )

    status = backup.get("status", BACKUP_UNKNOWN)
    if status != BACKUP_SUCCESS:
        message = f"Latest backup status is {status}."
        if backup.get("detail"):
            message += f" ({backup['detail']})"
        warnings.append(message)
    elif max_backup_age_hours is not None and backup.get("timestamp") is not None:
        # Log timestamps have no time zone, so they are treated as the local
        # time of the machine that wrote the log (assumed to be this one).
        current = now or datetime.now()
        age = current - backup["timestamp"]
        if age < timedelta(0):
            warnings.append("Latest successful backup is dated in the future. Check the system clock.")
        elif age > timedelta(hours=max_backup_age_hours):
            hours = age.total_seconds() / 3600
            warnings.append(
                f"Latest successful backup is {hours:.1f} hours old, exceeding the "
                f"{max_backup_age_hours:g}-hour limit."
            )

    return (STATUS_WARNING if warnings else STATUS_OK), warnings


# ---------------------------------------------------------------------------
# 4-6. SQLite database
# ---------------------------------------------------------------------------

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS health_checks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT    NOT NULL,
    hostname        TEXT    NOT NULL,
    cpu_usage       REAL,
    memory_usage    REAL,
    disk_usage      REAL,
    backup_status   TEXT    NOT NULL,
    overall_status  TEXT    NOT NULL,
    warning_details TEXT    NOT NULL DEFAULT ''
)
"""


def init_database(db_path: Path) -> None:
    """Create the database file and table if they do not already exist."""
    # closing() guarantees the connection is closed; "with conn" commits on
    # success and rolls back if an exception occurs inside the block.
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(CREATE_TABLE_SQL)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(health_checks)")}
            if "disk_path" not in columns:
                conn.execute("ALTER TABLE health_checks ADD COLUMN disk_path TEXT")
            if "http_label" not in columns:
                conn.execute("ALTER TABLE health_checks ADD COLUMN http_label TEXT")
            if "http_status" not in columns:
                conn.execute("ALTER TABLE health_checks ADD COLUMN http_status TEXT")
            if "http_elapsed_ms" not in columns:
                conn.execute("ALTER TABLE health_checks ADD COLUMN http_elapsed_ms REAL")


def save_health_check(db_path: Path, record: dict[str, Any], *,
                      keep_last: Optional[int] = None) -> int:
    """Insert one monitoring record and return its new row id."""
    if keep_last is not None and (type(keep_last) is not int or keep_last < 1):
        raise ValueError("keep_last must be a positive integer")
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO health_checks (
                    timestamp, hostname, cpu_usage, memory_usage, disk_usage,
                    backup_status, overall_status, warning_details, disk_path, http_label, http_status, http_elapsed_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["timestamp"],
                    record["hostname"],
                    record["cpu_usage"],
                    record["memory_usage"],
                    record["disk_usage"],
                    record["backup_status"],
                    record["overall_status"],
                    record["warning_details"],
                    record.get("disk_path"),
                    record.get("http_label"),
                    record.get("http_status"),
                    record.get("http_elapsed_ms"),
                ),
            )
            if keep_last is not None:
                # Prune this host in the same transaction as the insert.
                conn.execute("""
                    DELETE FROM health_checks
                    WHERE hostname = ? AND id < (
                        SELECT id FROM health_checks WHERE hostname = ?
                        ORDER BY id DESC LIMIT 1 OFFSET ?
                    )
                """, (record["hostname"], record["hostname"], keep_last - 1))
            return int(cursor.lastrowid)


def get_recent_checks(db_path: Path, limit: int, *, warnings_only: bool = False,
                      hostname: Optional[str] = None,
                      backup_status: Optional[str] = None,
                      since: Optional[date] = None, until: Optional[date] = None) -> list[dict[str, Any]]:
    """Return up to ``limit`` most recent records, newest first."""
    uri = db_path.resolve().as_uri()
    if not uri.startswith("file:///"):
        # A Windows network path. SQLite needs file:////server/share, not file://server/share.
        uri = uri.replace("file:", "file://", 1)
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        query = "SELECT * FROM health_checks"
        conditions = []
        parameters = []
        if warnings_only:
            conditions.append("overall_status = ?")
            parameters.append(STATUS_WARNING)
        if backup_status is not None:
            conditions.append("backup_status = ?")
            parameters.append(backup_status)
        if hostname is not None:
            conditions.append("hostname = ?")
            parameters.append(hostname)
        if since is not None:
            conditions.append("date(timestamp) >= ?")
            parameters.append(since.isoformat())
        if until is not None:
            conditions.append("date(timestamp) <= ?")
            parameters.append(until.isoformat())
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        rows = conn.execute(query + " ORDER BY id DESC LIMIT ?", (*parameters, limit)).fetchall()
    records = [dict(row) for row in rows]
    for record in records:
        if not record.get("http_label"):
            record.pop("http_label", None)
        if not valid_http_status(record.get("http_status")):
            record.pop("http_status", None)
            record.pop("http_elapsed_ms", None)
        elif "http_elapsed_ms" in record:
            elapsed = record["http_elapsed_ms"]
            if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
                record["http_elapsed_ms"] = None
        if record.get("disk_path") is None:
            record.pop("disk_path", None)
        for _, key in RESOURCE_FIELDS:
            record[key] = _percentage(record[key])
    return records


# ---------------------------------------------------------------------------
# 7. Terminal output
# ---------------------------------------------------------------------------

def format_percent(value: Optional[float]) -> str:
    """Format a percentage to one decimal place, or 'N/A' if missing."""
    return "N/A" if value is None else f"{value:.1f}%"


def format_bytes(value: Optional[int]) -> str:
    """Format a byte count as GB with one decimal place."""
    return "N/A" if value is None else f"{value / 1024 ** 3:.1f} GB"


def print_dashboard(
    metrics: dict[str, Any],
    backup: dict[str, Any],
    overall: str,
    warnings: list[str],
) -> None:
    """Print the health report. Uses plain ASCII so it works in any console."""
    timestamp = metrics["timestamp"].strftime("%Y-%m-%d %H:%M:%S UTC")
    rows = [
        ("Hostname", metrics["hostname"]),
        ("Timestamp", timestamp),
        ("CPU Usage", format_percent(metrics["cpu_usage"])),
        ("Memory Usage", format_percent(metrics["memory_usage"])),
        ("Memory Free", format_bytes(metrics["memory_available"])),
        ("Disk Path", metrics["disk_path"]),
        ("Disk Usage", format_percent(metrics["disk_usage"])),
        ("Disk Free", format_bytes(metrics["disk_free"])),
        ("Backup Status", backup["status"]),
        ("Overall Health", overall),
    ]
    print(SEPARATOR)
    print("SERVER HEALTH MONITOR".center(len(SEPARATOR)).rstrip())
    print(SEPARATOR)
    for label, value in rows:
        print(f"{label:<15}: {value}")
    if warnings:
        print(SEPARATOR)
        for warning in warnings:
            print(f"WARNING: {warning}")
    print(SEPARATOR)


RESOURCE_FIELDS = (("CPU", "cpu_usage"), ("Memory", "memory_usage"), ("Disk", "disk_usage"))


def trend_report(records: list[dict[str, Any]], size: int) -> dict[str, Any]:
    """Build adjacent sample windows in insertion order, newest records first."""
    metrics = {}
    report = {"window_size": size, "matched": len(records), "metrics": metrics}
    if len(records) < 2 * size:
        return report
    for _, key in RESOURCE_FIELDS:
        metric = {}
        for name, window in (("previous", records[size:]), ("latest", records[:size])):
            values = [row[key] for row in window if row[key] is not None]
            metric[name] = sum(values) / len(values) if values else None
            metric[name + "_count"] = len(values)
        before, after = metric["previous"], metric["latest"]
        metric["change_points"] = None if None in (before, after) else after - before
        metrics[key] = metric
    return report


def print_trend(records: list[dict[str, Any]], size: int) -> None:
    metrics = trend_report(records, size)["metrics"]
    if not metrics:
        print(f"Need {2 * size} matching checks for comparison. Found {len(records)}.")
        return
    print(f"Previous {size} vs latest {size} checks (average usage)")
    for label, key in RESOURCE_FIELDS:
        metric = metrics[key]
        before, after = metric["previous"], metric["latest"]
        delta = metric["change_points"]
        change = "N/A" if delta is None else f"{delta:+.1f} percentage points"
        print(f"{label}: {format_percent(before)} -> {format_percent(after)} "
              f"({change}, readings {metric['previous_count']} -> {metric['latest_count']})")


def disk_forecast(records: list[dict[str, Any]]) -> str:
    """Extrapolate net percentage growth from the oldest to newest valid reading."""
    paths = {row.get("disk_path") for row in records if row["disk_usage"] is not None}
    if len(paths) > 1:
        return "Unavailable (mixed or partially unknown disk paths)"
    samples = []
    for row in records:
        if row["disk_usage"] is None:
            continue
        try:
            stamp = datetime.fromisoformat(row["timestamp"])
        except (ValueError, TypeError):
            return "Unavailable (invalid timestamp)"
        if stamp.tzinfo is None:
            return "Unavailable (missing time zone)"
        samples.append((stamp, row["disk_usage"]))
    if len(samples) < 2:
        return "Unavailable (need two disk readings)"
    samples.sort()
    if any(a[0] == b[0] for a, b in zip(samples, samples[1:])):
        return "Unavailable (duplicate timestamps)"
    start, initial = samples[0]
    end, latest = samples[-1]
    if latest >= 100:
        return "Full at last reading"
    if latest <= initial:
        return "No net growth"
    days = (end - start).total_seconds() / 86400
    remaining = days * (100 - latest) / (latest - initial)
    return f"{remaining:.2f} days from last reading at constant net growth"


def sample_freshness(records, hours, now):
    """Classify each host using the newest timestamp within the selected sample."""
    latest = {}
    for row in records:
        host = row["hostname"]
        latest.setdefault(host, None)
        try:
            stamp = datetime.fromisoformat(row["timestamp"])
        except (ValueError, TypeError):
            continue
        if stamp.tzinfo is not None and (latest[host] is None or stamp > latest[host]):
            latest[host] = stamp
    result = {}
    for host, stamp in latest.items():
        if stamp is None:
            result[host] = "Unknown"
        elif stamp > now:
            result[host] = "Future timestamp"
        elif now - stamp > timedelta(hours=hours):
            result[host] = "Stale"
        else:
            result[host] = "Fresh"
    return result


def valid_http_status(status):
    """Accept stored response codes or the monitor's connection failure marker."""
    return status == "unavailable" or (
        isinstance(status, str) and len(status) == 3 and status.isascii()
        and status.isdecimal() and 100 <= int(status) <= 599
    )


def endpoint_uptime(records):
    groups = {}
    for row in records:
        label = row.get("http_label")
        if label and valid_http_status(row.get("http_status")):
            groups.setdefault(label, []).append(row)
    result = {}
    for label, rows in groups.items():
        hosts = http_uptime(rows)
        for host, latency in http_latency(rows).items():
            hosts[host]["latency"] = latency
        result[label] = hosts
    return result


def http_uptime(records):
    """Calculate the percentage of observed HTTP checks returning 2xx per host."""
    totals = {}
    for row in records:
        status = row.get("http_status")
        if not valid_http_status(status):
            continue
        host = row["hostname"]
        counts = totals.setdefault(host, {"checks": 0, "successful": 0})
        counts["checks"] += 1
        if status.isdigit() and 200 <= int(status) < 300:
            counts["successful"] += 1
    for counts in totals.values():
        counts["percent"] = round(100 * counts["successful"] / counts["checks"], 2)
    return totals


def _p95(values):
    """Nearest rank, with no interpolation between measurements."""
    return sorted(values)[(95 * len(values) - 1) // 100] if values else None


def http_latency(records):
    """Summarize completed responses, including HTTP errors but excluding failed connections."""
    samples = {}
    for row in records:
        elapsed = row.get("http_elapsed_ms")
        status = row.get("http_status")
        if (valid_http_status(status) and status != "unavailable"
                and type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= 0):
            samples.setdefault(row["hostname"], []).append(elapsed)
    return {
        host: {"responses": len(values), "average_ms": round(sum(values) / len(values), 2),
               "peak_ms": max(values), "p95_ms": _p95(values)}
        for host, values in samples.items()
    }


def summary_report(records: list[dict[str, Any]], thresholds: dict[str, Optional[float]]) -> dict[str, Any]:
    """Report the filtered sample without treating missing readings as zero."""
    warnings = sum(row["overall_status"] == STATUS_WARNING for row in records)
    resources = {}
    hosts = {}
    for row in records:
        host = row["hostname"]
        checks, flagged = hosts.get(host, (0, 0))
        hosts[host] = (checks + 1, flagged + (row["overall_status"] == STATUS_WARNING))
    for label, key in RESOURCE_FIELDS:
        values = [row[key] for row in records if row[key] is not None]
        average = sum(values) / len(values) if values else None
        # Nearest rank: ceil(0.95 * n), converted to a zero-based index.
        p95 = _p95(values)
        peak = max(values, default=None)
        limit = thresholds[key]
        resources[key] = {
            "readings": len(values), "missing": len(records) - len(values),
            "average": average, "peak": peak, "p95": p95, "threshold": limit,
            "above_threshold": sum(value > limit for value in values) if limit is not None else None,
        }
    return {
        "http_latency": http_latency(records),
        "http_endpoints": endpoint_uptime(records),
        "http_uptime": http_uptime(records),
        "checks": len(records), "warnings": warnings, "resources": resources,
        "hosts": {host: {"checks": total, "warnings": flagged, "warning_rate": flagged / total}
                  for host, (total, flagged) in sorted(hosts.items())},
    }


def print_summary(report: dict[str, Any]) -> None:
    print(f"Checks: {report['checks']} | Warnings: {report['warnings']}")
    for host, times in sorted(report["http_latency"].items()):
        print(f"HTTP latency on {host!r}: average {times['average_ms']:.2f} ms, "
              f"peak {times['peak_ms']:.2f} ms ({times['responses']} responses) "
              f"| P95: {times['p95_ms']:.2f} ms")
    for label, hosts in sorted(report["http_endpoints"].items()):
        for host, sample in sorted(hosts.items()):
            print(f"Endpoint {label!r} on {host!r}: {sample['percent']:.2f}% ({sample['checks']} checks)")
            if "latency" in sample:
                times = sample["latency"]
                print(f"  Average: {times['average_ms']:.2f} ms | P95: {times['p95_ms']:.2f} ms "
                      f"({times['responses']} responses)")
    for host, counts in sorted(report["http_uptime"].items()):
        print(f"Sampled HTTP uptime on {host!r}: {counts['percent']:.2f}% "
              f"({counts['successful']}/{counts['checks']} checks)")
    for host, counts in report["hosts"].items():
        print(f"Host {host!r}: {counts['warnings']}/{counts['checks']} warnings ({counts['warning_rate']:.1%})")
    for label, key in RESOURCE_FIELDS:
        metric = report["resources"][key]
        count = metric["readings"]
        limit = metric["threshold"]
        comparison = "Threshold disabled"
        if limit is not None:
            comparison = f"Above current {limit:g}%: {metric['above_threshold']}/{count}"
        print(f"{label}: average {format_percent(metric['average'])}, peak {format_percent(metric['peak'])} "
              f"({count} {'reading' if count == 1 else 'readings'}) | P95: {format_percent(metric['p95'])} "
              f"| {comparison} | Missing: {metric['missing']}/{report['checks']}")
    for host, status in sorted(report.get("freshness", {}).items()):
        print(f"Latest selected check for {host!r}: {status}")
    if "disk_forecast" in report:
        print("Disk forecast (assuming same disk):", report["disk_forecast"])


def print_history(records: list[dict[str, Any]]) -> None:
    """Print saved monitoring records as a simple table."""
    if not records:
        print("No monitoring records found.")
        return
    header = (
        f"{'ID':>5}  {'Timestamp (UTC)':<25}  {'Hostname':<18}  "
        f"{'CPU':>6}  {'Memory':>6}  {'Disk':>6}  {'Backup':<14}  Status"
    )
    print(header)
    print("-" * len(header))
    for row in records:
        print(
            f"{row['id']:>5}  {row['timestamp']:<25}  {row['hostname'][:18]:<18}  "
            f"{format_percent(row['cpu_usage']):>6}  "
            f"{format_percent(row['memory_usage']):>6}  "
            f"{format_percent(row['disk_usage']):>6}  "
            f"{row['backup_status']:<14}  {row['overall_status']}"
        )
        if row["warning_details"]:
            for warning in row["warning_details"].split("\n"):
                print(f"{'':>7}- {warning}")


# ---------------------------------------------------------------------------
# 8. Command-line arguments
# ---------------------------------------------------------------------------

def _bounded_number(kind: type, minimum: float, maximum: float, name: str):
    """Build an argparse type function that enforces a numeric range."""
    def convert(text: str):
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be a number, got {text!r}")
        if not minimum <= value <= maximum:
            raise argparse.ArgumentTypeError(
                f"{name} must be between {minimum:g} and {maximum:g}, got {text}"
            )
        return value
    return convert


def _history_date(text: str) -> date:
    try:
        day = date.fromisoformat(text)
        if day.isoformat() == text:
            return day
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a valid date in YYYY-MM-DD format")


def maintenance_active(window, timestamp):
    """Daily UTC interval with an inclusive start and an exclusive end."""
    if not window:
        return False
    start, end = window.split("-")
    now = timestamp.astimezone(timezone.utc).strftime("%H:%M")
    return start <= now < end if start < end else now >= start or now < end


def parse_arguments(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="monitor.py", allow_abbrev=False,
        description="Run one server health and backup log check, then exit.",
        epilog="Exit codes: 0 = OK, 1 = WARNING, 2 = invalid arguments, "
               "3 = monitoring tool error.",
    )
    parser.add_argument(
        "--history", metavar="N",
        type=_bounded_number(int, 1, MAX_HISTORY, "--history"),
        help=f"show the N most recent saved checks (1-{MAX_HISTORY}) instead of "
             "running a new check",
    )
    parser.add_argument(
        "--disk-path", default=default_disk_path(),
        help="disk or mount point to monitor (default: %(default)s)",
    )
    parser.add_argument(
        "--backup-log", type=Path, default=DEFAULT_BACKUP_LOG,
        help="backup log file to inspect (default: backup.log next to monitor.py)",
    )
    parser.add_argument(
        "--database", type=Path, default=DEFAULT_DATABASE,
        help="SQLite database file (default: system_health.db next to monitor.py)",
    )
    parser.add_argument(
        "--disk-threshold", type=_bounded_number(float, 0, 100, "--disk-threshold"),
        default=DEFAULT_DISK_THRESHOLD,
        help="warn when disk usage is greater than this percent (default: %(default)s)",
    )
    parser.add_argument(
        "--memory-threshold", type=_bounded_number(float, 0, 100, "--memory-threshold"),
        default=DEFAULT_MEMORY_THRESHOLD,
        help="warn when memory usage is greater than this percent (default: %(default)s)",
    )
    parser.add_argument(
        "--cpu-threshold", type=_bounded_number(float, 0, 100, "--cpu-threshold"),
        help="warn when sampled CPU usage exceeds this percent",
    )
    parser.add_argument(
        "--cpu-interval", type=_bounded_number(float, 0.1, 10, "--cpu-interval"),
        default=DEFAULT_CPU_INTERVAL,
        help="seconds to sample CPU usage over (default: %(default)s)",
    )
    parser.add_argument(
        "--max-backup-age-hours",
        type=_bounded_number(float, 0.1, 24 * 365, "--max-backup-age-hours"),
        help="optional: warn when the latest SUCCESS entry is older than this",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="show diagnostic log messages"
    )
    parser.add_argument("--tcp", nargs=2, metavar=("IP", "PORT"),
                        help="check one service by IPv4 or IPv6 address on each live check")
    parser.add_argument("--tcp-alert-after", type=_bounded_number(int, 1, 1000000, "--tcp-alert-after"),
                        help="log one alert after N consecutive TCP failures in repeat mode")
    parser.add_argument("--http-warn-ms", type=_bounded_number(float, 0.01, 86400000, "--http-warn-ms"),
                        help="warn when an HTTP response exceeds this many milliseconds")
    parser.add_argument("--http-alert-after", type=_bounded_number(int, 1, 1000000, "--http-alert-after"),
                        help="log once after N consecutive failed HTTP checks")
    parser.add_argument("--http-timeout", type=_bounded_number(float, 0.1, 30, "--http-timeout"),
                        help="HTTP socket timeout in seconds (default 5)")
    parser.add_argument("--http-maintenance", metavar="HH:MM-HH:MM",
                        help="Skip HTTP probes during this daily UTC interval")
    parser.add_argument("--http-label", help="Public endpoint alias for availability summaries")
    parser.add_argument("--http-health", metavar="URL",
                        help="check one HTTP(S) URL for a 2xx response without redirects")
    parser.add_argument("--tcp-timeout", type=_bounded_number(float, 0.1, 30, "--tcp-timeout"),
                        help="TCP connection timeout in seconds (default: 2)")
    parser.add_argument("--keep-last", type=_bounded_number(int, 1, 1000000, "--keep-last"),
                        help="delete older checks for this host after saving the newest N")
    parser.add_argument("--log-dir", type=Path, help="existing directory for rotating monitor.log diagnostics")
    parser.add_argument("--log-kib", type=_bounded_number(int, 1, 1048576, "--log-kib"),
                        help="rotation threshold in KiB (default 1024)")
    parser.add_argument("--log-copies", type=_bounded_number(int, 1, 20, "--log-copies"),
                        help="rotated files to retain (default 3)")
    parser.add_argument("--interval", type=_bounded_number(float, 0.1, 86400, "--interval"),
                        help="seconds to wait between completed checks")
    parser.add_argument("--count", type=_bounded_number(int, 1, 1000000, "--count"),
                        help="stop after this many checks when using --interval")
    config_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    config_parser.add_argument("--config", type=Path)
    parser.add_argument("--config", type=Path, help="JSON defaults for paths and thresholds")
    config, _ = config_parser.parse_known_args(argv)
    if config.config is not None:
        try:
            settings = json.loads(config.config.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            parser.error("Cannot read --config as JSON")
        numeric = {"cpu_threshold", "memory_threshold", "disk_threshold",
                   "max_backup_age_hours", "cpu_interval"}
        paths = {"database", "backup_log", "disk_path", "log_dir"}
        numeric.update({"log_kib", "log_copies"})
        if not isinstance(settings, dict) or settings.keys() - (numeric | paths):
            parser.error("Expected a JSON object with supported configuration keys")
        defaults = {}
        for key, value in settings.items():
            if key in numeric:
                if type(value) not in (int, float):
                    parser.error(f"{key} must be numeric")
                # String defaults use the same argparse converters as command-line values.
                defaults[key] = str(value)
            else:
                if not isinstance(value, str) or not value.strip() or "\x00" in value:
                    parser.error(f"{key} must be a nonempty path")
                defaults[key] = str(config.config.absolute().parent / value)
        parser.set_defaults(**defaults)

    parser.add_argument("--since", type=_history_date, metavar="YYYY-MM-DD",
                        help="include history starting on this UTC date")
    parser.add_argument("--until", type=_history_date, metavar="YYYY-MM-DD",
                        help="include history through this UTC date")
    parser.add_argument("--backup-status", type=str.upper,
                        choices=(BACKUP_SUCCESS, BACKUP_FAILED, BACKUP_UNKNOWN,
                                 BACKUP_LOG_MISSING, BACKUP_LOG_EMPTY, BACKUP_LOG_UNREADABLE),
                        help="with --history, select a saved backup status before limiting rows")
    parser.add_argument("--max-check-age-hours",
                        type=_bounded_number(float, 0.1, 24 * 365, "--max-check-age-hours"),
                        help="flag stale hosts within the selected history summary")
    parser.add_argument("--forecast-same-disk", action="store_true",
                        help="estimate time to full assuming one disk for the selected host")
    parser.add_argument("--hostname", help="with --history, match the exact recorded hostname")
    parser.add_argument("--warnings-only", action="store_true",
                        help="with --history, return only checks that raised warnings")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--html", type=Path, metavar="REPORT.html",
                        help="write history to a new standalone HTML report")
    output.add_argument("--summary-json", action="store_true", help="export history summary as JSON")
    output.add_argument("--trend-json", action="store_true",
                        help="print the two-window comparison as JSON")
    output.add_argument("--trend", action="store_true",
                        help="compare the latest N matching checks with the preceding N")
    output.add_argument("--summary", action="store_true",
                        help="show averages, peaks and warning counts for selected history")
    parser.add_argument("--min-uptime", type=float, metavar="PERCENT",
                        help="warn when a labelled endpoint falls below this sampled uptime")
    output.add_argument("--endpoint-csv", action="store_true", help="export sampled HTTP endpoint summaries")
    output.add_argument("--csv", action="store_true", help="write history to stdout as CSV")
    output.add_argument("--json", action="store_true",
                        help="print a live check as a JSON object or history as a JSON array")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    args = parser.parse_args(argv)
    if args.http_timeout is not None and not args.http_health:
        parser.error("--http-timeout requires --http-health")
    if args.http_warn_ms is not None and not args.http_health:
        parser.error("--http-warn-ms requires --http-health")
    if args.http_maintenance is not None:
        clock = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
        window = args.http_maintenance
        if not args.http_health or not re.fullmatch(f"{clock}-{clock}", window) or window[:5] == window[6:]:
            parser.error("--http-maintenance requires --http-health and distinct UTC times HH:MM-HH:MM")
    if args.http_label is not None:
        if not args.http_health or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", args.http_label):
            parser.error("--http-label requires --http-health and a public alias of 1-40 letters, digits, _ or -")
    if args.http_health is not None:
        try:
            url = urlsplit(args.http_health)
            if (args.history is not None or url.scheme not in ("http", "https")
                    or not url.hostname or url.username is not None or url.port == 0
                    or not args.http_health.isascii()
                    or any(c in args.http_health for c in "?#\\")
                    or any(ord(c) <= 32 or ord(c) == 127 for c in args.http_health)):
                raise ValueError
        except ValueError:
            parser.error("--http-health needs a live HTTP(S) URL without credentials, query or fragment")
    if not args.log_dir and (args.log_kib or args.log_copies):
        parser.error("--log-kib and --log-copies require --log-dir")
    if args.tcp is not None:
        if args.history is not None:
            parser.error("--tcp cannot be used with --history")
        host, port = args.tcp
        try:
            address = ip_address(host)
        except ValueError:
            parser.error("--tcp requires a numeric IPv4 or IPv6 address")
        if "%" in host or address.is_unspecified or address.is_multicast:
            parser.error("--tcp requires an unscoped unicast address")
        try:
            number = _bounded_number(int, 1, 65535, "PORT")(port)
        except argparse.ArgumentTypeError as exc:
            parser.error(str(exc))
        args.tcp = (str(address), number)
    elif args.tcp_timeout is not None:
        parser.error("--tcp-timeout requires --tcp")
    if args.keep_last is not None and args.history is not None:
        parser.error("--keep-last cannot be used with --history")
    if args.http_alert_after is not None and (args.interval is None or not args.http_health):
        parser.error("--http-alert-after requires --http-health and --interval")
    if args.tcp_alert_after is not None and (args.interval is None or args.tcp is None):
        parser.error("--tcp-alert-after requires --tcp and --interval")
    if args.count is not None and args.interval is None:
        parser.error("--count requires --interval")
    if args.interval is not None and args.history is not None:
        parser.error("--interval cannot be used with --history")
    if args.html is not None:
        if args.history is None:
            parser.error("--html requires --history")
        if args.html.suffix.lower() != ".html" or args.html.resolve() == args.database.resolve():
            parser.error("--html requires a separate .html file")
    if (args.trend or args.trend_json) and args.history is None:
        parser.error("--trend and --trend-json require --history")
    if args.summary_json:
        args.summary = True
    if args.summary and args.history is None:
        parser.error("--summary requires --history")
    if args.min_uptime is not None:
        if not args.summary or args.warnings_only or args.backup_status or _percentage(args.min_uptime) is None:
            parser.error("--min-uptime requires a summary, 0-100 and no warning or backup status filter")
    if args.endpoint_csv and args.history is None:
        parser.error("--endpoint-csv requires --history")
    if args.csv and args.history is None:
        parser.error("--csv requires --history")
    if (args.since or args.until) and args.history is None:
        parser.error("--since and --until require --history")
    if args.since and args.until and args.since > args.until:
        parser.error("--since must not be later than --until")
    if args.backup_status is not None and args.history is None:
        parser.error("--backup-status requires --history")
    if args.max_check_age_hours is not None and not args.summary:
        parser.error("--max-check-age-hours requires --summary")
    if args.forecast_same_disk and (not args.summary or not args.hostname or args.warnings_only):
        parser.error("--forecast-same-disk requires --summary and --hostname without --warnings-only")
    if args.hostname is not None and args.history is None:
        parser.error("--hostname requires --history")
    if args.warnings_only and args.history is None:
        parser.error("--warnings-only requires --history")
    if args.history is None and not os.path.exists(args.disk_path):
        parser.error(f"--disk-path does not exist or cannot be accessed: {args.disk_path}")
    return args


# ---------------------------------------------------------------------------
# 9. Program control
# ---------------------------------------------------------------------------

def check_tcp(endpoint: tuple[str, int], timeout: float) -> str:
    """Attempt one connection without sending application data."""
    try:
        with socket.create_connection(endpoint, timeout=timeout):
            return "connected"
    except (TimeoutError, socket.timeout):  # Different types before Python 3.10.
        return "timed out"
    except ConnectionRefusedError:
        return "connection refused"
    except OSError:
        return "unreachable"


def check_http(url: str, timeout: float = 5.0) -> str:
    """Inspect only the response status, without following redirects or logging URLs."""
    target = urlsplit(url)
    connection = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    try:
        with closing(connection(target.hostname, target.port, timeout=timeout)) as client:
            client.request("GET", target.path or "/")
            with client.getresponse() as response:
                return str(response.status)
    except (OSError, http.client.HTTPException, ValueError):
        return "unavailable"


def run_check(args: argparse.Namespace) -> int:
    """Run one complete monitoring cycle and return the process exit code."""
    metrics = collect_system_metrics(args.disk_path, args.cpu_interval)
    backup = check_backup_log(args.backup_log)
    overall, warnings = evaluate_health(
        metrics, backup,
        cpu_threshold=args.cpu_threshold,
        disk_threshold=args.disk_threshold,
        memory_threshold=args.memory_threshold,
        max_backup_age_hours=args.max_backup_age_hours,
    )
    # Collection errors carry technical detail, so they are appended as
    # extra diagnostic warnings (the plain-English warning already exists).
    warnings.extend(f"Diagnostic: {error}" for error in metrics["errors"])
    if args.tcp is not None:
        host, port = args.tcp
        endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        result = check_tcp(args.tcp, args.tcp_timeout or 2.0)
        if args.tcp_alert_after:
            args.tcp_failures = 0 if result == "connected" else args.tcp_failures + 1
            if args.tcp_failures == args.tcp_alert_after:
                logger.warning("TCP alert for %s after %d consecutive failures", endpoint, args.tcp_failures)
        if result != "connected":
            warnings.append(f"TCP service {endpoint}: {result}.")
    paused = maintenance_active(args.http_maintenance, metrics["timestamp"])
    if paused:
        args.http_failures = 0
        if not args.json:
            print("HTTP probe skipped during scheduled maintenance.")
    elif args.http_health:
        started = time.perf_counter()
        http_status = check_http(args.http_health, args.http_timeout or 5.0)
        http_elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        if (args.http_warn_ms is not None and http_status.isdigit()
                and http_elapsed_ms > args.http_warn_ms):
            warnings.append(f"HTTP response took {http_elapsed_ms:.2f} ms, exceeding {args.http_warn_ms:g} ms.")
        if args.http_alert_after:
            args.http_failures = 0 if http_status.startswith("2") else args.http_failures + 1
            if args.http_failures == args.http_alert_after:
                logger.warning("HTTP alert after %d consecutive failures", args.http_failures)
        if not http_status.startswith("2"):
            warnings.append(f"HTTP health check: {http_status}.")
        if not args.json:
            print(f"HTTP health check: {http_status} ({http_elapsed_ms:.2f} ms)")
    # Re-derive the overall status so that ANY warning shown on screen is
    # also reflected in the saved status and the exit code.
    overall = STATUS_WARNING if warnings else STATUS_OK

    if not args.json:
        print_dashboard(metrics, backup, overall, warnings)
        if args.tcp is not None and result == "connected":
            print(f"TCP service {endpoint}: {result}")

    record = {
        "timestamp": metrics["timestamp"].isoformat(timespec="seconds"),
        "hostname": metrics["hostname"],
        "cpu_usage": metrics["cpu_usage"],
        "memory_usage": metrics["memory_usage"],
        "disk_path": os.path.realpath(metrics["disk_path"]),
        "disk_usage": metrics["disk_usage"],
        "backup_status": backup["status"],
        "overall_status": overall,
        "warning_details": "\n".join(warnings),
    }
    if args.http_health and not paused:
        if args.http_label:
            record["http_label"] = args.http_label
        record.update(http_status=http_status, http_elapsed_ms=http_elapsed_ms)
    try:
        init_database(args.database)
        save_health_check(args.database, record, keep_last=args.keep_last)
    except (sqlite3.Error, OSError) as exc:
        # A failure of the monitoring tool itself, not of the monitored system.
        logger.error("Could not save monitoring record to %s: %s", args.database, exc)
        if not args.json:
            print(f"ERROR: Monitoring record could NOT be saved ({exc}).")
            print(SEPARATOR)
        return EXIT_ERROR

    if args.json:
        if args.tcp is not None:
            record["tcp"] = {"address": host, "port": port, "status": result}
        if paused:
            record["http_skipped"] = "maintenance"
        print(json.dumps(record))
    else:
        print("Monitoring record saved successfully.")
        print(SEPARATOR)
    return EXIT_OK if overall == STATUS_OK else EXIT_WARNING


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def print_endpoint_csv(records):
    writer = csv.writer(sys.stdout, lineterminator="\n", quoting=csv.QUOTE_ALL)
    writer.writerow(["endpoint", "hostname", "checks", "successful", "uptime_percent",
                     "responses", "average_ms", "p95_ms", "peak_ms"])
    for label, hosts in sorted(endpoint_uptime(records).items()):
        for host, sample in sorted(hosts.items()):
            times = sample.get("latency", {})
            writer.writerow([csv_cell(label), csv_cell(host), sample["checks"], sample["successful"],
                             sample["percent"], times.get("responses", 0), times.get("average_ms"),
                             times.get("p95_ms"), times.get("peak_ms")])


def print_csv(records):
    fields = ("id", "timestamp", "hostname", "cpu_usage", "memory_usage", "disk_usage",
              "backup_status", "overall_status", "warning_details")
    writer = csv.writer(sys.stdout, lineterminator="\n", quoting=csv.QUOTE_ALL)
    writer.writerow(fields)
    for record in records:
        writer.writerow([csv_cell(record[field]) for field in fields])


def write_html_report(path: Path, records: list[dict[str, Any]]) -> None:
    """Create an offline report. Treat every stored field as untrusted text."""
    warnings = sum(row["overall_status"] == STATUS_WARNING for row in records)
    headings = ("Timestamp", "Host", "CPU", "Memory", "Disk", "Backup", "Status", "Details")
    with path.open("x", encoding="utf-8") as out:
        out.write("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Server health report</title>
<style>
body {font: 1rem/1.5 system-ui; background: #f1f5f9; color: #162840; margin: 4vw}
h1 {margin-bottom: 0}
section {overflow-x: auto; border-radius: .7rem; background: white}
table {width: 100%; border-collapse: collapse; text-align: left}
caption {padding: 1rem; text-align: left}
th, td {padding: .8rem; border-bottom: 1px solid #dce4ed; vertical-align: top}
th {background: #18344d; color: white}
td {min-width: 5em; overflow-wrap: anywhere}
td:last-child {min-width: 14em; white-space: pre-wrap}
.warning {background: #fff4d9; color: #713b00}
@media print {section {overflow: visible} td, td:last-child {min-width: 0} body {font-size: 9pt}}
</style></head><body><main><h1>Server health report</h1>
""")
        out.write(f"<p>Checks: {len(records)} &middot; Warnings: {warnings}</p>")
        if records:
            out.write('<section tabindex="0" aria-label="Check history"><table>'
                      '<caption>Saved checks, newest first</caption><thead><tr>')
            for heading in headings:
                out.write(f'<th scope="col">{heading}</th>')
            out.write("</tr></thead><tbody>")
            for row in records:
                out.write('<tr class="warning">' if row["overall_status"] == STATUS_WARNING else "<tr>")
                cells = (row["timestamp"], row["hostname"], format_percent(row["cpu_usage"]),
                         format_percent(row["memory_usage"]), format_percent(row["disk_usage"]),
                         row["backup_status"], row["overall_status"], row["warning_details"] or "")
                for value in cells:
                    out.write(f"<td>{escape(str(value))}</td>")
                out.write("</tr>")
            out.write("</tbody></table></section>")
        else:
            out.write("<p>No matching checks.</p>")
        out.write("</main></body></html>")


def check_uptime(endpoints, minimum):
    """Compare raw sample counts before rounding percentages for display."""
    below = []
    for label, hosts in sorted(endpoints.items()):
        for host, counts in sorted(hosts.items()):
            if 100 * counts["successful"] / counts["checks"] < minimum:
                below.append({"endpoint": label, "hostname": host})
    return {"minimum_percent": minimum, "below_target": below, "has_samples": bool(endpoints)}


def show_history(args: argparse.Namespace) -> int:
    """Print saved history and return the process exit code."""
    try:
        args.database.stat()  # exists() can report a database it may not look at as missing.
        limit = args.history * 2 if args.trend or args.trend_json else args.history
        records = get_recent_checks(args.database, limit,
                                    warnings_only=args.warnings_only, hostname=args.hostname,
                                    backup_status=args.backup_status,
                                    since=args.since, until=args.until)
    except (FileNotFoundError, NotADirectoryError):
        if not (args.trend or args.trend_json or args.html or args.summary or args.csv or args.endpoint_csv or args.json):
            print(f"No monitoring records found (database {args.database} does not exist yet).")
            return EXIT_OK
        records = []
    except (sqlite3.Error, OSError) as exc:
        logger.error("Could not read history from %s: %s", args.database, exc)
        print(f"ERROR: Could not read monitoring history ({exc}).",
              file=sys.stderr if args.json or args.summary_json or args.trend_json or args.csv or args.endpoint_csv or args.html else sys.stdout)
        return EXIT_ERROR
    if args.html:
        try:
            write_html_report(args.html, records)
        except OSError as exc:
            print(f"ERROR: Could not create report ({exc}).", file=sys.stderr)
            return EXIT_ERROR
    elif args.trend_json:
        print(json.dumps(trend_report(records, args.history)))
    elif args.trend:
        print_trend(records, args.history)
    elif args.summary:
        report = summary_report(records, {
            "cpu_usage": args.cpu_threshold, "memory_usage": args.memory_threshold,
            "disk_usage": args.disk_threshold,
        })
        if args.max_check_age_hours is not None:
            report["freshness"] = sample_freshness(records, args.max_check_age_hours, datetime.now(timezone.utc))
        if args.forecast_same_disk:
            report["disk_forecast"] = disk_forecast(records)
        target = None
        if args.min_uptime is not None:
            target = check_uptime(report["http_endpoints"], args.min_uptime)
            report["uptime_target"] = target
        if args.summary_json:
            print(json.dumps(report, allow_nan=False))
        else:
            print_summary(report)
            if target:
                print(f"Minimum sampled endpoint uptime: {args.min_uptime:g}%")
                if not target["has_samples"]:
                    print("No labelled HTTP samples.")
                for item in target["below_target"]:
                    print(f"Below target: {item['endpoint']!r} on {item['hostname']!r}")
        if target and not target["has_samples"]:
            return EXIT_ERROR
        if target and target["below_target"]:
            return EXIT_WARNING
    elif args.endpoint_csv:
        print_endpoint_csv(records)
    elif args.csv:
        print_csv(records)
    elif args.json:
        print(json.dumps(records))
    else:
        print_history(records)
    return EXIT_OK


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point: parse arguments, run the requested action, return exit code."""
    args = parse_arguments(argv)  # Exits with code 2 on invalid arguments.
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if args.log_dir is None:
        return run_monitor(args)
    try:
        handler = diagnostic_handler(args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: Cannot open diagnostic log ({exc}).", file=sys.stderr)
        return EXIT_ERROR
    logger.addHandler(handler)
    try:
        return run_monitor(args)
    finally:
        logger.removeHandler(handler)
        handler.close()


def diagnostic_handler(args):
    """Reserve only monitor.log and its numbered copies in the chosen directory."""
    copies = args.log_copies or 3
    protected = [args.database, args.backup_log, args.config, args.html]
    for number in range(copies + 1):
        path = args.log_dir / ("monitor.log" if not number else f"monitor.log.{number}")
        if path.is_symlink() or any(
            other and (path.resolve() == other.resolve()
                       or (path.exists() and other.exists() and path.samefile(other)))
            for other in protected
        ):
            raise ValueError("choose a separate diagnostic directory")
    handler = RotatingFileHandler(args.log_dir / "monitor.log", encoding="utf-8",
                                  maxBytes=(args.log_kib or 1024) * 1024, backupCount=copies)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    return handler


def run_monitor(args: argparse.Namespace) -> int:
    if args.history is not None:
        return show_history(args)

    if psutil is None:
        print(
            "ERROR: The 'psutil' package is not installed.\n"
            "Install it with:  python -m pip install -r requirements.txt",
            file=sys.stderr,
        )
        return EXIT_ERROR

    if args.interval is None:
        return run_check(args)
    args.http_failures = 0
    args.tcp_failures = 0
    completed = 0
    result = EXIT_OK
    try:
        while True:
            code = run_check(args)
            sys.stdout.flush()
            if code == EXIT_ERROR:
                return code
            if code == EXIT_WARNING:
                result = code
            completed += 1
            if completed == args.count:
                return result
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):  # Not in IDLE or under pythonw.exe.
        # Redirected output on Windows cannot show every character. Escape those, do not crash.
        sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
