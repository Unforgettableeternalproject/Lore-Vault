"""憑證 → principal 對照（A22）。

principal 是服務依「請求用了哪一組憑證」判定的主體，寫進 note 的 `principal`／
`updated_by_principal`；**不可由請求指定**（請求 body 帶 `principal` 會被
`extra="forbid"` 以 422 拒絕）。

- 現階段只有一組憑證（`LORE_VAULT_API_TOKEN`），對應 `LORE_VAULT_PRINCIPAL`
  （D12；未設時為 `DEFAULT_PRINCIPAL` = `owner`，由 `ApiSettings.principal` 帶入）
- 設計成對照表：日後共享時一 token 一 principal，只要多加項目
- 只用於 Bearer 路徑；UI 登入（A23）的 principal 是 DB 內 UI 帳號的 username
  （首次啟動建立的管理員預設同 principal）
- 認證中介層把判定結果放進 ASGI scope 的 `state`，路由以 `principal_of` 取用；
  缺少時拋錯（fail closed），不預設成任何人
"""

from __future__ import annotations

import hmac
from collections.abc import Sequence

from starlette.requests import Request
from starlette.types import Scope

from lore_vault.config import Secret
from lore_vault.proposals.types import Actor
from lore_vault.schema import DEFAULT_PRINCIPAL
from lore_vault.schema.restricted import restricted_of

SCOPE_KEY = "lore_principal"
# 認證方式（D13：執行期設定只允許 UI session）與 UI 登入者的顯示名稱（稽核用）
AUTH_METHOD_KEY = "lore_auth_method"
DISPLAY_KEY = "lore_display_name"
AUTH_BEARER = "bearer"
AUTH_UI = "ui"


class Principals:
    """(憑證, principal) 的對照表。比對一律走過每一項（常數時間、不提早結束）。"""

    def __init__(self, entries: Sequence[tuple[Secret, str]]) -> None:
        if not entries:
            raise ValueError("至少要有一組憑證")
        seen: set[bytes] = set()
        table: list[tuple[bytes, str]] = []
        for secret, principal in entries:
            raw = secret.reveal().encode("utf-8")
            if raw in seen:
                raise ValueError("同一組憑證不可對應多個 principal")
            if not principal or principal != principal.strip():
                raise ValueError(f"principal 名稱不合法：{principal!r}")
            seen.add(raw)
            table.append((raw, principal))
        self._table = tuple(table)

    @classmethod
    def single(cls, token: Secret, principal: str = DEFAULT_PRINCIPAL) -> Principals:
        return cls([(token, principal)])

    def restricted_names(self) -> list[str]:
        """表內的受限 principal 名稱（`schema.restricted`），已排序。"""
        return sorted(p for _, p in self._table if restricted_of(p) is not None)

    def match(self, provided: bytes) -> str | None:
        found: str | None = None
        for expected, principal in self._table:
            if hmac.compare_digest(provided, expected) and found is None:
                found = principal
        return found


def set_principal(
    scope: Scope,
    principal: str,
    *,
    method: str = AUTH_BEARER,
    display: str | None = None,
) -> None:
    state = scope.setdefault("state", {})
    state[SCOPE_KEY] = principal
    state[AUTH_METHOD_KEY] = method
    state[DISPLAY_KEY] = display


def auth_method_of(request: Request) -> str | None:
    """認證中介層記下的認證方式（`bearer`／`ui`）；未經認證為 None。"""
    method = request.scope.get("state", {}).get(AUTH_METHOD_KEY)
    return method if isinstance(method, str) else None


def display_of(request: Request) -> str | None:
    display = request.scope.get("state", {}).get(DISPLAY_KEY)
    return display if isinstance(display, str) else None


def principal_of(request: Request) -> str:
    """認證中介層判定的 principal。缺少代表請求沒經過認證路徑，是程式錯誤（500）。"""
    principal = request.scope.get("state", {}).get(SCOPE_KEY)
    if not isinstance(principal, str) or not principal:
        raise RuntimeError("請求缺少 principal（未經認證中介層）")
    return principal


def actor_of(request: Request, author: str | None = None) -> Actor:
    """寫入者：認證方式決定 `kind`（UI session → ui、bearer → agent），
    **絕不由 principal 判斷**（UI 帳號與 bearer 可能是同一個 principal）。"""
    principal = principal_of(request)
    if auth_method_of(request) == AUTH_UI:
        return Actor.ui(principal, author)
    return Actor.agent(principal, author)
