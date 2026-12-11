"""`POST /v1/tasks_list`：bearer 可用的 change 列表唯讀端點（A25 第 3 點）。

- 認證：bearer 與 UI session 皆可；uep 不在白名單（403）、lobby 在白名單
- 契約：與 MCP `tasks(list)` 的判定逐項對齊（parity）；核心不能 import 任務層，
  所以 status 是核心的純函式版，這裡的 parity 測試是唯一的防漂移保護，並以
  mutation 證明拿掉保護時會紅
- 增量：`updated` 含授權紀錄／DECISIONS 鏡像／依賴的 updated，不然「待授權 → 可開工」
  不會出現在 since 之後
- 純讀：呼叫前後所有側載的版本不變（不像 MCP list 會補推快照）
- 項目 id：`<!-- u:xxxx -->` 剝成 id、text 不含註解，tasks.md 寫回時註解保留
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest

from lore_vault.api import task_format as tf
from lore_vault.api import tasks_list
from lore_vault.api.app import create_app
from lore_vault.api.auth import UEP_ALLOWED_PATHS
from lore_vault.config import Secret
from lore_vault.schema.restricted import LOBBY_ALLOWED_PATHS
from lore_vault.storage import sidecar as storage_sidecar
from lore_vault.storage.db import connect
from lore_vault.tasks import remote_ops
from lore_vault.tasks import remote_store as rs
from lore_vault.tasks import workspace as ws_mod

from .conftest import SpaceClient, make_settings
from .test_tasks_authorize_http import (
    ALIAS,
    VAULT,
    _config,
    change_doc,
    open_client,  # noqa: F401 - fixture
)

UEP_TOKEN = "uep-token-0123456789abcdef"
LOBBY_TOKEN = "lobby-token-0123456789abcdef"
PATH = tasks_list.PATH

TASKS_MD = """# Tasks

## 1. 實作

- [x] 先做這個 <!-- u:a1b2 -->
- [ ] 再做這個 <!-- u:c3-d_4 -->
  - [ ] 巢狀沒有 id
* [X] 星號項目 <!-- u:zz99 -->

## 2. 驗收

- [ ] 壞掉的註解 <!-- u: -->
- [ ] 註解在中間 <!-- u:mid1 --> 後面還有字
"""


def doc(name: str, *, state: str = "active", tasks_md: str = TASKS_MD, **meta):
    requires = bool(meta.pop("requires", False))
    base = change_doc(name, state=state, requires=requires)
    base["meta"] = {"goal": f"{name} 的目標", **meta}
    if requires:
        base["meta"]["requires_authorization"] = True
    base["tasks_md"] = tasks_md
    return base


def blob_put(client, key: str, data: dict | bytes, **extra):
    content = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
    return client.post(
        "/v1/blob_put",
        json={
            "space": "dev",
            "vault": VAULT,
            "key": key,
            "mime": "application/json",
            "content_base64": base64.b64encode(content).decode("ascii"),
            **extra,
        },
    )


def blob_get(client, key: str) -> dict | None:
    resp = client.post(
        "/v1/blob_get", json={"space": "dev", "vault": VAULT, "key": key}
    )
    return resp.json() if resp.status_code == 200 else None


def set_index(client, states: dict[str, str], **extra) -> None:
    current = blob_get(client, tf.INDEX_KEY)
    version = current["version"] if current else 0
    body = {"schema": 1, "changes": {n: {"state": s} for n, s in states.items()}}
    body.update(extra)
    resp = blob_put(client, tf.INDEX_KEY, body, expected_version=version)
    assert resp.status_code == 200, resp.text


def put_doc(client, document: dict) -> None:
    current = blob_get(client, tf.CHANGE_PREFIX + document["name"])
    resp = blob_put(
        client,
        tf.CHANGE_PREFIX + document["name"],
        document,
        expected_version=current["version"] if current else 0,
    )
    assert resp.status_code == 200, resp.text


def call(client, **body):
    return client.post(PATH, json={"vault": VAULT, **body})


def by_name(data: dict) -> dict[str, dict]:
    return {c["name"]: c for c in data["changes"]}


@pytest.fixture
def clients(open_client):  # noqa: F811
    bearer, ui = open_client(_config())
    resp = bearer.post(
        "/v1/vaults", json={"key": VAULT, "display": VAULT, "aliases": [ALIAS]}
    )
    assert resp.status_code == 201, resp.text
    return bearer, ui


# ── 認證與請求驗證 ─────────────────────────────────────────────────


def test_bearer_and_ui_session_both_allowed(clients):
    bearer, ui = clients
    set_index(bearer, {"demo": "active"})
    put_doc(bearer, doc("demo"))
    for client in (bearer, ui):
        resp = call(client, vault=ALIAS)  # 別名解析成正式 key
        assert resp.status_code == 200, resp.text
        assert resp.json()["vault"] == VAULT
        assert [c["name"] for c in resp.json()["changes"]] == ["demo"]


def test_not_mounted_on_ui_only_router():
    """守住「不掛在 UI-only router」：本檔 router 不帶認證依賴，管理 router 才有。"""
    from lore_vault.api import tasks_admin

    assert tasks_admin.router.dependencies  # UI-only 的那個
    assert not tasks_list.router.dependencies
    assert all(not getattr(r, "dependencies", None) for r in tasks_list.router.routes)


def test_uep_forbidden_but_lobby_allowed(db_path):
    """uep 是否開放本端點不在 lobby-principal 範圍（維持 403）；lobby 可用。"""
    assert PATH not in UEP_ALLOWED_PATHS
    assert PATH in LOBBY_ALLOWED_PATHS
    app = create_app(
        make_settings(
            db_path, uep_token=Secret(UEP_TOKEN), lobby_token=Secret(LOBBY_TOKEN)
        )
    )
    with SpaceClient(app) as uep, SpaceClient(app) as lobby:
        uep.headers.update({"Authorization": f"Bearer {UEP_TOKEN}"})
        lobby.headers.update({"Authorization": f"Bearer {LOBBY_TOKEN}"})
        owner_resp = uep.post(PATH, json={"vault": VAULT})
        assert owner_resp.status_code == 403
        assert owner_resp.json()["error"]["code"] == "uep_endpoint_forbidden"
        # 沒有這個 vault：通過認證與白名單才會走到 404（不是 403）
        resp = lobby.post(PATH, json={"vault": VAULT})
        assert resp.status_code == 404, resp.text


def test_unauthenticated_rejected(db_path):
    with SpaceClient(create_app(make_settings(db_path))) as anon:
        assert anon.post(PATH, json={"vault": VAULT}).status_code == 401


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"extra": 1}, 422),
        ({"space": "lore"}, 400),
        ({"vault": "*"}, 400),
        ({"since": "not-a-time"}, 400),
        ({"since": "2026-01-01T00:00:00"}, 400),  # 沒有時區
        ({"since": "2026-01-01T00:00:00+08:00"}, 400),  # 不是 UTC
        ({"vault": "folder/nope"}, 404),
    ],
)
def test_bad_requests(clients, body, status):
    bearer, _ = clients
    resp = bearer.post(PATH, json={"vault": VAULT, **body})
    assert resp.status_code == status, resp.text


def test_vault_is_required(clients):
    bearer, _ = clients
    assert bearer.post(PATH, json={}).status_code == 422


# ── 回應形狀 ────────────────────────────────────────────────────────


def test_full_shape_and_items(clients):
    bearer, _ = clients
    set_index(bearer, {"demo": "active"})
    put_doc(bearer, doc("demo"))
    data = call(bearer).json()
    assert set(data) == {
        "space",
        "vault",
        "enabled",
        "disabled",
        "watermark",
        "names",
        "invalid",
        "changes",
    }
    assert (data["enabled"], data["disabled"], data["names"], data["invalid"]) == (
        True,
        None,
        ["demo"],
        [],
    )
    row = data["changes"][0]
    assert set(row) == {
        "name",
        "state",
        "status",
        "status_code",
        "reasons",
        "goal",
        "tasks",
        "items",
        "requires_authorization",
        "version",
        "updated",
    }
    assert row["name"] == "demo" and row["state"] == "active"
    assert (row["status"], row["status_code"], row["reasons"]) == (
        "可開工",
        "ready",
        [],
    )
    assert row["goal"] == "demo 的目標"
    assert row["requires_authorization"] is False
    assert row["version"] == 1
    assert row["updated"] == data["watermark"]
    assert row["updated"].endswith("Z")
    assert row["items"] == [
        {"id": "a1b2", "text": "先做這個", "done": True},
        {"id": "c3-d_4", "text": "再做這個", "done": False},
        {"id": None, "text": "巢狀沒有 id", "done": False},
        {"id": "zz99", "text": "星號項目", "done": True},
        # 格式不符的註解不算 id，原樣留在 text
        {"id": None, "text": "壞掉的註解 <!-- u: -->", "done": False},
        {"id": None, "text": "註解在中間 <!-- u:mid1 --> 後面還有字", "done": False},
    ]
    assert row["tasks"] == {"done": 2, "total": 6}


def test_goal_null_when_missing(clients):
    bearer, _ = clients
    set_index(bearer, {"demo": "active"})
    document = doc("demo")
    document["meta"].pop("goal")
    put_doc(bearer, document)
    assert call(bearer).json()["changes"][0]["goal"] is None


def test_not_enabled_and_disabled_vault(clients, db_path):
    bearer, _ = clients
    # 新 vault 預設已啟用任務層（default-enable-task-layer）；直接刪掉索引模擬未啟用
    conn = connect(db_path)
    try:
        conn.execute(
            f"DELETE FROM {storage_sidecar.TABLE} WHERE vault = ? AND key = ?",
            (VAULT, tf.INDEX_KEY),
        )
        conn.commit()
    finally:
        conn.close()
    data = call(bearer).json()
    assert (data["enabled"], data["changes"], data["names"], data["watermark"]) == (
        False,
        [],
        [],
        None,
    )
    set_index(bearer, {"demo": "active"})
    put_doc(bearer, doc("demo"))
    resp = blob_put(
        bearer,
        tf.INDEX_KEY,
        {
            "schema": 1,
            "changes": {"demo": {"state": "active"}},
            "disabled": {"at": "2026-12-12T00:00:00Z", "by": "bernie"},
        },
        expected_version=blob_get(bearer, tf.INDEX_KEY)["version"],
    )
    assert resp.status_code == 200, resp.text
    data = call(bearer).json()  # 停用中讀取照常
    assert data["enabled"] is False
    assert data["disabled"] == {"at": "2026-12-12T00:00:00Z", "by": "bernie"}
    assert [c["name"] for c in data["changes"]] == ["demo"]


# ── 純讀 ────────────────────────────────────────────────────────────


def test_read_only_no_side_effects(clients):
    bearer, ui = clients
    set_index(bearer, {"demo": "active"})
    put_doc(bearer, doc("demo", requires=True))
    keys = (tf.INDEX_KEY, tf.CHANGE_PREFIX + "demo", tf.SNAPSHOT_KEY)
    before = {k: blob_get(bearer, k) for k in keys}
    for _ in range(2):
        for client in (bearer, ui):
            assert call(client).status_code == 200
    assert {k: blob_get(bearer, k) for k in keys} == before
    assert before[tf.SNAPSHOT_KEY] is None  # 沒有補推快照


# ── 增量、水位、刪除 ────────────────────────────────────────────────


def test_since_and_watermark(clients):
    bearer, _ = clients
    set_index(bearer, {"a": "active", "b": "active"})
    put_doc(bearer, doc("a"))
    first = call(bearer).json()
    mark = first["watermark"]
    assert mark == by_name(first)["a"]["updated"]
    # 沒有新資料：空清單，水位不倒退
    quiet = call(bearer, since=mark).json()
    assert quiet["changes"] == [] and quiet["watermark"] == mark
    assert quiet["names"] == ["a"]  # names 不受 since 影響
    # 新 change 與舊 change 修改都出現在 since 之後
    put_doc(bearer, doc("b"))
    put_doc(bearer, doc("a", tasks_md="- [x] 改過 <!-- u:new1 -->\n"))
    later = call(bearer, since=mark).json()
    assert [c["name"] for c in later["changes"]] == ["a", "b"]
    assert by_name(later)["a"]["version"] == 2
    assert by_name(later)["a"]["items"] == [
        {"id": "new1", "text": "改過", "done": True}
    ]
    assert later["watermark"] > mark
    assert call(bearer, since=later["watermark"]).json()["changes"] == []
    # since 接受 +00:00 與沒有毫秒的寫法（以 datetime 比較）
    older = mark.replace("Z", "+00:00")
    assert [c["name"] for c in call(bearer, since=older).json()["changes"]] == [
        "a",
        "b",
    ]


def test_deleted_change_disappears_from_names(clients):
    bearer, _ = clients
    set_index(bearer, {"a": "active", "b": "active"})
    put_doc(bearer, doc("a"))
    put_doc(bearer, doc("b"))
    mark = call(bearer).json()["watermark"]
    assert call(bearer, since=mark).json()["names"] == ["a", "b"]
    set_index(bearer, {"a": "active"})  # 側載沒有單筆刪除；從索引移除即不再列舉
    gone = call(bearer, since=mark).json()
    assert gone["names"] == ["a"] and gone["changes"] == []


def test_archived_listed_and_legacy_archive_only_in_names(clients):
    bearer, _ = clients
    set_index(
        bearer,
        {
            "live": "active",
            "done": "archived",
            "pending": "pending_apply",
            "old": "archived",
        },
    )
    put_doc(bearer, doc("live"))
    put_doc(bearer, doc("done", state="archived"))
    put_doc(bearer, doc("pending", state="pending_apply"))
    data = call(bearer).json()  # `old` 只有索引、沒有文件
    rows = by_name(data)
    assert data["names"] == ["done", "live", "old", "pending"]
    assert sorted(rows) == ["done", "live", "pending"]
    assert (
        rows["done"]["state"],
        rows["done"]["status"],
        rows["done"]["status_code"],
    ) == (
        "archived",
        "已完成",
        "done",
    )
    assert (rows["pending"]["state"], rows["pending"]["status_code"]) == (
        "pending_apply",
        "pending_apply",
    )


def test_broken_doc_does_not_fail_the_list(clients):
    bearer, _ = clients
    set_index(bearer, {"ok": "active", "junk": "active", "wrong": "active"})
    put_doc(bearer, doc("ok"))
    assert blob_put(bearer, tf.CHANGE_PREFIX + "junk", b"not json").status_code == 200
    wrong = doc("wrong")
    wrong["name"] = "other"  # 名稱不符；blob_put 的守衛只管需授權的 change
    assert blob_put(bearer, tf.CHANGE_PREFIX + "wrong", wrong).status_code == 200
    data = call(bearer).json()
    assert data["invalid"] == ["junk", "wrong"]
    assert data["names"] == ["junk", "ok", "wrong"]
    assert [c["name"] for c in data["changes"]] == ["ok"]


def test_updated_includes_authorization_and_derived_sources(clients):
    """status 會在 change 文件沒動時改變：UI 核准、DECISIONS 鏡像、依賴封存。"""
    bearer, ui = clients
    set_index(bearer, {"gated": "active", "wait": "active", "dep": "active"})
    put_doc(bearer, doc("gated", requires=True))
    put_doc(bearer, doc("dep"))
    put_doc(bearer, doc("wait", blocked_by=["D1"], depends_on=["dep"]))
    first = call(bearer).json()
    rows = by_name(first)
    assert rows["gated"]["status_code"] == "needs_authorization"
    assert rows["gated"]["reasons"] == [tasks_list.AUTH_REQUIRED_REASON]
    assert rows["wait"]["status_code"] == "blocked"
    mark = first["watermark"]

    # 1. UI 核准：change 文件沒動，但 since 之後要看得到
    assert (
        ui.post(
            "/v1/tasks_authorize", json={"vault": VAULT, "change": "gated"}
        ).status_code
        == 200
    )
    after_auth = call(bearer, since=mark).json()
    assert [c["name"] for c in after_auth["changes"]] == ["gated"]
    gated = after_auth["changes"][0]
    assert gated["status_code"] == "ready" and gated["version"] == 1
    assert gated["reasons"][0].startswith("已由 ")
    mark = after_auth["watermark"]

    # 2. DECISIONS 鏡像更新：只有帶 blocked_by 的 change 受影響
    resp = blob_put(
        bearer,
        "task-decisions",
        {"schema": 1, "decisions": {"D1": True}, "source_digest": ""},
    )
    assert resp.status_code == 200, resp.text
    after_decisions = call(bearer, since=mark).json()
    assert [c["name"] for c in after_decisions["changes"]] == ["wait"]
    assert after_decisions["changes"][0]["reasons"] == ["依賴 dep 未封存"]
    mark = after_decisions["watermark"]

    # 3. 依賴封存：dep 的文件變了，依賴它的 wait 也要出現
    set_index(bearer, {"gated": "active", "wait": "active", "dep": "archived"})
    put_doc(bearer, doc("dep", state="archived"))
    after_dep = call(bearer, since=mark).json()
    assert [c["name"] for c in after_dep["changes"]] == ["dep", "wait"]
    assert by_name(after_dep)["wait"]["status_code"] == "ready"


# ── 契約：與任務層的判定逐項對齊 ────────────────────────────────────


def _expected_rows(bearer) -> dict[str, tuple[str, list[str], tuple[int, int]]]:
    """以任務層（`derive_status`＋`apply_authorization`＋`tasks_progress`）重算同一批
    服務端內容的 (status, reasons, (done, total))，對照 MCP `tasks(list)`。"""
    index = json.loads(
        base64.b64decode(blob_get(bearer, tf.INDEX_KEY)["content_base64"])
    )
    changes: list[rs.RemoteChange] = []
    archived: set[str] = set()
    for name, entry in sorted(index["changes"].items()):
        got = blob_get(bearer, tf.CHANGE_PREFIX + name)
        if got is None:
            archived.add(name)
            continue
        data = json.loads(base64.b64decode(got["content_base64"]))
        change = rs.RemoteChange.from_doc(data, got["version"], VAULT)
        if entry["state"] == "archived" or change.state == "archived":
            archived.add(name)
            continue
        if change.state == "pending_apply":
            archived.add(name)
        changes.append(change)
    mirror = blob_get(bearer, "task-decisions")
    decisions = (
        json.loads(base64.b64decode(mirror["content_base64"]))["decisions"]
        if mirror
        else None
    )
    workspace = rs.RemoteWorkspace(
        root=None,  # type: ignore[arg-type]
        changes=changes,
        mirrors={},
        archived_names=archived,
        decisions_map=decisions
        if any(c.meta.get("blocked_by") for c in changes)
        else None,
    )
    expected = {}
    for change in changes:
        auth = None
        if change.state == "active" and change.meta.get("requires_authorization"):
            auth = remote_ops.AUTH_MISSING
            got = blob_get(bearer, tf.AUTHORIZATION_PREFIX + change.name)
            if got is not None:
                try:
                    record = rs.parse_authorization(
                        json.loads(base64.b64decode(got["content_base64"])), change.name
                    )
                except rs.StoreError:
                    pass
                else:
                    auth = record if record.matches(change) else remote_ops.AUTH_STALE
        if change.state == "pending_apply":
            status, reasons = ws_mod.STATUS_PENDING_APPLY, []
        else:
            status, reasons = remote_ops.apply_authorization(
                *ws_mod.derive_status(change, workspace), auth
            )
        expected[change.name] = (status, reasons, change.tasks_progress())
    return expected


def _parity_errors(bearer) -> list[str]:
    data = call(bearer).json()
    expected = _expected_rows(bearer)
    errors = []
    rows = {c["name"]: c for c in data["changes"] if c["state"] != "archived"}
    if sorted(rows) != sorted(expected):
        errors.append(f"change 集合不同：{sorted(rows)} != {sorted(expected)}")
    for name, (status, reasons, progress) in expected.items():
        row = rows.get(name)
        if row is None:
            continue
        got = (
            row["status"],
            row["reasons"],
            (row["tasks"]["done"], row["tasks"]["total"]),
        )
        if got != (status, reasons, progress):
            errors.append(f"{name}：{got} != {(status, reasons, progress)}")
    return errors


def _seed_parity_vault(bearer, ui) -> None:
    set_index(
        bearer,
        {
            "ready": "active",
            "undecided": "active",
            "decided": "active",
            "no-section": "active",
            "dep-open": "active",
            "dep-done": "active",
            "needs-auth": "active",
            "approved": "active",
            "stale": "active",
            "blocked-auth": "active",
            "pending": "pending_apply",
            "finished": "archived",
        },
    )
    for name, kwargs in {
        "ready": {},
        "undecided": {"blocked_by": ["D1"]},
        "decided": {"blocked_by": ["D2"]},
        "no-section": {"blocked_by": ["D9"]},
        "dep-open": {"depends_on": ["ready"]},
        "dep-done": {"depends_on": ["finished"]},
        "needs-auth": {"requires": True},
        "approved": {"requires": True},
        "stale": {"requires": True},
        "blocked-auth": {"requires": True, "blocked_by": ["D1"]},
    }.items():
        put_doc(bearer, doc(name, **kwargs))
    put_doc(bearer, doc("pending", state="pending_apply"))
    put_doc(bearer, doc("finished", state="archived"))
    resp = blob_put(
        bearer,
        "task-decisions",
        {"schema": 1, "decisions": {"D1": False, "D2": True}, "source_digest": ""},
    )
    assert resp.status_code == 200, resp.text
    for name in ("approved", "stale"):
        resp = ui.post("/v1/tasks_authorize", json={"vault": VAULT, "change": name})
        assert resp.status_code == 200, resp.text
    # 核准後再改內容 → 核准失效
    put_doc(bearer, doc("stale", requires=True, tasks_md="- [ ] 改過\n"))


def test_status_parity_with_task_layer(clients):
    bearer, ui = clients
    _seed_parity_vault(bearer, ui)
    assert _parity_errors(bearer) == []
    codes = {c["name"]: c["status_code"] for c in call(bearer).json()["changes"]}
    # 場景確實涵蓋了各種狀態（避免 fixture 退化成只測 ready）
    assert set(codes.values()) == {
        "ready",
        "blocked",
        "unknown",
        "needs_authorization",
        "pending_apply",
        "done",
    }
    assert codes["approved"] == "ready" and codes["stale"] == "needs_authorization"


def test_parity_goes_red_when_derivation_drifts(clients, monkeypatch):
    """拿掉保護會紅：核心的判定與任務層分歧時，parity 必須報不一致。"""
    bearer, ui = clients
    _seed_parity_vault(bearer, ui)
    real = tasks_list.derive_status

    def ignore_dependencies(document, **kwargs):
        meta = {k: v for k, v in document["meta"].items() if k != "depends_on"}
        return real({**document, "meta": meta}, **kwargs)

    monkeypatch.setattr(tasks_list, "derive_status", ignore_dependencies)
    assert any("dep-open" in e for e in _parity_errors(bearer))


def test_parity_goes_red_when_stale_authorization_is_trusted(clients, monkeypatch):
    bearer, ui = clients
    _seed_parity_vault(bearer, ui)
    real = tasks_list._auth_state

    def ignore_digest(blob, name, document):
        state = real(blob, name, document)
        if state == tasks_list.AUTH_STALE and blob is not None:
            data = json.loads(blob.content)
            return {"by": data["authorized_by"], "at": data["authorized_at"]}
        return state

    monkeypatch.setattr(tasks_list, "_auth_state", ignore_digest)
    assert any("stale" in e for e in _parity_errors(bearer))


def test_status_constants_match_task_layer():
    assert tasks_list.STATUS_READY == ws_mod.STATUS_READY
    assert tasks_list.STATUS_BLOCKED == ws_mod.STATUS_BLOCKED
    assert tasks_list.STATUS_AUTH == ws_mod.STATUS_AUTH
    assert tasks_list.STATUS_UNKNOWN == ws_mod.STATUS_UNKNOWN
    assert tasks_list.STATUS_PENDING_APPLY == ws_mod.STATUS_PENDING_APPLY
    assert tasks_list.STATUS_DONE == ws_mod.STATUS_DONE
    assert tasks_list.AUTH_REQUIRED_REASON == remote_ops.AUTH_REQUIRED_REASON
    assert tasks_list.AUTH_STALE_REASON == remote_ops.AUTH_STALE_REASON
    assert tasks_list.APPROVED_REASON == remote_ops.APPROVED_REASON
    assert set(tasks_list.STATUS_CODES) == {
        ws_mod.STATUS_READY,
        ws_mod.STATUS_BLOCKED,
        ws_mod.STATUS_AUTH,
        ws_mod.STATUS_UNKNOWN,
        ws_mod.STATUS_PENDING_APPLY,
        ws_mod.STATUS_DONE,
    }


# ── 項目 id ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "item"),
    [
        ("- [ ] 做事 <!-- u:ab12 -->", {"id": "ab12", "text": "做事", "done": False}),
        ("- [x] 做事<!--u:ab12-->", {"id": "ab12", "text": "做事", "done": True}),
        (
            "  * [X] 巢狀 <!--  u:A_b-9  -->  ",
            {"id": "A_b-9", "text": "巢狀", "done": True},
        ),
        ("- [ ] 沒有註解", {"id": None, "text": "沒有註解", "done": False}),
        (
            "- [ ] 別的註解 <!-- note -->",
            {"id": None, "text": "別的註解 <!-- note -->", "done": False},
        ),
        ("- [ ] 太長 <!-- u:%s -->" % ("x" * 33), None),
        ("- [ ] <!-- u:only -->", {"id": "only", "text": "", "done": False}),
    ],
)
def test_item_id_parsing(text, item):
    parsed = tf.parse_task_items(text)
    if item is None:
        assert parsed[0]["id"] is None
    else:
        assert parsed == [item]


def test_task_layer_text_and_counts_agree_with_endpoint_items():
    """任務層（快照、UI）與端點共用同一份項目解析：text 不含註解、計數相同。"""
    groups = ws_mod.parse_task_groups(TASKS_MD)
    flat = [i for g in groups for i in g["items"]]
    items = tf.parse_task_items(TASKS_MD)
    assert [(i["text"], i["done"]) for i in items] == [
        (i["text"], i["done"]) for i in flat
    ]
    assert all("<!-- u:" not in i["text"] for i in flat[:4])
    assert all(set(i) == {"text", "done"} for i in flat)  # 快照形狀不加 id 鍵


def test_item_id_comment_survives_write_back(tmp_path):
    """tasks.md 寫回本機（pull／edit 的落地）時註解原樣保留，不改寫。"""
    document = doc("demo")
    change = rs.RemoteChange.from_doc(document, 1, VAULT)
    rs.write_local(SimpleNamespace(changes_dir=tmp_path), change)
    written = (tmp_path / "demo" / "tasks.md").read_bytes()
    assert written == TASKS_MD.encode("utf-8")
    assert b"<!-- u:a1b2 -->" in written and b"<!-- u:c3-d_4 -->" in written
    # 再從本機讀回服務端文件形狀，內容不變
    again = rs.local_doc(ws_mod.Change("demo", tmp_path / "demo", False, {}))
    assert again["tasks_md"] == TASKS_MD


def test_id_extraction_goes_red_without_the_regex(clients, monkeypatch):
    """拿掉 id 剝除：端點的 id 全變 null 且 text 帶註解，上面的形狀測試會紅。"""
    bearer, _ = clients
    set_index(bearer, {"demo": "active"})
    put_doc(bearer, doc("demo"))
    good = call(bearer).json()["changes"][0]["items"]
    monkeypatch.setattr(tf, "ITEM_ID_RE", __import__("re").compile(r"(?!x)x"))
    broken = call(bearer).json()["changes"][0]["items"]
    assert broken != good
    assert all(i["id"] is None for i in broken)
    assert any("<!-- u:" in i["text"] for i in broken)
