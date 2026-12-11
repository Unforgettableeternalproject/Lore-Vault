"""個人大廳受限 principal `lobby`（A25-1，change lobby-principal）。

- 白名單制：未列的端點一律 403 `lobby_endpoint_forbidden`；space 只限 dev
- 寫入沿用 A24 一般 bearer 的待審規則，lobby 不享有 uep 的豁免
- auth 由 `schema.restricted` 表驅動；uep 行為不變
- `tasks_toggle`：定位、版本、只改一個字元、gated／封存拒絕
- doctor `auth.principals`：設定／路由／規則被放寬時轉紅
- 每個保護都有「拿掉就紅」的對照（monkeypatch 還原表內規則）
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from fastapi.testclient import TestClient

from lore_vault.api import task_format as tf
from lore_vault.api.app import create_app
from lore_vault.api.auth import app_route_paths
from lore_vault.config import ConfigError, Secret
from lore_vault.doctor import DoctorContext, default_registry
from lore_vault.schema import restricted
from lore_vault.storage import ui_login
from lore_vault.storage.db import connect

from .conftest import (
    AUTH,
    OMIT,
    UI_LOGIN,
    SpaceClient,
    create_vault,
    make_settings,
    seed_ui_account,
    write_note,
)
from .test_tasks_authorize_http import VAULT, _config
from .test_tasks_list_http import (
    blob_get,
    blob_put,
    by_name,
    call,
    doc,
    put_doc,
    set_index,
)

UI = {"X-Lore-Vault-UI": "1"}
LOBBY_TOKEN = "lobby-token-0123456789abcdef"
UEP_TOKEN = "uep-token-0123456789abcdef"
LOBBY_AUTH = {"Authorization": f"Bearer {LOBBY_TOKEN}"}
UEP_AUTH = {"Authorization": f"Bearer {UEP_TOKEN}"}
DEV = "folder/lobby-dev"
LORE = "lore/arc"
PERSONAL = "personal/diary"
TOGGLE = "/v1/tasks_toggle"

TASKS_MD = (
    "# Tasks\n\n## 1. 實作\n\n"
    "- [ ] 第一項 <!-- u:a1 -->\n"
    "- [x] 第二項 <!-- u:b2 -->\n"
    "  - [ ] 巢狀沒有 id\n"
    "* [ ] 星號項目 <!-- u:c3 -->\n"
    "\n## 2. 驗收\n\n"
    "- [ ] 結尾沒有換行 <!-- u:d4 -->"
)


class Rig:
    def __init__(self, owner, lobby, uep, ui, db_path):
        self.owner, self.lobby, self.uep, self.ui = owner, lobby, uep, ui
        self.db_path = db_path


@pytest.fixture
def rig(db_path):
    seed_ui_account(db_path)
    app = create_app(
        make_settings(
            db_path,
            config=_config(),
            uep_token=Secret(UEP_TOKEN),
            lobby_token=Secret(LOBBY_TOKEN),
        )
    )
    opened: list[TestClient] = []

    def client(headers, cls=SpaceClient, **kw):
        c = cls(app, **kw)
        c.__enter__()
        c.headers.update(headers)
        opened.append(c)
        return c

    owner = client(AUTH)
    lobby = client(LOBBY_AUTH)
    uep = client(UEP_AUTH)
    ui = client({}, TestClient, base_url="https://testserver")
    assert ui.post("/ui/api/login", json=UI_LOGIN, headers=UI).status_code == 204
    ui.headers.update(UI)
    create_vault(owner, DEV)
    create_vault(owner, LORE, space="lore")
    create_vault(owner, PERSONAL, space="personal")
    create_vault(owner, VAULT, aliases=[])
    yield Rig(owner, lobby, uep, ui, db_path)
    for c in reversed(opened):
        c.__exit__(None, None, None)


def code(resp, status):
    assert resp.status_code == status, resp.text
    return resp.json()["error"]["code"]


# ── 白名單：未列的端點一律 403 ──────────────────────────────────────

FORBIDDEN_POSTS = [
    "/v1/vault_resolve",
    "/v1/vaults",
    "/v1/ask",
    "/v1/status",
    "/v1/note_delete",
    "/v1/note_undelete",
    "/v1/document_delete",
    "/v1/document_undelete",
    "/v1/document_retry",
    "/v1/document_download",
    "/v1/documents",  # 上傳
    "/v1/blob_put",
    "/v1/blob_get",
    "/v1/tombstones",
    "/v1/vault_delete",
    "/v1/vault_update",
    "/v1/vault_alias_add",
    "/v1/vault_move_space",
    "/v1/vault_list",
    "/v1/concept_graph",
    "/v1/episodes",
    "/v1/concepts",
    "/v1/injections",
    "/v1/topics",
    "/v1/episode_summary",
    "/v1/tasks_authorize",
    "/v1/tasks_enable",
    "/v1/tasks_disable",
    "/v1/tasks_status",
    "/v1/settings_update",
    "/v1/settings_reset",
    "/v1/review/approve",
    "/v1/review/reject",
    "/v1/review/queue",
    "/v1/review/proposal_approve",
    "/v1/proposal_register",
    "/mcp",
]


@pytest.mark.parametrize("path", FORBIDDEN_POSTS)
def test_lobby_forbidden_endpoints(rig, path):
    resp = rig.lobby.post(path, json={})
    assert code(resp, 403) == "lobby_endpoint_forbidden"


@pytest.mark.parametrize("path", ["/v1/snapshot", "/v1/settings", "/v1/openapi.json"])
def test_lobby_forbidden_get_endpoints(rig, path):
    assert code(rig.lobby.get(path), 403) == "lobby_endpoint_forbidden"


def test_every_route_outside_the_whitelist_is_forbidden(rig):
    """新增路由時不會默默對 lobby 開放：app 所有 /v1 POST 路由不在白名單者都要被擋。"""
    paths = {p for p in app_route_paths(rig.lobby.app) if p.startswith("/v1/")}
    assert restricted.LOBBY_ALLOWED_PATHS <= paths  # 白名單都是真實路由
    outside = sorted(paths - restricted.LOBBY_ALLOWED_PATHS)
    assert len(outside) > 30  # 列舉真的走進了被掛入的 router
    for path in outside:
        resp = rig.lobby.post(path, json={})
        assert code(resp, 403) == "lobby_endpoint_forbidden", path
        # GET 版本同樣擋（middleware 只看路徑，不看方法）
        assert code(rig.lobby.get(path), 403) == "lobby_endpoint_forbidden", path


def test_whitelist_is_exact_set():
    assert restricted.LOBBY_ALLOWED_PATHS == frozenset(
        {
            "/v1/recall",
            "/v1/get",
            "/v1/list",
            "/v1/write",
            "/v1/update",
            "/v1/concept_query",
            "/v1/concept_scopes",
            "/v1/tasks_list",
            "/v1/tasks_toggle",
        }
    )


def test_whitelist_removal_turns_red(rig, monkeypatch):
    """拿掉保護會紅：把 blob_put 加進白名單，lobby 就不再被擋在中介層。"""
    widened = dataclasses.replace(
        restricted.LOBBY, paths=restricted.LOBBY_ALLOWED_PATHS | {"/v1/blob_put"}
    )
    monkeypatch.setitem(restricted.RESTRICTED, "lobby", widened)
    resp = rig.lobby.post("/v1/blob_put", json={})
    assert resp.status_code != 403  # 通過白名單進到 422（body 驗證）
    # doctor 看的是實際生效的白名單：同一個破壞會讓 auth.principals 轉紅
    status = rig.owner.post("/v1/status", json={"space": "dev"}).json()
    check = next(
        c for c in status["doctor"]["checks"] if c["name"] == "auth.principals"
    )
    assert check["status"] == "fail"
    assert any("blob_put" in d for d in check["details"])


# ── space：只限 dev ────────────────────────────────────────────────

SPACE_BODIES = {
    "/v1/recall": {"query": "x", "vault": "*"},
    "/v1/get": {"vault": DEV, "ids": ["n"]},
    "/v1/list": {"vault": DEV},
    "/v1/write": {"vault": DEV, "title": "t", "body": "b"},
    "/v1/update": {"vault": DEV, "id": "n", "expected_updated": "x", "title": "t"},
    "/v1/concept_query": {"vault": DEV},
    "/v1/concept_scopes": {"vault": DEV},
    "/v1/tasks_list": {"vault": VAULT},
    TOGGLE: {
        "vault": VAULT,
        "name": "demo",
        "expected_version": 1,
        "done": True,
        "item_id": "a1",
    },
}


def test_space_bodies_cover_the_whole_whitelist():
    assert set(SPACE_BODIES) == restricted.LOBBY_ALLOWED_PATHS


@pytest.mark.parametrize("space", ["lore", "personal"])
@pytest.mark.parametrize("path", sorted(SPACE_BODIES))
def test_lobby_rejects_non_dev_space(rig, path, space):
    resp = rig.lobby.post(path, json={**SPACE_BODIES[path], "space": space})
    assert code(resp, 403) == "lobby_space_forbidden"


def test_lobby_space_check_removal_turns_red(rig, monkeypatch):
    """拿掉 space 限制：lobby 對 lore 的讀取就會成功（這條測試證明檢查真的在擋）。"""
    widened = dataclasses.replace(restricted.LOBBY, spaces=("dev", "lore"))
    monkeypatch.setitem(restricted.RESTRICTED, "lobby", widened)
    resp = rig.lobby.post("/v1/list", json={"vault": LORE, "space": "lore"})
    assert resp.status_code == 200


def test_lobby_dev_access_works(rig):
    created = rig.lobby.post(
        "/v1/write", json={"vault": DEV, "title": "大廳寫的", "body": "月蝕"}
    )
    assert created.status_code == 201, created.text
    assert created.json()["principal"] == "lobby"
    assert created.json()["review_state"] == "none"
    assert rig.lobby.post("/v1/list", json={"vault": DEV}).status_code == 200
    got = rig.lobby.post("/v1/get", json={"vault": DEV, "ids": [created.json()["id"]]})
    assert got.status_code == 200
    recall = rig.lobby.post("/v1/recall", json={"query": "月蝕", "vault": DEV})
    assert recall.status_code == 200
    assert (
        rig.lobby.post(
            "/v1/concept_scopes", json={"space": "dev", "vault": DEV}
        ).status_code
        == 200
    )
    assert (
        rig.lobby.post(
            "/v1/concept_query", json={"space": "dev", "vault": DEV}
        ).status_code
        == 200
    )


# ── 寫入：沿用 A24 待審，不享有 uep 豁免 ─────────────────────────────


def _human_note(rig):
    created = write_note(rig.owner, DEV, "人類筆記", "原文")
    edited = rig.ui.post(
        "/v1/update",
        json={
            "space": "dev",
            "vault": DEV,
            "id": created["id"],
            "expected_updated": created["updated"],
            "body": "人類改過",
        },
    )
    assert edited.status_code == 200, edited.text
    return {"id": created["id"], "updated": edited.json()["updated"]}


def _update(client, note, **fields):
    return client.post(
        "/v1/update",
        json={
            "space": "dev",
            "vault": DEV,
            "id": note["id"],
            "expected_updated": note["updated"],
            **fields,
        },
    )


def test_lobby_update_of_human_note_goes_to_review(rig):
    note = _human_note(rig)
    resp = _update(rig.lobby, note, body="lobby 想改")
    assert resp.status_code == 202, resp.text
    assert resp.json()["applied"] is False and resp.json()["proposal_pending"] is True
    # 與一般 bearer 相同；uep 在 dev 直接生效（豁免只有 uep）
    assert _update(rig.owner, note, body="owner 想改").status_code == 202
    resp = _update(rig.uep, note, body="uep 直接改")
    assert resp.status_code == 200
    assert not resp.json().get("proposal_pending")


def test_lobby_review_exemption_leak_turns_red(rig, monkeypatch):
    """拿掉保護會紅：若 lobby 被加上 review_exempt，同一個請求會直接生效。"""
    leaked = dataclasses.replace(restricted.LOBBY, review_exempt=True)
    monkeypatch.setitem(restricted.RESTRICTED, "lobby", leaked)
    note = _human_note(rig)
    assert _update(rig.lobby, note, body="lobby 想改").status_code == 200


def test_review_exemption_is_only_uep():
    assert restricted.is_review_exempt("uep") is True
    for other in ("lobby", "owner", "UEPBernie", "", "UEP"):
        assert restricted.is_review_exempt(other) is False


# ── uep 行為不變 ──────────────────────────────────────────────────


def test_uep_unchanged(rig):
    assert code(rig.uep.post("/v1/tasks_list", json={"vault": VAULT}), 403) == (
        "uep_endpoint_forbidden"
    )
    assert code(rig.uep.post(TOGGLE, json={}), 403) == "uep_endpoint_forbidden"
    resp = rig.uep.post("/v1/list", json={"vault": PERSONAL, "space": "personal"})
    assert code(resp, 403) == "uep_space_forbidden"
    assert (
        rig.uep.post("/v1/list", json={"vault": LORE, "space": "lore"}).status_code
        == 200
    )
    assert rig.uep.post("/v1/list", json={"vault": DEV}).status_code == 200
    assert restricted.UEP.spaces == ("dev", "lore")
    assert restricted.UEP.forbidden_code == "uep_endpoint_forbidden"


def test_lobby_does_not_get_uep_lore_workflow(rig):
    """uep 在 lore 寫入是 pending；lobby 根本進不了 lore。"""
    resp = rig.lobby.post(
        "/v1/write",
        json={"space": "lore", "vault": LORE, "title": "t", "body": "b"},
    )
    assert code(resp, 403) == "lobby_space_forbidden"


# ── 設定與啟動檢查 ─────────────────────────────────────────────────


def test_lobby_token_not_configured_means_no_lobby(db_path):
    app = create_app(make_settings(db_path))
    with SpaceClient(app) as c:
        c.headers.update(LOBBY_AUTH)
        assert c.post("/v1/list", json={"vault": DEV}).status_code == 401


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"lobby_token": Secret("short")}, "太短"),
        ({"lobby_token": Secret("has space 0123456789abcdef")}, "空白"),
        ({"lobby_token": Secret("test-token-0123456789abcdef")}, "相同"),
        (
            {
                "lobby_token": Secret(LOBBY_TOKEN),
                "uep_token": Secret(LOBBY_TOKEN),
            },
            "相同",
        ),
        ({"lobby_token": Secret(LOBBY_TOKEN), "principal": "Lobby"}, "保留名稱"),
        ({"lobby_token": Secret(LOBBY_TOKEN), "admin_user": "lobby"}, "保留名稱"),
        # 沒有啟用專屬 token 也一樣拒絕
        ({"principal": "lobby"}, "保留名稱"),
        ({"principal": "UEP"}, "保留名稱"),
        ({"admin_user": "Lobby"}, "保留名稱"),
    ],
)
def test_startup_rejects_bad_lobby_config(db_path, overrides, message):
    with pytest.raises(ConfigError, match=message):
        create_app(make_settings(db_path, **overrides))


def test_token_value_never_in_error(db_path):
    with pytest.raises(ConfigError) as info:
        create_app(
            make_settings(db_path, lobby_token=Secret("test-token-0123456789abcdef"))
        )
    assert "test-token-0123456789abcdef" not in str(info.value)


def test_ui_username_lobby_is_reserved():
    with pytest.raises(ui_login.AccountError, match="保留名稱"):
        ui_login.validate_username("Lobby")
    assert ui_login.validate_username("UEPBernie") == "UEPBernie"


def test_load_settings_reads_lobby_env(tmp_path):
    from lore_vault.api.settings import load_settings

    env = {
        "LORE_VAULT_DATABASE_PATH": str(tmp_path / "x.db"),
        "LORE_VAULT_API_TOKEN": "test-token-0123456789abcdef",
        "LORE_VAULT_LOBBY_TOKEN": LOBBY_TOKEN,
    }
    settings = load_settings(environ=env, config_path=None, env_file=None)
    assert settings.lobby_token is not None
    assert settings.lobby_token.reveal() == LOBBY_TOKEN
    assert LOBBY_TOKEN not in repr(settings)  # Secret 不外洩
    env.pop("LORE_VAULT_LOBBY_TOKEN")
    assert load_settings(environ=env).lobby_token is None


# ── doctor：auth.principals ───────────────────────────────────────


def _doctor(**settings):
    report = default_registry().run(DoctorContext(settings=settings, resources={}))
    return next(c for c in report.to_dict()["checks"] if c["name"] == "auth.principals")


def _good(**override):
    paths = set(restricted.UEP.paths) | set(restricted.LOBBY.paths)
    base = {
        "restricted_configured": ["lobby", "uep"],
        "restricted_registered": ["lobby", "uep"],
        "app_paths": sorted(paths),
    }
    base.update(override)
    return base


def test_doctor_skipped_without_app():
    assert _doctor()["status"] == "skipped"


def test_doctor_passes_on_consistent_config():
    assert _doctor(**_good())["status"] == "pass"


def test_doctor_in_status_endpoint_is_pass(rig):
    resp = rig.owner.post("/v1/status", json={"space": "dev"})
    assert resp.status_code == 200, resp.text
    check = next(
        c for c in resp.json()["doctor"]["checks"] if c["name"] == "auth.principals"
    )
    assert check["status"] == "pass", check
    # 服務內的真實路由：兩組白名單都存在
    assert "lobby" in check["summary"]


def test_doctor_fails_when_configured_but_not_registered():
    result = _doctor(**_good(restricted_registered=["uep"]))
    assert result["status"] == "fail"
    assert any("不一致" in d for d in result["details"])


def test_doctor_fails_when_whitelist_path_is_not_a_route():
    paths = [p for p in _good()["app_paths"] if p != "/v1/tasks_toggle"]
    result = _doctor(**_good(app_paths=paths))
    assert result["status"] == "fail"
    assert any("/v1/tasks_toggle" in d for d in result["details"])


@pytest.mark.parametrize(
    "mutation",
    [
        {"paths": restricted.LOBBY_ALLOWED_PATHS | {"/v1/blob_put"}},
        {"paths": restricted.LOBBY_ALLOWED_PATHS | {"/v1/note_delete"}},
        {"spaces": ("dev", "lore")},
        {"review_exempt": True},
    ],
)
def test_doctor_fails_when_lobby_rules_are_loosened(monkeypatch, mutation):
    loosened = dataclasses.replace(restricted.LOBBY, **mutation)
    monkeypatch.setattr(restricted, "LOBBY", loosened)
    monkeypatch.setitem(restricted.RESTRICTED, "lobby", loosened)
    paths = set(restricted.UEP.paths) | set(restricted.LOBBY.paths) | {"/v1/blob_put"}
    result = _doctor(**_good(app_paths=sorted(paths | {"/v1/note_delete"})))
    assert result["status"] == "fail", result


# ── tasks_toggle ──────────────────────────────────────────────────


@pytest.fixture
def toggle(rig):
    set_index(rig.owner, {"demo": "active", "done": "archived", "gated": "active"})
    put_doc(rig.owner, doc("demo", tasks_md=TASKS_MD))
    put_doc(rig.owner, doc("done", state="archived", tasks_md=TASKS_MD))
    put_doc(rig.owner, doc("gated", requires=True, tasks_md=TASKS_MD))
    return rig


def tog(client, **body):
    base = {"vault": VAULT, "name": "demo", "expected_version": 1, "done": True}
    return client.post(TOGGLE, json={**base, **body})


def change_md(rig, name="demo") -> str:
    import base64

    got = blob_get(rig.owner, tf.CHANGE_PREFIX + name)
    return json.loads(base64.b64decode(got["content_base64"]))["tasks_md"]


def changed_chars(before: str, after: str) -> list[tuple[str, str]]:
    assert len(before) == len(after)
    return [(a, b) for a, b in zip(before, after, strict=True) if a != b]


def test_toggle_by_id_changes_exactly_one_character(toggle):
    before = change_md(toggle)
    resp = tog(toggle.lobby, item_id="a1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["changed"], body["version"], body["name"], body["vault"]) == (
        True,
        2,
        "demo",
        VAULT,
    )
    assert body["item"] == {"index": 0, "id": "a1", "text": "第一項", "done": True}
    assert body["tasks"] == {"done": 2, "total": 5}
    after = change_md(toggle)
    assert changed_chars(before, after) == [(" ", "x")]
    assert after.endswith("結尾沒有換行 <!-- u:d4 -->")  # 末尾無換行也不補
    assert "<!-- u:a1 -->" in after


def test_toggle_uncheck_and_noop(toggle):
    resp = tog(toggle.lobby, item_id="b2", done=False)
    assert resp.status_code == 200 and resp.json()["changed"] is True
    assert changed_chars(TASKS_MD, change_md(toggle)) == [("x", " ")]
    again = tog(toggle.lobby, item_id="b2", done=False, expected_version=2)
    assert again.status_code == 200
    assert again.json()["changed"] is False and again.json()["version"] == 2
    assert blob_get(toggle.owner, tf.CHANGE_PREFIX + "demo")["version"] == 2


def test_toggle_by_index_and_text(toggle):
    resp = tog(toggle.lobby, index=2, text="巢狀沒有 id")
    assert resp.status_code == 200, resp.text
    assert resp.json()["item"] == {
        "index": 2,
        "id": None,
        "text": "巢狀沒有 id",
        "done": True,
    }
    assert changed_chars(TASKS_MD, change_md(toggle)) == [(" ", "x")]
    star = tog(toggle.lobby, index=3, text="星號項目", expected_version=2)
    assert star.status_code == 200
    assert change_md(toggle).count("[x]") == 3


def test_toggle_keeps_crlf_and_other_bytes(toggle):
    crlf = "- [ ] 甲 <!-- u:k1 -->\r\n- [ ] 乙 <!-- u:k2 -->\r\n"
    put_doc(toggle.owner, doc("demo", tasks_md=crlf))
    resp = tog(toggle.lobby, item_id="k2", expected_version=2)
    assert resp.status_code == 200, resp.text
    assert change_md(toggle) == crlf.replace("[ ] 乙", "[x] 乙")


def test_toggle_bumps_version_and_since_sees_it(toggle):
    mark = call(toggle.owner).json()["watermark"]
    assert tog(toggle.lobby, item_id="a1").status_code == 200
    listed = call(toggle.lobby, since=mark).json()
    row = by_name(listed)["demo"]
    assert row["version"] == 2
    assert row["items"][0] == {"id": "a1", "text": "第一項", "done": True}
    assert listed["watermark"] > mark


def test_toggle_version_conflict_returns_current_version(toggle):
    assert tog(toggle.lobby, item_id="a1").status_code == 200  # 版本變 2
    stale = tog(toggle.lobby, item_id="c3")  # 還拿 1
    assert code(stale, 409) == "version_conflict"
    error = stale.json()["error"]
    assert error["expected"] == 1 and error["current_version"] == 2
    assert error["current_updated"]
    # 衝突不寫入
    assert change_md(toggle).count("[x]") == 2
    assert blob_get(toggle.owner, tf.CHANGE_PREFIX + "demo")["version"] == 2


def test_toggle_version_conflict_when_expected_is_ahead(toggle):
    assert code(tog(toggle.lobby, item_id="a1", expected_version=9), 409) == (
        "version_conflict"
    )


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"item_id": "nope"}, "item_not_found"),
        ({"index": 0, "text": "第二項"}, "item_mismatch"),  # 文字不符
        ({"index": 99, "text": "第一項"}, "item_mismatch"),  # 索引超出
        ({"item_id": "a1", "index": 1}, "item_mismatch"),  # id 與索引不同一項
        ({"item_id": "a1", "text": "別的文字"}, "item_mismatch"),
    ],
)
def test_toggle_locator_mismatch_never_writes(toggle, body, error):
    assert code(tog(toggle.lobby, **body), 409) == error
    assert change_md(toggle) == TASKS_MD
    assert blob_get(toggle.owner, tf.CHANGE_PREFIX + "demo")["version"] == 1


def test_toggle_duplicate_id_is_ambiguous(toggle):
    dup = "- [ ] 甲 <!-- u:same -->\n- [ ] 乙 <!-- u:same -->\n"
    put_doc(toggle.owner, doc("demo", tasks_md=dup))
    assert code(tog(toggle.lobby, item_id="same", expected_version=2), 409) == (
        "item_ambiguous"
    )
    ok = tog(toggle.lobby, index=1, text="乙", expected_version=2)  # 索引＋文字仍可定位
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize(
    "body",
    [
        {},  # 沒有任何定位
        {"index": 0},  # 缺 text
        {"text": "第一項"},  # 缺 index
        {"item_id": "a1", "extra": 1},
        {"item_id": "a1", "expected_version": 0},
        {"item_id": "a1", "done": "maybe"},
    ],
)
def test_toggle_bad_request_is_422(toggle, body):
    resp = tog(toggle.lobby, **body)
    assert resp.status_code == 422, resp.text
    assert change_md(toggle) == TASKS_MD


def test_toggle_rejects_archived_and_gated_changes(toggle):
    assert (
        code(tog(toggle.lobby, name="done", item_id="a1"), 409) == "change_not_active"
    )
    assert code(tog(toggle.lobby, name="gated", item_id="a1"), 403) == "change_gated"
    assert change_md(toggle, "done") == TASKS_MD
    assert change_md(toggle, "gated") == TASKS_MD


def test_toggle_unknown_change_and_vault(toggle):
    assert code(tog(toggle.lobby, name="ghost", item_id="a1"), 404) == "not_found"
    assert code(tog(toggle.lobby, vault="folder/none", item_id="a1"), 404) == (
        "unknown_vault"
    )


def test_toggle_broken_document_is_409(toggle):
    assert (
        blob_put(toggle.owner, tf.CHANGE_PREFIX + "demo", b"not json").status_code
        == 200
    )
    assert code(tog(toggle.lobby, item_id="a1", expected_version=2), 409) == (
        "change_invalid"
    )


def test_toggle_refused_when_tasks_disabled(toggle):
    index = blob_get(toggle.owner, tf.INDEX_KEY)
    import base64

    data = json.loads(base64.b64decode(index["content_base64"]))
    data["disabled"] = {"at": "2026-12-12T00:00:00Z", "by": "bernie"}
    assert (
        blob_put(
            toggle.owner, tf.INDEX_KEY, data, expected_version=index["version"]
        ).status_code
        == 200
    )
    assert code(tog(toggle.lobby, item_id="a1"), 403) == "tasks_disabled"
    assert change_md(toggle) == TASKS_MD


def test_toggle_available_to_bearer_and_ui(toggle):
    assert tog(toggle.owner, item_id="a1").status_code == 200
    assert tog(toggle.ui, item_id="c3", expected_version=2).status_code == 200
    assert change_md(toggle).count("[x]") == 3


def test_toggle_requires_auth(db_path):
    with SpaceClient(create_app(make_settings(db_path))) as anon:
        assert anon.post(TOGGLE, json={}).status_code == 401


def test_toggle_does_not_touch_other_keys(toggle):
    keys = (tf.INDEX_KEY, tf.CHANGE_PREFIX + "done", tf.CHANGE_PREFIX + "gated")
    before = {k: blob_get(toggle.owner, k) for k in keys}
    assert tog(toggle.lobby, item_id="a1").status_code == 200
    assert {k: blob_get(toggle.owner, k) for k in keys} == before


# ── 補測：space 省略、路徑變體、write_origin、跨 space ───────────────


def test_lobby_requests_without_space_are_not_a_bypass(rig):
    """space 省略（含 vault='*'）：不得落到 lore／personal；結果只能是 400 缺 space，
    或在 dev 內成功，不可讀到其他 space。"""
    note = write_note(rig.owner, LORE, "秘密", "月蝕", space="lore")
    for path, body in (
        ("/v1/recall", {"query": "月蝕", "vault": "*"}),
        ("/v1/list", {"vault": "*"}),
        ("/v1/get", {"vault": "*", "ids": [note["id"]]}),
    ):
        resp = rig.lobby.post(path, json={**body, "space": OMIT})
        assert resp.status_code in (200, 400, 404), (path, resp.text)
        assert note["id"] not in resp.text, path


@pytest.mark.parametrize("suffix", ["/", "?x=1", "/?x=1"])
def test_lobby_path_variants_do_not_slip_past_the_whitelist(rig, suffix):
    # 白名單內的路徑變體仍可用（尾斜線被容忍）；不在白名單者加變體照擋
    ok = rig.lobby.post(
        "/v1/recall" + suffix, json={"query": "x", "vault": DEV, "space": "dev"}
    )
    assert ok.status_code in (200, 307, 404), ok.text
    assert ok.status_code != 403
    bad = rig.lobby.post("/v1/blob_put" + suffix, json={})
    assert code(bad, 403) == "lobby_endpoint_forbidden"
    lore = rig.lobby.post(
        "/v1/recall" + suffix, json={"query": "x", "vault": LORE, "space": "lore"}
    )
    assert lore.status_code in (307, 404) or code(lore, 403) == "lobby_space_forbidden"


def test_lobby_write_origin_and_principal(rig):
    created = rig.lobby.post(
        "/v1/write", json={"vault": DEV, "title": "來源", "body": "b", "author": "Ui"}
    )
    assert created.status_code == 201, created.text
    note_id = created.json()["id"]
    conn = connect(rig.db_path)
    try:
        row = conn.execute(
            "SELECT principal, updated_by_principal, write_origin, review_state "
            "FROM notes WHERE id = ?",
            (note_id,),
        ).fetchone()
    finally:
        conn.close()
    # A22：principal 由憑證判定；A24：bearer 寫入來源為 agent，dev 不進 pending
    assert tuple(row) == ("lobby", "lobby", "agent", "none")
    # principal 不可由請求指定
    forged = rig.lobby.post(
        "/v1/write",
        json={"vault": DEV, "title": "t", "body": "b", "principal": "owner"},
    )
    assert forged.status_code == 422


def test_lobby_cannot_get_lore_note_through_dev(rig):
    lore_note = write_note(rig.owner, LORE, "lore 筆記", "月蝕", space="lore")
    for vault in (DEV, "*", LORE):
        resp = rig.lobby.post(
            "/v1/get", json={"space": "dev", "vault": vault, "ids": [lore_note["id"]]}
        )
        assert lore_note["id"] not in json.dumps(resp.json().get("items", [])), vault
        assert "月蝕" not in resp.text


def test_doctor_fails_on_existing_ui_account_with_reserved_name(rig):
    conn = connect(rig.db_path)
    try:
        conn.execute(
            "UPDATE ui_accounts SET username = 'Lobby' WHERE username = 'UEPBernie'"
        )
        conn.commit()
        report = default_registry().run(
            DoctorContext(settings=_good(), resources={"db": conn})
        )
    finally:
        conn.close()
    check = next(
        c for c in report.to_dict()["checks"] if c["name"] == "auth.principals"
    )
    assert check["status"] == "fail"
    assert any("保留名稱" in d for d in check["details"])
