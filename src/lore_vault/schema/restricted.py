"""受限 principal 表（A18 的例外、A25-1；純標準庫）。

一般 bearer（`LORE_VAULT_API_TOKEN`）不受限；每個受限 principal 對應一組專屬憑證，
由這張表決定它能做什麼，認證中介層、space 檢查、審核豁免都讀同一份，不再各自寫死
`uep`：

- `paths`：可用的端點白名單（精確比對；未列一律 403 `<name>_endpoint_forbidden`）
- `spaces`：可存取的 space（其餘 403 `<name>_space_forbidden`）
- `review_exempt`：是否豁免 A24 的待審規則（uep 在 dev 直接生效、在 lore 走自己的
  pending 契約；lobby 沒有豁免，寫入與一般 bearer 同樣受管制）
- `token_env`：專屬憑證的環境變數名稱（doctor 對帳用）

新增受限 principal 只要在這裡加一項、再到 `api.app._build_principals` 登記憑證。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import SPACE_DEV, UEP_PRINCIPAL

SPACE_LORE = "lore"
LOBBY_PRINCIPAL = "lobby"

# 路徑為 `/mcp` 或 `/v1/...`（不含結尾斜線）
TASKS_LIST_PATH = "/v1/tasks_list"
TASKS_TOGGLE_PATH = "/v1/tasks_toggle"
ETERNITY_PRINCIPAL = "eternity"
UI_LOGIN_LOG_PATH = "/v1/ui_login_log"
UI_UNLOCK_PATH = "/v1/ui_unlock"


@dataclass(frozen=True)
class RestrictedPrincipal:
    name: str
    paths: frozenset[str]
    spaces: tuple[str, ...]
    review_exempt: bool
    token_env: str

    @property
    def forbidden_code(self) -> str:
        return f"{self.name}_endpoint_forbidden"

    @property
    def space_forbidden_code(self) -> str:
        return f"{self.name}_space_forbidden"


# uep 的 token 只能打這些端點：不含 undelete、文件上傳／刪除／復原、建 vault、墓碑、
# 設定、任務層側載、快照與審核。space 限制（只能 dev／lore）在各端點的處理函式內檢查
UEP_ALLOWED_PATHS = frozenset(
    {
        "/mcp",
        "/v1/vault_resolve",
        "/v1/recall",
        "/v1/ask",
        "/v1/get",
        "/v1/list",
        "/v1/write",
        "/v1/update",
        "/v1/note_delete",
        "/v1/status",
        "/v1/document_download",
    }
)

# lobby（個人大廳本機收集器）：只限 dev；不含 delete／undelete／upload／vault 管理／
# 設定／blob_put／blob_get／ask／status／mcp
LOBBY_ALLOWED_PATHS = frozenset(
    {
        "/v1/recall",
        "/v1/get",
        "/v1/list",
        "/v1/write",
        "/v1/update",
        "/v1/concept_query",
        "/v1/concept_scopes",
        TASKS_LIST_PATH,
        TASKS_TOGGLE_PATH,
    }
)

UEP = RestrictedPrincipal(
    name=UEP_PRINCIPAL,
    paths=UEP_ALLOWED_PATHS,
    spaces=(SPACE_DEV, SPACE_LORE),
    review_exempt=True,
    token_env="LORE_VAULT_UEP_TOKEN",
)
LOBBY = RestrictedPrincipal(
    name=LOBBY_PRINCIPAL,
    paths=LOBBY_ALLOWED_PATHS,
    spaces=(SPACE_DEV,),
    review_exempt=False,
    token_env="LORE_VAULT_LOBBY_TOKEN",
)

# eternity（Eternity 後台）：只能查登入鎖定狀態與紀錄、解鎖；沒有任何 space，
# 拿不到記憶內容
ETERNITY = RestrictedPrincipal(
    name=ETERNITY_PRINCIPAL,
    paths=frozenset({UI_LOGIN_LOG_PATH, UI_UNLOCK_PATH}),
    spaces=(),
    review_exempt=False,
    token_env="LORE_VAULT_ETERNITY_TOKEN",
)

RESTRICTED: dict[str, RestrictedPrincipal] = {p.name: p for p in (UEP, LOBBY, ETERNITY)}
# 保留名稱：一般 principal 與 UI 帳號不可使用（比對一律 casefold）
RESERVED_NAMES = frozenset(RESTRICTED)


def restricted_of(principal: str) -> RestrictedPrincipal | None:
    """受限 principal 的規則；一般 principal 回 None。"""
    return RESTRICTED.get(principal)


def is_review_exempt(principal: str) -> bool:
    """是否豁免 A24 待審規則。**只有明列 `review_exempt` 的受限 principal 為真**，
    一般 bearer 與 lobby 都不是。"""
    spec = RESTRICTED.get(principal)
    return spec is not None and spec.review_exempt
