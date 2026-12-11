"""runtime.worker 用例：提示词拼装/游标契约/停机协议"""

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




def t_system_prompt_injects_memory_only_when_on() -> None:
    from loveless.services import memory
    from loveless.runtime import worker
    memory.save("dev", [{"content": "管理员讨厌半成品", "ts": "t", "source": "turn:1"}])
    on = worker.system_prompt(_role(memory="on"), ["dev", "leader"])
    assert "## 你的长期记忆（跨 session 的重要信息，优先参考）\n- 管理员讨厌半成品" in on, on[-400:]
    off = worker.system_prompt(_role(memory=""), ["dev", "leader"])
    assert "长期记忆" not in off, "没开记忆的角色也被注入了"



def t_system_prompt_sections_and_protocol() -> None:
    from loveless.runtime import worker
    p = worker.system_prompt(_role(goal="竖切优先\n风险高的先做", backstory="十年后端",
                                   memory="on"), ["dev", "leader"])
    assert p.startswith("你是开发。"), p[:40]
    assert "## 你的目标\n竖切优先\n风险高的先做" in p, p
    assert "## 你的背景\n十年后端" in p, p
    assert "# 群聊协作协议" in p and "NOOP" in p, p          # 协议永远拼在最后
    assert p.index("## 你的目标") < p.index("# 群聊协作协议"), "注入顺序变了"



def t_save_memories_gated_and_counted() -> None:
    """run_turn 里那段「回复 → 🧠 → 落库」的门控与计数（拆出来才测得到，不起子进程）。"""
    from loveless.services import memory
    from loveless.runtime import worker
    reply = "本轮验收通过。\n🧠 交付必须先跑自测\n🧠 管理员不要半成品\n其余照旧"
    on = _role(name="dev", memory="on")
    assert worker.save_memories(on, reply, "t1") == 2
    assert [m["content"] for m in memory.load("dev")] == ["交付必须先跑自测", "管理员不要半成品"], \
        memory.load("dev")
    assert [m["source"] for m in memory.load("dev")] == ["turn:t1", "turn:t1"], memory.load("dev")
    # 重派后同一句话再回一遍：条数不涨，来源刷成最新一轮
    assert worker.save_memories(on, reply, "t2") == 2
    got = memory.load("dev")
    assert len(got) == 2, got
    assert [m["source"] for m in got] == ["turn:t2", "turn:t2"], got
    # 没开记忆的角色一个字都不落盘；没有 🧠 的回复也不该造出记忆
    assert worker.save_memories(_role(name="writer", memory=""), reply, "t3") == 0
    assert memory.load("writer") == []
    assert worker.save_memories(_role(name="tester", memory="on"), "已完成，交给 @leader", "t4") == 0
    assert memory.load("tester") == []



def t_build_prompt_lists_only_new_messages() -> None:
    from loveless.runtime import worker

    class Msg:                                    # 只需要 sender/body 两个字段
        def __init__(self, sender, body):
            self.sender, self.body = sender, body

    got = worker.build_prompt("main", [Msg("管理员", "先做竖切"), Msg("leader", "@dev 接")])
    assert got.splitlines()[0] == "[群聊 main] 自你上次发言后的新消息：", got
    assert "- 管理员：先做竖切" in got and "- leader：@dev 接" in got, got
    assert got.endswith("请按协议回复（需要时用 @角色名 交接；无话可说回 NOOP）。"), got



async def t_run_turn_advances_cursor_only_on_success() -> None:
    """本模块最关键的一条契约：成功才推进水位，失败必须原地不动，否则消息会被永久吞掉。

    worker.run_turn 之前完全没有覆盖——把推进游标那行删掉、或者失败也推进，自检都全绿。
    """
    from loveless.runtime import worker

    roles.save(_role(name="dev"))
    m1 = bus.post_human("干活", mentions=["dev"])
    with _no_throttle():
        async def _fake(*a, **k):
            return _fake_turn({"type": "result", "result": "收到，@qa 接手", "session_id": "sid-9",
                               "total_cost_usd": 0.5})
        with _stub(worker, "_run_claude", _fake):
            res = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev", "qa"], "管理员发言")
    assert res["state"] == "done" and res["reply"] == "收到，@qa 接手", res
    assert res["mentions"] == ["qa"] and res["session_id"] == "sid-9"
    assert bus.get_cursor(config.ROOM, "dev") == m1.id, "成功后水位没推进，下一轮会重复烧钱"
    posted = bus.since(config.ROOM, None)[-1]
    assert posted.sender == "dev" and posted.meta["turn_id"] and posted.meta["chain"] == 0
    with db.ro() as s:
        row = s.scalars(select(models.TurnRow).where(models.TurnRow.who == "dev")).all()
    assert [r.state for r in row] == ["done"] and row[0].cost_usd == 0.5, row[0].state

    # 失败（解析不出结果 + 429 字样）：水位不动、轮次落 failed、群里报 error
    bus.set_cursor(config.ROOM, "dev", "")
    async def _fake_bad(*a, **k):
        return _fake_turn(raw="", returncode=1, stderr="HTTP 429 rate limit")
    with db.tx() as s:
        s.execute(sa_delete(models.CursorRow))
    with _no_throttle():
        with _stub(worker, "_run_claude", _fake_bad):
            res2 = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev", "qa"], "管理员发言")
    assert res2["state"] == "failed" and "429" in res2["error"], res2
    assert bus.get_cursor(config.ROOM, "dev") is None, "失败也把水位推进了，这条消息就再也读不到了"
    assert bus.since(config.ROOM, None)[-1].kind == "error", "失败要在群里看得见"



async def t_run_turn_without_new_messages_is_free() -> None:
    """没新未读就直接返回 idle：不建轮次、不起子进程、不烧配额。"""
    from loveless.runtime import worker

    roles.save(_role(name="dev"))
    bus.post_human("干活", mentions=["dev"])
    bus.set_cursor(config.ROOM, "dev", bus.last_id(config.ROOM))
    calls = []
    async def _fake(*a, **k):
        calls.append(1)
        return _fake_turn()
    with _stub(worker, "_run_claude", _fake):
        res = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev"], "管理员发言")
    assert res["state"] == "idle" and calls == [], (res, calls)
    assert bus.running_turns(config.ROOM) == []



async def t_request_stop_aborts_turn_without_broadcast() -> None:
    """退出契约（Ctrl+C 卡「正在停止」的回归位）：request_stop 后轮次必须立刻收场。

    不起新调用、不睡退避重试、不往群里广播；游标不动，消息未丢，重启自动补跑。
    变异点：worker 若还往循环外起新子进程、或停机了还广播失败，本条必 FAIL。
    """
    from loveless.runtime import worker

    roles.save(_role(name="dev"))
    bus.post_human("干活", mentions=["dev"])
    before = bus.last_id(config.ROOM)
    async def _fake_bad(*a, **k):
        return _fake_turn(raw="", returncode=1, stderr="HTTP 429 rate limit")
    calls: list[int] = []

    # 场景一：停机位已置上（排队里的轮次直接短路）——一次调用都不许起
    worker._stop.set()
    try:
        async def _fake_record(*a, **k):
            calls.append(1)
            return _fake_turn(raw="", returncode=1, stderr="HTTP 429 rate limit")
        with _no_throttle(), _stub(config, "RETRIES", 3), \
             _stub(worker, "_run_claude", _fake_record):
            res = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev"], "管理员发言")
        assert calls == [], calls
        assert res["state"] == "failed" and "进程退出" in res["error"], res

        # 场景二：调用中途被叫停（request_stop 杀掉 claude 后消费流返回）——
        # 429 本该重试，但停机位在就不许再起下一次，也不许往群里广播失败
        calls.clear()
        worker._stop.clear()               # 先清掉场景一的停机位，停机发生在调用之中

        async def _killed_midway(*a, **k):
            calls.append(1)                    # 证明确实起过这一次调用
            worker._stop.set()
            return _fake_turn(raw="", returncode=1, stderr="HTTP 429 rate limit")

        with _no_throttle(), _stub(config, "RETRIES", 3), \
             _stub(worker, "_run_claude", _killed_midway):
            res2 = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev"], "管理员发言")
        assert calls == [1], calls
        assert res2["state"] == "failed", res2

        # 场景三（「已全部停止但进程不退」的漏洞位）：预检通过后睡进节流，
        # 睡醒时停机令才落下——醒来后必须再查一次，不许照旧起调用
        calls.clear()
        worker._stop.clear()

        async def _stop_while_parked():
            worker._stop.set()          # 模拟：睡在节流里的那几秒里 Ctrl+C 到了

        with _no_throttle(), _stub(config, "RETRIES", 3), \
             _stub(worker, "_wait_slot", _stop_while_parked), \
             _stub(worker, "_run_claude", _fake_record):
            res3 = await worker.run_turn(roles.get("dev"), config.ROOM, ["dev"], "管理员发言")
        assert calls == [], calls
        assert res3["state"] == "failed" and "进程退出" in res3["error"], res3
    finally:
        worker._stop.clear()
    assert bus.get_cursor(config.ROOM, "dev") is None, "停机也不许推进水位"
    assert bus.last_id(config.ROOM) == before, "停机路上不该再往群里发任何消息"



async def t_worker_session_files_are_per_room() -> None:
    """同一角色进多个组合，claude 会话必须按 (房间, 角色) 分家——
    共用一个 session 会把 A 组的对话上下文漏进 B 组。"""
    from loveless.runtime import worker

    roles.save(_role(name="dev"))
    for room in ("main", "lab"):
        bus.post_human(f"开工-{room}", room=room)

    async def _fake(*a, **k):
        return _fake_turn({"type": "result", "result": "收到", "session_id": "sid-lab",
                           "total_cost_usd": 0.0})
    with _no_throttle(), _stub(worker, "_run_claude", _fake):
        res = await worker.run_turn(roles.get("dev"), "lab", ["dev"], "管理员发言")
    assert res["session_id"] == "sid-lab" and res["state"] == "done", res
    lab_file = config.DATA_DIR / "session_lab_dev.txt"
    assert lab_file.is_file() and lab_file.read_text(encoding="utf-8") == "sid-lab"
    # 跨用例防污染：别的用例可能给 main 写过会话文件，这里只断「没分家」这一件事
    assert worker._load_sid("main", "dev") != "sid-lab", "两个房间的会话没分家"

    # 读侧契约：分房文件优先；分房文件缺席时回退旧的单文件（老库升级续上下文）。
    # 回退断言用没人动过的房名，避免撞上前面的分房文件。
    assert worker._load_sid("lab", "dev") == "sid-lab"
    (config.DATA_DIR / "session_dev.txt").write_text("legacy-sid", encoding="utf-8")
    assert worker._load_sid("legacy-room", "dev") == "legacy-sid"
    assert worker._load_sid("another-legacy", "dev") == "legacy-sid"
