"""API 層共用的認證守衛。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.routing import APIRoute

from lore_vault.schema.restricted import ETERNITY_PRINCIPAL

from .errors import EternityTokenRequired, UiSessionRequired
from .principals import AUTH_BEARER, AUTH_UI, auth_method_of, principal_of
from .ui_auth import client_ip

log = logging.getLogger("lore_vault.api.ui")

UI_ONLY_DEFAULT = "審核只能由登入 UI 的使用者本人操作"


def ui_session_only(message: str = UI_ONLY_DEFAULT) -> Callable[[Request], None]:
    """產生 router 依賴：bearer 一律 403 `ui_session_required`。

    在 body 驗證之前檢查（FastAPI 的 router 依賴先於請求 body 解析），bearer 拿不到
    422 等任何細節。"""

    def require(request: Request) -> None:
        if auth_method_of(request) != AUTH_UI:
            raise UiSessionRequired(message)

    return require


def ui_only_route(message: str = UI_ONLY_DEFAULT) -> type[APIRoute]:
    """UI session 限定的路由類別：認證檢查在**解析 body 之前**，bearer 送壞 JSON 也
    拿到 403 `ui_session_required`（router 依賴擋不住 body 解析錯誤的 422）。"""

    class UiOnlyRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
            original = super().get_route_handler()

            async def handler(request: Request) -> Response:
                if auth_method_of(request) != AUTH_UI:
                    raise UiSessionRequired(message)
                return await original(request)

            return handler

    return UiOnlyRoute


class EternityOnlyRoute(APIRoute):
    """只收 `eternity` 專屬 bearer token 的路由類別：檢查在解析 body 之前。

    共用 bearer 是不受限的 principal，中介層的白名單擋不到它，要在這裡擋。UI 帳號名稱
    不能單獨當依據，所以認證方式與 principal 兩者都要符合。"""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            if (
                auth_method_of(request) != AUTH_BEARER
                or principal_of(request) != ETERNITY_PRINCIPAL
            ):
                log.warning(
                    "管理端點拒絕 path=%s ip=%s principal=%r method=%s",
                    request.url.path,
                    client_ip(request.scope, request.app.state.ui_auth.trusted_proxies),
                    principal_of(request),
                    auth_method_of(request),
                )
                raise EternityTokenRequired("此端點只接受 eternity 專屬憑證")
            return await original(request)

        return handler
