"""Offline tests for scripts/data_export.py (nightly data export).

Synthetic data only. No network: HTTP is replaced by fake sessions.
Run: python -m unittest tests/test_data_export.py -v
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import data_export  # noqa: E402

SECRET_SERIAL = "SN-SYNTHETIC-777"


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.content = content
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeRest:
    """Minimal PostgREST double supporting order, gt filter, limit and exact count."""

    def __init__(self, tables):
        self.tables = tables
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        table = urlparse(url).path.rsplit("/", 1)[-1]
        params = dict(params or {})
        self.calls.append((table, params, dict(headers or {})))
        rows = self.tables[table]
        pk = data_export.TABLES[table]
        if params.get("limit") == "1" and "count=exact" in (headers or {}).get("Prefer", ""):
            return FakeResponse(payload=rows[:1], headers={"Content-Range": f"0-0/{len(rows)}"})
        ordered = sorted(rows, key=lambda r: r[pk])
        for key, val in params.items():
            if key == pk and val.startswith("gt."):
                bound = val[3:]
                ordered = [r for r in ordered if str(r[pk]) > bound] if isinstance(ordered[0][pk] if ordered else "", str) \
                    else [r for r in ordered if r[pk] > int(bound)]
        limit = int(params.get("limit", 1000))
        return FakeResponse(payload=ordered[:limit])


def synthetic_tables(n_scans=2500):
    scans = [
        {"id": i, "part_id": "P1", "serial_number": f"S{i:06d}", "operator_name": "Op A",
         "created_at": "2026-12-01T12:00:00+00:00", "raw_scan": None, "meta": {"k": i}}
        for i in range(1, n_scans + 1)
    ]
    scans[min(10, n_scans - 1)]["serial_number"] = SECRET_SERIAL
    tables = {name: [] for name in data_export.TABLES}
    tables["scans"] = scans
    tables["serial_units"] = [{"serial_number": f"U{i:04d}", "status": "AVAILABLE"} for i in range(1, 1201)]
    tables["operators"] = [{"id": 1, "name": "Op A"}]
    return tables


class TestFetch(unittest.TestCase):
    def test_keyset_pagination_returns_every_row_once(self):
        rest = FakeRest(synthetic_tables())
        rows, count = data_export.fetch_table(rest, "https://x.supabase.co", "anon", "scans", page_size=1000)
        self.assertEqual(count, 2500)
        self.assertEqual([r["id"] for r in rows], list(range(1, 2501)))
        page_calls = [p for t, p, h in rest.calls if t == "scans" and p.get("limit") == "1000"]
        self.assertEqual(len(page_calls), 3)
        self.assertEqual(page_calls[1]["id"], "gt.1000")
        self.assertEqual(page_calls[0]["order"], "id.asc")

    def test_text_primary_key_table(self):
        rest = FakeRest(synthetic_tables())
        rows, count = data_export.fetch_table(rest, "https://x.supabase.co", "anon", "serial_units", page_size=500)
        self.assertEqual(count, 1200)
        self.assertEqual(len({r["serial_number"] for r in rows}), 1200)

    def test_empty_table(self):
        rest = FakeRest(synthetic_tables())
        rows, count = data_export.fetch_table(rest, "https://x.supabase.co", "anon", "stations")
        self.assertEqual((rows, count), ([], 0))


class TestArchive(unittest.TestCase):
    def test_zip_contains_lossless_and_readable_copies_with_verified_manifest(self):
        tables = synthetic_tables(50)
        results = {name: (rows, len(rows)) for name, rows in tables.items()}
        data = data_export.build_archive(results, started_utc="2026-12-03T08:30:00Z", source_ref="abc", git_sha="deadbeef")
        zf = zipfile.ZipFile(io.BytesIO(data))
        manifest = json.loads(zf.read("manifest.json"))
        self.assertEqual(manifest["tables"]["scans"]["rows"], 50)
        self.assertEqual(manifest["tables"]["scans"]["count_check"], "match")
        for name in data_export.TABLES:
            for ext in ("jsonl", "csv"):
                member = f"{name}.{ext}"
                self.assertIn(member, zf.namelist())
                body = zf.read(member)
                self.assertEqual(manifest["tables"][name]["files"][member]["sha256"], hashlib.sha256(body).hexdigest())
        first = json.loads(zf.read("scans.jsonl").splitlines()[0])
        self.assertEqual(first["meta"], {"k": 1})
        self.assertIsNone(first["raw_scan"])

    def test_count_mismatch_is_recorded(self):
        tables = synthetic_tables(5)
        results = {name: (rows, len(rows)) for name, rows in tables.items()}
        results["scans"] = (tables["scans"], 7)
        data = data_export.build_archive(results, started_utc="t", source_ref="r", git_sha="s")
        manifest = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("manifest.json"))
        self.assertEqual(manifest["tables"]["scans"]["count_check"], "differs")
        self.assertFalse(data_export.counts_ok(manifest))


class FakeDrive:
    def __init__(self, md5_override=None):
        self.md5_override = md5_override
        self.uploaded = None

    def post(self, url, data=None, headers=None, timeout=None):
        self.uploaded = data
        return FakeResponse(payload={"id": "file123", "name": "x.zip"})

    def get(self, url, params=None, timeout=None):
        body = self.uploaded
        # extract the zip part from the multipart body for checksum
        start = body.index(b"PK")
        end = body.rindex(b"\r\n--")
        zip_bytes = body[start:end]
        md5 = self.md5_override or hashlib.md5(zip_bytes).hexdigest()
        return FakeResponse(payload={"id": "file123", "size": str(len(zip_bytes)), "md5Checksum": md5})


class TestUpload(unittest.TestCase):
    def _zip(self):
        tables = synthetic_tables(3)
        return data_export.build_archive({n: (r, len(r)) for n, r in tables.items()}, "t", "r", "s")

    def test_upload_is_read_back_and_verified(self):
        drive = FakeDrive()
        meta = data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
        self.assertEqual(meta["id"], "file123")
        self.assertIn(b'"parents": ["folderX"]', drive.uploaded)

    def test_checksum_mismatch_fails(self):
        with self.assertRaises(data_export.ExportError):
            data_export.upload_to_drive(FakeDrive(md5_override="0" * 32), self._zip(), "export.zip", "folderX")


class TestMain(unittest.TestCase):
    def test_missing_drive_folder_fails_before_any_network_call(self):
        env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_KEY": "anon"}
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(data_export.main([]), 2)

    def test_local_run_writes_zip_and_never_prints_row_data(self):
        rest = FakeRest(synthetic_tables(30))
        env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_KEY": "anon"}
        with tempfile.TemporaryDirectory() as tmp, \
             unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", return_value=rest):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = data_export.main(["--local-dir", tmp])
            self.assertEqual(code, 0)
            files = list(Path(tmp).glob("pri-snsl-export_*.zip"))
            self.assertEqual(len(files), 1)
        log = out.getvalue()
        self.assertNotIn(SECRET_SERIAL, log)
        self.assertNotIn("Op A", log)
        self.assertIn("scans", log)


class TestWorkflow(unittest.TestCase):
    def test_workflow_is_scheduled_read_only_and_uses_secrets_via_env(self):
        text = (ROOT / ".github" / "workflows" / "data-export.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("contents: read", text)
        self.assertIn("BACKUP_DRIVE_FOLDER_ID: ${{ secrets.BACKUP_DRIVE_FOLDER_ID }}", text)
        self.assertNotRegex(text, r"run:.*\$\{\{\s*secrets\.")
        self.assertNotIn("upload-artifact", text)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
