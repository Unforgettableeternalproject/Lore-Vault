"""Eternity 後台的登入紀錄與解鎖端點（A23）：權限矩陣、查詢、解鎖、節流、doctor。"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from lore_vault.api.app import create_app
from lore_vault.api.auth import app_route_paths
from lore_vault.api.login_admin import UNLOCK_MAX_PER_WINDOW, UNLOCK_WINDOW_SECONDS
from lore_vault.api.settings import load_settings
from lore_vault.config import (
    Config,
    ConfigError,
    EmbeddingConfig,
    Secret,
    UiConfig,
    load_config,
)
from lore_vault.doctor import DoctorContext
from lore_vault.doctor.builtin import default_registry
from lore_vault.schema import restricted
from lore_vault.storage import ui_login
from lore_vault.storage.db import connect

from .conftest import (
    AUTH,
    DIM,
    TOKEN,
    UI_LOGIN,
    UI_USER,
    make_settings,
    seed_ui_account,
)

ETERNITY_TOKEN = "eternity-token-0123456789abcdef"
ETERNITY_AUTH = {"Authorization": f"Bearer {ETERNITY_TOKEN}"}
UEP_TOKEN = "uep-token-0123456789abcdef"
LOBBY_TOKEN = "lobby-token-0123456789abcdef"
LOG = "/v1/ui_login_log"
UNLOCK = "/v1/ui_unlock"
PATHS = [LOG, UNLOCK]
BODIES = {LOG: {}, UNLOCK: {"operator": "admin"}}
UI = {"X-Lore-Vault-UI": "1"}
WRONG_PASSWORD = "definitely wrong password"
START = datetime(2027, 1, 1, 4, 0, tzinfo=UTC).timestamp()


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def make_app(db_path, clock):
    seed_ui_account(db_path)
    opened: list[TestClient] = []

    def make(headers=None, **overrides) -> TestClient:
        base = {
            "eternity_token": Secret(ETERNITY_TOKEN),
            "uep_token": Secret(UEP_TOKEN),
            "lobby_token": Secret(LOBBY_TOKEN),
            "clock": clock,
        }
        base.update(overrides)
        client = TestClient(
            create_app(make_settings(db_path, **base)),
            base_url="https://testserver",
        )
        client.__enter__()
        client.headers.update(ETERNITY_AUTH if headers is None else headers)
        opened.append(client)
        return client

    yield make
    for client in opened:
        client.__exit__(None, None, None)


@pytest.fixture
def eternity(make_app):
    return make_app()


@pytest.fixture
def ui_log(caplog):
    """直接掛在目標 logger 上：走正式啟動路徑的測試會關掉 `lore_vault` 的 propagate，
    只靠 root 的 caplog 在整套執行時收不到。"""
    logger = logging.getLogger("lore_vault.api.ui")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def code(resp, status):
    assert resp.status_code == status, resp.text
    return resp.json()["error"]["code"]


def fail_login(client, times=1, username=UI_USER):
    for _ in range(times):
        client.post(
            "/ui/api/login",
            json={"username": username, "password": WRONG_PASSWORD},
            headers=UI,
        )


def log_rows(db_path):
    conn = connect(db_path)
    try:
        return ui_login.login_log(conn, limit=100)
    finally:
        conn.close()


# ── 權限矩陣 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("headers", "status", "error"),
    [
        (ETERNITY_AUTH, 200, None),
        (AUTH, 403, "eternity_token_required"),
        ({"Authorization": f"Bearer {UEP_TOKEN}"}, 403, "uep_endpoint_forbidden"),
        ({"Authorization": f"Bearer {LOBBY_TOKEN}"}, 403, "lobby_endpoint_forbidden"),
        ({}, 401, "unauthorized"),
        ({"Authorization": "Bearer wrong-token-0123456789abcdef"}, 401, "unauthorized"),
    ],
    ids=["eternity", "shared", "uep", "lobby", "anonymous", "wrong"],
)
def test_permission_matrix(make_app, path, headers, status, error):
    client = make_app(headers=headers)
    resp = client.post(path, json=BODIES[path])
    assert resp.status_code == status, resp.text
    if error is not None:
        assert resp.json()["error"]["code"] == error


@pytest.mark.parametrize("path", PATHS)
def test_ui_session_is_rejected(make_app, path):
    client = make_app(headers={})
    assert client.post("/ui/api/login", json=UI_LOGIN, headers=UI).status_code == 204
    resp = client.post(path, json=BODIES[path], headers=UI)
    assert code(resp, 403) == "eternity_token_required"


@pytest.mark.parametrize("path", PATHS)
def test_unconfigured_rejects_everyone_the_same_way(make_app, path):
    configured = make_app()
    unconfigured = make_app(eternity_token=None)
    # 原本的 eternity 權杖變成一般的錯誤權杖
    assert code(unconfigured.post(path, json=BODIES[path]), 401) == "unauthorized"
    for headers in (AUTH, {"Authorization": "Bearer nope-0123456789abcdef"}):
        a, b = (
            c.post(path, content=b"{", headers=headers)
            for c in (configured, unconfigured)
        )
        assert (a.status_code, a.json()) == (b.status_code, b.json())
    shared = unconfigured.post(path, json=BODIES[path], headers=AUTH)
    assert code(shared, 403) == "eternity_token_required"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer "}, {"Authorization": ""}],
    ids=["anonymous", "empty-bearer", "empty-header"],
)
@pytest.mark.parametrize("token", [ETERNITY_TOKEN, None], ids=["configured", "unset"])
def test_anonymous_requests_are_401(make_app, path, headers, token):
    client = make_app(headers={}, eternity_token=Secret(token) if token else None)
    assert "authorization" not in client.headers
    resp = client.post(path, json=BODIES[path], headers=headers)
    assert code(resp, 401) == "unauthorized"


@pytest.mark.parametrize("path", PATHS)
def test_path_variants_do_not_bypass_the_guard(make_app, path):
    client = make_app(headers=AUTH)
    for variant in (path + "/", path + "//", path.upper(), "/v1/" + path, "//" + path):
        resp = client.post(variant, json=BODIES[path], follow_redirects=True)
        assert resp.status_code in (403, 404, 405), (variant, resp.status_code)
        assert "items" not in resp.text and "was_locked" not in resp.text
    other = make_app(headers={"Authorization": f"Bearer {LOBBY_TOKEN}"})
    resp = other.post(path + "/", json=BODIES[path], follow_redirects=True)
    assert resp.status_code in (403, 404)


@pytest.mark.parametrize("path", PATHS)
def test_rejections_are_logged_without_tokens(make_app, path, ui_log):
    client = make_app(headers={})
    wrong = "wrong-token-0123456789abcdef"
    for token in (TOKEN, LOBBY_TOKEN, wrong):
        ui_log.clear()
        client.post(
            path, json=BODIES[path], headers={"Authorization": f"Bearer {token}"}
        )
        assert "管理端點拒絕" in ui_log.text
        assert token not in ui_log.text


@pytest.mark.parametrize("path", PATHS)
def test_guard_runs_before_body_parsing(make_app, path):
    client = make_app(headers=AUTH)
    resp = client.post(
        path, content=b"not json", headers={"Content-Type": "application/json"}
    )
    assert code(resp, 403) == "eternity_token_required"


def test_eternity_cannot_reach_anything_else(eternity):
    paths = {p for p in app_route_paths(eternity.app) if p.startswith("/v1/")}
    assert set(PATHS) <= paths
    for path in sorted(paths - set(PATHS)) + ["/mcp"]:
        resp = eternity.post(path, json={})
        assert code(resp, 403) == "eternity_endpoint_forbidden", path


# ── 查詢 ────────────────────────────────────────────────────────────


def test_query_reports_lock_and_log_without_password(eternity, clock):
    fail_login(eternity, 3, username="intruder")
    resp = eternity.post(LOG, json={})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["lock"]["locked"] is True
    assert data["lock"]["locked_at"] == "2027-01-01T04:00:00.000Z"
    assert data["lock"]["failures"] == 3
    assert data["lock"]["max_failures"] == ui_login.MAX_FAILURES
    assert data["has_more"] is False
    assert len(data["items"]) == 3
    for item in data["items"]:
        assert set(item) == {"seq", "at", "ip", "username", "result"}
        assert item["username"] == "intruder"
        assert item["result"] == "bad_credentials"
    assert WRONG_PASSWORD not in resp.text


def test_query_limit_and_time_range(eternity, clock):
    for offset, name in enumerate(["a", "b", "c"]):
        clock.now = START + offset * 60
        fail_login(eternity, username=name)

    def names(**body):
        resp = eternity.post(LOG, json=body)
        assert resp.status_code == 200, resp.text
        return [i["username"] for i in resp.json()["items"]], resp.json()["has_more"]

    assert names(limit=2) == (["c", "b"], True)
    assert names(limit=3) == (["c", "b", "a"], False)
    # since 含、until 不含；其他時區換算成 UTC 後比較
    assert names(since="2027-01-01T04:01:00Z") == (["c", "b"], False)
    assert names(until="2027-01-01T04:01:00Z") == (["a"], False)
    assert names(
        since="2027-01-01T12:01:00+08:00", until="2027-01-01T12:02:00+08:00"
    ) == (["b"], False)


@pytest.mark.parametrize(
    "body",
    [
        {"limit": 0},
        {"limit": 501},
        {"since": "2027-01-01T04:00:00"},
        {"extra": 1},
        {"since": "0001-01-01T00:00:00+08:00"},
        {"since": "0999-01-01T00:00:00Z"},
        {"until": "9999-12-31T23:59:59-08:00"},
        {"before_seq": 0},
        {"before_seq": 2**63},
        {"result": []},
        {"result": ["nope"]},
        {"result": "unlock"},
    ],
)
def test_query_rejects_bad_body(eternity, body):
    assert eternity.post(LOG, json=body).status_code == 422


def test_query_extreme_but_valid_years(eternity):
    body = {"since": "2000-01-01T00:00:00+14:00", "until": "9998-12-31T23:59:59-14:00"}
    assert eternity.post(LOG, json=body).status_code == 200


def test_query_pages_by_seq_and_filters_result(eternity):
    # 時鐘不動：四列同一毫秒，用 at 翻頁會漏，用序號不會
    assert eternity.post(UNLOCK, json={"operator": "a"}).status_code == 200
    for name in ("x", "y", "z"):
        fail_login(eternity, username=name)

    def query(**body):
        resp = eternity.post(LOG, json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    first = query(limit=2)
    assert [i["username"] for i in first["items"]] == ["z", "y"]
    assert first["has_more"] is True
    second = query(limit=2, before_seq=first["items"][-1]["seq"])
    assert [i["username"] for i in second["items"]] == ["x", "eternity:a"]
    assert second["has_more"] is False
    assert [i["result"] for i in query(result=["unlock"])["items"]] == ["unlock"]
    both = query(result=["unlock", "bad_credentials"], limit=10)["items"]
    assert len(both) == 4
    assert query(result=["success"])["items"] == []


def test_query_strips_invisible_characters_from_username(eternity):
    fail_login(eternity, username="ad\u202emin\u200b\u2028x\u2066 y")
    items = eternity.post(LOG, json={}).json()["items"]
    assert items[0]["username"] == "adminx y"


# ── 解鎖 ────────────────────────────────────────────────────────────


def test_unlock_clears_lock_and_records_operator(eternity, db_path):
    fail_login(eternity, 3)
    resp = eternity.post(UNLOCK, json={"operator": "管理員甲"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["was_locked"] is True
    assert data["before"]["failures"] == 3
    assert data["lock"]["locked"] is False and data["lock"]["failures"] == 0
    row = log_rows(db_path)[0]
    assert (row["result"], row["username"], row["ip"]) == (
        "unlock",
        "eternity:管理員甲",
        "testclient",
    )
    login = eternity.post("/ui/api/login", json=UI_LOGIN, headers=UI)
    assert login.status_code == 204


def test_unlock_is_idempotent_and_still_logged(eternity, db_path):
    for _ in range(2):
        resp = eternity.post(UNLOCK, json={"operator": "admin"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["was_locked"] is False
    assert [r["result"] for r in log_rows(db_path)] == ["unlock", "unlock"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"operator": ""},
        {"operator": " a"},
        {"operator": "a\nb"},
        {"operator": "x" * 56},
        {"operator": "a", "extra": 1},
        {"operator": "a b"},
        {"operator": "a\u2028b"},
        {"operator": "a\u202eb"},
        {"operator": "a\u200bb"},
        {"operator": "a\u3000b"},
    ],
)
def test_unlock_requires_valid_operator(eternity, db_path, body):
    assert eternity.post(UNLOCK, json=body).status_code == 422
    assert log_rows(db_path) == []


def test_longest_operator_is_not_truncated(eternity, db_path):
    assert eternity.post(UNLOCK, json={"operator": "x" * 55}).status_code == 200
    assert log_rows(db_path)[0]["username"] == "eternity:" + "x" * 55


def test_unlock_rate_limit(make_app, clock, db_path):
    client = make_app()
    # 被拒的身分與格式錯的請求都不佔次數
    for _ in range(UNLOCK_MAX_PER_WINDOW + 1):
        assert (
            client.post(UNLOCK, json={"operator": "a"}, headers=AUTH).status_code == 403
        )
        assert client.post(UNLOCK, json={}).status_code == 422
    for _ in range(UNLOCK_MAX_PER_WINDOW):
        assert client.post(UNLOCK, json={"operator": "a"}).status_code == 200
    fail_login(client, 3)
    clock.now += 100
    resp = client.post(UNLOCK, json={"operator": "a"})
    assert code(resp, 429) == "unlock_rate_limited"
    assert resp.json()["error"]["retry_after"] == UNLOCK_WINDOW_SECONDS - 100
    assert client.post(LOG, json={}).json()["lock"]["locked"] is True
    clock.now = START + UNLOCK_WINDOW_SECONDS
    assert client.post(UNLOCK, json={"operator": "a"}).status_code == 200


def test_unlock_daily_limit(make_app, clock, db_path, ui_log):
    client = make_app()
    limit = 10
    for index in range(limit):
        # 每次隔一個短窗口，只測每日上限
        clock.now = START + index * UNLOCK_WINDOW_SECONDS
        assert client.post(UNLOCK, json={"operator": "a"}).status_code == 200
    fail_login(client, 3)
    elapsed = limit * UNLOCK_WINDOW_SECONDS
    clock.now = START + elapsed
    ui_log.clear()
    resp = client.post(UNLOCK, json={"operator": "a"})
    assert code(resp, 429) == "unlock_daily_limit_reached"
    # START 是台北 12:00，距換日還有 12 小時
    assert resp.json()["error"]["retry_after"] == 12 * 3600 - elapsed
    assert "unlock_daily_limit_reached" in ui_log.text
    assert client.post(LOG, json={}).json()["lock"]["locked"] is True
    # 重啟（新的 app）不歸零
    restarted = make_app()
    resp = restarted.post(UNLOCK, json={"operator": "a"})
    assert code(resp, 429) == "unlock_daily_limit_reached"
    # 主機 CLI 的解鎖不受限，也不計入次數
    conn = connect(db_path)
    try:
        now = datetime.fromtimestamp(clock.now, UTC)
        assert ui_login.unlock(conn, now=now)["was_locked"] is True
        assert ui_login.remote_unlocks_today(conn, now) == limit
        assert (
            ui_login.lock_check(conn, now=now).counts["remote_unlocks_today"] == limit
        )
    finally:
        conn.close()
    clock.now = START + 12 * 3600
    assert restarted.post(UNLOCK, json={"operator": "a"}).status_code == 200


def test_daily_limit_is_configurable(make_app):
    config = Config(
        embedding=EmbeddingConfig(dim=DIM), ui=UiConfig(unlock_daily_limit=1)
    )
    client = make_app(config=config)
    assert client.post(UNLOCK, json={"operator": "a"}).status_code == 200
    resp = client.post(UNLOCK, json={"operator": "a"})
    assert code(resp, 429) == "unlock_daily_limit_reached"
    assert resp.json()["error"]["retry_after"] > 0
    with pytest.raises(ConfigError, match="unlock_daily_limit"):
        load_config(environ={"LORE_VAULT_UI_UNLOCK_DAILY_LIMIT": "-1"})


def test_unlock_disabled_by_zero_limit(make_app, clock, db_path, ui_log):
    config = Config(
        embedding=EmbeddingConfig(dim=DIM), ui=UiConfig(unlock_daily_limit=0)
    )
    client = make_app(config=config)
    fail_login(client, 3)
    ui_log.clear()
    # 超過固定窗口次數仍是同一個回應：停用時不佔次數
    for _ in range(UNLOCK_MAX_PER_WINDOW + 1):
        resp = client.post(UNLOCK, json={"operator": "a"})
        assert resp.status_code == 403, resp.text
        assert resp.json() == {
            "error": {
                "code": "unlock_remote_disabled",
                "message": "遠端解鎖已停用；需要時在主機以 "
                "`cli.admin ui-unlock --yes` 解鎖",
            }
        }
    assert "unlock_remote_disabled" in ui_log.text
    assert client.post(LOG, json={}).json()["lock"]["locked"] is True
    assert "unlock" not in [r["result"] for r in log_rows(db_path)]
    # 主機 CLI 的解鎖不受影響
    conn = connect(db_path)
    try:
        now = datetime.fromtimestamp(clock.now, UTC)
        assert ui_login.unlock(conn, now=now)["was_locked"] is True
    finally:
        conn.close()


def test_rate_limit_rejection_is_logged(eternity, ui_log):
    for _ in range(UNLOCK_MAX_PER_WINDOW):
        eternity.post(UNLOCK, json={"operator": "a"})
    ui_log.clear()
    assert eternity.post(UNLOCK, json={"operator": "a"}).status_code == 429
    assert "unlock_rate_limited" in ui_log.text
    assert ETERNITY_TOKEN not in ui_log.text


# ── 設定與 doctor ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"eternity_token": Secret("short")}, "太短"),
        ({"eternity_token": Secret(TOKEN)}, "相同"),
        ({"eternity_token": Secret("has space 0123456789abcdef")}, "空白"),
        (
            {"eternity_token": Secret(UEP_TOKEN), "uep_token": Secret(UEP_TOKEN)},
            "相同",
        ),
        (
            {"eternity_token": Secret(LOBBY_TOKEN), "lobby_token": Secret(LOBBY_TOKEN)},
            "相同",
        ),
        (
            {"eternity_token": Secret(ETERNITY_TOKEN), "admin_user": "Eternity"},
            "保留名稱",
        ),
    ],
)
def test_startup_rejects_bad_config(db_path, overrides, message):
    with pytest.raises(ConfigError, match=message):
        create_app(make_settings(db_path, **overrides))


def test_load_settings_reads_env(tmp_path):
    env = {
        "LORE_VAULT_DATABASE_PATH": str(tmp_path / "lore.db"),
        "LORE_VAULT_API_TOKEN": TOKEN,
        "LORE_VAULT_ETERNITY_TOKEN": ETERNITY_TOKEN,
    }
    settings = load_settings(environ=env)
    assert settings.eternity_token is not None
    assert settings.eternity_token.reveal() == ETERNITY_TOKEN
    env.pop("LORE_VAULT_ETERNITY_TOKEN")
    assert load_settings(environ=env).eternity_token is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [({}, "eternity 憑證已設定"), ({"eternity_token": None}, "eternity 憑證未設定")],
)
def test_doctor_in_status_reports_configuration(make_app, overrides, expected):
    client = make_app(headers=AUTH, **overrides)
    resp = client.post("/v1/status", json={"space": "dev"})
    assert resp.status_code == 200, resp.text
    check = next(
        c for c in resp.json()["doctor"]["checks"] if c["name"] == "auth.principals"
    )
    assert check["status"] == "pass", check
    assert expected in check["summary"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"paths": restricted.ETERNITY.paths | {"/v1/get"}},
        {"paths": frozenset({LOG})},
        {"spaces": ("dev",)},
        {"review_exempt": True},
    ],
)
def test_doctor_fails_when_eternity_rules_change(monkeypatch, mutation):
    changed = dataclasses.replace(restricted.ETERNITY, **mutation)
    monkeypatch.setattr(restricted, "ETERNITY", changed)
    monkeypatch.setitem(restricted.RESTRICTED, "eternity", changed)
    paths = {p for spec in restricted.RESTRICTED.values() for p in spec.paths}
    context = DoctorContext(
        settings={
            "restricted_configured": [],
            "restricted_registered": [],
            "app_paths": sorted(paths | set(PATHS)),
        },
        resources={},
    )
    report = default_registry().run(context).to_dict()
    check = next(c for c in report["checks"] if c["name"] == "auth.principals")
    assert check["status"] == "fail", check
    assert any("eternity" in d for d in check["details"])
