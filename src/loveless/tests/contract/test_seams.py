"""接缝契约（M0 钉版）：桩与断言依赖的私有接缝点名"""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import sqlite3
import subprocess
import threading
import urllib.error
from pathlib import Path

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, inspect as sa_inspect, select, text

from loveless import config, models, schemas
from loveless.core import db
from loveless.runtime.env import runtime_env
from loveless.services import masking, profiles as settings, protocol, roles, room as bus, seed
from loveless.tests import harness
from loveless.tests.harness import (
    FAKE_KEY,
    FAKE_TOKEN,
    FAKE_URL_PW,
    FAKE_URL_USER,
    GW,
    _client,
    _columns_of,
    _drain,
    _drop_meta,
    _env,
    _fake_proc,
    _forge_column_text,
    _forge_legacy_roles_table,
    _has_role,
    _indexes_of,
    _no_global_gateway,
    _no_throttle,
    _probe_role,
    _raw_update,
    _role,
    _row_count,
    _stub,
    _stub_post,
    _tables,
    _ts_interfaces,
    _wipe_profiles,
    _wipe_roles,
    _wipe_runtime,
    swap_db,
)




def t_seam_contract_is_pinned() -> None:
    """分层重构的接缝契约（M0 钉版）：桩与断言依赖的私有接缝全部在此点名。

    _stub 靠把替身 setattr 到模块属性上、跑完再还原真函数——所以这些名字必须
    一直是「模块里的属性」。搬家可以；改名、或改成 from-import 直绑，这里当场红。
    函数级 from . import 与本文件既有风格一致：后续阶段翻转 import 行，
    本条自动跟随指向新家。
    """
    import types

    from sqlalchemy.engine import Engine

    from loveless.services import memory
    from loveless.runtime import supervisor
    from loveless.services import probing as probe
    from loveless.runtime import worker
    from loveless import api as api_mod

    for mod in (probe, worker, supervisor, api_mod, db, roles, memory):
        assert isinstance(mod, types.ModuleType), f"{mod!r} 应仍是模块"

    # probe：_stub(probe, "_post", …) ×22 的接缝；_NoRedirect 是拒跟随重定向的 handler 类
    assert callable(probe._post), "probe._post 必须保持模块级可调用（探针桩接缝）"
    assert callable(probe._opener), "probe._opener 必须保持模块级可调用"
    assert isinstance(probe._NoRedirect, type), "probe._NoRedirect 必须仍是类"

    # worker：_stop 是停机协议的共享 Event；_run_claude/_wait_slot 是桩接缝
    assert callable(worker._run_claude), "worker._run_claude 必须保持模块级可调用"
    assert callable(worker._wait_slot), "worker._wait_slot 必须保持模块级可调用"
    assert isinstance(worker._stop, threading.Event), "worker._stop 必须仍是 Event（停机协议共享位）"

    assert callable(supervisor._parse_retry_after), \
        "supervisor._parse_retry_after 必须保持可调用（退避字符串协议）"
    assert callable(probe.probe_failure), "api._probe_failed 已正名 probing.probe_failure，必须保持可调用"

    # db：engine 懒建——None 或 Engine 都合法，唯独不能变成别的
    assert db._engine is None or isinstance(db._engine, Engine), "db._engine 必须保持懒建 engine 位"
    assert db.REBUILD_TABLES == ("messages", "cursors", "turns", "queue_state"), \
        "REBUILD_TABLES 四表名单冻结"

    assert roles._FIELDS == tuple(schemas.Role.model_fields), "roles._FIELDS 必须继续派生自 Role schema"
    assert roles._VERSION_KEY == "roles_version", "roles._VERSION_KEY 冻结"
    assert callable(roles.columns), "roles.columns 必须保持可调用"

    assert memory.MAX_ENTRIES == 20, "memory.MAX_ENTRIES 冻结为 20"
