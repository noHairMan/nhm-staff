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
    _fake_turn,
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




async def t_supervisor_wakes_mentioned_then_breaks_the_chain() -> None:
    """两条防线此前零覆盖：员工互 @ 到上限必须熔断，且熔断只播报不再排人。"""
    from loveless.runtime import supervisor
    from loveless.services import groups

    for n in ("dev", "qa"):
        roles.save(_role(name=n))
    groups.create(config.ROOM, members=["dev", "qa"])      # 多组合后唤醒只在组内生效
    sup = supervisor.Supervisor()
    assert await sup.dispatch() == 0                      # 没有比开局更新的消息

    bus.post(config.ROOM, "管理员", "@dev 上", "msg", {"human": True, "mentions": ["dev"]})
    assert await sup.dispatch() == 1
    assert _drain(sup) == [("dev", 1)], "管理员点名应该只排 dev，chain 从 1 起"

    # 员工发言：只有被 @ 到的 qa 醒，chain 加一层
    bus.post(config.ROOM, "dev", "@qa 你看下", "msg", {"chain": 1, "mentions": ["qa"]})
    await sup.dispatch()
    assert _drain(sup) == [("qa", 2)], "接力 chain 算错了"

    # 到上限：熔断播报一条 sys，且不再排任何人
    bus.post(config.ROOM, "qa", "@dev 你没说完", "msg", {"chain": config.MAX_CHAIN})
    before = _row_count(models.MessageRow)        # qa 那句本身也是新增的一行
    assert await sup.dispatch() == 1
    assert _drain(sup) == [], "接力到上限还在排人，就是没熔断"
    tail = bus.since(config.ROOM, None)[-1]
    assert tail.kind == "sys" and "上限" in tail.body, (tail.kind, tail.body)
    assert _row_count(models.MessageRow) == before + 1

    # 前面排过队的人还在 sup.queued 里，去重会吞掉新请求：换个干净的实例
    sup = supervisor.Supervisor()
    sup.seen_id = bus.last_id(config.ROOM)   # 旧构造期语义：干净实例从当前水位起步，不回放历史
    roles.save(_role(name="sleepy", wake_on="off"))
    bus.post(config.ROOM, "管理员", "@dev 正文也点了 @sleepy", "msg",
             {"human": True, "mentions": ["dev"]})
    await sup.dispatch()
    assert [w for w, _ in _drain(sup)] == ["dev"], "名单要以 meta 为准，off 的角色不能上岗"



async def t_supervisor_leader_supervises_and_retry_backoff_is_parsed() -> None:
    """wake_on='*' 的值班角色要盯每一条员工发言；429 提示的等待秒数要夹在 [20, 上限] 里。"""
    from loveless.runtime import supervisor
    from loveless.services import groups

    roles.save(_role(name="leader", wake_on="*"))
    roles.save(_role(name="dev"))
    groups.create(config.ROOM, members=["leader", "dev"])  # 监督只在同组合内生效
    sup = supervisor.Supervisor()
    bus.post(config.ROOM, "dev", "干完了", "msg", {"chain": 2, "mentions": []})
    await sup.dispatch()
    assert sorted(_drain(sup)) == [("leader", 3)], _drain(sup)

    assert supervisor._parse_retry_after("上游说 retry in 137s 再来") == 137.0
    assert supervisor._parse_retry_after("没有提示") == config.RETRY_COOLDOWN
    assert supervisor._parse_retry_after("retry in 1s") == 20.0          # 下界：热循环更贵
    assert supervisor._parse_retry_after("retry in 999999s") == config.RETRY_COOLDOWN_CAP
    assert supervisor._parse_retry_after("") == config.RETRY_COOLDOWN



async def t_fleet_tracks_groups_and_isolates_rooms() -> None:
    """多组合的核心承诺：每个组合一个 Supervisor 任务；唤醒/点名/监督只在组内生效。"""
    from loveless.runtime import supervisor
    from loveless.services import groups

    roles.save(_role(name="dev"))
    roles.save(_role(name="qa"))
    roles.save(_role(name="boss", wake_on="*"))
    groups.create("g1", members=["dev", "boss"])
    groups.create("g2", members=["qa"])
    fleet = supervisor.Fleet()
    try:
        async def _noop(self, once=False):
            return None
        with _stub(supervisor.Supervisor, "run", _noop):
            await fleet.sync()              # 任务空转即退：测试只要书账对得上
        assert set(fleet.sups) == {"g1", "g2"}, set(fleet.sups)

        # 管理员在 g1 同时点名 dev 和 qa：只有组内的 dev 醒，qa 是隔壁组合的人
        bus.post("g1", "管理员", "@dev @qa 都来", "msg", {"human": True, "mentions": ["dev", "qa"]})
        assert await fleet.sups["g2"].dispatch() == 0, "隔壁房间的消息不该唤醒 g2"
        assert await fleet.sups["g1"].dispatch() == 1
        assert _drain(fleet.sups["g1"]) == [("dev", 1)], _drain(fleet.sups["g1"])

        # 员工发言的值班角色监督同样只在组内：qa 说话不惊动 g1 的 boss
        bus.post("g2", "qa", "干完了", "msg", {"chain": 1, "mentions": []})
        assert await fleet.sups["g2"].dispatch() == 1
        assert _drain(fleet.sups["g2"]) == [], "g2 没有 leader，也没有被 @ 的人"
        assert _drain(fleet.sups["g1"]) == []

        # 组合表变化 → sync 跟随：删掉 g1 后它的 Supervisor 退场，新建的组合进场
        groups.delete("g1")
        groups.create("g3", members=["dev"])
        with _stub(supervisor.Supervisor, "run", _noop):
            await fleet.sync()
        assert set(fleet.sups) == {"g2", "g3"}, set(fleet.sups)
    finally:
        fleet.shutdown()
        from loveless.runtime import worker
        worker._stop.clear()        # shutdown 会置全局停机位，别漏进后面的 worker 用例
