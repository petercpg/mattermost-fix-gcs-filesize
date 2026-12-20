# mattermost-fix-gcs-filesize

Backfill Mattermost `FileInfo.Size` stuck at -1 for uploads stored on GCS via the S3-compatible endpoint.

## The problem

When Mattermost stores files on Google Cloud Storage through the S3-compatible endpoint (`storage.googleapis.com`), every uploaded file gets `FileInfo.Size = -1`, and clients show "-1 B". The files themselves are fine; only the size metadata is wrong.

Root cause: Mattermost's S3 backend passes an unknown length (`objSize = -1`) to minio-go. minio-go v7.3.0 short-circuits Google endpoints to a single PUT, which echoes the input size instead of the real byte count. The multipart path that fills in the real size is never taken for GCS. See [Mattermost #37323](https://github.com/mattermost/mattermost/issues/37323) for the same code path with a different symptom.

## What this does

`fix-gcs-file-size.py` runs on a schedule (for example, every 10 minutes). Each run:

1. Scans at most `--limit` rows from `FileInfo` where `Size = -1` and `DeleteAt = 0`, oldest first, in `--batch-size` pages.
2. Asks GCS for the real size (`HeadObject`) of each file.
3. Writes the real size back to the `FileInfo` row, one commit per row.

It only touches rows where `Size = -1`. Files missing from GCS are skipped and logged. A lock file prevents overlapping runs.

The scan position is saved to a state file (`/var/lock/mm-gcs-size-fix.state` by default) and the next run resumes after it, wrapping back to the oldest row at the end. Missing or error rows therefore cannot block the queue: they are retried on a later pass, and newer rows still get fixed in the meantime. `--dry-run` writes nothing and does not advance the saved position. A run also stops starting new rows after `--max-seconds` (default 540) or 20 errors.

Exit code is non-zero when any row errored. Missing files alone exit zero; pass `--fail-on-missing` to make them fail the run too.

## Usage

Requirements: Python 3.10+, PostgreSQL, network access to the Mattermost database and to GCS.

```sh
pip install --require-hashes -r requirements.txt
python3 fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500 --dry-run
python3 fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500
```

### Configuration

Settings are read from the Mattermost config so the script follows the server instead of duplicating values:

- `SqlSettings.DriverName` and `SqlSettings.DataSource`
- `FileSettings.DriverName`, `AmazonS3Endpoint`, `AmazonS3Bucket`, `AmazonS3PathPrefix`, `AmazonS3Region`, `AmazonS3AccessKeyId`, `AmazonS3SecretAccessKey`, `AmazonS3SSL`, `AmazonS3SignV2`, `AmazonS3RequestTimeoutMilliseconds`

Missing fields use Mattermost's own defaults: endpoint `s3.amazonaws.com`, SSL on, Signature V4, request timeout 30000 ms. An `http://` endpoint is refused while `AmazonS3SSL` is true, except for localhost. `AmazonS3Trace` is deliberately not honoured: boto3 debug logging prints signed request headers.

Precedence, lowest to highest:

1. `config.json`
2. Mattermost environment overrides, e.g. `MM_SQLSETTINGS_DATASOURCE`, `MM_FILESETTINGS_AMAZONS3ENDPOINT`, `MM_FILESETTINGS_AMAZONS3SSL`
3. This script's overrides: `MM_DSN`, `MM_S3_ENDPOINT`, `MM_S3_BUCKET`, `MM_S3_PREFIX`, `MM_S3_REGION`, `MM_S3_ACCESS_KEY`, `MM_S3_SECRET_KEY`, `MM_S3_SSL`, `MM_S3_SIGN_V2`, `MM_S3_REQUEST_TIMEOUT_MS`

With `--no-config`, or when the config file does not exist but the environment provides everything, no config file is needed.

If the credentials cannot list the bucket, GCS may answer `403` instead of `404` for a missing object. `--missing-on-403` treats that as missing; only enable it when that is known to be the case, otherwise a wrong credential looks like every file is missing.

The lock and state files default to `/var/lock/mm-gcs-size-fix.lock` and `/var/lock/mm-gcs-size-fix.state`. If the cron user cannot write there, point `--lock-file` and `--state-file` at a directory it owns. Do not run an old version (which locked in `/tmp`) at the same time as this one.

Cron (every 10 minutes, as the `mattermost` user):

```cron
*/10 * * * * mattermost /usr/bin/python3 /opt/mattermost/scripts/fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500 >> /var/log/mattermost/gcs-size-fix.log 2>&1
```

## Limitations

- This is a band-aid, not a fix. New uploads keep landing at -1, so the job has to keep running until the server-side fix lands (a `StatObject` after upload when `PutObject` reports a negative size).
- It writes directly to the Mattermost database. It only updates `Size` and `UpdateAt` on rows where `Size = -1`, but check one file in a client after the first run to confirm the size displays correctly.
- Mattermost has no index on `FileInfo.Size`, so the scan query walks rows in `CreateAt` order. On a large table, check with `EXPLAIN` and consider a partial index. This changes the Mattermost schema, so it is an operator decision, not something the script does:

  ```sql
  CREATE INDEX CONCURRENTLY idx_fileinfo_size_neg1
      ON FileInfo (CreateAt, Id)
      WHERE Size = -1 AND DeleteAt = 0;
  ```

## Development

```sh
pip install --require-hashes -r requirements.txt -r requirements-dev.txt
python3 -m pytest
ruff check .
ruff format --check fix-gcs-file-size.py tests/
```

Direct dependencies are pinned in `requirements.in` and `requirements-dev.in`; the `.txt` files are compiled from them with exact versions and hashes for every transitive dependency:

```sh
uv pip compile --universal --generate-hashes --python-version 3.10 requirements.in -o requirements.txt
uv pip compile --universal --generate-hashes --python-version 3.10 requirements-dev.in -o requirements-dev.txt
```
