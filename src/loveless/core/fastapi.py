"""FastAPI 基座（porsche core/ 的翻译）：第三方框架只在这里被 import，政策只在基座里写一次。

LovelessAPI 的两件事：

1. **全局异常漏斗**（A5 收窄版，只接三类）：
   - `RequestValidationError` → 400 + `_readable()` 中文整句（文案逐字，历史契约是
     「400 一句话」而不是 FastAPI 默认的 422 结构化数组，前端把 detail 原样贴给用户）；
   - `LovelessBadRequest` → 400 + str(e)；
   - `LovelessNotFound` → 404。
   裸 ValueError / 裸 KeyError **不**做全局映射（维持 500 语义，零行为漂移）——
   业务 handler 从此不再手写 `try/except ValueError → HTTPException(400)`，
   服务层源头直接抛 `LovelessBadRequest`（core.errors）。

2. **响应契约门禁 `enforce_contracts()`**：每次 `include_router` 后扫描 `app.routes`，
   任何 `APIRoute`（SSE `/api/stream` 除外）缺 `response_model` 即 `RuntimeError`——
   路由想「顺手」返回裸 dict 都过不了创建期。`/api/docs` 里的 schema 也因此是真的。

`_readable` / `_field` 于 M8 从 api.py 逐字平移到这里，detail 文案一字不改。
"""

from __future__ import annotations

import copy
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute, APIRouter

from .errors import LovelessBadRequest, LovelessNotFound


def _field(err: dict) -> str:
    """校验错误落在哪个字段上（去掉 body/query/path 这些位置前缀）。"""
    loc = [str(x) for x in err.get("loc", ()) if x not in ("body", "query", "path")]
    return ".".join(loc) or "请求"


def _readable(exc: RequestValidationError) -> str:
    """把 pydantic 的校验错误翻成一句能直接给人看的话。

    自定义校验器抛的就是中文整句（"wake_on 只能 @me / * / off"），pydantic 会在前面
    加一段 "Value error, "，这里剥掉——历史 detail 文案不能变。
    """
    out: list[str] = []
    for err in exc.errors()[:3]:
        msg = str(err.get("msg", "")).strip()
        if msg.startswith("Value error, "):
            out.append(msg[len("Value error, "):])
        else:
            out.append(f"{_field(err)}: {msg}")
    tail = "" if len(exc.errors()) <= 3 else f"（还有 {len(exc.errors()) - 3} 处）"
    return "；".join(out) + tail


async def _validation_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=400, content={"detail": _readable(exc)})


async def _bad_request_handler(_request: Request, exc: LovelessBadRequest):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


async def _not_found_handler(_request: Request, exc: LovelessNotFound):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


class LovelessRouter(APIRouter):
    """表现层路由的统一基座：api/ 包下的每个 router 都用它构造
    （include_router 咬住这一点，裸 APIRouter 进不了 LovelessAPI）。"""


# SSE /api/stream 没有响应体可挂 response_model，豁免门禁。
_SSE_PATHS = frozenset({"/api/stream"})


class LovelessAPI(FastAPI):
    """loveless 的 app 基座：三漏斗 + 响应契约门禁（政策只在这里写一次）。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.add_exception_handler(RequestValidationError, _validation_handler)
        self.add_exception_handler(LovelessBadRequest, _bad_request_handler)
        self.add_exception_handler(LovelessNotFound, _not_found_handler)

    def include_router(self, router: APIRouter, **kwargs: Any) -> None:
        if not isinstance(router, LovelessRouter):
            raise RuntimeError(
                f"api 路由必须是 LovelessRouter（拿到 {type(router).__name__}）："
                "表现层路由统一走基座，门禁才有统一的咬合点")
        if kwargs:
            raise RuntimeError(
                "LovelessAPI.include_router 不收 include 参数（prefix/tags/dependencies 等）："
                "组合根一律裸 include，路由形状即 router 原样")
        # FastAPI 新版把 include_router 改成了懒装载（app.routes 里躺的是 _IncludedRouter
        # 包装，不再平铺出 APIRoute）。响应契约门禁与既有契约断言都要在 app.routes 上
        # 逐条读 APIRoute 的 response_model/methods，这里按旧版 include 的形状把每条
        # 路由**浅克隆**后挂到本 app：路由对象每 app 一份（同一 router include 进两个
        # app 不共享同一批 APIRoute 实例），dependency_overrides_provider 也挂本 app
        # 的 router——直挂原对象并重指 provider 的话，后建的 app 会改写先建 app 手里
        # 同一批路由的 provider（后建者胜），依赖覆盖会互相串。
        for route in router.routes:
            new_route = copy.copy(route)
            new_route.dependency_overrides_provider = self.router.dependency_overrides_provider
            self.router.routes.append(new_route)
        self.enforce_contracts()

    def enforce_contracts(self) -> None:
        """响应契约门禁：凡 APIRoute（SSE 除外）缺 response_model 即 RuntimeError。"""
        for route in self.routes:
            if isinstance(route, APIRoute) and route.path not in _SSE_PATHS \
                    and route.response_model is None:
                raise RuntimeError(
                    f"路由 {route.path} 缺 response_model：返回裸 dict 过不了创建期"
                    "（SSE /api/stream 除外）")
