"""HTTP 服務的啟動設定：資料庫路徑、bearer token（A15）、embedder 與 worker 注入點。

`load_settings()` 從環境變數（與可選的設定檔、`.env`）組出設定；
token 太短或含空白時 `create_app` 拒絕啟動，不會默默以無認證狀態開放。
`LORE_VAULT_API_TOKEN` 未設時（D12）改用資料目錄 `secrets/api-token`，
檔案不存在就產生（`api.bootstrap`）；直接建構 `ApiSettings` 的呼叫端（測試）
必須自己給 token。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING

from lore_vault.config import (
    API_TOKEN_ENV,
    ETERNITY_TOKEN_ENV,
    LOBBY_TOKEN_ENV,
    UEP_TOKEN_ENV,
    Config,
    ConfigError,
    Secret,
    admin_credentials,
    api_token,
    configured_principal,
    eternity_token,
    load_config,
    lobby_token,
    openai_api_key,
    uep_token,
)
from lore_vault.enrich.clients import Transport
from lore_vault.enrich.worker import EnrichWorker
from lore_vault.recall.embedder import Embedder
from lore_vault.schema import DEFAULT_PRINCIPAL, UEP_PRINCIPAL
from lore_vault.schema.restricted import ETERNITY_PRINCIPAL, LOBBY_PRINCIPAL

from .bootstrap import ensure_api_token, secrets_dir_for

if TYPE_CHECKING:
    from lore_vault.ask.client import Answerer
    from lore_vault.documents.worker import DocumentWorker

# token 最短長度：擋掉 "test"、"1234" 這類一看就猜得到的值
MIN_TOKEN_LENGTH = 16

# (背景執行緒自己的連線, should_stop) -> worker
WorkerFactory = Callable[[sqlite3.Connection, Callable[[], bool]], EnrichWorker]
# 文件 worker 的建構方式（同上；預設 documents.worker.build_document_worker）
DocumentWorkerFactory = Callable[
    [sqlite3.Connection, Callable[[], bool]], "DocumentWorker"
]


@dataclass(frozen=True)
class ApiSettings:
    db_path: Path
    token: Secret
    config: Config = field(default_factory=Config)
    # 補算摘要用；None 時 worker 略過摘要（與命令列行為一致）
    openai_key: Secret | None = None
    # ── 測試注入點；None 表示依 config 建立 ──
    # recall 與 write 查重用的 embedder（預設 Ollama、逾時 embedding.query_timeout）
    query_embedder: Embedder | None = None
    # 背景 worker 的建構方式（預設 enrich.command.build_worker）
    worker_factory: WorkerFactory | None = None
    # 覆寫 config.api.enrich_worker
    enrich_worker: bool | None = None
    # 關閉時等 worker 執行緒結束的秒數（進行中的 HTTP 呼叫可能還要一段時間）
    worker_join_timeout: float = 5.0
    # Ollama HTTP transport（預設 urllib）；查詢 embedder 與暖機 embedder 都用它
    embed_transport: Transport | None = None
    # 覆寫 config.api.embedding_warmup
    embedding_warmup: bool | None = None
    # 快照快取目錄（`GET /v1/snapshot`）；None = 啟動後在系統暫存目錄建一個，關閉時刪除
    snapshot_cache_dir: Path | None = None
    # 文件 worker 的建構方式（預設 documents.worker.build_document_worker）
    document_worker_factory: DocumentWorkerFactory | None = None
    # 覆寫 config.api.document_worker
    document_worker: bool | None = None
    # UI session 與登入限流用的時鐘（epoch 秒；None = time.time）
    clock: Callable[[], float] | None = None
    # `/v1/ask` 的問答模型（D11）；None = 依 config.ask 與 openai_key 建立
    # （沒有 key 時 ask 回 `ask_not_configured`）
    answerer: Answerer | None = None
    # 問答模型的 HTTP transport（預設 urllib）；只在 answerer 為 None 時使用
    llm_transport: Transport | None = None
    # 唯一憑證對應的 principal（D12，`LORE_VAULT_PRINCIPAL`）
    principal: str = DEFAULT_PRINCIPAL
    # U.E.P 專屬 token（選配）：對應固定 principal `uep`；None = 不啟用
    uep_token: Secret | None = None
    # 個人大廳專屬 token（選配）：對應固定 principal `lobby`；None = 不啟用
    lobby_token: Secret | None = None
    # Eternity 後台專屬 token（選配）：對應固定 principal `eternity`；None = 不啟用
    eternity_token: Secret | None = None
    # 首次啟動建立 UI 管理員（D12）。只有 `load_settings()`（正式啟動路徑）打開；
    # 直接建構設定的測試預設不建，避免憑空多一個帳號
    bootstrap_admin: bool = False
    # 管理員帳號（None = 同 principal）與密碼（None = 產生一次性密碼寫進 secrets_dir）
    admin_user: str | None = None
    admin_password: Secret | None = None
    # 產生的密鑰檔目錄（None = 資料庫所在目錄下的 secrets/）
    secrets_dir: Path | None = None

    @property
    def resolved_secrets_dir(self) -> Path:
        return self.secrets_dir or secrets_dir_for(self.db_path)

    @property
    def resolved_admin_user(self) -> str:
        return self.admin_user or self.principal

    @property
    def run_worker(self) -> bool:
        if self.enrich_worker is not None:
            return self.enrich_worker
        return self.config.api.enrich_worker

    @property
    def run_document_worker(self) -> bool:
        """blob_dir 未設定時文件功能整個關閉，worker 不啟動。"""
        if not self.config.documents.blob_dir:
            return False
        if self.document_worker is not None:
            return self.document_worker
        return self.config.api.document_worker

    @property
    def run_warmup(self) -> bool:
        if self.embedding_warmup is not None:
            return self.embedding_warmup
        return self.config.api.embedding_warmup


def _validate_optional_token(token: Secret | None, env_name: str) -> Secret | None:
    """未設定回 None；設定了就套用與主 token 相同的長度與空白規則。"""
    if token is None:
        return None
    value = token.reveal()
    if len(value) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"{env_name} 太短，至少 {MIN_TOKEN_LENGTH} 個字元")
    if any(ch.isspace() for ch in value):
        raise ConfigError(f"{env_name} 不可包含空白字元")
    return token


def validate_uep_token(token: Secret | None) -> Secret | None:
    return _validate_optional_token(token, UEP_TOKEN_ENV)


def validate_lobby_token(token: Secret | None) -> Secret | None:
    return _validate_optional_token(token, LOBBY_TOKEN_ENV)


def validate_eternity_token(token: Secret | None) -> Secret | None:
    return _validate_optional_token(token, ETERNITY_TOKEN_ENV)


def configured_restricted(settings: ApiSettings) -> list[str]:
    """設定了專屬憑證的受限 principal 名稱（doctor 與 app 登記對帳用；不含 token）。"""
    names = []
    if settings.uep_token is not None:
        names.append(UEP_PRINCIPAL)
    if settings.lobby_token is not None:
        names.append(LOBBY_PRINCIPAL)
    if settings.eternity_token is not None:
        names.append(ETERNITY_PRINCIPAL)
    return names


def validate_token(token: Secret | None) -> Secret:
    """缺少、太短或含空白的 token 一律拒絕；訊息不含 token 內容。"""
    if token is None or not token.reveal():
        raise ConfigError(
            f"未設定 {API_TOKEN_ENV}，拒絕啟動（HTTP API 不可無認證開放）"
        )
    value = token.reveal()
    if len(value) < MIN_TOKEN_LENGTH:
        raise ConfigError(f"{API_TOKEN_ENV} 太短，至少 {MIN_TOKEN_LENGTH} 個字元")
    if any(ch.isspace() for ch in value):
        raise ConfigError(f"{API_TOKEN_ENV} 不可包含空白字元")
    return token


def load_settings(
    *,
    config_path: str | PathLike[str] | None = None,
    env_file: str | PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> ApiSettings:
    """從環境變數組設定。資料庫路徑取 `database.path`（`LORE_VAULT_DATABASE_PATH`）。

    token：`LORE_VAULT_API_TOKEN` 優先；未設時讀（或首次產生）資料目錄的
    `secrets/api-token`（D12）。
    """
    config = load_config(config_path, env_file=env_file, environ=environ)
    if not config.database.path:
        raise ConfigError(
            "缺少資料庫路徑：設定 database.path（環境變數 LORE_VAULT_DATABASE_PATH）"
        )
    db_path = Path(config.database.path)
    principal = configured_principal(env_file=env_file, environ=environ)
    secrets_dir = secrets_dir_for(db_path)
    token = validate_token(
        ensure_api_token(api_token(env_file=env_file, environ=environ), secrets_dir)
    )
    admin_user, admin_password = admin_credentials(env_file=env_file, environ=environ)
    return ApiSettings(
        db_path=db_path,
        token=token,
        config=config,
        openai_key=openai_api_key(env_file=env_file, environ=environ),
        principal=principal,
        uep_token=validate_uep_token(uep_token(env_file=env_file, environ=environ)),
        lobby_token=validate_lobby_token(
            lobby_token(env_file=env_file, environ=environ)
        ),
        eternity_token=validate_eternity_token(
            eternity_token(env_file=env_file, environ=environ)
        ),
        bootstrap_admin=True,
        admin_user=admin_user,
        admin_password=admin_password,
        secrets_dir=secrets_dir,
    )
