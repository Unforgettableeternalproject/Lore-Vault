"""A25 (2)：repo 類 dev vault 預設啟用任務層（新建、v21 遷移補齊、doctor 對帳）。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from lore_vault.api import task_format as tf
from lore_vault.doctor.builtin import default_registry
from lore_vault.doctor.framework import DoctorContext, Status
from lore_vault.schema import Vault
from lore_vault.storage import migrate as migrate_mod
from lore_vault.storage import sidecar, task_defaults
from lore_vault.storage import vaults as vaults_mod
from lore_vault.storage.db import transaction
from lore_vault.storage.vaults import ensure_vault, upsert_vault

CHECK = "sidecar.task_index_default"


def _index(conn, key: str):
    try:
        return sidecar.get(conn, key, "task-index", space="dev")
    except Exception:
        return None


def _doctor(conn):
    report = default_registry().run(
        DoctorContext(resources={"db": conn}), categories=["sidecar"]
    )
    (outcome,) = [o for o in report.outcomes if o.name == CHECK]
    return outcome.result


def test_empty_index_matches_task_format():
    assert task_defaults.EMPTY_INDEX == tf.encode(tf.empty_index())


def test_new_repo_dev_vault_gets_empty_index(conn, add_vault):
    add_vault("github.com/o/new")
    blob = _index(conn, "github.com/o/new")
    assert blob is not None
    assert blob.version == 1
    assert json.loads(blob.content) == {"schema": 1, "changes": {}}


def test_ensure_vault_auto_created_repo_is_enabled(conn):
    key, created = ensure_vault(
        conn, Vault(key="github.com/o/auto", display="auto"), origin="episode"
    )
    assert created and _index(conn, key) is not None


@pytest.mark.parametrize(
    ("key", "kind", "space"),
    [
        ("global", "global", "dev"),
        ("lore/world", "repo", "lore"),
        ("personal/me", "repo", "personal"),
    ],
)
def test_other_kinds_and_spaces_not_enabled(conn, key, kind, space):
    upsert_vault(conn, Vault(key=key, display=key, kind=kind, space=space))
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sidecar_blobs WHERE vault = ?", (key,)
        ).fetchone()[0]
        == 0
    )


def test_updating_existing_vault_does_not_reenable(conn, add_vault):
    key = add_vault("github.com/o/keep")
    conn.execute("DELETE FROM sidecar_blobs WHERE vault = ?", (key,))
    add_vault("github.com/o/keep")  # 更新既有 vault（非新建）
    assert _index(conn, key) is None


def test_vault_creation_and_index_are_one_transaction(conn):
    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        with transaction(conn):
            upsert_vault(conn, Vault(key="github.com/o/rb", display="rb"))
            raise Boom
    assert _index(conn, "github.com/o/rb") is None
    count = conn.execute(
        "SELECT COUNT(*) FROM vaults WHERE key = 'github.com/o/rb'"
    ).fetchone()[0]
    assert count == 0


# ── v21 遷移 ──


def _open_v20(path):
    c = sqlite3.connect(path, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    migrate_mod.migrate(c, migrations=migrate_mod.MIGRATIONS[:20])
    return c


@pytest.fixture
def v20_conn(tmp_path):
    connection = _open_v20(tmp_path / "v20.db")
    yield connection
    connection.close()


def _raw_vault(conn, key, kind="repo", space="dev"):
    conn.execute(
        "INSERT INTO vaults (key, display, kind, created, origin, space)"
        " VALUES (?, ?, ?, '2026-01-01T00:00:00.000Z', 'manual', ?)",
        (key, key, kind, space),
    )


def _raw_index(conn, key, content: bytes, space="dev"):
    conn.execute(
        "INSERT INTO sidecar_blobs (vault, space, key, mime, content, updated)"
        " VALUES (?, ?, 'task-index', 'application/json', ?,"
        " '2026-01-01T00:00:00.000Z')",
        (key, space, content),
    )


def test_v21_enables_missing_and_respects_existing_and_disabled(v20_conn):
    c = v20_conn
    _raw_vault(c, "github.com/o/plain")
    _raw_vault(c, "github.com/o/enabled")
    _raw_vault(c, "github.com/o/disabled")
    _raw_vault(c, "global", kind="global")
    _raw_vault(c, "misc", kind="misc")
    _raw_vault(c, "lore/world", space="lore")
    enabled = tf.encode({"schema": 1, "changes": {"x": {}}})
    disabled = tf.encode(
        {"schema": 1, "changes": {}, "disabled": {"at": "t", "by": "u"}}
    )
    _raw_index(c, "github.com/o/enabled", enabled)
    _raw_index(c, "github.com/o/disabled", disabled)

    assert migrate_mod.migrate(c) == migrate_mod.SCHEMA_VERSION

    rows = {
        r["vault"]: bytes(r["content"])
        for r in c.execute("SELECT vault, content FROM sidecar_blobs")
    }
    assert rows["github.com/o/plain"] == task_defaults.EMPTY_INDEX
    assert rows["github.com/o/enabled"] == enabled  # 已啟用不動
    assert rows["github.com/o/disabled"] == disabled  # 停用不重新啟用
    assert set(rows) == {
        "github.com/o/plain",
        "github.com/o/enabled",
        "github.com/o/disabled",
    }


def test_enable_missing_is_idempotent(conn):
    upsert_vault(conn, Vault(key="github.com/o/a", display="a"))
    conn.execute("DELETE FROM sidecar_blobs")
    assert task_defaults.enable_missing(conn) == ["github.com/o/a"]
    assert task_defaults.enable_missing(conn) == []
    assert _index(conn, "github.com/o/a").version == 1


# ── doctor 對帳 ──


def test_doctor_passes_when_all_repo_dev_vaults_enabled(conn, add_vault):
    add_vault("github.com/o/a")
    assert _doctor(conn).status is Status.PASS


def test_doctor_ignores_disabled_vault(conn, add_vault):
    key = add_vault("github.com/o/a")
    sidecar.put(
        conn,
        key,
        "task-index",
        tf.encode({"schema": 1, "changes": {}, "disabled": {"at": "t", "by": "u"}}),
        space="dev",
    )
    assert _doctor(conn).status is Status.PASS


def test_doctor_warns_on_missing_index(conn, add_vault):
    key = add_vault("github.com/o/a")
    conn.execute("DELETE FROM sidecar_blobs WHERE vault = ?", (key,))
    result = _doctor(conn)
    assert result.status is Status.WARN
    assert result.details == (key,)
    assert result.counts["missing"] == 1


def test_doctor_turns_red_when_creation_guard_removed(conn, monkeypatch):
    """拿掉 upsert_vault 的預設啟用，新建的 repo dev vault 會被 doctor 抓到。"""
    monkeypatch.setattr(vaults_mod, "is_default_enabled", lambda kind, space: False)
    upsert_vault(conn, Vault(key="github.com/o/unguarded", display="x"))
    assert _doctor(conn).status is Status.WARN


def test_doctor_turns_red_when_migration_step_removed(tmp_path):
    """拿掉 v21 補啟用，既有 repo dev vault 會被 doctor 抓到。"""
    c = _open_v20(tmp_path / "x.db")
    try:
        _raw_vault(c, "github.com/o/old")
        assert _doctor(c).status is Status.WARN  # 沒有 v21：warn
        migrate_mod.migrate(c)
        assert _doctor(c).status is Status.PASS
    finally:
        c.close()
