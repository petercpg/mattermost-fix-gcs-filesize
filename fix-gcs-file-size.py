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
import time

log = logging.getLogger("gcs-size-fix")

LOCK_PATH = "/tmp/mm-gcs-size-fix.lock"
MAX_ERRORS = 20


def build_key(prefix: str, path: str) -> str:
    """Object key in the bucket: path prefix + FileInfo.Path."""
    prefix = (prefix or "").strip("/")
    path = (path or "").lstrip("/")
    return f"{prefix}/{path}" if prefix else path


def load_settings(config_path: str | None) -> dict:
    """Return {'dsn': ..., 'endpoint': ..., 'bucket': ..., 'prefix': ...,
    'access_key': ..., 'secret_key': ...} from config.json + env overrides."""
    settings: dict = {}
    if config_path:
        try:
            with open(config_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except OSError as exc:
            raise SystemExit(str(exc)) from exc
        sql = cfg.get("SqlSettings", {})
        if (sql.get("DriverName") or "").lower() != "postgres":
            raise SystemExit(
                f"SqlSettings.DriverName is {sql.get('DriverName')!r}, "
                "this script only handles postgres."
            )
        files = cfg.get("FileSettings", {})
        if (files.get("DriverName") or "").lower() != "amazons3":
            raise SystemExit(
                f"FileSettings.DriverName is {files.get('DriverName')!r}, "
                "expected 'amazons3' (GCS via S3 interop)."
            )
        settings = {
            "dsn": sql.get("DataSource", ""),
            "endpoint": files.get("AmazonS3Endpoint", ""),
            "bucket": files.get("AmazonS3Bucket", ""),
            "prefix": files.get("AmazonS3PathPrefix", ""),
            "access_key": files.get("AmazonS3AccessKeyId", ""),
            "secret_key": files.get("AmazonS3SecretAccessKey", ""),
        }
    env_map = {
        "dsn": "MM_DSN",
        "endpoint": "MM_S3_ENDPOINT",
        "bucket": "MM_S3_BUCKET",
        "prefix": "MM_S3_PREFIX",
        "access_key": "MM_S3_ACCESS_KEY",
        "secret_key": "MM_S3_SECRET_KEY",
    }
    for key, env in env_map.items():
        if os.environ.get(env):
            settings[key] = os.environ[env]
    missing = [k for k in ("dsn", "endpoint", "bucket", "access_key", "secret_key")
               if not settings.get(k)]
    if missing:
        raise SystemExit(
            f"missing settings: {', '.join(missing)} "
            "(pass --config or set the MM_* env vars)"
        )
    endpoint = settings["endpoint"]
    if "://" not in endpoint:
        endpoint = "https://" + endpoint
    settings["endpoint"] = endpoint.rstrip("/")
    return settings


def run_batch(conn, s3, bucket: str, prefix: str, limit: int,
              dry_run: bool) -> dict:
    """Fix one batch of Size=-1 rows. Returns counts."""
    counts = {"scanned": 0, "fixed": 0, "missing": 0, "errors": 0}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT Id, Path FROM FileInfo"
            " WHERE Size = -1 AND DeleteAt = 0"
            " ORDER BY CreateAt ASC, Id ASC LIMIT %s",
            (limit,),
        )
        rows = cur.fetchall()
    counts["scanned"] = len(rows)
    if not rows:
        return counts
    now_ms = int(time.time() * 1000)
    for file_id, path in rows:
        key = build_key(prefix, path)
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
            size = int(head["ContentLength"])
        except Exception as exc:  # noqa: BLE001 - logged, counted, next row
            resp = getattr(exc, "response", None) or {}
            code = str(resp.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey"):
                counts["missing"] += 1
                log.warning("missing in GCS, skipped: id=%s key=%s", file_id, key)
                continue
            counts["errors"] += 1
            log.warning("stat failed: id=%s key=%s err=%s", file_id, key, exc)
            if counts["errors"] >= MAX_ERRORS:
                log.error("too many errors, aborting this run")
                break
            continue
        if size < 0:
            counts["errors"] += 1
            log.warning("bad size from GCS: id=%s key=%s size=%s", file_id, key, size)
            continue
        if dry_run:
            counts["fixed"] += 1
            log.info("[dry-run] would fix id=%s key=%s size=%s", file_id, key, size)
            continue
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE FileInfo SET Size = %s, UpdateAt = %s"
                " WHERE Id = %s AND Size = -1",
                (size, now_ms, file_id),
            )
            if cur.rowcount == 1:
                counts["fixed"] += 1
            else:
                log.warning("row changed under us, skipped: id=%s", file_id)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill FileInfo.Size=-1 rows from GCS (HeadObject).")
    parser.add_argument("--config", default="/opt/mattermost/config/config.json",
                        help="Mattermost config.json (default: %(default)s)")
    parser.add_argument("--limit", type=int, default=500,
                        help="max rows per run (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would change, write nothing")
    parser.add_argument("--lock-file", default=LOCK_PATH)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    try:
        settings = load_settings(args.config)
    except (OSError, ValueError, SystemExit) as exc:
        log.error("%s", exc)
        return 1

    try:
        import boto3
        import psycopg
        from botocore.config import Config as BotoConfig
    except ImportError:
        log.error('need "psycopg[binary]" and boto3: pip install "psycopg[binary]" boto3')
        return 1

    try:
        lock_fh = open(args.lock_file, "w", encoding="utf-8")
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.info("another run is in progress, exiting")
        return 0

    s3 = boto3.client(
        "s3",
        endpoint_url=settings["endpoint"],
        aws_access_key_id=settings["access_key"],
        aws_secret_access_key=settings["secret_key"],
        region_name="us-east-1",
        config=BotoConfig(signature_version="s3v4",
                          connect_timeout=10, read_timeout=30,
                          retries={"max_attempts": 3}),
    )
    total = {"scanned": 0, "fixed": 0, "missing": 0, "errors": 0}
    try:
        with psycopg.connect(settings["dsn"], autocommit=False) as conn:
            while True:
                counts = run_batch(conn, s3, settings["bucket"],
                                   settings["prefix"], args.limit, args.dry_run)
                for key in total:
                    total[key] += counts[key]
                if args.dry_run:
                    conn.rollback()
                else:
                    conn.commit()
                if counts["scanned"] < args.limit or counts["errors"] >= MAX_ERRORS:
                    break
                if counts["scanned"] == 0:
                    break
    except Exception as exc:  # noqa: BLE001 - top-level, logged
        log.error("run failed: %s", exc)
        return 1
    log.info("done: scanned=%d fixed=%d missing=%d errors=%d dry_run=%s",
             total["scanned"], total["fixed"], total["missing"],
             total["errors"], args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
