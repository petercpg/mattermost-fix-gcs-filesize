import argparse
import importlib.util
import json
import logging
import os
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


@pytest.fixture(autouse=True)
def clean_mm_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("MM_"):
            monkeypatch.delenv(name)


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


def test_load_settings_from_config_defaults_mirror_mattermost(tmp_path):
    settings = load_script().load_settings(fake_config(tmp_path))
    assert settings["bucket"] == "fake-bucket"
    assert settings["endpoint"] == "https://storage.googleapis.com"
    assert settings["prefix"] == "mm"
    assert settings["dsn"].startswith("postgres://")
    # Mattermost FileSettings defaults: SSL on, Signature V4, 30s timeout.
    assert settings["ssl"] is True
    assert settings["sign_v2"] is False
    assert settings["request_timeout_ms"] == 30000
    assert settings["region"] == "us-east-1"


def test_load_settings_reads_mattermost_s3_fields(tmp_path):
    path = fake_config(
        tmp_path,
        FileSettings={
            "AmazonS3Endpoint": "minio.internal:9000",
            "AmazonS3SSL": False,
            "AmazonS3SignV2": True,
            "AmazonS3Region": "garage",
            "AmazonS3RequestTimeoutMilliseconds": 5000,
        },
    )
    settings = load_script().load_settings(path)
    assert settings["endpoint"] == "http://minio.internal:9000"
    assert settings["sign_v2"] is True
    assert settings["region"] == "garage"
    assert settings["request_timeout_ms"] == 5000


def test_load_settings_mattermost_env_overrides_config(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3BUCKET", "env-bucket")
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3SSL", "false")
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3ENDPOINT", "minio.internal:9000")
    settings = load_script().load_settings(fake_config(tmp_path))
    assert settings["bucket"] == "env-bucket"
    assert settings["endpoint"] == "http://minio.internal:9000"


def test_load_settings_script_env_wins_over_mattermost_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3BUCKET", "mm-env-bucket")
    monkeypatch.setenv("MM_S3_BUCKET", "script-env-bucket")
    settings = load_script().load_settings(fake_config(tmp_path))
    assert settings["bucket"] == "script-env-bucket"


def test_load_settings_env_only_without_config_file(tmp_path, monkeypatch):
    monkeypatch.setenv("MM_SQLSETTINGS_DATASOURCE", "postgres://u:p@db/mm")
    monkeypatch.setenv("MM_FILESETTINGS_DRIVERNAME", "amazons3")
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3BUCKET", "env-bucket")
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3ACCESSKEYID", "key")
    monkeypatch.setenv("MM_FILESETTINGS_AMAZONS3SECRETACCESSKEY", "secret")
    settings = load_script().load_settings(str(tmp_path / "nope.json"))
    assert settings["bucket"] == "env-bucket"
    assert settings["endpoint"] == "https://s3.amazonaws.com"


def test_load_settings_missing_file_and_env(tmp_path):
    with pytest.raises(SystemExit):
        load_script().load_settings(str(tmp_path / "nope.json"))


def test_load_settings_rejects_wrong_driver(tmp_path):
    path = fake_config(tmp_path, FileSettings={"DriverName": "local"})
    with pytest.raises(SystemExit):
        load_script().load_settings(path)


def test_load_settings_rejects_http_endpoint_when_ssl_on(tmp_path):
    path = fake_config(
        tmp_path, FileSettings={"AmazonS3Endpoint": "http://storage.googleapis.com"}
    )
    with pytest.raises(SystemExit):
        load_script().load_settings(path)


def test_load_settings_allows_http_localhost(tmp_path):
    path = fake_config(
        tmp_path, FileSettings={"AmazonS3Endpoint": "http://127.0.0.1:9000"}
    )
    settings = load_script().load_settings(path)
    assert settings["endpoint"] == "http://127.0.0.1:9000"


def test_load_settings_null_sections_do_not_crash(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"SqlSettings": None, "FileSettings": None}), encoding="utf-8"
    )
    with pytest.raises(SystemExit):
        load_script().load_settings(str(path))


@pytest.mark.parametrize("value", ["0", "-1", "-500"])
def test_positive_int_rejects_non_positive(value):
    with pytest.raises(argparse.ArgumentTypeError):
        load_script().positive_int(value)


class S3Error(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.conn.executed.append((query, params))
        if query.startswith("SELECT"):
            if len(params) == 1:
                cursor, limit = None, params[0]
            else:
                cursor, limit = (params[0], params[1]), params[2]
            rows = [
                r
                for r in self.conn.rows
                if r["size"] == -1
                and r["delete_at"] == 0
                and (cursor is None or (r["create_at"], r["id"]) > cursor)
            ]
            rows.sort(key=lambda r: (r["create_at"], r["id"]))
            self.rows = [(r["id"], r["path"], r["create_at"]) for r in rows[:limit]]
        else:
            size, _update_at, file_id = params
            if file_id in self.conn.fail_update_ids:
                raise RuntimeError("update boom")
            self.rowcount = 0
            for row in self.conn.rows:
                if row["id"] == file_id and row["size"] == -1:
                    row["size"] = size
                    self.rowcount = 1

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, rows, fail_update_ids=()):
        self.rows = [
            {
                "id": file_id,
                "path": path,
                "create_at": create_at,
                "size": -1,
                "delete_at": 0,
            }
            for file_id, path, create_at in rows
        ]
        self.fail_update_ids = set(fail_update_ids)
        self.executed = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class FakeS3:
    def __init__(self, sizes=None, errors=None):
        self.sizes = sizes or {}
        self.errors = errors or {}
        self.calls = []

    def head_object(self, Bucket, Key):
        self.calls.append(Key)
        if Key in self.errors:
            raise S3Error(self.errors[Key])
        return {"ContentLength": self.sizes[Key]}


def make_rows(count, start=0):
    return [
        (f"id-{i}", f"20261204/{i}.pdf", 1000 + i) for i in range(start, start + count)
    ]


def run(mod, conn, s3, **kwargs):
    kwargs.setdefault("bucket", "fake-bucket")
    kwargs.setdefault("prefix", "mm")
    kwargs.setdefault("limit", 500)
    kwargs.setdefault("batch_size", 100)
    kwargs.setdefault("dry_run", False)
    return mod.run(conn, s3, **kwargs)


def test_dry_run_terminates_at_limit():
    # Regression: dry-run with at least `limit` rows used to loop forever.
    mod = load_script()
    conn = FakeConn(make_rows(10))
    s3 = FakeS3({f"mm/20261204/{i}.pdf": 100 + i for i in range(10)})
    total, cursor = run(mod, conn, s3, limit=3, batch_size=2, dry_run=True)
    assert total == {"scanned": 3, "fixed": 3, "missing": 0, "errors": 0}
    assert cursor == (1002, "id-2")
    assert all(r["size"] == -1 for r in conn.rows)


def test_missing_rows_do_not_block_later_rows():
    mod = load_script()
    conn = FakeConn(make_rows(4))
    s3 = FakeS3(
        sizes={"mm/20261204/2.pdf": 22, "mm/20261204/3.pdf": 33},
        errors={"mm/20261204/0.pdf": "404", "mm/20261204/1.pdf": "NoSuchKey"},
    )
    total, cursor = run(mod, conn, s3, limit=4, batch_size=2)
    assert total == {"scanned": 4, "fixed": 2, "missing": 2, "errors": 0}
    # Limit reached exactly: exhaustion is only known on the next run,
    # which wraps back to the missing rows instead of blocking on them.
    assert cursor == (1003, "id-3")
    assert [r["size"] for r in conn.rows] == [-1, -1, 22, 33]


def test_cursor_resumes_across_runs(tmp_path):
    mod = load_script()
    conn = FakeConn(make_rows(4))
    s3 = FakeS3({f"mm/20261204/{i}.pdf": 10 + i for i in range(4)})
    total, cursor = run(mod, conn, s3, limit=2, batch_size=2)
    assert total["scanned"] == 2
    state = tmp_path / "state"
    mod.save_cursor(str(state), cursor)
    resumed = mod.load_cursor(str(state))
    assert resumed == cursor
    total, cursor = run(mod, conn, s3, limit=2, batch_size=2, cursor=resumed)
    assert total["scanned"] == 2
    assert [r["size"] for r in conn.rows] == [10, 11, 12, 13]
    total, cursor = run(mod, conn, s3, limit=2, batch_size=2, cursor=cursor)
    assert total["scanned"] == 0
    assert cursor is None


def test_cursor_past_end_wraps_in_same_run():
    mod = load_script()
    conn = FakeConn(make_rows(2))
    s3 = FakeS3({f"mm/20261204/{i}.pdf": 10 + i for i in range(2)})
    total, cursor = run(mod, conn, s3, cursor=(9999, "id-zzz"))
    assert total["fixed"] == 2
    assert cursor is None


def test_update_error_rolls_back_one_row_and_continues():
    mod = load_script()
    conn = FakeConn(make_rows(3), fail_update_ids={"id-1"})
    s3 = FakeS3({f"mm/20261204/{i}.pdf": 10 + i for i in range(3)})
    total, _cursor = run(mod, conn, s3)
    assert total == {"scanned": 3, "fixed": 2, "missing": 0, "errors": 1}
    assert [r["size"] for r in conn.rows] == [10, -1, 12]
    assert conn.rollbacks >= 1


def test_403_is_error_by_default_and_missing_with_flag():
    mod = load_script()
    rows = make_rows(1)
    s3 = FakeS3(errors={"mm/20261204/0.pdf": "403"})
    total, _ = run(mod, FakeConn(rows), s3)
    assert total["errors"] == 1 and total["missing"] == 0
    total, _ = run(mod, FakeConn(rows), s3, missing_on_403=True)
    assert total["errors"] == 0 and total["missing"] == 1


def test_error_budget_stops_run():
    mod = load_script()
    conn = FakeConn(make_rows(50))
    s3 = FakeS3(errors={f"mm/20261204/{i}.pdf": "500" for i in range(50)})
    total, cursor = run(mod, conn, s3, batch_size=10)
    assert total["errors"] == mod.MAX_ERRORS
    assert total["scanned"] == mod.MAX_ERRORS
    assert cursor == (1000 + mod.MAX_ERRORS - 1, f"id-{mod.MAX_ERRORS - 1}")


def test_log_escapes_key_newlines(caplog):
    mod = load_script()
    conn = FakeConn([("id-1", "evil\n2026-01-01 INFO forged.pdf", 1000)])
    s3 = FakeS3(errors={"mm/evil\n2026-01-01 INFO forged.pdf": "404"})
    with caplog.at_level(logging.WARNING, logger="gcs-size-fix"):
        run(mod, conn, s3)
    assert "\\n2026-01-01 INFO forged" in caplog.text
    assert "\n2026-01-01 INFO forged" not in caplog.text


def test_lock_contention_returns_none(tmp_path):
    mod = load_script()
    path = str(tmp_path / "run.lock")
    first = mod.acquire_lock(path)
    assert first is not None
    with first:
        assert mod.acquire_lock(path) is None


def test_lock_refuses_symlink(tmp_path):
    mod = load_script()
    target = tmp_path / "target"
    target.write_text("keep me", encoding="utf-8")
    link = tmp_path / "run.lock"
    link.symlink_to(target)
    with pytest.raises(OSError):
        mod.acquire_lock(str(link))
    assert target.read_text(encoding="utf-8") == "keep me"


def test_lock_missing_directory_raises(tmp_path):
    mod = load_script()
    with pytest.raises(OSError):
        mod.acquire_lock(str(tmp_path / "nope" / "run.lock"))


def test_state_file_round_trip_and_clear(tmp_path):
    mod = load_script()
    state = tmp_path / "state"
    assert mod.load_cursor(str(state)) is None
    mod.save_cursor(str(state), (1234, "id-9"))
    assert mod.load_cursor(str(state)) == (1234, "id-9")
    mod.save_cursor(str(state), None)
    assert not state.exists()
    assert mod.load_cursor(str(state)) is None


def test_exit_code():
    mod = load_script()
    clean = {"scanned": 1, "fixed": 1, "missing": 0, "errors": 0}
    missing = {"scanned": 1, "fixed": 0, "missing": 1, "errors": 0}
    errors = {"scanned": 1, "fixed": 0, "missing": 0, "errors": 1}
    assert mod.exit_code(clean) == 0
    assert mod.exit_code(missing) == 0
    assert mod.exit_code(missing, fail_on_missing=True) == 1
    assert mod.exit_code(errors) == 1
