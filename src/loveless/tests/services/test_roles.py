"""services.roles 用例：库存储/缓存/写库闸口/导出视图"""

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




def t_save_returns_name_not_path() -> None:
    """存储在库里：save 的返回值是角色名，不再有文件路径。"""
    roles.save(_role(base_url="https://gw.test/", auth_token=FAKE_TOKEN, max_turns=5))
    assert roles.save(roles.load("dev")) == "dev", "save 还在返回文件路径？"
    assert _has_role("dev"), "roles 表里没有这一行"



def t_save_rejects_bad_name() -> None:
    for bad in ("../x", "a/b", "..\\x", "  ", "", "na" * 20, "带 空格"):
        try:
            roles.save(_role(name=bad))
        except ValueError:
            continue
        raise AssertionError(f"非法角色名 {bad!r} 竟然存进了库")
    assert roles.load("../nope") is None
    assert roles.delete("../nope") is False
    assert roles.name_ok("qa") and roles.name_ok("前端-1") and not roles.name_ok("*")



def t_save_load_roundtrip_gateway_fields() -> None:
    """网关三件套 + 新字段整行往返：这是「每角色独立 apikey/baseurl/模型」的落地处。"""
    roles.save(_role(base_url="https://gw.test/", auth_token=FAKE_TOKEN, api_key=FAKE_KEY,
                     goal="拿下可交付竖切\n风险最高的先做", backstory="十年后端", memory="on",
                     max_turns=7, allowed_tools=["Read", "Grep"], plugin_dirs=["plugins/x"]))
    back = roles.load("dev")
    assert back is not None
    assert back.base_url == "https://gw.test", back.base_url          # save 里洗掉了尾斜杠
    assert back.auth_token == FAKE_TOKEN, "auth_token 存歪了"
    assert back.api_key == FAKE_KEY, back.api_key
    assert (back.goal, back.backstory) == ("拿下可交付竖切\n风险最高的先做", "十年后端"), back.goal
    assert (back.memory, back.max_turns) == ("on", 7), (back.memory, back.max_turns)
    assert back.allowed_tools == ["Read", "Grep"], back.allowed_tools
    assert back.plugin_dirs == ["plugins/x"], back.plugin_dirs
    assert back.auto_start is True and back.is_leader is False
    assert roles.has_credentials(back) is True
    assert roles.has_credentials(_role(name="plain")) is False



def t_load_returns_writable_copy() -> None:
    """registry() 是共享对象，load() 才是可改副本——改缓存会串台到调度器。"""
    roles.save(_role(name="dev", goal="旧目标"))
    roles.save(_role(name="leader", wake_on="*"))
    shared = roles.registry()["dev"]
    copy = roles.load("dev")
    copy.goal = "新目标"
    assert shared.goal == "旧目标", "load() 返回的是缓存里的同一个对象"
    roles.save(copy)
    assert roles.get("dev").goal == "新目标"
    assert roles.get("leader").is_leader is True and roles.wakeable(roles.get("leader"))



def t_update_and_delete_rows() -> None:
    roles.save(_role(name="dev"))
    roles.save(_role(name="qa", model="Slow"))
    assert roles.list_names() == ["dev", "qa"], roles.list_names()
    assert roles.delete("dev") is True
    assert roles.delete("dev") is False, "重复删除应该报「没删到」"
    assert roles.list_names() == ["qa"]



def t_registry_cache_invalidates_on_write() -> None:
    """缓存按写入版本号失效：调度器每秒问一次，既不能读到旧值，也不能每次全表扫。"""
    roles.save(_role(name="dev2", goal="旧目标"))
    assert roles.registry()["dev2"].goal == "旧目标"
    roles.save(_role(name="dev2", goal="新目标"))
    assert roles.get("dev2").goal == "新目标", "写入后缓存没失效"
    roles.delete("dev2")
    assert "dev2" not in roles.registry(), "删除没推进缓存版本号"



def t_old_roles_table_is_upgraded() -> None:
    """老库只有一列 name：新代码一打开库就要把 Role 的字段 ALTER 出来，存量行不许丢。

    迁移挂在「建引擎」那一刻（db.engine() 第一次被调时），和旧版每进程建表一次等价——
    所以这里用 reconnect() 模拟「升级代码后重启进程」，而不是假装每次写库都会补列。
    """
    _forge_legacy_roles_table()
    roles.reset_process_state()
    with sqlite3.connect(config.DB_PATH) as raw:      # 绕过 ORM 看库的真实形状
        assert {r[1] for r in raw.execute("PRAGMA table_info(roles)")} == {"name"}

    db.reconnect()                                    # 重开库 = 跑一次迁移
    roles.reset_process_state()
    missing = {"base_url", "auth_token", "api_key", "goal", "backstory",
               "memory", "max_turns", "updated"} - _columns_of("roles")
    assert missing == set(), f"迁移没补出这些列：{sorted(missing)}"

    roles.save(_role(name="newbie", base_url=GW, auth_token=FAKE_TOKEN, max_turns=3))
    assert roles.list_names() == ["legacy", "newbie"], "补列把老角色弄丢了"
    old = roles.load("legacy")
    assert old.auto_start is True, "老角色补列后默认不该变成下岗"
    assert old.base_url == "" and old.auth_token == ""
    fresh = roles.load("newbie")
    assert (fresh.base_url, fresh.auth_token, fresh.max_turns) == (GW, FAKE_TOKEN, 3)



def t_public_dict_contract_keys() -> None:
    """前端按这份键集渲染角色页：加字段要同步改 types.ts，别偷偷漏。"""
    want = ["allowed_tools", "api_key_hint", "api_key_set", "auth_token_hint", "auth_token_set",
            "auto_start", "backstory", "base_url", "effort", "goal", "llm_profile_id",
            "max_turns", "mcp_config", "memory", "model", "name", "permission_mode",
            "plugin_dirs", "prompt", "wake_on"]
    got = sorted(roles.public_dict(_role()).keys())
    assert got == want, f"出接口的键集变了：多 {set(got) - set(want)} 少 {set(want) - set(got)}"



def t_public_dict_hides_secrets() -> None:
    """读接口的唯一出口：密钥原文永不外泄，只给「配没配 + 尾 4 位」。"""
    r = _role(auth_token="sk-secret-abcdef0123", api_key="sk-ant-ZZZZ7777")
    d = roles.public_dict(r)
    assert "auth_token" not in d and "api_key" not in d, sorted(d)
    blob = json.dumps(d, ensure_ascii=False)
    assert "sk-secret" not in blob, "public_dict 泄了 auth_token"
    assert "sk-ant" not in blob, "public_dict 泄了 api_key"
    assert d["auth_token_set"] is True and d["auth_token_hint"] == "0123", d
    assert d["api_key_set"] is True and d["api_key_hint"] == "7777", d
    assert roles.to_dict(r)["auth_token"] == "sk-secret-abcdef0123", "内部视图不该跟着删字段"
    empty = roles.public_dict(_role(name="plain"))
    assert (empty["auth_token_set"], empty["auth_token_hint"]) == (False, ""), empty
    assert (empty["api_key_set"], empty["api_key_hint"]) == (False, ""), empty



def t_merge_update_three_state() -> None:
    """PUT 的写语义全在这里：不传=保持，传 ""=清空，传值=覆盖；密钥要 trim。"""
    r = _role(base_url="https://old.test", auth_token="tok-old-123456",
              api_key="key-old-123456", model="Fast", memory="on")
    roles.merge_update(r, {"model": None, "base_url": "https://new.test/",
                           "auth_token": "", "memory": "", "name": "别的名字"})
    assert r.model == "Fast", "None 应该保持原值"
    assert r.base_url == "https://new.test", r.base_url          # 覆盖 + 顺手清洗
    assert r.auth_token == "", "传空串必须清空，否则用户点不掉旧密钥"
    assert r.api_key == "key-old-123456", "没传的密钥键被误清了"
    assert r.memory == "" and r.name == "dev", (r.memory, r.name)   # name 不可改
    roles.merge_update(r, {"auth_token": "  tok-new-999999  "})
    assert r.auth_token == "tok-new-999999", repr(r.auth_token)
    roles.merge_update(r, {"不认识的字段": "x"})                  # 忽略，别长出一身野属性
    assert not hasattr(r, "不认识的字段")
    try:
        roles.merge_update(r, {"base_url": "gw.example.com"})
    except ValueError:
        pass
    else:
        raise AssertionError("merge_update 把非法网关地址塞进了角色")



def t_remembers_truth_table() -> None:
    cases = [("on", True), ("ON", True), ("true", True), ("yes", True), ("1", True),
             ("", False), ("off", False), ("0", False)]
    got = [(v, roles.remembers(_role(memory=v))) for v, _ in cases]
    assert got == cases, got
    assert roles.remembers(None) is False



def t_illegal_enums_already_in_db_are_refused_on_write() -> None:
    """校验只放在请求模型里管不住「库里已有非法值」：只改 prompt 的 PUT 会把脏枚举
    原样播报进无鉴权群聊，还会当作 --permission-mode 传给 claude。落库前必须再过一道。"""
    roles.save(_role(name="dev"))
    _raw_update("roles", "wake_on", "everybody", "name", "dev")
    _raw_update("roles", "permission_mode", "yolo", "name", "dev")
    roles.reset_process_state()
    before = _row_count(models.MessageRow)

    r = _client().put("/api/roles/dev", json={"prompt": "只改提示词"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "wake_on 只能 @me / * / off", r.text
    assert _row_count(models.MessageRow) == before, "被拒的 PUT 不该往群里播一条"
    blob = json.dumps(_client().get("/api/messages?limit=500").json(), ensure_ascii=False)
    assert "everybody" not in blob, "非法枚举被播报进无鉴权接口了"

    # 两个枚举都修成合法值之后照常能存
    ok = _client().put("/api/roles/dev", json={"prompt": "只改提示词", "wake_on": "*",
                                               "permission_mode": "acceptEdits"})
    assert ok.status_code == 200, ok.text
    assert (roles.get("dev").wake_on, roles.get("dev").permission_mode) == ("*", "acceptEdits")



def t_role_roundtrip_keeps_every_field() -> None:
    """全字段哨兵往返：加字段漏改 to_role / role_values，这条会逐字指出是哪个字段。

    「加字段 = 改两处」的说法只到这里才算被机制钉住——列对得上但读的时候忘了搬，
    手写映射版会安静地把新列的值丢掉，一次 PUT 就清零。
    """
    kw = {name: f"哨兵-{name}" for name in ("prompt", "goal", "backstory", "mcp_config", "memory",
                                            "effort", "base_url", "auth_token", "api_key")}
    role = roles.Role(
        name="full", model="Ultimate", permission_mode="bypassPermissions", wake_on="*",
        allowed_tools=["Read", "Write"], plugin_dirs=["plugins/a", "plugins/b"],
        auto_start=False, max_turns=42, **kw)
    role.base_url = "https://gw.test"
    roles.save(role)
    roles.reset_process_state()
    back = roles.load("full")
    assert back is not None
    diff = {f: (getattr(role, f), getattr(back, f)) for f in schemas.Role.model_fields
            if getattr(role, f) != getattr(back, f)}
    assert diff == {}, f"这些字段存进去读不回来（或串了值）：{diff}"
    # 出接口的视图也不许丢字段
    view = roles.public_dict(back)
    assert set(view) - {"cursor_seen"} == set(schemas.Role.model_fields) - set(schemas.SECRET_FIELDS) | {
        "auth_token_set", "auth_token_hint", "api_key_set", "api_key_hint"}



def t_legacy_row_gets_read_defaults() -> None:
    """老库被 ALTER 补出来的空列：permission_mode / wake_on 要回落默认值，
    model / effort 的空串则是合法语义（= 跟随系统级配置），解析链负责保证
    拼给 claude 的值永远非空——`--model ""` 直接把 claude 打懵过。"""
    _forge_legacy_roles_table()
    db.reconnect()
    roles.reset_process_state()
    old = roles.load("legacy")
    assert (old.wake_on, old.permission_mode) == (schemas.DEFAULT_WAKE_ON,
                                                  schemas.DEFAULT_PERMISSION_MODE)
    assert (old.model, old.effort) == ("", ""), old          # 空串不再被读时补默认
    eff = settings.effective_llm(old)
    assert (eff.model, eff.effort) == (config.DEFAULT_MODEL, config.DEFAULT_EFFORT), eff
    assert old.auto_start is True and roles.wakeable(old) is True
    assert old.allowed_tools == [] and old.max_turns == 0



def t_version_counter_starts_at_one_and_invalidates_the_cache() -> None:
    """bump 的起始值不是可有可无的：从 0 起步会让「第一次写入」恰好撞上缓存的空版本号。"""
    _drop_meta(roles._VERSION_KEY)
    assert bus.meta_bump("brand_new_key") == 1, "计数器起点必须是 1（老库就是这个口径）"
    assert bus.meta_bump("brand_new_key") == 2
    roles.reset_process_state()
    assert roles.registry() == {}
    roles.save(_role(name="late"))
    assert "late" in roles.registry(), "版本号推进没让缓存失效"
    _drop_meta(roles._VERSION_KEY)
    roles.reset_process_state()
    roles.save(_role(name="later"))          # 版本号被删掉后重新从 1 起，仍然要看见新行
    assert "later" in roles.registry()
