"""`POST /v1/tasks_toggle`：單項勾選／取消勾選一個 change 的 tasks.md 項目（A25-1）。

bearer（含 `lobby`）與 UI session 皆可；認證由外層 `BearerAuthMiddleware` 負責，本檔
router 不帶認證依賴。只開 dev space。

請求（`extra="forbid"`）：
    {"space"?: "dev", "vault": str, "name": str, "expected_version": int >= 1,
     "done": bool, "item_id"?: str, "index"?: int >= 0, "text"?: str}

項目定位：
- 有 `item_id`（行尾 `<!-- u:xxxx -->` 的 xxxx）：以 id 找（重複 id 409
  `item_ambiguous`，找不到 409 `item_not_found`）；同時帶 `index`／`text` 則一併
  核對，不符 409 `item_mismatch`
- 沒有 `item_id`：`index`（0-based、攤平，與 `tasks_list` 的 `items` 同序）與 `text`
  （`items[].text`）**兩者都要給**並雙重確認，缺一 422、不符 409 `item_mismatch`

只改該行 checkbox 的 `[ ]`／`[x]` 一個字元，其餘位元組（含 id 註解、換行、其他行）不動；
change 文件的側載版本 +1、`updated` 更新（`tasks_list` 的 since 撈得到）。已是目標狀態時
不寫入（`changed: false`，版本不變）。

回應 200：
    {"space": "dev", "vault": 正式 key, "name", "version", "updated", "changed": bool,
     "item": {"index", "id", "text", "done"}, "tasks": {"done", "total"}}

錯誤：
- 409 `version_conflict`（`expected_version` 不是目前版本；附 `expected`、
  `current_version`、`current_updated`，呼叫端重讀 `tasks_list` 後重送）
- 409 `change_not_active`（change 不是 active：已封存或待落地）
- 409 `change_invalid`（change 文件壞掉）、`item_not_found`／`item_mismatch`／
  `item_ambiguous`（見上）
- 403 `change_gated`（`requires_authorization` 的 change：核准綁定 tasks.md 內容雜湊，
  勾選會讓 UI 核准失效，所以不開放；請在任務層處理）
- 403 `tasks_disabled`（任務層停用中）、`tasks_remote_sync_disabled`；
  403 `lobby_space_forbidden`（受限 principal 用了 dev 以外的 space）
- 404 `not_found`（change 不存在）、`unknown_vault`

不經 `guard_change_write`：本端點只改 active、非 gated 的 tasks.md 一個字元，不碰
授權、簿記與 state，那個守衛在這條路徑上沒有可守的東西。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from lore_vault.notes.review import check_principal_space
from lore_vault.schema.restricted import TASKS_TOGGLE_PATH
from lore_vault.storage import sidecar as storage_sidecar
from lore_vault.storage.errors import NotFound
from lore_vault.storage.vaults import resolve_write

from . import task_format as tf
from .errors import TasksRemoteSyncDisabled, TaskToggleError
from .principals import principal_of
from .state import AppState
from .tasks_admin import require_enabled

TASK_SPACE = "dev"
PATH = TASKS_TOGGLE_PATH

router = APIRouter(prefix="/v1")


class TasksToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space: str = TASK_SPACE
    vault: str
    name: str = Field(min_length=1)
    expected_version: int = Field(ge=1)
    done: bool
    item_id: str | None = None
    index: int | None = Field(None, ge=0)
    text: str | None = None

    @model_validator(mode="after")
    def _locator(self) -> TasksToggleRequest:
        if self.item_id is None and (self.index is None or self.text is None):
            raise ValueError(
                "沒有 item_id 時必須同時給 index（0-based 攤平索引）與 text 雙重確認"
            )
        return self


def _items(lines: list[str]) -> list[tuple[int, int, dict[str, Any]]]:
    """(行號, checkbox 字元位置, {id, text, done})；與 `parse_task_items` 同源。"""
    found: list[tuple[int, int, dict[str, Any]]] = []
    for number, line in enumerate(lines):
        match = tf.TASK_ITEM_RE.match(line.rstrip("\r\n"))
        if match is None:
            continue
        text, item_id = tf.split_item_id(match.group(2))
        found.append(
            (
                number,
                match.start(1),
                {"id": item_id, "text": text, "done": match.group(1) != " "},
            )
        )
    return found


def locate(
    tasks_md: str, req: TasksToggleRequest
) -> tuple[list[str], int, int, dict[str, Any], int]:
    """(行清單, 行號, checkbox 位置, 項目, 項目索引)；定位失敗拋 `TaskToggleError`。"""
    lines = tasks_md.splitlines(keepends=True)
    items = _items(lines)
    if req.item_id is not None:
        hits = [i for i, (_, _, item) in enumerate(items) if item["id"] == req.item_id]
        if not hits:
            raise TaskToggleError(
                409, "item_not_found", f"找不到 id 為 {req.item_id!r} 的項目"
            )
        if len(hits) > 1:
            raise TaskToggleError(
                409, "item_ambiguous", f"id {req.item_id!r} 對應多個項目，無法定位"
            )
        position = hits[0]
    else:
        assert req.index is not None  # 模型驗證已保證
        if req.index >= len(items):
            raise TaskToggleError(
                409,
                "item_mismatch",
                f"索引 {req.index} 超出範圍（共 {len(items)} 項）",
            )
        position = req.index
    number, column, item = items[position]
    if req.index is not None and req.index != position:
        raise TaskToggleError(
            409, "item_mismatch", f"id 項目的索引是 {position}，不是 {req.index}"
        )
    if req.text is not None and req.text.strip() != item["text"]:
        raise TaskToggleError(
            409, "item_mismatch", f"索引 {position} 的項目文字與請求的 text 不符"
        )
    return lines, number, column, item, position


def _doc(blob: storage_sidecar.SidecarBlob, name: str) -> dict[str, Any]:
    try:
        data = json.loads(blob.content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    if (
        not isinstance(data, dict)
        or data.get("schema") != tf.SCHEMA
        or data.get("name") != name
        or not isinstance(data.get("meta"), dict)
        or data.get("state") not in tf.STATES
        or not isinstance(data.get("tasks_md") or "", str)
    ):
        raise TaskToggleError(
            409, "change_invalid", f"change {name} 的內容不是有效的任務文件"
        )
    return data


def _version_conflict(
    expected: int, current: storage_sidecar.SidecarBlob | None
) -> TaskToggleError:
    return TaskToggleError(
        409,
        "version_conflict",
        f"change 版本已變動：預期 {expected}，目前 "
        f"{'不存在' if current is None else current.version}；請重讀 tasks_list",
        expected=expected,
        current_version=None if current is None else current.version,
        current_updated=None if current is None else current.updated,
    )


@router.post("/tasks_toggle")
def tasks_toggle(request: Request, req: TasksToggleRequest) -> dict[str, Any]:
    check_principal_space(principal_of(request), req.space)
    if req.space != TASK_SPACE:
        raise ValueError(
            f"任務層只屬於 dev space（D15），{req.space!r} space 不能勾選項目"
        )
    state: AppState = request.app.state.lore
    if not state.runtime.current().tasks.remote_sync:
        raise TasksRemoteSyncDisabled(
            "服務未開啟任務層遠端同步（設定 tasks.remote_sync）；"
            "task- 開頭的側載不收，任務層請在本機操作"
        )
    key = tf.CHANGE_PREFIX + req.name
    with state.connection() as conn:
        vault = resolve_write(conn, req.vault, space=TASK_SPACE)
        require_enabled(conn, vault, TASK_SPACE)
        try:
            blob = storage_sidecar.get(conn, vault, key, space=TASK_SPACE)
        except NotFound:
            raise NotFound(f"change {req.name!r} 不存在") from None
        if blob.version != req.expected_version:
            raise _version_conflict(req.expected_version, blob)
        doc = _doc(blob, req.name)
        if doc["state"] != tf.STATE_ACTIVE:
            raise TaskToggleError(
                409,
                "change_not_active",
                f"change {req.name} 的狀態是 {doc['state']}，只有 active 可勾選",
            )
        if tf.requires_authorization(doc):
            raise TaskToggleError(
                403,
                "change_gated",
                f"change {req.name} 標記 requires_authorization：核准綁定 tasks.md "
                "的內容雜湊，勾選會讓 UI 核准失效，請在任務層處理",
            )
        tasks_md = doc.get("tasks_md") or ""
        lines, number, column, item, position = locate(tasks_md, req)
        changed = item["done"] != req.done
        updated, version = blob.updated, blob.version
        if changed:
            line = lines[number]
            lines[number] = (
                line[:column] + ("x" if req.done else " ") + line[column + 1 :]
            )
            doc["tasks_md"] = "".join(lines)
            try:
                saved = storage_sidecar.put(
                    conn,
                    vault,
                    key,
                    tf.encode(doc),
                    space=TASK_SPACE,
                    mime=blob.mime,
                    expected_version=blob.version,
                )
            except storage_sidecar.SidecarVersionConflict as exc:
                # 讀與寫之間被改過（CAS 沒過）：同樣回 409，附目前版本
                raise _version_conflict(req.expected_version, exc.current) from None
            updated, version = saved.updated, saved.version
        final = tf.parse_task_items(doc["tasks_md"] if changed else tasks_md)
    return {
        "space": TASK_SPACE,
        "vault": vault,
        "name": req.name,
        "version": version,
        "updated": updated,
        "changed": changed,
        "item": {
            "index": position,
            "id": item["id"],
            "text": item["text"],
            "done": req.done,
        },
        "tasks": {
            "done": sum(1 for i in final if i["done"]),
            "total": len(final),
        },
    }
