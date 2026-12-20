#!/usr/bin/env python3
"""Backfill FileInfo.Size for GCS-backed Mattermost uploads stuck at -1.

See README.md for the root cause, usage, and cron setup.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sys
import tempfile
import time
from urllib.parse import urlparse

log = logging.getLogger("gcs-size-fix")

LOCK_PATH = "/var/lock/mm-gcs-size-fix.lock"
STATE_PATH = "/var/lock/mm-gcs-size-fix.state"
MAX_ERRORS = 20
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def build_key(prefix: str, path: str) -> str:
    """Object key in the bucket: path prefix + FileInfo.Path."""
    prefix = (prefix or "").strip("/")
    path = (path or "").lstrip("/")
    return f"{prefix}/{path}" if prefix else path


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}")
    return number


def _section(cfg: dict, name: str) -> dict:
    section = cfg.get(name) or {}
    if not isinstance(section, dict):
        raise SystemExit(f"{name} in config is not an object")
    return section


def _config_str(section: dict, key: str) -> str:
    value = section.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SystemExit(f"config value {key} is not a string")
    return value


def _config_bool(section: dict, key: str, default: bool) -> bool:
    value = section.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise SystemExit(f"config value {key} is not a boolean")
    return value


def _config_int(section: dict, key: str, default: int) -> int:
    value = section.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise SystemExit(f"config value {key} is not an integer")
    return value


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    lowered = raw.strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    raise SystemExit(f"environment variable {name} is not a boolean: {raw!r}")


def load_settings(config_path: str | None) -> dict:
    """Settings from Mattermost config.json, Mattermost MM_* environment
    overrides, then this script's MM_* overrides, in that order of
    increasing precedence.

    Defaults mirror Mattermost's own FileSettings defaults: endpoint
    s3.amazonaws.com, SSL on, Signature V4, request timeout 30000 ms.
    """
    cfg: dict = {}
    config_missing = False
    if config_path:
        try:
            with open(config_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except FileNotFoundError:
            config_missing = True
        except OSError as exc:
            raise SystemExit(str(exc)) from exc
        except ValueError as exc:
            raise SystemExit(f"cannot parse {config_path}: {exc}") from exc
        if not isinstance(cfg, dict):
            raise SystemExit(f"{config_path} does not contain a JSON object")

    sql = _section(cfg, "SqlSettings")
    files = _section(cfg, "FileSettings")

    # Mattermost environment overrides use MM_<SECTION>_<FIELD> with the
    # field name uppercased and no separators, e.g.
    # MM_FILESETTINGS_AMAZONS3ENDPOINT. The script's own shorter names win.
    settings = {
        "sql_driver": _config_str(sql, "DriverName"),
        "file_driver": _config_str(files, "DriverName"),
        "dsn": _config_str(sql, "DataSource"),
        "endpoint": _config_str(files, "AmazonS3Endpoint"),
        "bucket": _config_str(files, "AmazonS3Bucket"),
        "prefix": _config_str(files, "AmazonS3PathPrefix"),
        "region": _config_str(files, "AmazonS3Region"),
        "access_key": _config_str(files, "AmazonS3AccessKeyId"),
        "secret_key": _config_str(files, "AmazonS3SecretAccessKey"),
        "ssl": _config_bool(files, "AmazonS3SSL", True),
        "sign_v2": _config_bool(files, "AmazonS3SignV2", False),
        "trace": _config_bool(files, "AmazonS3Trace", False),
        "request_timeout_ms": _config_int(
            files, "AmazonS3RequestTimeoutMilliseconds", 30000
        ),
    }
    mm_env_map = {
        "sql_driver": "MM_SQLSETTINGS_DRIVERNAME",
        "file_driver": "MM_FILESETTINGS_DRIVERNAME",
        "dsn": "MM_SQLSETTINGS_DATASOURCE",
        "endpoint": "MM_FILESETTINGS_AMAZONS3ENDPOINT",
        "bucket": "MM_FILESETTINGS_AMAZONS3BUCKET",
        "prefix": "MM_FILESETTINGS_AMAZONS3PATHPREFIX",
        "region": "MM_FILESETTINGS_AMAZONS3REGION",
        "access_key": "MM_FILESETTINGS_AMAZONS3ACCESSKEYID",
        "secret_key": "MM_FILESETTINGS_AMAZONS3SECRETACCESSKEY",  # nosec B105 - env name
    }
    script_env_map = {
        "dsn": "MM_DSN",
        "endpoint": "MM_S3_ENDPOINT",
        "bucket": "MM_S3_BUCKET",
        "prefix": "MM_S3_PREFIX",
        "region": "MM_S3_REGION",
        "access_key": "MM_S3_ACCESS_KEY",
        "secret_key": "MM_S3_SECRET_KEY",  # nosec B105 - env name
    }
    for env_map in (mm_env_map, script_env_map):
        for key, env in env_map.items():
            if os.environ.get(env):
                settings[key] = os.environ[env]
    for key, env_names in (
        ("ssl", ("MM_FILESETTINGS_AMAZONS3SSL", "MM_S3_SSL")),
        ("sign_v2", ("MM_FILESETTINGS_AMAZONS3SIGNV2", "MM_S3_SIGN_V2")),
        ("trace", ("MM_FILESETTINGS_AMAZONS3TRACE",)),
    ):
        for env in env_names:
            value = _env_bool(env)
            if value is not None:
                settings[key] = value
    timeout_env = os.environ.get(
        "MM_FILESETTINGS_AMAZONS3REQUESTTIMEOUTMILLISECONDS"
    ) or os.environ.get("MM_S3_REQUEST_TIMEOUT_MS")
    if timeout_env:
        try:
            settings["request_timeout_ms"] = int(timeout_env)
        except ValueError as exc:
            raise SystemExit(
                f"request timeout environment value is not an integer: {timeout_env!r}"
            ) from exc
    if settings["request_timeout_ms"] <= 0:
        raise SystemExit("AmazonS3RequestTimeoutMilliseconds must be positive")

    if settings["sql_driver"] and settings["sql_driver"].lower() != "postgres":
        raise SystemExit(
            f"SqlSettings.DriverName is {settings['sql_driver']!r}, "
            "this script only handles postgres."
        )
    if settings["file_driver"] and settings["file_driver"].lower() != "amazons3":
        raise SystemExit(
            f"FileSettings.DriverName is {settings['file_driver']!r}, "
            "expected 'amazons3' (GCS via S3 interop)."
        )

    if not settings["endpoint"]:
        settings["endpoint"] = "s3.amazonaws.com"
    missing = [
        k for k in ("dsn", "bucket", "access_key", "secret_key") if not settings.get(k)
    ]
    if missing:
        hint = f"config file {config_path} not found and " if config_missing else ""
        raise SystemExit(
            f"{hint}missing settings: {', '.join(missing)} "
            "(pass --config, set the Mattermost MM_FILESETTINGS_*/"
            "MM_SQLSETTINGS_* environment variables, or set MM_DSN, "
            "MM_S3_BUCKET, MM_S3_ACCESS_KEY and MM_S3_SECRET_KEY)"
        )

    endpoint = settings["endpoint"].strip()
    if "://" not in endpoint:
        endpoint = ("https://" if settings["ssl"] else "http://") + endpoint
    parsed = urlparse(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SystemExit(f"invalid S3 endpoint: {settings['endpoint']!r}")
    if (
        parsed.scheme == "http"
        and settings["ssl"]
        and parsed.hostname not in LOCAL_HOSTS
    ):
        raise SystemExit(
            "S3 endpoint uses http but FileSettings.AmazonS3SSL is true; "
            "fix the endpoint or set AmazonS3SSL to false in the "
            "Mattermost config if plaintext is intended"
        )
    settings["endpoint"] = endpoint.rstrip("/")
    if not settings["region"]:
        # boto3 needs a region for Signature V4 signing even against GCS.
        settings["region"] = "us-east-1"
    return settings


def acquire_lock(path: str):
    """Take the run lock. Returns the open file object, or None when
    another run holds it. Other OSErrors propagate: a lock path that
    cannot be opened is an operator error, not a concurrent run.

    O_NOFOLLOW refuses a pre-planted symlink at the lock path.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    lock_fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        return None
    except BaseException:
        lock_fh.close()
        raise
    return lock_fh


def load_cursor(path: str) -> tuple[int, str] | None:
    """Resume position (CreateAt, Id) from the previous run, if any."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return int(data["create_at"]), str(data["id"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("ignoring unreadable state file %r: %s", path, exc)
        return None


def save_cursor(path: str, cursor: tuple[int, str] | None) -> None:
    """Persist the resume position atomically; None clears it so the
    next run starts from the oldest row again."""
    if cursor is None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".mm-gcs-size-fix-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"create_at": cursor[0], "id": cursor[1]}, fh)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def fetch_batch(conn, cursor: tuple[int, str] | None, limit: int) -> list:
    """One page of Size=-1 rows after cursor, oldest first.

    The SELECT transaction is rolled back immediately so no database
    transaction stays open across HeadObject calls.
    """
    query = "SELECT Id, Path, CreateAt FROM FileInfo WHERE Size = -1 AND DeleteAt = 0"
    params: tuple = ()
    if cursor is not None:
        query += " AND (CreateAt, Id) > (%s, %s)"
        params = cursor
    query += " ORDER BY CreateAt ASC, Id ASC LIMIT %s"
    try:
        with conn.cursor() as cur:
            cur.execute(query, (*params, limit))
            return cur.fetchall()
    finally:
        conn.rollback()


def _error_code(exc: Exception) -> str:
    resp = getattr(exc, "response", None) or {}
    return str(resp.get("Error", {}).get("Code", ""))


def process_rows(
    conn,
    s3,
    bucket: str,
    prefix: str,
    rows: list,
    *,
    dry_run: bool,
    missing_on_403: bool = False,
    deadline: float | None = None,
    error_budget: int = MAX_ERRORS,
) -> tuple[dict, int]:
    """HeadObject each row and write sizes back, one commit per row so
    a single bad row cannot roll back the batch. Returns counts and
    how many rows were processed (less than len(rows) when the error
    budget or deadline stops the batch early)."""
    counts = {"scanned": 0, "fixed": 0, "missing": 0, "errors": 0}
    processed = 0
    for file_id, path, _create_at in rows:
        if counts["errors"] >= error_budget:
            log.error("too many errors, aborting this run")
            break
        if deadline is not None and time.monotonic() >= deadline:
            log.warning("time budget reached, stopping this run")
            break
        processed += 1
        counts["scanned"] += 1
        key = build_key(prefix, path)
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
            size = int(head["ContentLength"])
        except Exception as exc:  # noqa: BLE001 - logged, counted, next row
            code = _error_code(exc)
            missing_codes = {"404", "NoSuchKey"}
            if missing_on_403:
                missing_codes |= {"403", "Forbidden", "AccessDenied"}
            if code in missing_codes:
                counts["missing"] += 1
                log.warning("missing in GCS, skipped: id=%r key=%r", file_id, key)
            else:
                counts["errors"] += 1
                log.warning("stat failed: id=%r key=%r err=%s", file_id, key, exc)
            continue
        if size < 0:
            counts["errors"] += 1
            log.warning("bad size from GCS: id=%r key=%r size=%s", file_id, key, size)
            continue
        if dry_run:
            counts["fixed"] += 1
            log.info("[dry-run] would fix id=%r key=%r size=%s", file_id, key, size)
            continue
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE FileInfo SET Size = %s, UpdateAt = %s"
                    " WHERE Id = %s AND Size = -1",
                    (size, int(time.time() * 1000), file_id),
                )
                rowcount = cur.rowcount
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - logged, counted, next row
            conn.rollback()
            counts["errors"] += 1
            log.warning("update failed: id=%r err=%s", file_id, exc)
            continue
        if rowcount == 1:
            counts["fixed"] += 1
        else:
            log.warning("row changed under us, skipped: id=%r", file_id)
    return counts, processed


def run(
    conn,
    s3,
    *,
    bucket: str,
    prefix: str,
    limit: int,
    batch_size: int,
    dry_run: bool,
    cursor: tuple[int, str] | None = None,
    missing_on_403: bool = False,
    deadline: float | None = None,
) -> tuple[dict, tuple[int, str] | None]:
    """Scan at most `limit` rows in cursor order. Missing and error
    rows still advance the cursor, so they cannot block the queue
    within a run; the returned cursor is persisted by the caller so
    they cannot block later runs either. Returns total counts and the
    cursor to resume from (None when the scan reached the end)."""
    total = {"scanned": 0, "fixed": 0, "missing": 0, "errors": 0}
    wrapped = False
    while total["scanned"] < limit and total["errors"] < MAX_ERRORS:
        if deadline is not None and time.monotonic() >= deadline:
            log.warning("time budget reached, stopping this run")
            break
        page = min(batch_size, limit - total["scanned"])
        rows = fetch_batch(conn, cursor, page)
        if not rows:
            if cursor is not None and total["scanned"] == 0 and not wrapped:
                # Resume position is past the last -1 row; start over
                # in the same run instead of wasting it.
                cursor = None
                wrapped = True
                continue
            return total, None
        counts, processed = process_rows(
            conn,
            s3,
            bucket,
            prefix,
            rows,
            dry_run=dry_run,
            missing_on_403=missing_on_403,
            deadline=deadline,
            error_budget=MAX_ERRORS - total["errors"],
        )
        for key in total:
            total[key] += counts[key]
        if processed:
            last = rows[processed - 1]
            cursor = (int(last[2]), str(last[0]))
        if processed < len(rows):
            break
        if len(rows) < page:
            return total, None
    return total, cursor


def exit_code(total: dict, *, fail_on_missing: bool = False) -> int:
    if total["errors"] > 0:
        return 1
    if fail_on_missing and total["missing"] > 0:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill FileInfo.Size=-1 rows from GCS (HeadObject)."
    )
    parser.add_argument(
        "--config",
        default="/opt/mattermost/config/config.json",
        help="Mattermost config.json (default: %(default)s)",
    )
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="ignore config.json; use environment variables only",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        default=500,
        help="max rows scanned per run (default: %(default)s)",
    )
    parser.add_argument(
        "--batch-size",
        type=positive_int,
        default=100,
        help="rows per SELECT page (default: %(default)s)",
    )
    parser.add_argument(
        "--max-seconds",
        type=positive_int,
        default=540,
        help="stop starting new rows after this many seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change, write nothing, keep the saved scan position",
    )
    parser.add_argument(
        "--missing-on-403",
        action="store_true",
        help="treat HeadObject 403 as a missing object; only use when "
        "the credentials cannot list the bucket, otherwise a wrong "
        "credential looks like every file is missing",
    )
    parser.add_argument(
        "--fail-on-missing",
        action="store_true",
        help="exit non-zero when files are missing from GCS "
        "(errors always exit non-zero)",
    )
    parser.add_argument("--lock-file", default=LOCK_PATH)
    parser.add_argument("--state-file", default=STATE_PATH)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        settings = load_settings(None if args.no_config else args.config)
    except SystemExit as exc:
        log.error("%s", exc)
        return 1
    if settings["trace"]:
        log.warning(
            "FileSettings.AmazonS3Trace is on in the Mattermost config; "
            "not enabling boto3 debug logging here because it prints "
            "signed request headers"
        )

    try:
        import boto3
        import psycopg
        from botocore.config import Config as BotoConfig
    except ImportError:
        log.error('need "psycopg[binary]" and boto3: pip install -r requirements.txt')
        return 1

    try:
        lock_fh = acquire_lock(args.lock_file)
    except OSError as exc:
        log.error("cannot open lock file %r: %s", args.lock_file, exc)
        return 1
    if lock_fh is None:
        log.info("another run is in progress, exiting")
        return 0

    with lock_fh:
        read_timeout = max(1, settings["request_timeout_ms"] // 1000)
        s3 = boto3.client(
            "s3",
            endpoint_url=settings["endpoint"],
            aws_access_key_id=settings["access_key"],
            aws_secret_access_key=settings["secret_key"],
            region_name=settings["region"],
            config=BotoConfig(
                signature_version="s3" if settings["sign_v2"] else "s3v4",
                connect_timeout=min(10, read_timeout),
                read_timeout=read_timeout,
                retries={"max_attempts": 3},
            ),
        )
        cursor = load_cursor(args.state_file)
        try:
            with psycopg.connect(settings["dsn"], autocommit=False) as conn:
                total, next_cursor = run(
                    conn,
                    s3,
                    bucket=settings["bucket"],
                    prefix=settings["prefix"],
                    limit=args.limit,
                    batch_size=args.batch_size,
                    dry_run=args.dry_run,
                    cursor=cursor,
                    missing_on_403=args.missing_on_403,
                    deadline=time.monotonic() + args.max_seconds,
                )
        except Exception as exc:  # noqa: BLE001 - top-level, logged
            log.error("run failed: %s", exc)
            return 1
        if not args.dry_run:
            try:
                save_cursor(args.state_file, next_cursor)
            except OSError as exc:
                log.error("cannot save state file %r: %s", args.state_file, exc)
                return 1
    log.info(
        "done: scanned=%d fixed=%d missing=%d errors=%d dry_run=%s",
        total["scanned"],
        total["fixed"],
        total["missing"],
        total["errors"],
        args.dry_run,
    )
    return exit_code(total, fail_on_missing=args.fail_on_missing)


if __name__ == "__main__":
    sys.exit(main())
