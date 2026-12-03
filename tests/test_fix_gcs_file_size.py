import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "fix_gcs_file_size", REPO_ROOT / "fix-gcs-file-size.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "prefix,path,expected",
    [
        ("", "20261204/abc/file.pdf", "20261204/abc/file.pdf"),
        ("mm", "20261204/abc/file.pdf", "mm/20261204/abc/file.pdf"),
        ("mm/", "/20261204/abc/file.pdf", "mm/20261204/abc/file.pdf"),
        ("a/b", "x", "a/b/x"),
    ],
)
def test_build_key(prefix, path, expected):
    assert load_script().build_key(prefix, path) == expected


def fake_config(tmp_path, **overrides):
    cfg = {
        "SqlSettings": {
            "DriverName": "postgres",
            "DataSource": "postgres://mmuser:fake@127.0.0.1:5432/mattermost?sslmode=disable",
        },
        "FileSettings": {
            "DriverName": "amazons3",
            "AmazonS3Endpoint": "storage.googleapis.com",
            "AmazonS3Bucket": "fake-bucket",
            "AmazonS3PathPrefix": "mm",
            "AmazonS3AccessKeyId": "fake-key",
            "AmazonS3SecretAccessKey": "fake-secret",
        },
    }
    for section, values in overrides.items():
        cfg.setdefault(section, {}).update(values)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path)


def test_load_settings_from_config(tmp_path):
    settings = load_script().load_settings(fake_config(tmp_path))
    assert settings["bucket"] == "fake-bucket"
    assert settings["endpoint"] == "https://storage.googleapis.com"
    assert settings["prefix"] == "mm"
    assert settings["dsn"].startswith("postgres://")


def test_load_settings_env_overrides_config(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_S3_BUCKET", "override-bucket")
    settings = load_script().load_settings(fake_config(tmp_path))
    assert settings["bucket"] == "override-bucket"


def test_load_settings_rejects_wrong_driver(tmp_path):
    path = fake_config(tmp_path, FileSettings={"DriverName": "local"})
    with pytest.raises(SystemExit):
        load_script().load_settings(path)


def test_load_settings_missing_file(tmp_path):
    with pytest.raises(SystemExit):
        load_script().load_settings(str(tmp_path / "nope.json"))


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, rows):
        self.select_cursor = FakeCursor(rows)
        self.update_cursor = FakeCursor()
        self.calls = 0

    def cursor(self):
        self.calls += 1
        return self.select_cursor if self.calls == 1 else self.update_cursor


class FakeS3:
    def __init__(self, sizes):
        self.sizes = sizes

    def head_object(self, Bucket, Key):  # noqa: N803 - boto3 naming
        return {"ContentLength": self.sizes[Key]}


def test_run_batch_dry_run_writes_nothing():
    mod = load_script()
    conn = FakeConn([("id-1", "20261204/a.pdf"), ("id-2", "20261204/b.pdf")])
    s3 = FakeS3({"mm/20261204/a.pdf": 123, "mm/20261204/b.pdf": 456})
    counts = mod.run_batch(conn, s3, "fake-bucket", "mm", 500, dry_run=True)
    assert counts == {"scanned": 2, "fixed": 2, "missing": 0, "errors": 0}
    assert conn.update_cursor.executed == []


def test_run_batch_updates_sizes():
    mod = load_script()
    conn = FakeConn([("id-1", "20261204/a.pdf")])
    s3 = FakeS3({"mm/20261204/a.pdf": 123})
    counts = mod.run_batch(conn, s3, "fake-bucket", "mm", 500, dry_run=False)
    assert counts["fixed"] == 1
    query, params = conn.update_cursor.executed[0]
    assert "UPDATE FileInfo SET Size" in query
    assert params[0] == 123
    assert params[2] == "id-1"
