# mattermost-fix-gcs-filesize

Backfill Mattermost `FileInfo.Size` stuck at -1 for uploads stored on GCS via the S3-compatible endpoint.

## The problem

When Mattermost stores files on Google Cloud Storage through the S3-compatible endpoint (`storage.googleapis.com`), every uploaded file gets `FileInfo.Size = -1`, and clients show "-1 B". The files themselves are fine; only the size metadata is wrong.

Root cause: Mattermost's S3 backend passes an unknown length (`objSize = -1`) to minio-go. minio-go v7.3.0 short-circuits Google endpoints to a single PUT, which echoes the input size instead of the real byte count. The multipart path that fills in the real size is never taken for GCS. See [Mattermost #37323](https://github.com/mattermost/mattermost/issues/37323) for the same code path with a different symptom.

## What this does

`fix-gcs-file-size.py` runs on a schedule (for example, every 10 minutes). Each run:

1. Selects up to N rows from `FileInfo` where `Size = -1` and `DeleteAt = 0`, oldest first.
2. Asks GCS for the real size (`HeadObject`) of each file.
3. Writes the real size back to the `FileInfo` row.

It only touches rows where `Size = -1`. Files missing from GCS are skipped and logged. A lock file prevents overlapping runs.

## Usage

Requirements: Python 3.10+, PostgreSQL, network access to the Mattermost database and to GCS.

```sh
pip install -r requirements.txt
python3 fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500 --dry-run
python3 fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500
```

Settings come from Mattermost `config.json` (`SqlSettings.DataSource`, `FileSettings.*`) and can be overridden with environment variables: `MM_DSN`, `MM_S3_ENDPOINT`, `MM_S3_BUCKET`, `MM_S3_PREFIX`, `MM_S3_ACCESS_KEY`, `MM_S3_SECRET_KEY`.

Cron (every 10 minutes, as the `mattermost` user):

```cron
*/10 * * * * mattermost /usr/bin/python3 /opt/mattermost/scripts/fix-gcs-file-size.py --config /opt/mattermost/config/config.json --limit 500 >> /var/log/mattermost/gcs-size-fix.log 2>&1
```

## Limitations

- This is a band-aid, not a fix. New uploads keep landing at -1, so the job has to keep running until the server-side fix lands (a `StatObject` after upload when `PutObject` reports a negative size).
- It writes directly to the Mattermost database. It only updates `Size` and `UpdateAt` on rows where `Size = -1`, but check one file in a client after the first run to confirm the size displays correctly.

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest
```
