"""api 契约用例：响应包络/显式 null/三态/校验文案/response_model"""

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




def t_api_messages_payload_is_typed() -> None:
    c = _client()
    body = c.get("/api/messages").json()
    assert sorted(body) == ["latest", "messages", "ok", "room"], sorted(body)
    assert body["ok"] is True and body["latest"] is None and body["messages"] == []

    m = bus.post_human("第一条", mentions=["dev"])
    got = c.get("/api/messages").json()
    assert sorted(got["messages"][0]) == ["body", "id", "kind", "meta", "room", "sender", "seq", "ts"]
    assert got["messages"][0]["meta"] == {"human": True, "mentions": ["dev"]}
    assert got["messages"][0]["seq"] == m.seq and got["latest"] == m.id
    assert c.get("/api/messages?after=" + m.id).json()["messages"] == []
    bad = c.get("/api/messages?limit=0")
    assert bad.status_code == 400, f"校验失败必须还是 400 一句话：{bad.status_code}"
    assert "limit" in bad.json()["detail"], bad.text



def t_api_say_reports_mentions() -> None:
    from loveless.services import groups
    roles.save(_role(name="dev"))
    groups.create(config.ROOM, members=["dev"])       # 点名过滤只认本组合成员
    c = _client()
    r = c.post("/api/say", json={"text": "@dev 看一下", "sender": "管理员"})
    assert r.status_code == 200 and r.json()["mentions"] == ["dev"], r.text
    assert sorted(r.json()) == ["id", "mentions", "ok"], sorted(r.json())
    assert c.post("/api/say", json={"text": "   "}).json()["detail"] == "empty"
    assert c.post("/api/say", json={}).status_code == 400
    assert c.post("/api/say", json={"text": "x" * 20001}).status_code == 400



def t_api_roles_view_hides_secrets() -> None:
    roles.save(_role(name="dev", auth_token=FAKE_TOKEN, api_key=FAKE_KEY, base_url=GW))
    body = _client().get("/api/roles").json()
    assert sorted(body) == ["ok", "roles"]
    r0 = body["roles"][0]
    assert sorted(r0) == ["allowed_tools", "api_key_hint", "api_key_set", "auth_token_hint",
                          "auth_token_set", "auto_start", "backstory", "base_url", "cursor_seen",
                          "effort", "goal", "llm_profile_id", "max_turns", "mcp_config", "memory",
                          "model", "name", "permission_mode", "plugin_dirs", "prompt", "wake_on"], \
        sorted(r0)
    assert r0["auth_token_set"] is True and r0["auth_token_hint"] == FAKE_TOKEN[-4:]
    assert r0["api_key_hint"] == FAKE_KEY[-4:] and r0["cursor_seen"] is False
    blob = json.dumps(body, ensure_ascii=False)
    assert FAKE_TOKEN not in blob and FAKE_KEY not in blob, "密钥原文出接口了"



def t_api_role_write_validation_lives_in_pydantic() -> None:
    """枚举/取值/上下界的校验都在请求模型里，端点只管「prompt 合并后不能为空」这类业务规则。"""
    c = _client()
    bad = c.put("/api/roles/dev", json={"prompt": "x", "wake_on": "everybody"})
    assert bad.status_code == 400 and bad.json()["detail"] == "wake_on 只能 @me / * / off", bad.text
    bad = c.put("/api/roles/dev", json={"prompt": "x", "permission_mode": "yolo"})
    assert bad.json()["detail"] == "permission_mode 只能 manual / acceptEdits / auto / bypassPermissions"
    assert c.put("/api/roles/dev", json={"prompt": "x", "max_turns": -1}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x", "allowed_tools": "Read,Grep"}).status_code == 400
    bad = c.put("/api/roles/dev", json={"prompt": "x", "base_url": f"https://{FAKE_TOKEN}@gw.test"})
    assert bad.status_code == 400 and "auth_token" in bad.json()["detail"], bad.text
    assert FAKE_TOKEN not in bad.text, "拒绝文案里回显了密钥"
    assert c.put("/api/roles/bad name", json={"prompt": "x"}).json()["detail"] == "角色名只能用中英文/数字/-/_"
    assert c.put("/api/roles/dev", json={}).json()["detail"] == "prompt 不能为空"
    assert _row_count(models.RoleRow) == 0, "校验没过也别把半套配置写进库"
    from loveless.services import groups
    groups.create(config.ROOM, members=["dev"])       # 播报发到收编角色的组合
    ok = c.put("/api/roles/dev", json={"prompt": "写代码", "wake_on": "*"})
    assert ok.status_code == 200 and ok.json() == {"ok": True, "name": "dev"}, ok.text
    assert roles.get("dev").is_leader is True
    assert bus.history(config.ROOM, limit=1)[0].kind == "sys", "保存成功要往群里播一条"
    assert "未配独立上游" in bus.history(config.ROOM, limit=1)[0].body, "播报不能说成沿用全局配置"



def t_api_delete_and_wake() -> None:
    from loveless.services import groups
    roles.save(_role(name="dev"))
    groups.create(config.ROOM, members=["dev"])
    c = _client()
    assert c.delete("/api/roles/qa").status_code == 404
    assert c.delete("/api/roles/bad name").json()["detail"] == "角色名非法"
    r = c.delete("/api/roles/dev")
    assert r.json() == {"ok": True, "name": "dev"}, r.text
    assert roles.list_names() == []
    assert groups.members_of(config.ROOM) == [], "删掉的角色不该再挂在组合里"
    assert c.post("/api/wake").json()["targets"] == [], "没角色也要照发，别报错"
    roles.save(_role(name="leader"))
    groups.update(config.ROOM, {"members": ["leader"]})
    assert c.post("/api/wake?name=nobody").status_code == 404
    w = c.post("/api/wake", params={"name": "leader", "note": "汇报进展"})
    assert w.json()["targets"] == ["leader"] and sorted(w.json()) == ["id", "ok", "targets"]
    last = bus.since(config.ROOM, None)[-1]
    assert last.meta["mentions"] == ["leader"] and last.meta["human"] is True



def t_api_status_is_flat_and_typed() -> None:
    from loveless.services import groups
    roles.save(_role(name="dev"))
    groups.create(config.ROOM, members=["dev"])       # 状态页按组合看成员
    bus.post_human("干活", mentions=["dev"])
    bus.set_member_state(config.ROOM, "dev", "running", "管理员发言")
    bus.turn_start(config.ROOM, "dev", "管理员发言")
    c = _client()
    s = c.get("/api/status").json()
    assert sorted(s) == ["concurrency", "heartbeat_min", "latest_seq", "max_chain", "members",
                         "ok", "room", "running", "supervisor_age", "supervisor_live",
                         "totals", "turn_timeout", "work_dir"], sorted(s)
    assert s["supervisor_live"] is False and s["supervisor_age"] is None
    assert s["latest_seq"] == 1 and s["totals"] == {"turns": 1, "cost_usd": 0.0, "messages": 1}
    assert sorted(s["running"][0]) == ["cost_usd", "ended_at", "error", "id", "room", "session_id",
                                       "started_at", "state", "trigger", "who"], s["running"]
    dev = s["members"][0]
    assert sorted(dev) == ["detail", "has_cursor", "last_spoke", "name", "read_seq", "status", "unread"]
    assert dev["status"] == "offline", "调度器停了还报 working 就是骗人"
    bus.beat()
    s2 = c.get("/api/status").json()
    assert s2["supervisor_live"] is True and s2["members"][0]["status"] == "working"
    assert s2["members"][0]["detail"] == "管理员发言"



def t_api_rejects_absurd_sizes() -> None:
    """有下界还得有上界：max_turns 进 INTEGER 列，2^63 会让 PUT 直接 500 而不是 400。"""
    c = _client()
    assert c.put("/api/roles/dev", json={"prompt": "x", "max_turns": 2 ** 62}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x" * 50000}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x", "auth_token": "t" * 5000}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x", "base_url": "https://" + "g" * 2000}).status_code == 400
    assert _row_count(models.RoleRow) == 0, "被拒的请求一个都不该落库"



def t_every_api_endpoint_declares_a_response_model() -> None:
    """逐端点硬编码期望的 response_model。

    只断言「没有模型的端点为空集」是假断言：把端点退回 `-> dict`（FastAPI 仍给个泛型
    object 模型？不会——返回 dict 的端点 response_model 是 None）它照样全绿。
    这里直接比对期望映射：漏挂、挂错模型、挂的不是 pydantic 类，三种都算失败。
    """
    import pydantic

    from loveless import api as api_mod

    # 键是 (方法, 路径)：GET/PUT 同路径共用一个 response_model，按 path 建字典会塌缩成
    # 一条，单边漏挂测不出来（变异：删掉 PUT 的 response_model，本条 FAIL）
    want = {("GET", "/api/messages"): schemas.MessagesResponse,
            ("POST", "/api/say"): schemas.SayResponse,
            ("GET", "/api/roles"): schemas.RolesResponse,
            ("PUT", "/api/roles/{name}"): schemas.RoleNameResponse,
            ("DELETE", "/api/roles/{name}"): schemas.RoleNameResponse,
            ("POST", "/api/roles/probe"): schemas.ProbeResult,
            ("GET", "/api/status"): schemas.StatusResponse,
            ("POST", "/api/wake"): schemas.WakeResponse,
            ("GET", "/api/workdir"): schemas.WorkdirResponse,
            ("GET", "/api/llm-profiles"): schemas.LLMProfileList,
            ("POST", "/api/llm-profiles"): schemas.LLMProfilePublic,
            ("PUT", "/api/llm-profiles/{pid}"): schemas.LLMProfilePublic,
            ("DELETE", "/api/llm-profiles/{pid}"): schemas.Ok,
            ("POST", "/api/llm-profiles/{pid}/default"): schemas.LLMProfilePublic,
            ("POST", "/api/llm-profiles/{pid}/probe"): schemas.ProbeResult,
            ("GET", "/api/groups"): schemas.GroupsResponse,
            ("POST", "/api/groups"): schemas.GroupNameResponse,
            ("PUT", "/api/groups/{name}"): schemas.GroupNameResponse,
            ("DELETE", "/api/groups/{name}"): schemas.GroupNameResponse}
    app = api_mod.create_app()
    got = {}
    for r in app.routes:
        m = getattr(r, "response_model", None)
        if m is None:
            continue
        for meth in sorted(getattr(r, "methods", ())):
            if meth in ("HEAD", "OPTIONS"):      # GET 路由会自动捎带 HEAD，别让它撑爆映射
                continue
            got[(meth, r.path)] = m
    assert got == want, {k: getattr(v, "__name__", v) for k, v in got.items()}
    assert all(isinstance(m, type) and issubclass(m, pydantic.BaseModel) for m in got.values())



def t_api_response_models_are_exact() -> None:
    """逐端点硬编码期望的 response_model。

    上一版只断言「没有 response_model 的端点为空集」——把端点退回 `-> dict` 它照样全绿，
    等于没测。这里直接比对期望映射：漏挂、挂错、类型不是 pydantic 模型，都算失败。
    """
    import pydantic

    from loveless import api as api_mod

    # 键是 (方法, 路径)：GET/PUT 同路径共用一个 response_model，按 path 建字典会塌缩成
    # 一条，单边漏挂测不出来（变异：删掉 PUT 的 response_model，本条 FAIL）
    want = {("GET", "/api/messages"): schemas.MessagesResponse,
            ("POST", "/api/say"): schemas.SayResponse,
            ("GET", "/api/roles"): schemas.RolesResponse,
            ("PUT", "/api/roles/{name}"): schemas.RoleNameResponse,
            ("DELETE", "/api/roles/{name}"): schemas.RoleNameResponse,
            ("POST", "/api/roles/probe"): schemas.ProbeResult,
            ("GET", "/api/status"): schemas.StatusResponse,
            ("POST", "/api/wake"): schemas.WakeResponse,
            ("GET", "/api/workdir"): schemas.WorkdirResponse,
            ("GET", "/api/llm-profiles"): schemas.LLMProfileList,
            ("POST", "/api/llm-profiles"): schemas.LLMProfilePublic,
            ("PUT", "/api/llm-profiles/{pid}"): schemas.LLMProfilePublic,
            ("DELETE", "/api/llm-profiles/{pid}"): schemas.Ok,
            ("POST", "/api/llm-profiles/{pid}/default"): schemas.LLMProfilePublic,
            ("POST", "/api/llm-profiles/{pid}/probe"): schemas.ProbeResult,
            ("GET", "/api/groups"): schemas.GroupsResponse,
            ("POST", "/api/groups"): schemas.GroupNameResponse,
            ("PUT", "/api/groups/{name}"): schemas.GroupNameResponse,
            ("DELETE", "/api/groups/{name}"): schemas.GroupNameResponse}
    app = api_mod.create_app()
    got = {}
    for r in app.routes:
        m = getattr(r, "response_model", None)
        if m is None:
            continue
        for meth in sorted(getattr(r, "methods", ())):
            if meth in ("HEAD", "OPTIONS"):      # GET 路由会自动捎带 HEAD，别让它撑爆映射
                continue
            got[(meth, r.path)] = m
    assert got == want, {k: getattr(v, "__name__", v) for k, v in got.items()}
    assert all(isinstance(m, type) and issubclass(m, pydantic.BaseModel) for m in got.values())
