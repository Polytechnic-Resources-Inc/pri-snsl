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
    def __init__(self, status=200, payload=None, headers=None, content=b"", json_error=False):
        self.status_code = status
        self._payload = payload
        self._json_error = json_error
        self.headers = headers or {}
        self.content = content
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        if self._json_error:
            raise ValueError("not json")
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
    """Fake Google Drive HTTP session supporting resumable upload + read-back."""

    SESSION_URL = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=sess123"

    def __init__(self, md5_override=None, init_response=None, put_response=None, get_response=None):
        self.md5_override = md5_override
        self.init_response = init_response
        self.put_response = put_response
        self.get_response = get_response
        self.post_calls = []
        self.put_calls = []
        self.get_calls = []
        self.uploaded_bytes = None

    def post(self, url, data=None, headers=None, timeout=None):
        self.post_calls.append((url, data, dict(headers or {}), timeout))
        if self.init_response is not None:
            return self.init_response
        return FakeResponse(status=200, headers={"Location": self.SESSION_URL})

    def put(self, url, data=None, headers=None, timeout=None):
        self.put_calls.append((url, data, dict(headers or {}), timeout))
        self.uploaded_bytes = data
        if self.put_response is not None:
            return self.put_response
        return FakeResponse(status=200, payload={"id": "file123", "name": "x.zip"})

    def get(self, url, params=None, timeout=None):
        self.get_calls.append((url, dict(params or {}), timeout))
        if self.get_response is not None:
            return self.get_response
        zip_bytes = self.uploaded_bytes or b""
        md5 = self.md5_override or hashlib.md5(zip_bytes).hexdigest()
        return FakeResponse(payload={"id": "file123", "size": str(len(zip_bytes)), "md5Checksum": md5})


class TestUpload(unittest.TestCase):
    def _zip(self):
        tables = synthetic_tables(3)
        return data_export.build_archive({n: (r, len(r)) for n, r in tables.items()}, "t", "r", "s")

    def test_upload_uses_resumable_session_and_verifies_readback(self):
        drive = FakeDrive()
        payload = self._zip()
        meta = data_export.upload_to_drive(drive, payload, "export.zip", "folderX")
        self.assertEqual(meta["id"], "file123")

        self.assertEqual(len(drive.post_calls), 1)
        init_url, init_body, init_headers, _ = drive.post_calls[0]
        parsed = urlparse(init_url)
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get("uploadType"), ["resumable"])
        self.assertEqual(qs.get("supportsAllDrives"), ["true"])
        self.assertEqual(qs.get("fields"), ["id,name"])
        self.assertEqual(init_headers.get("Content-Type"), "application/json; charset=UTF-8")
        self.assertEqual(init_headers.get("X-Upload-Content-Type"), "application/zip")
        self.assertEqual(init_headers.get("X-Upload-Content-Length"), str(len(payload)))
        self.assertEqual(
            json.loads(init_body.decode("utf-8")),
            {"name": "export.zip", "parents": ["folderX"], "mimeType": "application/zip"},
        )

        self.assertEqual(len(drive.put_calls), 1)
        put_url, put_body, put_headers, _ = drive.put_calls[0]
        self.assertEqual(put_url, FakeDrive.SESSION_URL)
        self.assertEqual(put_body, payload)
        self.assertEqual(put_headers.get("Content-Type"), "application/zip")
        self.assertEqual(put_headers.get("Content-Length"), str(len(payload)))

    def test_upload_accepts_201_created_and_lowercase_location_header(self):
        alt_url = (
            "https://upload.googleapis.com/upload/drive/v3/files"
            "?uploadType=resumable&supportsAllDrives=true&fields=id,name&upload_id=sess456"
        )
        drive = FakeDrive(
            init_response=FakeResponse(status=200, headers={"location": alt_url}),
            put_response=FakeResponse(status=201, payload={"id": "file123", "name": "export.zip"}),
        )
        meta = data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
        self.assertEqual(meta["id"], "file123")
        self.assertEqual(drive.put_calls[0][0], alt_url)

    def test_upload_accepts_opaque_google_session_query_params(self):
        valid_urls = (
            (
                "https://www.googleapis.com/upload/drive/v3/files"
                "?uploadType=resumable&supportsAllDrives=true&fields=id,name"
                "&upload_id=AFy3sg0eeh09_fake_session&session_crd=AHSoBRWX_opaque_token"
            ),
            (
                "https://www.googleapis.com/resumable/upload/drive/v3/files"
                "?uploadType=resumable&upload_id=AFy3sg0eeh09_fake_session&session_crd=AHSoBRWX_opaque_token"
            ),
        )
        for session_url in valid_urls:
            drive = FakeDrive(init_response=FakeResponse(status=200, headers={"Location": session_url}))
            meta = data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
            self.assertEqual(meta["id"], "file123")
            self.assertEqual(drive.put_calls[0][0], session_url)

    def test_upload_rejects_missing_location_header(self):
        drive = FakeDrive(init_response=FakeResponse(status=200, headers={}))
        with self.assertRaises(data_export.ExportError):
            data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
        self.assertEqual(drive.put_calls, [])

    def test_upload_rejects_untrusted_location_url(self):
        bad_cases = (
            ("https://evil.example/upload", "(host)"),
            ("http://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1", "(scheme)"),
            ("https://storage.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1", "(host)"),
            ("https://user:pass@www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1", "(host)"),
            ("https://www.googleapis.com:8443/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1", "(host)"),
            ("https://www.googleapis.com/other/endpoint?uploadType=resumable&upload_id=TOK1", "(path)"),
            ("https://www.googleapis.com/upload/drive/v3/files.evil?uploadType=resumable&upload_id=TOK1", "(path)"),
            ("https://www.googleapis.com/upload/drive/v3/files/../other?uploadType=resumable&upload_id=TOK1", "(path)"),
            ("https://www.googleapis.com/upload/drive/v3/files;p=1?uploadType=resumable&upload_id=TOK1", "(path)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1#frag", "(fragment)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable", "(upload_id)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=", "(upload_id)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1&upload_id=TOK2", "(upload_id)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=media&upload_id=TOK1", "(uploadType)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1&=1", "(query)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1&barekey", "(query)"),
            ("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=TOK1\x00", "valid Location header"),
        )
        for bad_url, expected_reason in bad_cases:
            drive = FakeDrive(init_response=FakeResponse(status=200, headers={"Location": bad_url}))
            with self.assertRaises(data_export.ExportError) as ctx:
                data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
            msg = str(ctx.exception)
            self.assertIn(expected_reason, msg)
            for secret_marker in ("evil.example", "user:pass", "TOK1", "TOK2", "#frag", "barekey"):
                self.assertNotIn(secret_marker, msg)
            self.assertEqual(drive.put_calls, [])

    def test_upload_rejects_malformed_put_and_readback_responses(self):
        bad_puts = (
            FakeResponse(status=200, json_error=True),
            FakeResponse(status=200, payload=["not-a-dict"]),
            FakeResponse(status=200, payload={"id": 12345}),
            FakeResponse(status=200, payload={"id": "../escape"}),
        )
        for resp in bad_puts:
            drive = FakeDrive(put_response=resp)
            with self.assertRaises(data_export.ExportError):
                data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
            self.assertEqual(drive.get_calls, [])

        for resp in (FakeResponse(status=200, json_error=True), FakeResponse(status=200, payload=["list"])):
            drive = FakeDrive(get_response=resp)
            with self.assertRaises(data_export.ExportError):
                data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")

    def test_checksum_mismatch_fails(self):
        with self.assertRaises(data_export.ExportError):
            data_export.upload_to_drive(FakeDrive(md5_override="0" * 32), self._zip(), "export.zip", "folderX")

    def test_upload_strips_folder_id_whitespace(self):
        drive = FakeDrive()
        data_export.upload_to_drive(drive, self._zip(), "export.zip", "  1VtUqjJz_YZV-16JAYtuQ \r\n")
        _, init_body, _, _ = drive.post_calls[0]
        self.assertEqual(json.loads(init_body.decode("utf-8"))["parents"], ["1VtUqjJz_YZV-16JAYtuQ"])

    def test_upload_rejects_empty_or_malformed_folder_id(self):
        bad_values = (
            "   \n",
            "https://drive.google.com/drive/folders/abc123",
            "abc123?usp=sharing",
            "abc123#fragment",
            "abc123&extra=1",
            "../parent",
            "abc 123",
        )
        for bad in bad_values:
            drive = FakeDrive()
            with self.assertRaises(data_export.ExportError) as ctx:
                data_export.upload_to_drive(drive, self._zip(), "export.zip", bad)
            self.assertEqual(drive.post_calls, [])
            msg = str(ctx.exception)
            for marker in ("abc123", "usp=sharing", "fragment", "parent"):
                self.assertNotIn(marker, msg)

    def test_drive_init_http_error_surfaces_allowlisted_reason_only(self):
        err_payload = {
            "error": {
                "code": 404,
                "message": f"File not found: secretFolder999 PRIVATE-KEY-999 {SECRET_SERIAL}",
                "errors": [{"reason": "notFound", "message": "File not found: secretFolder999."}],
            }
        }
        drive = FakeDrive(init_response=FakeResponse(status=404, payload=err_payload))
        with self.assertRaises(data_export.ExportError) as ctx:
            data_export.upload_to_drive(drive, self._zip(), "export.zip", "secretFolder999")
        msg = str(ctx.exception)
        self.assertIn("404", msg)
        self.assertIn("notFound", msg)
        for forbidden in ("secretFolder999", "PRIVATE-KEY-999", SECRET_SERIAL, "File not found"):
            self.assertNotIn(forbidden, msg)
        self.assertEqual(drive.put_calls, [])

    def test_drive_put_http_error_surfaces_allowlisted_reason_only(self):
        err_payload = {
            "error": {
                "code": 403,
                "message": "Quota exceeded for sa@example.iam.gserviceaccount.com",
                "errors": [{"reason": "storageQuotaExceeded"}],
            }
        }
        drive = FakeDrive(put_response=FakeResponse(status=403, payload=err_payload))
        with self.assertRaises(data_export.ExportError) as ctx:
            data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
        msg = str(ctx.exception)
        self.assertIn("403", msg)
        self.assertIn("storageQuotaExceeded", msg)
        self.assertNotIn("gserviceaccount", msg)
        self.assertNotIn("Quota exceeded", msg)

    def test_drive_http_error_drops_unlisted_reason_and_handles_non_json(self):
        err_payload = {
            "error": {
                "code": 403,
                "message": f"Bearer SECRET-CRED-MARKER {SECRET_SERIAL}",
                "errors": [{"reason": "unlistedReason_SECRET-CRED-MARKER"}],
            }
        }
        drive = FakeDrive(put_response=FakeResponse(status=403, payload=err_payload))
        with self.assertRaises(data_export.ExportError) as ctx:
            data_export.upload_to_drive(drive, self._zip(), "export.zip", "folderX")
        msg = str(ctx.exception)
        self.assertIn("403", msg)
        self.assertNotIn("SECRET-CRED-MARKER", msg)
        self.assertNotIn(SECRET_SERIAL, msg)
        self.assertNotIn("unlistedReason", msg)

        drive2 = FakeDrive(put_response=FakeResponse(status=503, json_error=True))
        with self.assertRaises(data_export.ExportError) as ctx2:
            data_export.upload_to_drive(drive2, self._zip(), "export.zip", "folderX")
        self.assertIn("503", str(ctx2.exception))

    def test_readback_malformed_size_or_mismatched_id_raises_export_error(self):
        payload = self._zip()
        md5 = hashlib.md5(payload).hexdigest()
        for bad_size in ("not-a-number", None, True, float(len(payload)) + 0.5, -1, "-1"):
            drive = FakeDrive(get_response=FakeResponse(payload={"id": "file123", "size": bad_size, "md5Checksum": md5}))
            with self.assertRaises(data_export.ExportError):
                data_export.upload_to_drive(drive, payload, "export.zip", "folderX")
        wrong_id = FakeDrive(get_response=FakeResponse(payload={"id": "other999", "size": str(len(payload)), "md5Checksum": md5}))
        with self.assertRaises(data_export.ExportError):
            data_export.upload_to_drive(wrong_id, payload, "export.zip", "folderX")


class TestMain(unittest.TestCase):
    def test_missing_drive_folder_fails_before_any_network_call(self):
        env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_KEY": "anon"}
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(data_export.main([]), 2)

    def test_whitespace_only_drive_folder_fails_before_any_network_call(self):
        env = {
            "SUPABASE_URL": "https://x.supabase.co",
            "SUPABASE_KEY": "anon",
            "BACKUP_DRIVE_FOLDER_ID": "   \r\n",
            "GSHEET_CREDENTIALS_JSON": "e30=",
        }
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(data_export.main([]), 2)

    def test_url_drive_folder_fails_before_any_network_call_without_echoing_value(self):
        env = {
            "SUPABASE_URL": "https://x.supabase.co",
            "SUPABASE_KEY": "anon",
            "BACKUP_DRIVE_FOLDER_ID": "https://drive.google.com/drive/folders/secretFolder999",
            "GSHEET_CREDENTIALS_JSON": "e30=",
        }
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(data_export.main([]), 2)
        self.assertNotIn("secretFolder999", err.getvalue())

    def test_main_strips_drive_folder_id_before_upload(self):
        rest = FakeRest(synthetic_tables(5))
        drive = FakeDrive()
        env = {
            "SUPABASE_URL": " https://x.supabase.co ",
            "SUPABASE_KEY": " anon ",
            "BACKUP_DRIVE_FOLDER_ID": "  folderX \n",
            "GSHEET_CREDENTIALS_JSON": " e30= ",
        }
        out = io.StringIO()
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", return_value=rest), \
             unittest.mock.patch.object(data_export, "drive_session", return_value=drive):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = data_export.main([])
        self.assertEqual(code, 0)
        _, init_body, _, _ = drive.post_calls[0]
        self.assertEqual(json.loads(init_body.decode("utf-8"))["parents"], ["folderX"])
        combined = out.getvalue() + err.getvalue()
        self.assertNotIn("file123", combined)
        self.assertNotIn("folderX", combined)

    def test_main_drive_error_never_leaks_credentials_folder_or_row_data(self):
        rest = FakeRest(synthetic_tables(5))
        err_payload = {
            "error": {
                "code": 403,
                "message": f"Denied secretFolder999 PRIVATE-KEY-999 {SECRET_SERIAL}",
                "errors": [{"reason": "leak_PRIVATE-KEY-999"}],
            }
        }
        drive = FakeDrive(init_response=FakeResponse(status=403, payload=err_payload))
        env = {
            "SUPABASE_URL": "https://x.supabase.co",
            "SUPABASE_KEY": "anon",
            "BACKUP_DRIVE_FOLDER_ID": "secretFolder999",
            "GSHEET_CREDENTIALS_JSON": "e30=",
        }
        out = io.StringIO()
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", return_value=rest), \
             unittest.mock.patch.object(data_export, "drive_session", return_value=drive):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = data_export.main([])
        self.assertEqual(code, 1)
        combined = out.getvalue() + err.getvalue()
        self.assertIn("403", err.getvalue())
        for forbidden in ("secretFolder999", "PRIVATE-KEY-999", SECRET_SERIAL):
            self.assertNotIn(forbidden, combined)

    def test_main_unexpected_exception_hides_message_from_stderr(self):
        env = {
            "SUPABASE_URL": "https://x.supabase.co",
            "SUPABASE_KEY": "anon",
            "BACKUP_DRIVE_FOLDER_ID": "folderX",
            "GSHEET_CREDENTIALS_JSON": "e30=",
        }
        err = io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(data_export, "make_session", side_effect=RuntimeError("SECRET-CRED-MARKER")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = data_export.main([])
        self.assertEqual(code, 1)
        self.assertIn("RuntimeError", err.getvalue())
        self.assertNotIn("SECRET-CRED-MARKER", err.getvalue())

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
