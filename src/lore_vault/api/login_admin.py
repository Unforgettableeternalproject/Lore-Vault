"""`POST /v1/ui_login_log`、`POST /v1/ui_unlock`：Eternity 後台查詢與解除 UI 登入鎖定
（A23）。

只收 `eternity` 專屬 bearer token（`guards.EternityOnlyRoute`）；鎖定、紀錄與解鎖規則
都在 `storage.ui_login`，與 CLI 共用。密碼從不記錄，這裡也就沒有可回傳的密碼欄位。
解鎖能繞過鎖定，所以有兩層次數上限：固定窗口（程序記憶體）與每日上限
（`ui.unlock_daily_limit`，依紀錄計數、重啟不歸零；0 = 停用遠端解鎖，回 403）。

紀錄的 `username` 是登入時輸入的任意字串，可能是誤打進帳號欄的密碼：呼叫端不要另外
轉存或寫進 log。
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from lore_vault.schema.restricted import (
    ETERNITY_PRINCIPAL,
    UI_LOGIN_LOG_PATH,
    UI_UNLOCK_PATH,
)
from lore_vault.storage import ui_login

from .errors import UnlockRateLimited, UnlockRemoteDisabled
from .guards import EternityOnlyRoute
from .state import AppState
from .ui_auth import UiAuth, client_ip

log = logging.getLogger("lore_vault.api.ui")

DEFAULT_LOG_LIMIT = 50
MAX_LOG_LIMIT = 500
# 紀錄裡的操作者寫成 `eternity:<operator>`，總長不超過紀錄的 username 上限
OPERATOR_PREFIX = f"{ETERNITY_PRINCIPAL}:"
OPERATOR_MAX = ui_login.LOG_USERNAME_MAX - len(OPERATOR_PREFIX)
UNLOCK_MAX_PER_WINDOW = 5
UNLOCK_WINDOW_SECONDS = 900
# 查詢時間範圍的年份界線：換算 UTC 不會溢位，年份也固定四位數（字串比較才正確）
MIN_YEAR = 2000
MAX_YEAR = 9998

LogResult = Literal["success", "bad_credentials", "locked", "no_account", "unlock"]

router = APIRouter(route_class=EternityOnlyRoute)


class UnlockLimiter:
    """固定窗口計數（程序記憶體，重啟歸零）；每個 app 一個。"""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._start = 0.0
        self._count = 0

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            if self._count == 0 or now - self._start >= UNLOCK_WINDOW_SECONDS:
                self._start, self._count = now, 0
            if self._count >= UNLOCK_MAX_PER_WINDOW:
                wait = math.ceil(self._start + UNLOCK_WINDOW_SECONDS - now)
                raise UnlockRateLimited("解鎖次數過多，請稍後再試", max(1, wait))
            self._count += 1


class LoginLogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(DEFAULT_LOG_LIMIT, ge=1, le=MAX_LOG_LIMIT)
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    before_seq: int | None = Field(None, ge=1, le=2**63 - 1)
    result: Annotated[list[LogResult], Field(min_length=1, max_length=20)] | None = None

    @field_validator("since", "until")
    @classmethod
    def _sane_year(cls, value: datetime | None) -> datetime | None:
        if value is not None and not MIN_YEAR <= value.year <= MAX_YEAR:
            raise ValueError(f"年份必須在 {MIN_YEAR}–{MAX_YEAR}")
        return value


class UnlockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, max_length=OPERATOR_MAX)

    @field_validator("operator")
    @classmethod
    def _printable(cls, value: str) -> str:
        # isprintable 排除控制、方向控制、零寬與行／段分隔；空白另外排除
        if not value.isprintable() or any(ch.isspace() for ch in value):
            raise ValueError("operator 只接受可列印字元，且不可包含空白")
        return value


def _now(request: Request) -> datetime:
    ui: UiAuth = request.app.state.ui_auth
    return datetime.fromtimestamp(ui.clock(), UTC)


@router.post(UI_LOGIN_LOG_PATH)
def ui_login_log(body: LoginLogRequest, request: Request) -> dict[str, Any]:
    state: AppState = request.app.state.lore
    with state.connection() as conn:
        status = ui_login.lock_status(conn, _now(request))
        # 多取一筆判斷是否還有更舊的紀錄
        items = ui_login.login_log(
            conn,
            limit=body.limit + 1,
            since=body.since,
            until=body.until,
            before_seq=body.before_seq,
            results=body.result,
        )
    return {
        "lock": status.to_dict(),
        "items": items[: body.limit],
        "has_more": len(items) > body.limit,
    }


@router.post(UI_UNLOCK_PATH)
def ui_unlock(body: UnlockRequest, request: Request) -> dict[str, Any]:
    ui: UiAuth = request.app.state.ui_auth
    state: AppState = request.app.state.lore
    ip = client_ip(request.scope, ui.trusted_proxies)
    daily_limit = state.settings.config.ui.unlock_daily_limit
    # 停用要在佔用固定窗口次數之前判斷，且不可與「今日次數用完」混為一談
    if daily_limit <= 0:
        _log_limited(ip, body.operator, "unlock_remote_disabled")
        raise UnlockRemoteDisabled(
            "遠端解鎖已停用；需要時在主機以 `cli.admin ui-unlock --yes` 解鎖"
        )
    try:
        request.app.state.unlock_limiter.acquire()
        with state.connection() as conn:
            result = ui_login.unlock(
                conn,
                now=_now(request),
                source=ip,
                operator=OPERATOR_PREFIX + body.operator,
                daily_limit=daily_limit,
            )
            status = ui_login.lock_status(conn, _now(request))
    except UnlockRateLimited as exc:
        _log_limited(ip, body.operator, exc.code)
        raise
    except ui_login.DailyUnlockLimitReached as exc:
        code = "unlock_daily_limit_reached"
        _log_limited(ip, body.operator, code)
        raise UnlockRateLimited(str(exc), exc.retry_after, code) from None
    log.warning(
        "UI 登入解鎖 ip=%s operator=%r was_locked=%s",
        ip,
        body.operator,
        result["was_locked"],
    )
    return {**result, "lock": status.to_dict()}


def _log_limited(ip: str, operator: str, code: str) -> None:
    log.warning("UI 登入解鎖被拒 ip=%s operator=%r code=%s", ip, operator, code)
