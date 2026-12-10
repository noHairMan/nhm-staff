"""跨语言契约：types.ts/Roles.vue ↔ schemas"""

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




def t_frontend_typescript_types_match_the_backend_models() -> None:
    """前端 `r.json()` 直接 cast 成 TS 类型，没有运行时校验——后端少一个键 tsc 也不会响。

    所以这条在 Python 侧咬：改任何一边的字段集，另一边必须同步改。
    """
    src = config.FRONTEND_DIR / "src" / "types.ts"
    assert src.is_file(), f"找不到前端类型文件：{src}"
    ts = _ts_interfaces(src.read_text(encoding="utf-8"))
    pairs = {"Message": schemas.Message, "Role": schemas.RolePublic, "RolePatch": schemas.RolePatch,
             "Turn": schemas.Turn, "Member": schemas.Member, "Status": schemas.StatusResponse,
             "ProbeResult": schemas.ProbeResult, "WorkFile": schemas.WorkFile,
             "LLMProfilePublic": schemas.LLMProfilePublic, "LLMProfilePatch": schemas.LLMProfilePatch,
             "LLMProfileList": schemas.LLMProfileList,
             "Group": schemas.Group, "GroupPatch": schemas.GroupPatch}
    for name, model in pairs.items():
        assert name in ts, f"types.ts 里没有 interface {name}"
        want = set(model.model_fields) - {"ok"}       # 信封键 ok 前端只在类型里按需交叉
        got = set(ts[name]) - {"ok"}
        assert got == want, (f"{name} 字段对不上：前端多了 {sorted(got - want)}，"
                             f"少了 {sorted(want - got)}")
    # 唤醒取值两边都得知道，否则前端下拉里能选出一个后端不要的值
    wake = re.search(r"^export type WakeOn = (.+)$", src.read_text(encoding="utf-8"), re.M)
    assert wake, "types.ts 里找不到 WakeOn"
    assert set(re.findall(r"'([^']*)'", wake.group(1))) == set(schemas.WAKE_ONS)
    vue = (config.FRONTEND_DIR / "src" / "views" / "Roles.vue").read_text(encoding="utf-8")
    for mode in schemas.PERMISSION_MODES:
        assert mode in vue, f"后端允许 permission_mode={mode}，前端选不出来"



def t_message_json_roundtrips() -> None:
    """SSE 帧就是 Message 的 JSON：形状变了前端的消息渲染与已读回执会一起歪。"""
    m = bus.post(config.ROOM, "dev", "带中文和 emoji ✅", "msg", {"chain": 2, "mentions": ["qa"]})
    raw = m.model_dump_json()
    assert "带中文" in raw, "SSE 里中文不该被转成 \\uXXXX：前端解得出，但日志和 curl 里没法看"
    back = schemas.Message.model_validate_json(raw)
    assert back == m and back.seq == m.seq and back.meta["chain"] == 2
