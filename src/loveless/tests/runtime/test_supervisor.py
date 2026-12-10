"""runtime.supervisor 用例：点名接力/熔断/退避解析"""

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




def t_supervisor_wakes_mentioned_then_breaks_the_chain() -> None:
    """两条防线此前零覆盖：员工互 @ 到上限必须熔断，且熔断只播报不再排人。"""
    from loveless.runtime import supervisor

    for n in ("dev", "qa"):
        roles.save(_role(name=n))
    sup = supervisor.Supervisor()
    assert sup.dispatch() == 0                      # 没有比构造时更新的消息

    bus.post(config.ROOM, "管理员", "@dev 上", "msg", {"human": True, "mentions": ["dev"]})
    assert sup.dispatch() == 1
    assert _drain(sup) == [("dev", 1)], "管理员点名应该只排 dev，chain 从 1 起"

    # 员工发言：只有被 @ 到的 qa 醒，chain 加一层
    bus.post(config.ROOM, "dev", "@qa 你看下", "msg", {"chain": 1, "mentions": ["qa"]})
    sup.dispatch()
    assert _drain(sup) == [("qa", 2)], "接力 chain 算错了"

    # 到上限：熔断播报一条 sys，且不再排任何人
    bus.post(config.ROOM, "qa", "@dev 你没说完", "msg", {"chain": config.MAX_CHAIN})
    before = _row_count(models.MessageRow)        # qa 那句本身也是新增的一行
    assert sup.dispatch() == 1
    assert _drain(sup) == [], "接力到上限还在排人，就是没熔断"
    tail = bus.since(config.ROOM, None)[-1]
    assert tail.kind == "sys" and "上限" in tail.body, (tail.kind, tail.body)
    assert _row_count(models.MessageRow) == before + 1

    # 前面排过队的人还在 sup.queued 里，去重会吞掉新请求：换个干净的实例
    sup = supervisor.Supervisor()
    roles.save(_role(name="sleepy", wake_on="off"))
    bus.post(config.ROOM, "管理员", "@dev 正文也点了 @sleepy", "msg",
             {"human": True, "mentions": ["dev"]})
    sup.dispatch()
    assert [w for w, _ in _drain(sup)] == ["dev"], "名单要以 meta 为准，off 的角色不能上岗"



def t_supervisor_leader_supervises_and_retry_backoff_is_parsed() -> None:
    """wake_on='*' 的值班角色要盯每一条员工发言；429 提示的等待秒数要夹在 [20, 上限] 里。"""
    from loveless.runtime import supervisor

    roles.save(_role(name="leader", wake_on="*"))
    roles.save(_role(name="dev"))
    sup = supervisor.Supervisor()
    bus.post(config.ROOM, "dev", "干完了", "msg", {"chain": 2, "mentions": []})
    sup.dispatch()
    assert sorted(_drain(sup)) == [("leader", 3)], _drain(sup)

    assert supervisor._parse_retry_after("上游说 retry in 137s 再来") == 137.0
    assert supervisor._parse_retry_after("没有提示") == config.RETRY_COOLDOWN
    assert supervisor._parse_retry_after("retry in 1s") == 20.0          # 下界：热循环更贵
    assert supervisor._parse_retry_after("retry in 999999s") == config.RETRY_COOLDOWN_CAP
    assert supervisor._parse_retry_after("") == config.RETRY_COOLDOWN
