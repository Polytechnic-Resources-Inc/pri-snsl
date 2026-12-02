"""Offline regression tests for the daily report's date and write boundaries.

Extract only selected functions: importing daily_report would load live configuration.
All data and service functions below are synthetic.
"""

import ast
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "daily_report.py"
WORKFLOW = ROOT / ".github" / "workflows" / "daily-report.yml"


def isolated_function(name, namespace):
    definitions = [
        node for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    assert definitions, f"Missing function: {name}"
    function = definitions[-1]
    function.decorator_list = []
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace[name]


class TestSafeReportMode(unittest.TestCase):
    def test_test_mode_never_calls_email_or_sheets_and_uses_selected_date(self):
        email_calls = []
        sheets_calls = []
        cleanup_calls = []
        synthetic_scan = {"id": "synthetic"}
        query = FakeScansQuery()
        query.data = [synthetic_scan]
        namespace = {
            "Client": object,
            "datetime": datetime,
            "timedelta": timedelta,
            "timezone": timezone,
            "ZoneInfo": ZoneInfo,
            "sys": sys,
            "os": SimpleNamespace(remove=lambda path: cleanup_calls.append(path)),
            "REPORT_RECIPIENTS": "synthetic@example.invalid",
            "get_supabase_client": lambda: query,
            "group_scans": lambda scans: {"synthetic": scans},
            "generate_excel_report": lambda *args: "synthetic-build.xlsx",
            "generate_qb_import_file": lambda *args: "synthetic-qb.xlsx",
            "send_email": lambda *args: email_calls.append(args),
            "backup_to_google_sheets": lambda *args: sheets_calls.append(args),
        }
        isolated_function("fetch_scans_for_date", namespace)
        main = isolated_function("main", namespace)
        with patch.object(sys, "argv", ["daily_report.py", "2026-07-15", "--test"]):
            with redirect_stdout(io.StringIO()):
                main()
        self.assertEqual(query.bounds, {
            "start": "2026-07-15T04:00:00+00:00",
            "end": "2026-07-16T04:00:00+00:00",
        })
        self.assertEqual(email_calls, [])
        self.assertEqual(sheets_calls, [])
        self.assertEqual(cleanup_calls, [])

    def test_workflow_test_mode_propagates_the_selected_date(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        step = text.split("      - name: Generate and send report", 1)[1]
        env_block, run_block = step.split("        run: |", 1)
        script = textwrap.dedent(run_block.split("      - name: Report complete", 1)[0])
        self.assertIn("REPORT_DATE: ${{ github.event.inputs.report_date }}", env_block)
        self.assertIn("TEST_MODE: ${{ github.event.inputs.test_mode }}", env_block)
        self.assertNotIn("${{", script)  # Inputs must not be interpolated into shell source.
        for line in script.splitlines():
            command = line.strip()
            self.assertTrue(
                not command or command.startswith(("if [", "elif [", "else", "fi", "python scripts/daily_report.py", "echo ", "exit ")),
                f"Unexpected workflow command: {command}",
            )
        fake_python = 'python() { printf "%s\\n" "$@"; }\n'
        bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else "/bin/bash"
        for date, mode, expected in (
            ("2026-07-15", "true", ["scripts/daily_report.py", "2026-07-15", "--test"]),
            ("", "true", ["scripts/daily_report.py", "--test"]),
            ("2026-07-15", "false", ["scripts/daily_report.py", "2026-07-15"]),
        ):
            with self.subTest(date=date, mode=mode):
                result = subprocess.run(
                    [bash, "-c", fake_python + script],
                    env={"PATH": os.environ["PATH"], "REPORT_DATE": date, "TEST_MODE": mode},
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(result.stdout.splitlines(), expected)
        rejected = subprocess.run(
            [bash, "-c", fake_python + script],
            env={"PATH": os.environ["PATH"], "REPORT_DATE": "2026-07-15$(printf BAD)", "TEST_MODE": "true"},
            capture_output=True, text=True,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("Invalid report date format", rejected.stderr)

    def test_normal_mode_retains_email_and_sheet_backup(self):
        called = []
        namespace = {
            "datetime": datetime, "sys": sys,
            "os": SimpleNamespace(remove=lambda path: called.append("cleanup")),
            "get_supabase_client": lambda: object(),
            "fetch_scans_for_date": lambda client, day: [{"id": "synthetic"}],
            "group_scans": lambda scans: {},
            "generate_excel_report": lambda *args: "synthetic-build.xlsx",
            "generate_qb_import_file": lambda *args: "synthetic-qb.xlsx",
            "send_email": lambda *args: called.append("email"),
            "backup_to_google_sheets": lambda *args: called.append("sheets"),
        }
        main = isolated_function("main", namespace)
        with patch.object(sys, "argv", ["daily_report.py", "2026-07-15"]):
            with redirect_stdout(io.StringIO()):
                main()
        self.assertEqual(called, ["email", "sheets", "cleanup", "cleanup"])

    def test_default_yesterday_uses_eastern_date_even_when_runner_is_utc(self):
        class UtcRunnerClock(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2026, 7, 16, 1, tzinfo=timezone.utc)
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        selected = []
        namespace = {
            "datetime": UtcRunnerClock, "timedelta": timedelta, "ZoneInfo": ZoneInfo,
            "sys": sys, "REPORT_RECIPIENTS": "synthetic@example.invalid",
            "get_supabase_client": lambda: object(),
            "fetch_scans_for_date": lambda client, day: (selected.append(day), [])[1],
        }
        main = isolated_function("main", namespace)
        with patch.object(sys, "argv", ["daily_report.py", "--test"]):
            with redirect_stdout(io.StringIO()):
                main()
        self.assertEqual([day.date().isoformat() for day in selected], ["2026-07-14"])

    def test_active_info_mode_describes_eastern_calendar_not_fixed_offset(self):
        main = isolated_function("main", {"datetime": datetime, "sys": sys})
        output = io.StringIO()
        with patch.object(sys, "argv", ["daily_report.py", "--info"]):
            with redirect_stdout(output), self.assertRaises(SystemExit) as exit_status:
                main()
        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn("America/New_York", output.getvalue())
        self.assertNotIn("timedelta(hours=-5)", output.getvalue())


class FakeScansQuery:
    def __init__(self):
        self.bounds = {}
        self.data = []

    def table(self, name):
        assert name == "scans"
        return self

    def select(self, columns):
        return self

    def gte(self, column, value):
        self.bounds["start"] = value
        return self

    def lt(self, column, value):
        self.bounds["end"] = value
        return self

    def order(self, column):
        return self

    def execute(self):
        return self


class TestEasternCalendar(unittest.TestCase):
    def test_query_uses_eastern_midnights_for_standard_daylight_and_transitions(self):
        cases = [
            ("2026-01-15", "2026-01-15T05:00:00+00:00", "2026-01-16T05:00:00+00:00", 24),
            ("2026-07-15", "2026-07-15T04:00:00+00:00", "2026-07-16T04:00:00+00:00", 24),
            ("2026-03-08", "2026-03-08T05:00:00+00:00", "2026-03-09T04:00:00+00:00", 23),
            ("2026-11-01", "2026-11-01T04:00:00+00:00", "2026-11-02T05:00:00+00:00", 25),
        ]
        namespace = {
            "Client": object,
            "datetime": datetime,
            "timedelta": timedelta,
            "timezone": timezone,
            "ZoneInfo": ZoneInfo,
        }
        fetch = isolated_function("fetch_scans_for_date", namespace)
        for day, start, end, hours in cases:
            with self.subTest(day=day), redirect_stdout(io.StringIO()):
                query = FakeScansQuery()
                fetch(query, datetime.fromisoformat(day))
                self.assertEqual(query.bounds, {"start": start, "end": end})
                self.assertEqual(
                    (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 3600,
                    hours,
                )

    def test_display_uses_timezone_database_for_both_dst_transitions(self):
        format_timestamp = isolated_function(
            "format_eastern_timestamp", {"datetime": datetime, "timezone": timezone, "ZoneInfo": ZoneInfo}
        )
        cases = {
            "2026-01-15T05:30:00Z": "2026-01-15 00:30:00",
            "2026-07-15T04:30:00+00:00": "2026-07-15 00:30:00",
            "2026-07-15T05:30:00+01:00": "2026-07-15 00:30:00",
            "2026-03-08T06:30:00Z": "2026-03-08 01:30:00",
            "2026-03-08T07:30:00Z": "2026-03-08 03:30:00",
            "2026-11-01T05:30:00Z": "2026-11-01 01:30:00",
            "2026-11-01T06:30:00Z": "2026-11-01 01:30:00",
            "invalid": "invalid",
            "": "",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(format_timestamp(raw), expected)

    def test_all_report_display_paths_use_the_eastern_formatter(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        for name, expected_count in (("generate_excel_report", 2), ("backup_to_google_sheets", 1)):
            with self.subTest(function=name):
                function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
                calls = [
                    node for node in ast.walk(function)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "format_eastern_timestamp"
                ]
                self.assertEqual(len(calls), expected_count)

    def test_workbook_timestamp_headers_say_eastern_not_est(self):
        function = next(
            node for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == "generate_excel_report"
        )
        headers = [node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        self.assertEqual(headers.count("Timestamp (Eastern)"), 2)
        self.assertNotIn("Timestamp (EST)", headers)


if __name__ == "__main__":
    unittest.main()
