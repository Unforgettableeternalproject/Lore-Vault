"""`POST /v1/tasks_list`：bearer 與 UI session 皆可的 change 列表唯讀端點（A25-3）。

給個人大廳（Utopia）的本機收集器用，也是任何想讀 change 與進度的 bearer 客戶端的
穩定契約。**不掛在 `tasks_admin.router`**（那個 router 整個要求 UI session）；本檔自己的
router 不帶任何認證依賴，認證由外層 `BearerAuthMiddleware` 負責。路徑是固定字串
（`PATH`，定義在 `schema.restricted`）：受限 principal 的白名單是精確比對，
`lobby` 在表內、`uep` 不在（403）。

純讀：不寫任何側載、不補推快照（MCP `tasks(list)` 會，這裡刻意不會）。只開 dev space。

請求（`extra="forbid"`）：`{"space"?: "dev", "vault": str, "since"?: ISO-8601 UTC 字串}`
`vault` 可用別名；`*`、省略一律 400。`since` 必須明確是 UTC（`Z` 或 `+00:00`），
解析失敗 400；以 datetime 比較（不比字串）。

回應：
    {"space": "dev", "vault": 正式 key, "enabled": bool, "disabled": null | {at, by},
     "watermark": str | null, "names": [str], "invalid": [str],
     "changes": [{"name", "state", "status", "status_code", "reasons", "goal",
                  "tasks": {"done", "total"}, "items": [{"id", "text", "done"}],
                  "requires_authorization", "version", "updated"}]}

- `changes`：`updated > since` 的 change（沒帶 since 為全部），依 name 排序；
  `active`／`pending_apply`／`archived` 都列，狀態看 `state`
- `state`：change 文件的 state（`active`／`pending_apply`／`archived`）
- `status`：與 MCP `tasks(list)`／CLI `list` 同一套判定的中文字串（可開工／被擋住／
  待授權／無法判定／已封存（待落地）／已完成）；`status_code` 是對應的穩定英文代碼
  （`ready`／`blocked`／`needs_authorization`／`unknown`／`pending_apply`／`done`）。
  本端點沒有本機工作區：`blocked_by` 只依 `task-decisions` 鏡像判定（對齊 MCP HTTP
  模式，沒推過鏡像時為「無法判定」）。`reasons` 是人讀的原因
- `tasks`：整數 `{done, total}`；`items`：tasks.md 的 checkbox 逐條（攤平，不含階段），
  `id` 取自行尾 `<!-- u:xxxx -->`（見 `task_format.split_item_id`），沒有註解為 null，
  `text` 不含註解
- `version`：change 文件的側載版本（正整數）；`updated`：見下方「增量」
- `goal`：`meta.goal`，沒有為 null

增量：
- 一筆的 `updated` 是**推導來源的最大 updated**：change 文件、（需授權時）其 UI 核准
  紀錄、（有 `blocked_by` 時）`task-decisions` 鏡像、`depends_on` 各 change 的文件。
  status 會在 change 文件本身沒動時改變（UI 核准、DECISIONS 鏡像更新、依賴封存），
  所以這些都算進 `updated`，收集器用 `since` 才不會漏掉「待授權 → 可開工」
- `watermark`：max(全部有效 change 的 `updated`、傳入的 since)；收集器存起來當下次的
  `since`。同毫秒並列的極小風險：要零風險就拿 `watermark` 減 1 毫秒再傳，用 `name`＋
  `version` 去重
- 沒有 change 且沒帶 since 時 `watermark` 為 null

刪除與封存：側載沒有單筆刪除，增量算不出刪除，所以**每次回應（含帶 since）都附
`names`**：目前存在的全部 change 名稱（任何 state、不受 since 影響）。收集器把自己
記著、但不在 `names` 的名稱視為已刪。封存的 change 照列（`state: "archived"`）；索引標
`archived` 但沒有文件的舊封存只出現在 `names`。文件壞掉（不是 schema 1 的 JSON、名稱
或 state 不符）的 change 不讓整份列表失敗：名稱在 `names` 與 `invalid`，不在 `changes`。

沒有 `task-index`（未啟用）回空清單與 `enabled: false`；停用中照常可讀（回
`disabled: {at, by}`）。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from lore_vault.notes.review import check_principal_space
from lore_vault.schema.restricted import TASKS_LIST_PATH
from lore_vault.storage import sidecar as storage_sidecar
from lore_vault.storage.errors import NotFound
from lore_vault.storage.timeutil import format_utc, parse_utc
from lore_vault.storage.vaults import resolve_write

from . import task_format as tf
from .principals import principal_of
from .state import AppState

TASK_SPACE = "dev"
PATH = TASKS_LIST_PATH
DECISIONS_KEY = "task-decisions"

# 狀態字串：與 `tasks.workspace`／`tasks.remote_ops` 一致（契約測試逐項比對）
STATUS_READY = "可開工"
STATUS_BLOCKED = "被擋住"
STATUS_AUTH = "待授權"
STATUS_UNKNOWN = "無法判定"
STATUS_PENDING_APPLY = "已封存（待落地）"
STATUS_DONE = "已完成"
AUTH_REQUIRED_REASON = "需艾斯維爾在 UI 任務頁核准"
AUTH_STALE_REASON = "內容已修改，需重新核准"
APPROVED_REASON = "已由 {by} 核准（{at}）"
STATUS_CODES = {
    STATUS_READY: "ready",
    STATUS_BLOCKED: "blocked",
    STATUS_AUTH: "needs_authorization",
    STATUS_UNKNOWN: "unknown",
    STATUS_PENDING_APPLY: "pending_apply",
    STATUS_DONE: "done",
}

# 授權狀態：有效紀錄（dict，含 by／at）、沒有（或格式不合格）、核准後內容已改過
AUTH_MISSING = "missing"
AUTH_STALE = "stale"

router = APIRouter(prefix="/v1")


class TasksListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space: str = TASK_SPACE
    vault: str
    since: str | None = None


def _json_dict(content: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _blob(conn: Any, vault: str, key: str) -> storage_sidecar.SidecarBlob | None:
    try:
        return storage_sidecar.get(conn, vault, key, space=TASK_SPACE)
    except NotFound:
        return None


def _valid_doc(data: dict[str, Any] | None, name: str) -> bool:
    return (
        data is not None
        and data.get("schema") == tf.SCHEMA
        and data.get("name") == name
        and isinstance(data.get("meta"), dict)
        and data.get("state") in tf.STATES
    )


def _decisions(blob: storage_sidecar.SidecarBlob | None) -> dict[str, bool] | None:
    """`task-decisions` 鏡像的 `{D 編號: 是否已裁決}`；沒有或格式不符為 None。"""
    data = _json_dict(blob.content) if blob is not None else None
    raw = data.get("decisions") if data is not None else None
    if data is None or data.get("schema") != tf.SCHEMA:
        return None
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, bool) for k, v in raw.items()
    ):
        return None
    return dict(raw)


def _auth_state(
    blob: storage_sidecar.SidecarBlob | None, name: str, doc: dict[str, Any]
) -> dict[str, str] | str:
    """核准狀態：有效且對應目前內容 → `{by, at}`；其餘 `AUTH_MISSING`／`AUTH_STALE`。
    紀錄格式要求同 `tasks.remote_store.parse_authorization`（契約測試比對）。"""
    data = _json_dict(blob.content) if blob is not None else None
    if data is None or data.get("schema") != tf.SCHEMA:
        return AUTH_MISSING
    principal = data.get("principal")
    by = data.get("authorized_by")
    version = data.get("change_version")
    at = data.get("authorized_at")
    ok = (
        data.get("change") == name
        and isinstance(by, str)
        and bool(by.strip())
        and not isinstance(version, bool)
        and isinstance(version, int)
        and version >= 1
        and tf.is_digest(data.get("content_digest"))
        and isinstance(at, str)
        and isinstance(principal, dict)
        and principal.get("kind") == tf.PRINCIPAL_UI
    )
    if not ok:
        return AUTH_MISSING
    if data["content_digest"] != tf.authorization_digest(doc):
        return AUTH_STALE
    return {"by": by.strip(), "at": at}


def _str_list(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def derive_status(
    doc: dict[str, Any],
    *,
    archived_names: set[str],
    decisions: dict[str, bool] | None,
    auth: dict[str, str] | str | None,
) -> tuple[str, list[str]]:
    """(中文狀態, 原因)：`tasks.workspace.derive_status` 加
    `tasks.remote_ops.apply_authorization` 的純函式版（核心不能 import 任務層，
    契約測試保證兩邊結果一致）。
    順序：待落地／已完成 > 被擋住 > 無法判定 > 待授權 > 可開工。"""
    state = doc["state"]
    if state == tf.STATE_PENDING_APPLY:
        return STATUS_PENDING_APPLY, []
    if state == tf.STATE_ARCHIVED:
        return STATUS_DONE, []
    meta = doc["meta"]
    reasons: list[str] = []
    unknown: list[str] = []
    for d in _str_list(meta.get("blocked_by")):
        if decisions is None:
            unknown.append(f"{d}：找不到 DECISIONS.md")
        elif d not in decisions:
            unknown.append(f"{d}：DECISIONS.md 沒有此小節")
        elif not decisions[d]:
            reasons.append(f"{d} 未裁決")
    for dep in _str_list(meta.get("depends_on")):
        if dep not in archived_names:
            reasons.append(f"依賴 {dep} 未封存")
    if reasons:
        status, reasons = STATUS_BLOCKED, reasons + unknown
    elif unknown:
        status, reasons = STATUS_UNKNOWN, unknown
    elif meta.get("requires_authorization"):
        status, reasons = STATUS_AUTH, []
    else:
        status, reasons = STATUS_READY, []
    if isinstance(auth, dict):
        if status == STATUS_AUTH:
            status, reasons = STATUS_READY, []
        return status, [*reasons, APPROVED_REASON.format(by=auth["by"], at=auth["at"])]
    if status == STATUS_AUTH:
        return status, [
            AUTH_STALE_REASON if auth == AUTH_STALE else AUTH_REQUIRED_REASON
        ]
    return status, reasons


def _latest(*blobs: storage_sidecar.SidecarBlob | None) -> tuple[datetime, str]:
    found = [(parse_utc(b.updated), b.updated) for b in blobs if b is not None]
    return max(found, key=lambda pair: pair[0])


def build_list(conn: Any, vault: str, since: datetime | None) -> dict[str, Any]:
    """端點的全部邏輯（單一連線讀取；不寫入）。"""
    index_blob = _blob(conn, vault, tf.INDEX_KEY)
    index = _json_dict(index_blob.content) if index_blob is not None else None
    entries = index.get("changes") if index is not None else None
    result: dict[str, Any] = {
        "space": TASK_SPACE,
        "vault": vault,
        "enabled": False,
        "disabled": None,
        "watermark": format_utc(since) if since is not None else None,
        "names": [],
        "invalid": [],
        "changes": [],
    }
    if index is None or not isinstance(entries, dict):
        return result
    result["disabled"] = tf.disabled_info(index)
    result["enabled"] = result["disabled"] is None

    blobs: dict[str, storage_sidecar.SidecarBlob] = {}
    docs: dict[str, dict[str, Any]] = {}
    names: set[str] = set()
    invalid: list[str] = []
    archived_names: set[str] = set()
    for name, entry in sorted(entries.items()):
        indexed_archived = (
            isinstance(entry, dict) and entry.get("state") == tf.STATE_ARCHIVED
        )
        blob = _blob(conn, vault, tf.CHANGE_PREFIX + name)
        if blob is None:
            if indexed_archived:  # 舊封存沒有文件：只進 names
                names.add(name)
                archived_names.add(name)
            continue
        names.add(name)
        data = _json_dict(blob.content)
        if not _valid_doc(data, name):
            invalid.append(name)
            if indexed_archived:
                archived_names.add(name)
            continue
        assert data is not None
        blobs[name], docs[name] = blob, data
        if indexed_archived or data["state"] != tf.STATE_ACTIVE:
            archived_names.add(name)

    decisions_blob = None
    if any(_str_list(d["meta"].get("blocked_by")) for d in docs.values()):
        decisions_blob = _blob(conn, vault, DECISIONS_KEY)
    decisions = _decisions(decisions_blob)

    rows: list[tuple[datetime, dict[str, Any]]] = []
    for name, doc in docs.items():
        meta = doc["meta"]
        auth: dict[str, str] | str | None = None
        sources = [blobs[name]]
        if doc["state"] == tf.STATE_ACTIVE and meta.get("requires_authorization"):
            auth_blob = _blob(conn, vault, tf.AUTHORIZATION_PREFIX + name)
            auth = _auth_state(auth_blob, name, doc)
            sources.append(auth_blob)
        if _str_list(meta.get("blocked_by")):
            sources.append(decisions_blob)
        sources += [blobs.get(dep) for dep in _str_list(meta.get("depends_on"))]
        moment, stamp = _latest(*sources)
        status, reasons = derive_status(
            doc, archived_names=archived_names, decisions=decisions, auth=auth
        )
        items = tf.parse_task_items(doc.get("tasks_md") or "")
        goal = meta.get("goal")
        rows.append(
            (
                moment,
                {
                    "name": name,
                    "state": doc["state"],
                    "status": status,
                    "status_code": STATUS_CODES[status],
                    "reasons": reasons,
                    "goal": goal if isinstance(goal, str) else None,
                    "tasks": {
                        "done": sum(1 for i in items if i["done"]),
                        "total": len(items),
                    },
                    "items": items,
                    "requires_authorization": bool(meta.get("requires_authorization")),
                    "version": blobs[name].version,
                    "updated": stamp,
                },
            )
        )
    rows.sort(key=lambda pair: pair[1]["name"])
    stamps = [(m, r["updated"]) for m, r in rows]
    if stamps:
        top_moment, top_stamp = max(stamps, key=lambda pair: pair[0])
        if since is None or top_moment > since:
            result["watermark"] = top_stamp
    result["names"] = sorted(names)
    result["invalid"] = sorted(invalid)
    result["changes"] = [r for m, r in rows if since is None or m > since]
    return result


@router.post("/tasks_list")
def tasks_list(request: Request, req: TasksListRequest) -> dict[str, Any]:
    state: AppState = request.app.state.lore
    # 受限 principal 的 space 限制先於任何處理（lobby 打 lore／personal 一律 403）
    check_principal_space(principal_of(request), req.space)
    if req.space != TASK_SPACE:
        raise ValueError(
            f"任務層只屬於 dev space（D15），{req.space!r} space 不能查詢任務層"
        )
    since = parse_utc(req.since) if req.since is not None else None
    with state.connection() as conn:
        vault = resolve_write(conn, req.vault, space=TASK_SPACE)
        return build_list(conn, vault, since)
