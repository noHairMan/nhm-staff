"""框架胶水层：第三方框架（SQLAlchemy / FastAPI）只在这里被 import，政策只在基座里写一次。

分层规则（rank 1）：只依赖 config；models 反下来 import 本包的 db 基座
（porsche 的 models→core 方向）。本包是单一导入面：LovelessAPI / LovelessRouter /
两个域错误类、db 的全部公共名（engine 等函数与不可变常量，显式名单）都从这里出；
懒建的 `_engine` 不值出口，请走 `core.db` 命名空间访问。
"""
from .db import (  # 仅不可变常量与函数，显式名单，不用 import *；_engine 懒建不在此列
    REBUILD_TABLES, engine, migrate, now_iso, reconnect, ro, tx,
)
from .errors import LovelessBadRequest, LovelessNotFound
from .fastapi import LovelessAPI, LovelessRouter
