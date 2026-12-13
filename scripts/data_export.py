#!/usr/bin/env python3
"""Nightly export of the PRI-SNSL Supabase tables to a Google Shared Drive.

Why: the Supabase project is on the Free plan, which has no project backups.
This job keeps a dated, checksummed copy of every table off Supabase.

What it does (read-only on Supabase):
  1. Reads every row of each table through the public REST API, ordered by
     primary key, in pages (keyset pagination), and records the exact row count.
  2. Builds one zip: <table>.jsonl (lossless, for restore) and <table>.csv
     (readable) per table, plus manifest.json with row counts and SHA-256.
  3. Uploads the zip to a Google Drive folder (Shared Drive) using the existing
     service account, then reads the file back and compares MD5 and size.

It never prints row contents (the GitHub repository and its logs are public).
Exit codes: 0 ok, 1 export/upload/count failure, 2 configuration error.

Environment:
  SUPABASE_URL, SUPABASE_KEY   project URL and the anon key already used by the app
  GSHEET_CREDENTIALS_JSON      base64 service-account JSON (same secret as the Sheets backup)
  BACKUP_DRIVE_FOLDER_ID       Drive folder ID in a Shared Drive the service account can write to

Local run without upload:  python scripts/data_export.py --local-dir <folder>
"""
import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

# table -> primary key column (from pg_constraint, 2026-12-02)
TABLES = {
    "scans": "id",
    "serial_units": "serial_number",
    "serial_events": "id",
    "flagged_scans": "id",
    "operators": "id",
    "stations": "id",
    "part_map": "id",
    "part_number_patterns": "id",
    "allocation_ranges": "id",
}
PAGE_SIZE = 1000
TIMEOUT = 60
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
ALLOWED_UPLOAD_HOSTS = frozenset({"www.googleapis.com", "upload.googleapis.com"})
ALLOWED_UPLOAD_PATHS = frozenset({"/upload/drive/v3/files", "/resumable/upload/drive/v3/files"})
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
SAFE_DRIVE_REASONS = frozenset({
    "authError",
    "backendError",
    "badRequest",
    "dailyLimitExceeded",
    "domainPolicy",
    "fileSizeLimitExceeded",
    "forbidden",
    "insufficientFilePermissions",
    "insufficientPermissions",
    "internalError",
    "invalid",
    "invalidCredentials",
    "notFound",
    "rateLimitExceeded",
    "storageQuotaExceeded",
    "teamDriveFileLimitExceeded",
    "userRateLimitExceeded",
})


class ExportError(Exception):
    pass


def make_session():
    import requests

    return requests.Session()


def _rest_headers(key, extra=None):
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def fetch_table(session, base_url, key, table, page_size=PAGE_SIZE):
    """Return (rows, exact_count_before_reading) for one table."""
    url = f"{base_url.rstrip('/')}/rest/v1/{table}"
    pk = TABLES[table]
    resp = session.get(url, params={"select": pk, "limit": "1"},
                       headers=_rest_headers(key, {"Prefer": "count=exact"}), timeout=TIMEOUT)
    resp.raise_for_status()
    content_range = resp.headers.get("Content-Range", "")
    try:
        count = int(content_range.rsplit("/", 1)[1])
    except (IndexError, ValueError):
        raise ExportError(f"{table}: no exact count returned")

    rows, last = [], None
    while True:
        params = {"select": "*", "order": f"{pk}.asc", "limit": str(page_size)}
        if last is not None:
            params[pk] = f"gt.{last}"
        resp = session.get(url, params=params, headers=_rest_headers(key), timeout=TIMEOUT)
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, list):
            raise ExportError(f"{table}: unexpected response")
        rows.extend(page)
        if len(page) < page_size:
            break
        last = page[-1][pk]
    return rows, count


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def _table_files(rows):
    jsonl = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows).encode("utf-8")
    columns = []
    for row in rows:
        for col in row:
            if col not in columns:
                columns.append(col)
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_csv_value(row.get(c)) for c in columns])
    return jsonl, buf.getvalue().encode("utf-8-sig")


def build_archive(results, started_utc, source_ref, git_sha):
    """results: {table: (rows, exact_count)} -> zip bytes with manifest.json."""
    manifest = {
        "system": "PRI-SNSL",
        "source_project_ref": source_ref,
        "export_started_utc": started_utc,
        "export_finished_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": git_sha,
        "note": "Tables are read one after another, not as a single database snapshot. "
                "jsonl is the lossless copy; csv is for reading (empty cell = null).",
        "tables": {},
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for table, (rows, count) in results.items():
            jsonl, csv_bytes = _table_files(rows)
            files = {}
            for name, body in ((f"{table}.jsonl", jsonl), (f"{table}.csv", csv_bytes)):
                zf.writestr(name, body)
                files[name] = {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            pk = TABLES.get(table)
            manifest["tables"][table] = {
                "rows": len(rows),
                "count_at_start": count,
                "count_check": "match" if len(rows) == count else "differs",
                "max_primary_key": max((r[pk] for r in rows), default=None) if pk else None,
                "files": files,
            }
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True, default=str))
    return out.getvalue()


def counts_ok(manifest):
    return all(t["count_check"] == "match" for t in manifest["tables"].values())


def drive_session(credentials_b64):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    info = json.loads(base64.b64decode(credentials_b64).decode("utf-8"))
    creds = Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/drive"])
    return AuthorizedSession(creds)


def _header_get(headers, name):
    target = name.lower()
    for k, v in (headers or {}).items():
        if k.lower() == target:
            return v
    return None


def _validate_upload_location(upload_url):
    if (
        not isinstance(upload_url, str)
        or not upload_url
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in upload_url)
    ):
        raise ExportError("Drive resumable upload did not return a valid Location header")
    parsed = urlparse(upload_url)
    if parsed.scheme != "https":
        raise ExportError("Drive resumable upload returned an unexpected Location URL (scheme)")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.netloc.lower() not in ALLOWED_UPLOAD_HOSTS
    ):
        raise ExportError("Drive resumable upload returned an unexpected Location URL (host)")
    if parsed.path not in ALLOWED_UPLOAD_PATHS or parsed.params:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (path)")
    if parsed.fragment:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (fragment)")
    if not parsed.query:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (upload_id)")
    try:
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (query)")
    if "" in query:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (query)")
    upload_ids = query.get("upload_id", [])
    if len(upload_ids) != 1 or not upload_ids[0]:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (upload_id)")
    if "uploadType" in query and query["uploadType"] != ["resumable"]:
        raise ExportError("Drive resumable upload returned an unexpected Location URL (uploadType)")
    return upload_url


def _clean_folder_id(folder_id):
    cleaned = (folder_id or "").strip()
    if not cleaned:
        raise ExportError("BACKUP_DRIVE_FOLDER_ID is empty")
    if not FOLDER_ID_RE.fullmatch(cleaned):
        raise ExportError("BACKUP_DRIVE_FOLDER_ID must be a bare Drive folder ID")
    return cleaned


def _parse_drive_size(raw_size):
    if isinstance(raw_size, bool):
        raise ExportError("Drive read-back returned invalid file size")
    if isinstance(raw_size, int):
        if raw_size < 0:
            raise ExportError("Drive read-back returned invalid file size")
        return raw_size
    if isinstance(raw_size, str) and raw_size.isascii() and raw_size.isdigit():
        return int(raw_size)
    raise ExportError("Drive read-back returned invalid file size")


def _raise_for_drive_status(resp, step):
    if resp.status_code < 400:
        return
    reason = ""
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            errors = err.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                candidate = errors[0].get("reason")
                if isinstance(candidate, str) and candidate in SAFE_DRIVE_REASONS:
                    reason = candidate
    detail = f"HTTP {resp.status_code}"
    if reason:
        detail += f", reason={reason}"
    raise ExportError(f"Drive {step} failed ({detail})")


def upload_to_drive(session, data, filename, folder_id):
    """Upload zip bytes via resumable upload, read back, and verify MD5 and size."""
    folder_id = _clean_folder_id(folder_id)
    metadata = json.dumps({"name": filename, "parents": [folder_id], "mimeType": "application/zip"}).encode("utf-8")
    init_resp = session.post(
        f"{DRIVE_UPLOAD}?uploadType=resumable&supportsAllDrives=true&fields=id,name",
        data=metadata,
        headers={
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "application/zip",
            "X-Upload-Content-Length": str(len(data)),
        },
        timeout=TIMEOUT,
    )
    _raise_for_drive_status(init_resp, "upload init")
    if not (200 <= init_resp.status_code < 300):
        raise ExportError(f"Drive upload init returned unexpected HTTP {init_resp.status_code}")
    upload_url = _validate_upload_location(_header_get(init_resp.headers, "Location"))

    put_resp = session.put(
        upload_url,
        data=data,
        headers={
            "Content-Type": "application/zip",
            "Content-Length": str(len(data)),
        },
        timeout=180,
    )
    _raise_for_drive_status(put_resp, "upload")
    if put_resp.status_code not in (200, 201):
        raise ExportError(f"Drive resumable upload returned unexpected HTTP {put_resp.status_code}")
    try:
        uploaded = put_resp.json()
    except ValueError:
        raise ExportError("Drive resumable upload returned invalid JSON")
    if not isinstance(uploaded, dict):
        raise ExportError("Drive resumable upload response missing file id")
    file_id = uploaded.get("id")
    if not isinstance(file_id, str) or not FOLDER_ID_RE.fullmatch(file_id):
        raise ExportError("Drive resumable upload response returned invalid file id")

    check = session.get(
        f"{DRIVE_FILES}/{file_id}",
        params={"fields": "id,size,md5Checksum", "supportsAllDrives": "true"},
        timeout=TIMEOUT,
    )
    _raise_for_drive_status(check, "read-back")
    if not (200 <= check.status_code < 300):
        raise ExportError(f"Drive read-back returned unexpected HTTP {check.status_code}")
    try:
        meta = check.json()
    except ValueError:
        raise ExportError("Drive read-back returned invalid JSON")
    if not isinstance(meta, dict):
        raise ExportError("Drive read-back returned unexpected response")
    remote_size = _parse_drive_size(meta.get("size"))
    if meta.get("id") != file_id or meta.get("md5Checksum") != hashlib.md5(data).hexdigest() or remote_size != len(data):
        raise ExportError("Drive read-back does not match the uploaded file")
    return meta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--local-dir", help="write the zip here and skip the Drive upload")
    args = parser.parse_args(argv)

    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_KEY", "").strip()
    folder = os.environ.get("BACKUP_DRIVE_FOLDER_ID", "").strip()
    creds = os.environ.get("GSHEET_CREDENTIALS_JSON", "").strip()
    missing = [n for n, v in (("SUPABASE_URL", url), ("SUPABASE_KEY", key)) if not v]
    if not args.local_dir:
        missing += [n for n, v in (("BACKUP_DRIVE_FOLDER_ID", folder), ("GSHEET_CREDENTIALS_JSON", creds)) if not v]
    if missing:
        print(f"[ERROR] Missing configuration: {', '.join(missing)}", file=sys.stderr)
        return 2
    if not args.local_dir:
        try:
            folder = _clean_folder_id(folder)
        except ExportError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2

    started = datetime.now(timezone.utc)
    stamp = started.strftime("%Y-%m-%dT%H%MZ")
    source_ref = (urlparse(url).hostname or "").split(".")[0]
    try:
        session = make_session()
        results = {}
        for table in TABLES:
            rows, count = fetch_table(session, url, key, table)
            results[table] = (rows, count)
            print(f"[OK] {table}: {len(rows)} rows (count at start {count})")
        data = build_archive(results, started.strftime("%Y-%m-%dT%H:%M:%SZ"), source_ref,
                             os.environ.get("GITHUB_SHA", "local"))
        manifest = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("manifest.json"))
        if not results["scans"][0]:
            raise ExportError("scans returned no rows")
        filename = f"pri-snsl-export_{stamp}.zip"
        print(f"[OK] archive {filename}: {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}")
        if args.local_dir:
            os.makedirs(args.local_dir, exist_ok=True)
            with open(os.path.join(args.local_dir, filename), "wb") as fh:
                fh.write(data)
            print(f"[OK] written locally ({args.local_dir})")
        else:
            upload_to_drive(drive_session(creds), data, filename, folder)
            print("[OK] uploaded to Drive and verified")
        if not counts_ok(manifest):
            print("[WARN] row count changed during export; see manifest.json (job marked failed)", file=sys.stderr)
            return 1
        return 0
    except ExportError as exc:
        print(f"[ERROR] export failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # report type only; messages may echo URLs or data
        print(f"[ERROR] export failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
