"""repo 類 dev vault 預設啟用任務層（DECISIONS A25 (2)）。

啟用＝該 vault 有 `task-index` 側載列（內容與 `api.task_format.empty_index()` 的固定
編碼相同；`tests/storage/test_task_defaults.py` 防漂移）。這裡只負責「建立空索引」：

- 只補沒有索引列的 vault，**不碰既有索引**：已啟用的不動；被使用者停用的（索引帶
  `disabled` 欄位）也不會被重新啟用，尊重停用意圖。冪等
- 範圍只有 kind=repo 且 space=dev；global／misc 與 lore／personal 不啟用
- 直接寫側載表、不經 `blob_put`：`tasks.remote_sync` 開關管的是遠端寫入入口，
  不影響建 vault 時的預設索引
- 給 `upsert_vault`（新建 vault 的同一交易）與 schema v21 遷移共用；本模組不依賴
  `api`／`vaults`，避免循環 import
"""

from __future__ import annotations

import sqlite3

from lore_vault.schema import SPACE_DEV

from .timeutil import utc_now

INDEX_KEY = "task-index"
INDEX_MIME = "application/json"
# 與 `api.task_format.encode(empty_index())` 位元組一致（鍵排序、無空白）
EMPTY_INDEX = b'{"changes":{},"schema":1}'
DEFAULT_KIND = "repo"

_TABLE = "sidecar_blobs"


def is_default_enabled(kind: str, space: str) -> bool:
    """新建的 vault 是否預設啟用任務層。"""
    return kind == DEFAULT_KIND and space == SPACE_DEV


def _has_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_TABLE,)
        ).fetchone()
        is not None
    )


def ensure_index(conn: sqlite3.Connection, vault: str, space: str) -> bool:
    """沒有 `task-index` 列才建空索引；回傳是否有建立。呼叫端負責交易。"""
    if not _has_table(conn):
        return False
    cursor = conn.execute(
        f"INSERT OR IGNORE INTO {_TABLE} (vault, space, key, mime, content, updated)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (vault, space, INDEX_KEY, INDEX_MIME, EMPTY_INDEX, utc_now()),
    )
    return cursor.rowcount == 1


def missing_index_vaults(conn: sqlite3.Connection) -> list[str]:
    """kind=repo、space=dev 卻沒有 `task-index` 列的 vault（排序後的 key）。"""
    if not _has_table(conn):
        return []
    return [
        r[0]
        for r in conn.execute(
            f"""
            SELECT v.key FROM vaults v
            WHERE v.kind = ? AND v.space = ?
              AND NOT EXISTS (SELECT 1 FROM {_TABLE} s
                              WHERE s.vault = v.key AND s.key = ?)
            ORDER BY v.key
            """,
            (DEFAULT_KIND, SPACE_DEV, INDEX_KEY),
        )
    ]


def enable_missing(conn: sqlite3.Connection) -> list[str]:
    """一次性補啟用既有 repo dev vault；回傳這次補建的 vault key。呼叫端負責交易。"""
    return [
        key
        for key in missing_index_vaults(conn)
        if ensure_index(conn, key, SPACE_DEV)
    ]
