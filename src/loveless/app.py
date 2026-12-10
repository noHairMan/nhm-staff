"""组合根①：create_app() 装配 LovelessAPI + 4 router + 门禁；模块级 app 是 uvicorn 的目标。

全仓只有这里建 app。APP_REF = "loveless.api:app" 字符串不改：api 包按 A3 用 PEP 562
惰性转发 `app` / `create_app` 到本模块，uvicorn 字符串目标与 selftest 的
`api_mod.create_app()` 都零感知。

import 副作用时序不变：config.load_dotenv 仍在 import loveless.* 时执行；ensure_dirs
的 mkdir 从「import api」移到「首次触达 app」——全部真实消费者（uvicorn 字符串目标、
selftest 的 create_app()）都在 import 后立即访问，门禁验证。

进程模型：本 API 与 supervisor 是两个独立进程，共享同一个 SQLite（WAL）。
前端（Vite dev server / 构建产物）通过 /api 访问，跨域由 CORS 中间件放行。
"""

from __future__ import annotations

from fastapi.middleware.cors import CORSMiddleware

from . import config
from .api import chat, groups as groups_api, profiles, roles as roles_api, status
from .core import LovelessAPI


def create_app() -> LovelessAPI:
    config.ensure_dirs()
    app = LovelessAPI(title="loveless", version="0.1.0", docs_url="/api/docs",
                      openapi_url="/api/openapi.json")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins(),
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(chat.router)
    app.include_router(roles_api.router)
    app.include_router(profiles.router)
    app.include_router(status.router)
    app.include_router(groups_api.router)
    app.enforce_contracts()
    return app


app = create_app()
