"""services.room 用例：水位/轮次账本/成员状态/房间隔离/读宽容"""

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




def t_since_and_history_anchor_semantics() -> None:
    """锚点失效时两个函数的不对称是有意的：since 退回最近一页，history 给空页。"""
    ids = [bus.post(config.ROOM, "管理员", f"第{i}条").id for i in range(1, 4)]
    assert [m.seq for m in bus.since(config.ROOM, ids[1])] == [3]
    assert [m.seq for m in bus.since(config.ROOM, None, limit=2)] == [2, 3]
    assert [m.seq for m in bus.since(config.ROOM, "查无此id")] == [1, 2, 3]
    assert [m.seq for m in bus.history(config.ROOM, ids[1])] == [1]
    assert bus.history(config.ROOM, "查无此id") == [], "坏锚点该给空页，不是最近一页"
    assert [m.seq for m in bus.history(config.ROOM, limit=2)] == [2, 3]
    assert bus.latest_seq(config.ROOM) == 3 and bus.last_id(config.ROOM) == ids[2]
    assert bus.latest_seq("没有这个房间") == 0 and bus.last_id("没有这个房间") is None



def t_cursor_watermark_counts_only_others() -> None:
    """未读只算别人的 msg，且算的是水位之后的——sys/error 播报不欠债。"""
    m1 = bus.post(config.ROOM, "管理员", "派活", "msg", {"human": True})
    bus.post(config.ROOM, "系统", "调度器上线", "sys")
    m2 = bus.post(config.ROOM, "dev", "收到", "msg")
    bus.post(config.ROOM, "管理员", "报错播报", "error")
    assert bus.latest_seq(config.ROOM) == 4
    states = bus.read_states(config.ROOM, ["dev", "qa"])
    assert states["dev"].unread == 1, states["dev"]          # 管理员那句，不含自己那句
    assert states["dev"].has_cursor is False and states["dev"].read_seq == 0
    assert states["qa"].unread == 2, states["qa"]            # 两条 msg，播报不算
    assert states["dev"].last_spoke == m2.ts and states["qa"].last_spoke == ""
    bus.set_cursor(config.ROOM, "dev", m1.id)
    again = bus.read_states(config.ROOM, ["dev"])
    assert again["dev"].read_seq == 1 and again["dev"].unread == 0, again["dev"]
    assert again["dev"].has_cursor is True



def t_turn_note_appends_then_turn_end_overwrites() -> None:
    """重试备注在 SQL 侧追加；收尾是整行覆盖——worker 的调用顺序就靠这个语义。"""
    tid = bus.turn_start(config.ROOM, "dev", "管理员发言")
    running = bus.running_turns(config.ROOM)
    assert [t.id for t in running] == [tid] and running[0].ended_at == ""
    bus.turn_note(tid, "重试 1/2：429")
    bus.turn_note(tid, "重试 2/2：529")
    with db.ro() as s:
        assert s.get(models.TurnRow, tid).error == "重试 1/2：429 | 重试 2/2：529"
    bus.turn_end(tid, "done", session_id="sid-1", cost=0.5)
    with db.ro() as s:
        row = s.get(models.TurnRow, tid)
        assert (row.state, row.error, row.session_id, row.ended_at != "") == ("done", "", "sid-1", True)
    assert bus.running_turns(config.ROOM) == []
    assert bus.totals().model_dump() == {"turns": 1, "cost_usd": 0.5, "messages": 0}
    bus.turn_start(config.ROOM, "qa", "孤儿")
    assert bus.reap_stale_turns() == 1
    assert bus.reap_stale_turns() == 0, "回收过的行不该再算一次"



def t_member_state_is_last_writer_wins() -> None:
    bus.set_member_state(config.ROOM, "dev", "queued", "管理员发言")
    assert bus.member_states(config.ROOM)["dev"].state == "queued"
    bus.set_member_state(config.ROOM, "dev", "running", "x" * 400)
    st = bus.member_states(config.ROOM)["dev"]
    assert st.state == "running" and len(st.detail) == 300, "detail 没截断就等着撑爆接口"
    assert _row_count(models.QueueStateRow) == 1, "同一个 (room,who) 不该攒出两行"



def t_supervisor_liveness_follows_the_beat() -> None:
    live, age = bus.supervisor_status()
    assert (live, age) == (False, None), "没心跳就该报「调度器没跑」"
    bus.beat()
    live, age = bus.supervisor_status()
    assert live is True and 0.0 <= age < 2.0, (live, age)   # ts 精确到秒，别指望刚好 0
    bus.meta_set("supervisor_beat", "坏掉的时间戳")
    assert bus.supervisor_status() == (False, None)



def t_queries_are_scoped_to_their_room() -> None:
    """每个带 room 参数的仓储都必须真的按房间过滤：跨房间串消息等于把两个群的上下文混喂。"""
    bus.post(config.ROOM, "管理员", "本房间", "msg", {"human": True})
    bus.post("other", "管理员", "隔壁房间", "msg", {"human": True})
    bus.set_cursor("other", "dev", bus.last_id("other"))
    assert [m.body for m in bus.history(config.ROOM, limit=10)] == ["本房间"]
    assert [m.body for m in bus.history("other", limit=10)] == ["隔壁房间"]
    assert [m.body for m in bus.since(config.ROOM, None)] == ["本房间"]
    assert bus.last_id("other") != bus.last_id(config.ROOM)
    assert bus.cursor_seqs(config.ROOM) == {}, bus.cursor_seqs(config.ROOM)
    assert set(bus.cursor_seqs("other")) == {"dev"}
    assert bus.get_cursor(config.ROOM, "dev") is None
    bus.set_member_state("other", "dev", "queued", "隔壁的触发")
    assert set(bus.member_states(config.ROOM)) == set()
    assert bus.member_states("other")["dev"].state == "queued"
    assert [m.body for m in bus.since("other", None)] == ["隔壁房间"]



def t_reap_stale_turns_writes_the_full_row() -> None:
    """回收孤儿轮次要真的把 state / error / ended_at 都写上，光返回条数不算修好。"""
    tid = bus.turn_start(config.ROOM, "dev", "管理员发言")
    assert bus.reap_stale_turns() == 1
    with db.ro() as s:
        row = s.get(models.TurnRow, tid)
        assert row.state == "failed" and "孤儿" in row.error and row.ended_at != "", (
            row.state, row.error, row.ended_at)
    assert bus.running_turns(config.ROOM) == []
    assert bus.reap_stale_turns() == 0



def t_dirty_stored_values_stay_readable() -> None:
    """库里躺着没见过的值时，读路径必须降级而不是打死整个群聊。

    kind / cost_usd / max_turns / meta 都没有 CHECK 约束，手工 UPDATE、从更早备份回灌
    都能塞进来。旧版是透传的：一行脏值最多显示得奇怪，绝不能让 /api/messages 变 500、
    让每个员工每轮的 bus.since() 抛 ValidationError。
    """
    m = bus.post(config.ROOM, "dev", "kind 被改脏了", "msg", {"chain": 1})
    _raw_update("messages", "kind", "note", "id", m.id)
    got = [x for x in bus.history(config.ROOM) if x.id == m.id]
    assert got and got[0].kind == "note", got

    other = bus.post(config.ROOM, "dev", "meta 被写成了裸标量", "msg")
    _raw_update("messages", "meta", "5", "id", other.id)
    back = [x for x in bus.history(config.ROOM) if x.id == other.id]
    assert back[0].meta == {}, back[0].meta

    c = _client()
    r = c.get("/api/messages?limit=500")
    assert r.status_code == 200, r.text
    assert any(x["id"] == m.id and x["kind"] == "note" for x in r.json()["messages"])

    tid = bus.turn_start(config.ROOM, "dev", "脏值")
    _raw_update("turns", "cost_usd", "不是数字", "id", tid)
    t = [x for x in bus.running_turns(config.ROOM) if x.id == tid][0]
    assert t.cost_usd == 0.0 and t.state == "running", t
    assert c.get("/api/status").status_code == 200, c.get("/api/status").text

    roles.save(_role(name="dev"))
    _raw_update("roles", "max_turns", "不限", "name", "dev")
    roles.reset_process_state()
    assert roles.get("dev").max_turns == 0, "读不懂的整数列必须降级，否则 registry() 拖死调度循环"
