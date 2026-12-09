"""回归自检：`uv run loveless selftest`（或 `uv run python -m loveless.selftest`）。

覆盖三块：长期记忆读写、角色落库（SQLite 的 roles 表 + 每角色独立网关/密钥）、
连通性探针的判定表。不起 claude、不联网、不碰真实的 .loveless/ 与 roles/。
探针靠替换 probe._post 这个接缝来跑，全部离线。
所有期望值都是手写字面量，不由被测函数算出——断言必须能失败。
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import tempfile
import threading
import traceback
import urllib.error
import re
import shutil
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, inspect as sa_inspect, select, text

from . import bus, config, db, models, roles, schemas, settings

_TMP_ROOT = Path(".")

# 假密钥一律 ≥8 位：roles.MIN_SECRET_LEN 以下不打码，短串会让脱敏断言假绿。
FAKE_TOKEN = "tok-FAKE-0123456789"
FAKE_KEY = "sk-ant-FAKEKEY-9876543210"
FAKE_URL_USER = "svc-user"
FAKE_URL_PW = "pw-FROB-99999"
GW = "https://gw.test"

# 探针出口的进程级变量名：本机 .env 里躺着全局 ANTHROPIC_*，不掐掉就没法测「没配密钥」。
_GATEWAY_VARS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


def _isolate(tmp: Path) -> None:
    """把 config 里的路径全部指到临时目录，并把连接与缓存丢掉。

    模块属性是调用时读的，所以改得动；但 bus._conn 和 roles 的进程缓存是在此之前
    就可能已经建好的——不重连，这条命令会直接把测试数据写进真实的 .loveless/。
    """
    global _TMP_ROOT
    _TMP_ROOT = tmp
    config.DATA_DIR = tmp / "state"
    config.MEMORY_DIR = config.DATA_DIR / "memories"
    config.LOG_DIR = config.DATA_DIR / "logs"
    config.DB_PATH = config.DATA_DIR / "bus.sqlite3"
    config.ROLES_DIR = tmp / "roles"
    config.WORK_DIR = tmp / "work"
    bus.reconnect()
    roles.reset_process_state()


@contextmanager
def _stub(obj, name, value):
    """临时替换一个属性/接缝，用完必还——漏还会让后面的用例被上一轮的桩带着走。"""
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


@contextmanager
def _env(**kw):
    """临时改 os.environ（值为 None 表示删掉这个键）。

    roles.runtime_env 默认继承进程环境，探针吃的就是它：不隔离本机 .env，
    「没配密钥」这类断言会随着开发机上有没有 ANTHROPIC_AUTH_TOKEN 而随机变色。
    """
    old = {k: os.environ.get(k) for k in kw}
    try:
        for k, v in kw.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------- 库层探针
#
# 自检不再自己写裸 SQL：读写一律走运行时同一套入口（db.ro()/db.tx() + ORM 语句）。
# 唯一保留 text() 的地方是「故意造老库结构 / 手工写坏一个列值」——那本来就是要绕过
# 映射去模拟外部改动，用参数绑定而不是字符串拼接，防止自检自己写脏库。

def _has_role(name: str) -> bool:
    with db.ro() as s:
        return s.get(models.RoleRow, name) is not None


def _row_count(model) -> int:
    with db.ro() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)


def _tables() -> set[str]:
    return set(sa_inspect(db.engine()).get_table_names())


def _columns_of(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {c["name"] for c in sa_inspect(db.engine()).get_columns(table)}


def _drop_meta(key: str) -> None:
    with db.tx() as s:
        s.execute(sa_delete(models.MetaRow).where(models.MetaRow.key == key))


def _wipe_roles() -> None:
    with db.tx() as s:
        s.execute(sa_delete(models.RoleRow))


def _wipe_runtime() -> None:
    """清掉群聊/水位/轮次/队列状态 + 调度器心跳：用例之间必须互不污染。

    meta 里的 schema_version / roles_seeded / roles_version 故意留着——它们正是
    「种子只导一次」「缓存按版本号失效」这些用例的依据。
    """
    with db.tx() as s:
        for model in (models.MessageRow, models.CursorRow, models.TurnRow, models.QueueStateRow):
            s.execute(sa_delete(model))
        s.execute(sa_delete(models.MetaRow).where(models.MetaRow.key == "supervisor_beat"))


def _forge_legacy_roles_table() -> None:
    """造一张只有一列 name 的老 roles 表，并塞一行存量数据（迁移必须保住它）。"""
    with db.tx() as s:
        s.execute(sa_delete(models.RoleRow))
        s.execute(text("DROP TABLE roles"))
        s.execute(text("CREATE TABLE roles(name TEXT PRIMARY KEY)"))
        s.execute(text("INSERT INTO roles(name) VALUES('legacy')"))


def _indexes_of(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {ix["name"] for ix in sa_inspect(db.engine()).get_indexes(table)}


def _raw_update(table: str, column: str, value: str, pk_col: str, pk_val: str) -> None:
    """绕过映射写任意一列：用来造库里历史上可能存在的脏值（手工 UPDATE / 备份回灌）。"""
    with db.tx() as s:
        s.execute(text(f"UPDATE {table} SET {column} = :v WHERE {pk_col} = :k"),
                  {"v": value, "k": pk_val})


def _forge_column_text(table: str, column: str, value: str, name: str) -> None:
    """绕过映射直接写一个列值：模拟有人用 sqlite 命令行改了库。"""
    with db.tx() as s:
        s.execute(text(f"UPDATE {table} SET {column} = :v WHERE name = :n"),
                  {"v": value, "n": name})


def _no_global_gateway():
    """清空三个 ANTHROPIC_* 全局值：用例只吃角色自己填的那份。"""
    return _env(**{k: None for k in _GATEWAY_VARS})


# ---------------------------------------------------------------- 记忆

def t_append_dedupes_same_content() -> None:
    from . import memory
    memory.save("dev", [])
    assert memory.append("dev", "  老板偏好：一次只派一件事\n", source="turn:1") is True
    memory.append("dev", "老板偏好：一次只派一件事", source="turn:2")   # 只差首尾空白 → 同一条
    got = memory.load("dev")
    assert len(got) == 1, f"去重失败，存了 {len(got)} 条"
    assert got[0]["content"] == "老板偏好：一次只派一件事", repr(got[0]["content"])
    assert got[0]["source"] == "turn:2", got[0]["source"]          # 新副本顶掉旧的
    memory.append("dev", "Daily 交付要先跑自测")
    memory.append("dev", "DAILY 交付要先跑自测")                    # 只差大小写 → 同一条
    assert [m["content"] for m in memory.load("dev")] == [
        "老板偏好：一次只派一件事", "Daily 交付要先跑自测"], memory.load("dev")


def t_append_ignores_blank() -> None:
    from . import memory
    memory.save("writer", [])
    assert memory.append("writer", "") is False
    assert memory.append("writer", "   \n ") is False
    assert memory.load("writer") == []


def t_append_trims_to_max_entries() -> None:
    from . import memory
    memory.save("leader", [])
    for i in range(1, 26):                      # 写 25 条，上限 20
        memory.append("leader", f"教训第{i}条")
    got = [m["content"] for m in memory.load("leader")]
    assert len(got) == 20, f"裁剪后应是 20 条，实际 {len(got)}"
    assert got[0] == "教训第6条", got[0]         # 最旧的 5 条被淘汰
    assert got[-1] == "教训第25条", got[-1]


def t_save_leaves_no_temp_and_recovers_truncated() -> None:
    from . import memory
    memory.save("dev", [{"content": "甲", "ts": "2026-12-01T00:00:00+00:00", "source": ""}])
    leftovers = sorted(p.name for p in config.MEMORY_DIR.glob("*.tmp"))
    assert leftovers == [], f"原子替换没做干净，残留 {leftovers}"
    # 上次崩在半路留下的截断 JSON：读的时候当没有，写的时候能盖回去
    (config.MEMORY_DIR / "dev.json").write_text('[{"content": "甲"', encoding="utf-8")
    assert memory.load("dev") == [], "截断文件没被当成空记忆"
    memory.append("dev", "乙")
    assert [m["content"] for m in memory.load("dev")] == ["乙"], memory.load("dev")


def t_save_never_truncates_in_place() -> None:
    """save 必须写临时文件再原子替换：直接覆盖目标文件的话，崩在半路就是一条截断的 JSON。"""
    from . import memory
    memory.save("dev", [{"content": "旧内容", "ts": "2026-12-01T00:00:00+00:00", "source": ""}])
    target = config.MEMORY_DIR / "dev.json"
    real_open, real_write = Path.open, Path.write_text

    def no_touch_open(self, *a, **kw):
        mode = str(a[0] if a else kw.get("mode", "r"))
        if self == target and mode[0] in "wax":
            raise AssertionError("save 直接覆盖了记忆文件本体")
        return real_open(self, *a, **kw)

    def no_touch_write(self, data, *a, **kw):
        if self == target:
            raise AssertionError("save 直接覆盖了记忆文件本体")
        return real_write(self, data, *a, **kw)

    Path.open, Path.write_text = no_touch_open, no_touch_write
    try:
        memory.append("dev", "新内容")
    finally:
        Path.open, Path.write_text = real_open, real_write
    assert [m["content"] for m in memory.load("dev")] == ["旧内容", "新内容"], memory.load("dev")


def t_format_survives_broken_entries() -> None:
    from . import memory
    memory.save("dev", ["裸字符串", 5, {"ts": "无 content"},
                        {"content": "   ", "ts": "空"},
                        {"content": "唯一有效的一条", "ts": "2026-12-02T00:00:00+00:00"}])
    block = memory.format_for_prompt("dev")
    assert block == "## 你的长期记忆（跨 session 的重要信息，优先参考）\n- 唯一有效的一条", repr(block)


def t_format_respects_max_items() -> None:
    from . import memory
    memory.save("dev", [{"content": f"记忆{i}", "ts": "t", "source": ""} for i in range(1, 6)])
    block = memory.format_for_prompt("dev", max_items=2)
    assert block.splitlines() == ["## 你的长期记忆（跨 session 的重要信息，优先参考）",
                                 "- 记忆4", "- 记忆5"], block.splitlines()
    assert memory.format_for_prompt("nobody") == ""      # 没写过记忆 → 空串，不注入标题


def t_load_skips_non_dict_entries() -> None:
    from . import memory
    (config.MEMORY_DIR / "tester.json").write_text(
        json.dumps(["x", {"content": "y"}, 5, None]), encoding="utf-8")
    got = memory.load("tester")
    assert len(got) == 1 and got[0]["content"] == "y", got


def t_rejects_traversal_name() -> None:
    from . import memory
    for bad in ("../evil", "a/b", "..\\x", "  "):
        try:
            memory.load(bad)
        except ValueError:
            continue
        raise AssertionError(f"角色名 {bad!r} 没被拦住")


def t_concurrent_append_loses_nothing() -> None:
    """6 个线程同时写同一角色，一条都不能被后写覆盖掉（读改写必须整体互斥）。"""
    from . import memory
    old_max = memory.MAX_ENTRIES
    memory.MAX_ENTRIES = 200
    try:
        memory.save("dev", [])

        def worker(batch: int) -> None:
            for i in range(10):
                memory.append("dev", f"线程{batch}第{i}条", source=f"turn:{batch}")

        threads = [threading.Thread(target=worker, args=(b,)) for b in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        got = sorted(m["content"] for m in memory.load("dev"))
        want = sorted(f"线程{b}第{i}条" for b in range(6) for i in range(10))
        assert got == want, f"丢了 {len(want) - len(got)} 条（锁没生效）"
    finally:
        memory.MAX_ENTRIES = old_max


def t_extract_marker_lines() -> None:
    from . import memory
    reply = "任务已验收。\n🧠 老板讨厌半成品\n  🧠dev 的产物要先跑自测\n下一轮交给 @tester"
    assert memory.extract_from_reply(reply) == ["老板讨厌半成品", "dev 的产物要先跑自测"], \
        memory.extract_from_reply(reply)
    assert memory.extract_from_reply("NOOP") == []
    assert memory.extract_from_reply("") == []


# ------------------------------------------------------------ 角色：库存储

def _role(**kw):
    base = dict(name="dev", prompt="你是开发。", model="Fast", effort="medium",
                permission_mode="acceptEdits", wake_on="@me", auto_start=True)
    base.update(kw)
    return roles.Role(**base)


def t_save_returns_name_not_path() -> None:
    """存储从文件换成库：save 的返回值不再是路径，而且一个 yaml 都不该再落盘。"""
    roles.save(_role(base_url="https://gw.test/", auth_token=FAKE_TOKEN, max_turns=5))
    assert roles.save(roles.load("dev")) == "dev", "save 还在返回文件路径？"
    assert [p.name for p in config.ROLES_DIR.iterdir()] == [], "角色还在往 roles/*.yaml 写"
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


def t_deleted_role_is_not_reseeded() -> None:
    """yaml 只剩「空库种子」一个用途：库里删掉的角色不能被旧 yaml 复活。"""
    (config.ROLES_DIR / "ghost.yaml").write_text(
        "name: ghost\nmodel: Fast\nwake_on: '@me'\nprompt: 幽灵员工\n", encoding="utf-8")
    assert roles.import_yaml_dir() == 1
    assert roles.get("ghost") is not None
    assert roles.delete("ghost") is True
    bus.reconnect()                     # 装作新进程重新连库
    roles.reset_process_state()
    assert roles.load("ghost") is None, "种子记账丢了，被删的角色从 yaml 复活了"
    assert (config.ROLES_DIR / "ghost.yaml").is_file(), "import/export 不该动源文件"
    # 反证：去掉记账就会复活——上面那条断言测的确实是记账，不是「文件没被读到」
    _drop_meta("roles_seeded")
    roles.reset_process_state()
    assert roles.load("ghost") is not None
    assert roles.delete("ghost") is True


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


def t_hand_written_list_column_is_parsed() -> None:
    """列表字段存 JSON 文本；有人手工 UPDATE 成裸列表时也不能读崩。"""
    roles.save(_role(name="dev", allowed_tools=["Read"], plugin_dirs=[]))
    _forge_column_text("roles", "allowed_tools", "Read, Grep", "dev")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["Read", "Grep"]
    _forge_column_text("roles", "allowed_tools", "坏掉的 JSON", "dev")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["坏掉的 JSON"]


# ------------------------------------------------------------ 角色：导出视图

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


def t_clean_base_url_rules() -> None:
    assert roles.clean_base_url("") == "", "空串是合法值（= 不注入），不能报错"
    assert roles.clean_base_url("  https://gw.test/  ") == "https://gw.test"
    assert roles.clean_base_url("http://127.0.0.1:8787/v1//") == "http://127.0.0.1:8787/v1"
    for bad in ("gw.example.com", "ftp://x", "https://gw test", "//gw.test"):
        try:
            roles.clean_base_url(bad)
        except ValueError:
            continue
        raise AssertionError(f"非法网关地址 {bad!r} 没被拦住")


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


# ------------------------------------------------------------ 角色：导出格式

def t_multiline_fields_survive_export() -> None:
    """多行字段一律走块标量：裸写成 `key: 第一行` 会掉换行，后续行还会被当成新键。"""
    r = _role(prompt="第一行\n  缩进行\n最后一行", goal="拿下竖切\n风险先做",
              backstory="十年后端\n带 空 格")
    text = roles.to_yaml(r)
    assert "goal: |" in text and "backstory: |" in text, text
    parsed = roles.parse_simple_yaml(text)
    assert "风险先做" not in parsed, f"块标量没兜住，第二行泄漏成键：{sorted(parsed)}"
    assert parsed["goal"] == "拿下竖切\n风险先做", repr(parsed["goal"])
    assert parsed["prompt"] == "第一行\n  缩进行\n最后一行", repr(parsed["prompt"])
    assert parsed["backstory"] == "十年后端\n带 空 格", repr(parsed["backstory"])
    roles.save(r)                                     # 同一份内容再走一遍库
    back = roles.load("dev")
    assert back.prompt == "第一行\n  缩进行\n最后一行", repr(back.prompt)
    assert back.goal == "拿下竖切\n风险先做", repr(back.goal)


def t_wake_on_star_is_quoted() -> None:
    """YAML 里裸 * 是别名起始；库里则原样存字符串，两条路都得保住 "*"。"""
    text = roles.to_yaml(_role(name="leader", wake_on="*"))
    assert 'wake_on: "*"' in text, text
    back = roles.from_dict("leader", roles.parse_simple_yaml(text))
    assert back.wake_on == "*" and back.is_leader is True, back.wake_on
    roles.save(_role(name="leader", wake_on="*"))
    assert roles.get("leader").is_leader is True
    assert roles.to_yaml(_role(name="dev", wake_on="@me")).count("wake_on: @me") == 1


def t_memory_and_list_fields_roundtrip() -> None:
    """memory 空值不落行；列表字段在导出里是缩进列表，在库里是 JSON 列。"""
    assert "memory:" not in roles.to_yaml(_role(memory=""))
    assert "memory: on" in roles.to_yaml(_role(memory="on"))
    r = _role(memory="on", allowed_tools=["Read", "Grep"], plugin_dirs=["plugins/x"])
    parsed = roles.parse_simple_yaml(roles.to_yaml(r))
    assert roles.from_dict("dev", parsed).memory == "on"
    assert roles.from_dict("dev", parsed).allowed_tools == ["Read", "Grep"], parsed
    assert roles.from_dict("dev", parsed).plugin_dirs == ["plugins/x"], parsed
    assert roles.from_dict("dev", {"allowed_tools": "Read, Grep"}).allowed_tools == \
        ["Read", "Grep"]
    roles.save(r)
    back = roles.load("dev")
    assert (back.allowed_tools, back.plugin_dirs, back.memory) == \
        (["Read", "Grep"], ["plugins/x"], "on"), (back.allowed_tools, back.plugin_dirs)
    assert roles.remembers(roles.get("dev")) is True


def t_remembers_truth_table() -> None:
    cases = [("on", True), ("ON", True), ("true", True), ("yes", True), ("1", True),
             ("", False), ("off", False), ("0", False)]
    got = [(v, roles.remembers(_role(memory=v))) for v, _ in cases]
    assert got == cases, got
    assert roles.remembers(None) is False


def t_export_yaml_dir_writes_no_secrets() -> None:
    """导出是给人看 diff 的：网关地址带走，密钥必须留在库里。"""
    dst = _TMP_ROOT / "backup"
    roles.save(_role(base_url=GW, auth_token=FAKE_TOKEN, api_key=FAKE_KEY, goal="拿竖切"))
    assert roles.export_yaml_dir(dst) == 1
    text = (dst / "dev.yaml").read_text(encoding="utf-8")
    for secret in (FAKE_TOKEN, FAKE_KEY):
        assert secret not in text, "导出文件泄了密钥"
    assert "auth_token" not in text and "api_key" not in text, text
    assert f"base_url: {GW}" in text and "goal: |" in text, text
    assert roles.delete("dev") is True
    assert roles.import_yaml_dir(dst, overwrite=True) == 1
    back = roles.get("dev")
    assert (back.base_url, back.auth_token, back.api_key) == (GW, "", ""), "导回时密钥不该凭空出现"


def t_import_yaml_dir_skips_dirty_files() -> None:
    """种子目录里可能有手抖留下的坏文件：非法名跳过（没写 name 就拿文件名兜底）。"""
    src = _TMP_ROOT / "seed"
    src.mkdir(parents=True, exist_ok=True)
    (src / "ok.yaml").write_text("name: qa\nprompt: 测试\nwake_on: '@me'\n", encoding="utf-8")
    (src / "escape.yaml").write_text("name: ../escape\nprompt: x\n", encoding="utf-8")
    (src / "bad name.yaml").write_text("prompt: 文件名也非法\n", encoding="utf-8")
    (src / "no-name.yaml").write_text("prompt: 没写名字\n", encoding="utf-8")
    assert roles.import_yaml_dir(src) == 2, "只该收下两个合法角色"
    assert roles.list_names() == ["no-name", "qa"], roles.list_names()
    assert roles.get("no-name").prompt == "没写名字"
    assert not _has_role("bad name")
    assert not _has_role("escape")


# ------------------------------------------------------------ 角色：子进程环境

def t_runtime_env_overrides_only_filled_fields() -> None:
    """留空 = 不覆盖：应用不去解释 ANTHROPIC_*，只把角色自己填的写进去。"""
    base = {"ANTHROPIC_BASE_URL": "https://global.test", "ANTHROPIC_AUTH_TOKEN": "global-token",
            "PATH": "/usr/bin", "NO_COLOR": "1"}
    full = roles.runtime_env(_role(base_url=GW, auth_token=FAKE_TOKEN, api_key=FAKE_KEY), base)
    assert full["ANTHROPIC_BASE_URL"] == GW, full
    assert full["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, full
    assert full["ANTHROPIC_API_KEY"] == FAKE_KEY, full
    assert full["PATH"] == "/usr/bin" and full["NO_COLOR"] == "1", "没填的键要被原样透传"
    assert base["ANTHROPIC_AUTH_TOKEN"] == "global-token", "runtime_env 改的是副本，不是入参"
    plain = roles.runtime_env(_role(name="plain"), base)
    assert plain["ANTHROPIC_BASE_URL"] == "https://global.test", "空字段不该把全局值抹掉"
    assert "ANTHROPIC_API_KEY" not in plain, "没配的密钥根本不该出现在环境里"


# ------------------------------------------------------- 系统级大模型配置


def _wipe_profiles() -> None:
    """清空 llm_profiles：配置用例之间必须互不污染（多行表，不再只有一行）。"""
    with db.tx() as s:
        s.execute(sa_delete(models.LLMProfileRow))


def t_settings_api_three_state_and_400() -> None:
    """llm-profiles 六端点的接口契约（TestClient 直打）：name 必填、三态、400/404、密钥永不外泄。

    重点咬 settings.update 必须呆在 400 的 try 里：它自己会清洗 base_url，
    挪到 try 外非法地址就从 400 变 500（老端点冒烟抓到过一次）。
    """
    _wipe_profiles()
    from fastapi.testclient import TestClient

    from . import api as api_mod
    client = TestClient(api_mod.create_app())
    # name 必填：缺名字 400 一句中文，库里也不该多出半条
    r = client.post("/api/llm-profiles", json={"model": "SYS-M9"})
    assert r.status_code == 400 and "新建大模型配置必须给名字" in r.json()["detail"], r.text
    assert _row_count(models.LLMProfileRow) == 0, "被拒的新建不该留下半条配置"
    # 非法 base_url 也要 400 而不是 500（create 里的清洗在 ValueError 的捕获范围内）
    r = client.post("/api/llm-profiles", json={"name": "坏地址", "base_url": "gw.example.com"})
    assert r.status_code == 400 and "http" in r.json()["detail"], r.text
    assert _row_count(models.LLMProfileRow) == 0, "地址非法的新建不该落库"
    # 建一条：响应里密钥只有 *_set/*_hint，原文不出现
    r = client.post("/api/llm-profiles", json={"name": "主力", "model": "SYS-M9", "effort": "xhigh",
                                               "base_url": "https://sysgw.test/",
                                               "auth_token": FAKE_TOKEN})
    assert r.status_code == 200, r.text
    d = r.json()
    pid = d["id"]
    assert (d["name"], d["model"], d["effort"]) == ("主力", "SYS-M9", "xhigh"), d
    assert d["base_url"] == "https://sysgw.test", d            # 入口顺手清洗掉尾斜杠
    assert d["is_default"] is True, "库里第一条必须自动成为默认"
    assert d["auth_token_set"] is True and d["auth_token_hint"] == FAKE_TOKEN[-4:], d
    assert "auth_token" not in d and FAKE_TOKEN not in r.text, "响应泄了密钥原文"
    # PUT 三态之一：不传 = 保持
    r = client.put(f"/api/llm-profiles/{pid}", json={"effort": "low"})
    d = r.json()
    assert (d["model"], d["effort"]) == ("SYS-M9", "low"), d
    assert d["auth_token_set"] is True, "没传的密钥键要保持"
    # PUT 三态之二：空串 = 清空
    r = client.put(f"/api/llm-profiles/{pid}", json={"auth_token": ""})
    d = r.json()
    assert d["auth_token_set"] is False, "空串要清空，否则用户点不掉旧密钥"
    assert d["model"] == "SYS-M9", "没传的键被误动了"
    # PUT 三态之三：非空 = 覆盖
    assert client.put(f"/api/llm-profiles/{pid}", json={"model": "NEXT-1"}).json()["model"] == "NEXT-1"
    # PUT 不存在的 pid → 404；DELETE 不存在的 pid → 404；default 一样 404
    assert client.put("/api/llm-profiles/9999", json={"model": "x"}).status_code == 404
    assert client.delete("/api/llm-profiles/9999").status_code == 404
    assert client.post("/api/llm-profiles/9999/default").status_code == 404
    # DELETE 的竞态窗：get 预检通过之后行才被并发的 DELETE 删掉（settings.delete 重查抛
    # KeyError）——必须映射成 404 与 update / set_default 同契约，漏了 except 就是 500
    def _raced_away(p: int) -> None:
        raise KeyError(p)

    with _stub(settings, "delete", _raced_away):
        r = client.delete(f"/api/llm-profiles/{pid}")
    assert r.status_code == 404, f"竞态删除回的是 {r.status_code}：{r.text}"
    names = [p["name"] for p in client.get("/api/llm-profiles").json()["profiles"]]
    assert "主力" in names, "竞态桩不该真删掉那条配置"
    # 重名：把一条 PUT 成另一条的名字 → 400 且指名「同名」
    client.post("/api/llm-profiles", json={"name": "备用"})
    assert len(client.get("/api/llm-profiles").json()["profiles"]) == 2
    r = client.put(f"/api/llm-profiles/{pid}", json={"name": "备用"})
    assert r.status_code == 400 and "同名" in r.json()["detail"], r.text
    # 群播报只说配没配，永不说钥匙
    blob = "".join(m.body for m in bus.history(config.ROOM, limit=20))
    assert FAKE_TOKEN not in blob, "群播报泄了密钥"
    _wipe_profiles()


def t_settings_probe_endpoint_tests_the_form_not_the_db() -> None:
    """配置探针测的是「表单保存后会是什么」：表单清空的字段不许被库里旧值偷偷还原。

    探针端点必须真把请求发出去（不是永远 invalid 的假闸）：对本地保留端口打一次，
    连接当场被拒、停在 connect 阶段（t_probe_post_signature 同款手法，不联网）。
    """
    _wipe_profiles()
    from fastapi.testclient import TestClient

    from . import api as api_mod, probe
    client = TestClient(api_mod.create_app())
    r = client.post("/api/llm-profiles", json={"name": "探针对象", "model": "SYS-M9",
                                               "base_url": "http://127.0.0.1:9",
                                               "auth_token": FAKE_TOKEN})
    pid = r.json()["id"]
    # 表单没给 patch = 按库里存值测：请求真打到保留端口、在 connect 阶段收口
    res = client.post(f"/api/llm-profiles/{pid}/probe", json={}).json()
    assert res["ok"] is False and res["stage"] == "connect", res
    assert res["probed"]["base_url"] == "http://127.0.0.1:9", res["probed"]
    # 表单把网关清空：结论必须按表单（保存后网关没了），一发请求都不许打向旧地址
    stub = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res2 = client.post(f"/api/llm-profiles/{pid}/probe", json={"base_url": ""}).json()
    assert stub.calls == [], f"表单清空了网关，探针却拿库里的旧地址打了请求：{stub.calls}"
    assert (res2["ok"], res2["stage"]) == (False, "invalid"), res2
    assert res2["probed"]["base_url"] == "", res2["probed"]
    # 反证：表单真填了地址就照表单测，清了模型就兜 config 默认
    stub2 = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub2):
        res3 = client.post(f"/api/llm-profiles/{pid}/probe",
                           json={"base_url": "https://form.test", "model": ""}).json()
    assert stub2.calls[0]["url"] == "https://form.test/v1/messages", stub2.calls
    assert stub2.calls[0]["body"]["model"] == config.DEFAULT_MODEL, stub2.calls
    assert res3["probed"]["base_url"] == "https://form.test", res3["probed"]
    # pid 不存在 → 404
    assert client.post("/api/llm-profiles/9999/probe", json={}).status_code == 404
    _wipe_profiles()


def t_llm_profile_fields_and_columns_stay_in_sync() -> None:
    """LLMProfile 的字段与 llm_profiles 表的列对齐：加字段漏加列当场咬人。

    LLMProfile 自带 id / name / is_default / updated，列集合就是字段集合，不再需要并集补课。
    """
    cols = set(models.LLMProfileRow.__table__.columns.keys())
    assert cols == set(schemas.LLMProfile.model_fields), cols


def t_llm_profile_patch_three_state() -> None:
    """配置 patch 的三态（preview 试套，不落库）：不传=保持，""=清空，传值=覆盖；未知键丢弃。"""
    p = schemas.LLMProfile(model="Fast", effort="medium", base_url="https://old.test",
                           auth_token="tok-old-123456", api_key="")
    out = settings.preview(p, {"model": None, "base_url": "https://new.test/",
                               "auth_token": "", "不认识的字段": "x"})
    assert out.model == "Fast", out.model                      # None 保持原值
    assert out.base_url == "https://new.test", out.base_url    # 覆盖 + 顺手清洗
    assert out.auth_token == "", "传空串必须清空"
    assert out.api_key == "", "没传的键被误动了"
    assert p.model == "Fast" and p.base_url == "https://old.test", "preview 不许动原对象"
    assert not hasattr(out, "不认识的字段")
    # base_url 清洗与角色同口径：去首尾空白与尾斜杠，协议大小写不敏感
    out = settings.preview(p, {"base_url": "  HTTPS://GW.Test/x//  "})
    assert out.base_url == "HTTPS://GW.Test/x", out.base_url
    # model / effort / 密钥 trim
    out = settings.preview(p, {"model": "  Trim-M  ", "effort": "  high  ",
                               "api_key": "  sk-new-999999  "})
    assert (out.model, out.effort) == ("Trim-M", "high"), (out.model, out.effort)
    assert out.api_key == "sk-new-999999", repr(out.api_key)
    # 名字单独校验：空白名字被拒，配置不许变成无名氏
    try:
        settings.preview(p, {"name": "   "})
    except ValueError:
        pass
    else:
        raise AssertionError("配置的名字不能被清成空白")


def t_llm_profile_roundtrip_hides_secrets() -> None:
    """配置整行往返（create / get / update / public）：密钥原文只住库里，出接口只有配没配 + 尾 4 位。"""
    _wipe_profiles()
    assert settings.default_profile() is None, "全新库里必须一条配置都没有"
    p = settings.create({"name": "主力", "model": "Ultimate", "effort": "high",
                         "base_url": "https://sysgw.test/",
                         "auth_token": FAKE_TOKEN, "api_key": FAKE_KEY})
    assert p.is_default is True, "库里第一条必须自动成为默认"
    assert p.base_url == "https://sysgw.test", p.base_url        # create 顺手洗掉尾斜杠
    back = settings.get(p.id)
    assert back is not None
    assert (back.auth_token, back.api_key) == (FAKE_TOKEN, FAKE_KEY), back   # 原文只在库里
    view = settings.public(back).model_dump()
    assert "auth_token" not in view and "api_key" not in view, sorted(view)
    assert (view["auth_token_set"], view["auth_token_hint"]) == (True, FAKE_TOKEN[-4:]), view
    assert (view["api_key_set"], view["api_key_hint"]) == (True, FAKE_KEY[-4:]), view
    assert view["updated"], view
    upd = settings.update(p.id, {"effort": "low", "auth_token": ""})
    assert (upd.model, upd.effort) == ("Ultimate", "low"), upd   # 不传 = 保持
    assert upd.auth_token == "" and upd.api_key == FAKE_KEY, upd  # 空串清空，没传的保持
    view2 = settings.public(upd).model_dump()
    assert (view2["auth_token_set"], view2["api_key_set"]) == (False, True), view2
    _wipe_profiles()
    assert settings.default_profile() is None, "清空后必须一条不剩"


def t_llm_profile_default_lifecycle() -> None:
    """默认标记的完整生命周期：首条自动默认、后来者不抢、set_default 互斥切换、删除顺延。"""
    _wipe_profiles()
    a = settings.create({"name": "甲", "model": "M-A"})
    assert a.is_default is True, "库里第一条必须自动成为默认"
    b = settings.create({"name": "乙", "model": "M-B"})
    c = settings.create({"name": "丙", "model": "M-C"})
    assert (b.is_default, c.is_default) == (False, False), "后来的配置不许抢默认"
    got = settings.default_profile()
    assert got is not None and got.id == a.id, f"默认应是甲，实际 {got}"
    # set_default：同一事务里先清后设，全库恰好一条为真
    settings.set_default(c.id)
    flags = [(p.id, p.is_default) for p in settings.list_profiles()]
    assert flags == [(a.id, False), (b.id, False), (c.id, True)], flags
    # 删非默认：默认原地不动
    settings.delete(b.id)
    flags = {p.id: p.is_default for p in settings.list_profiles()}
    assert flags[a.id] is False and flags[c.id] is True, f"删非默认不该动默认：{flags}"
    # 删默认：顺延给剩下第一条（排序 is_default desc, id，即 id 最小的活口）
    settings.delete(c.id)
    flags = [(p.id, p.is_default) for p in settings.list_profiles()]
    assert flags == [(a.id, True)], f"删默认后必须顺延出恰好一条：{flags}"
    assert settings.default_profile().id == a.id, "default_profile 要跟顺延后的那条一致"
    # id_by_name：查名给 id；查不到给 None（cli 的 --llm 靠它报「没有这条配置」）
    assert settings.id_by_name("甲") == a.id, settings.id_by_name("甲")
    assert settings.id_by_name("  甲  ") == a.id, "查名要容忍首尾空白"
    assert settings.id_by_name("查无此配置") is None, "查不到必须给 None，不能给 0 或抛错"
    _wipe_profiles()
    assert settings.default_profile() is None, "清空后不许剩默认"


def t_llm_profile_delete_detaches_roles() -> None:
    """删配置时把还指着它的角色挪回 0：角色跟着默认走，角色缓存也要看见新值。"""
    _wipe_profiles()
    keep = settings.create({"name": "主力", "model": "KEEP-9", "base_url": "https://keep.test"})
    gone = settings.create({"name": "要删的", "model": "GONE-9", "base_url": "https://gone.test",
                            "auth_token": FAKE_TOKEN})
    roles.save(_role(name="dev", model="", effort="", llm_profile_id=gone.id))
    assert roles.load("dev").llm_profile_id == gone.id, "前置没铺好：角色没指向要删的配置"
    settings.delete(gone.id)
    back = roles.load("dev")
    assert back.llm_profile_id == 0, f"引用角色没被挪回跟随默认：llm_profile_id={back.llm_profile_id}"
    eff = settings.effective_llm(back)
    assert (eff.profile_id, eff.model) == (keep.id, "KEEP-9"), eff
    assert eff.base_url == "https://keep.test", eff
    assert eff.auth_token == "", "已删配置的密钥不许残留在生效值里"
    # detach_profile 与缓存版本号同事务推进：registry() 里不许还是旧 id
    assert roles.get("dev").llm_profile_id == 0, "删配置没推进角色缓存版本号，registry 还是旧引用"
    _wipe_profiles()


def t_role_put_rejects_missing_profile() -> None:
    """PUT /api/roles 指向不存在的配置必须 400 指名道姓，不许静默存一个死引用。"""
    roles.save(_role(name="dev"))
    c = _client()
    r = c.put("/api/roles/dev", json={"prompt": "还在", "llm_profile_id": 4321})
    assert r.status_code == 400 and "大模型配置" in r.json()["detail"], r.text
    assert roles.load("dev").llm_profile_id == 0, "被拒的 PUT 不许把死引用写进库"
    # 指向真实存在的配置就放行；0 = 跟随默认，同样放行
    p = settings.create({"name": "主力", "model": "OK-9"})
    ok = c.put("/api/roles/dev", json={"prompt": "还在", "llm_profile_id": p.id})
    assert ok.status_code == 200 and roles.load("dev").llm_profile_id == p.id, ok.text
    ok0 = c.put("/api/roles/dev", json={"prompt": "还在", "llm_profile_id": 0})
    assert ok0.status_code == 200 and roles.load("dev").llm_profile_id == 0, ok0.text
    _wipe_profiles()


def t_role_follows_selected_profile() -> None:
    """解析链逐格硬编码：角色 → 所选配置（0 / 失效 → 默认那条）→ 兜底，谁补谁、谁覆盖谁。"""
    _wipe_profiles()
    plain = _role(name="plain", model="", effort="")
    eff = settings.effective_llm(plain)
    assert (eff.model, eff.effort) == (config.DEFAULT_MODEL, config.DEFAULT_EFFORT), eff
    assert (eff.base_url, eff.auth_token, eff.api_key) == ("", "", ""), eff
    assert (eff.profile_id, eff.profile_name) == (0, ""), eff     # 一条配置都没有

    first = settings.create({"name": "主力", "model": "SYS-MODEL-9", "effort": "xhigh",
                             "base_url": "https://sysgw.test", "auth_token": FAKE_TOKEN})
    second = settings.create({"name": "备用", "model": "BACKUP-1", "effort": "low",
                              "base_url": "https://backup.test", "api_key": FAKE_KEY})
    assert first.is_default is True and second.is_default is False, "首条默认，后来的不抢"

    eff = settings.effective_llm(plain)                     # llm_profile_id=0 → 默认那条
    assert (eff.model, eff.effort) == ("SYS-MODEL-9", "xhigh"), eff
    assert (eff.base_url, eff.auth_token, eff.api_key) == \
        ("https://sysgw.test", FAKE_TOKEN, ""), eff
    assert (eff.profile_id, eff.profile_name) == (first.id, "主力"), eff

    chosen = _role(name="chosen", model="", effort="", llm_profile_id=second.id)
    eff = settings.effective_llm(chosen)                    # 显式选第二条 → 跟第二条
    assert (eff.model, eff.effort) == ("BACKUP-1", "low"), eff
    assert (eff.base_url, eff.auth_token, eff.api_key) == \
        ("https://backup.test", "", FAKE_KEY), eff
    assert (eff.profile_id, eff.profile_name) == (second.id, "备用"), eff

    broken = _role(name="broken", model="", effort="", llm_profile_id=99999)
    eff = settings.effective_llm(broken)                    # 指向的 id 不存在 → 回落默认
    assert (eff.model, eff.profile_id) == ("SYS-MODEL-9", first.id), eff

    own = _role(name="own", model="OWN-MODEL", effort="", llm_profile_id=second.id,
                auth_token=FAKE_TOKEN)
    eff = settings.effective_llm(own)
    assert (eff.model, eff.effort) == ("OWN-MODEL", "low"), eff           # 自己填的 model 覆盖
    assert (eff.base_url, eff.api_key) == ("https://backup.test", FAKE_KEY), eff  # 留空的逐字段跟随
    assert eff.auth_token == FAKE_TOKEN, eff                              # 自己填的 token 覆盖

    # runtime_env 吃解析后的副本：所选配置的网关注入环境；没配的密钥不许出现
    env = roles.runtime_env(settings.resolved_role(plain), {"PATH": "/usr/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://sysgw.test", env
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, env
    assert "ANTHROPIC_API_KEY" not in env, env
    assert env["PATH"] == "/usr/bin", "没动的键要被原样透传"
    env2 = roles.runtime_env(settings.resolved_role(chosen), {"PATH": "/usr/bin"})
    assert env2["ANTHROPIC_BASE_URL"] == "https://backup.test", env2
    assert env2["ANTHROPIC_API_KEY"] == FAKE_KEY, env2
    assert "ANTHROPIC_AUTH_TOKEN" not in env2, env2
    _wipe_profiles()


def t_worker_args_use_effective_llm() -> None:
    """worker 拼的命令行与环境吃解析后的配置：--model 永远非空，网关按生效值注入。"""
    _wipe_profiles()
    from . import worker
    p = settings.create({"name": "主力", "model": "SYS-MODEL-9", "effort": "high",
                         "base_url": "https://sysgw.test", "auth_token": FAKE_TOKEN})
    assert p.is_default is True, "库里第一条必须自动成为默认"
    role = _role(name="dev", model="", effort="")
    args = worker._build_args(role, settings.effective_llm(role), [], "")
    assert args[args.index("--model") + 1] == "SYS-MODEL-9", args
    assert args[args.index("--effort") + 1] == "high", args
    assert "--permission-mode" not in args or \
        args[args.index("--permission-mode") + 1] == "acceptEdits", args
    env = roles.runtime_env(settings.resolved_role(role), {"PATH": "/usr/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://sysgw.test", env
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, env
    _wipe_profiles()


def t_worker_failure_masks_effective_secrets() -> None:
    """失败播报/turns.error 的脱敏名单必须含**生效**密钥：角色留空 + 配置密钥回显时不许漏原文。

    角色密钥留空时它的生效密钥来自所选的大模型配置（只存在库里，不在进程环境），
    mask_for(role, ...) 的名单盖不住它——变异：把名单改回 role-only，本条必 FAIL。
    """
    _wipe_profiles()
    from . import worker
    settings.create({"name": "网关", "base_url": "https://sysgw.test", "auth_token": FAKE_TOKEN})
    roles.save(_role(name="dev", model="", effort=""))        # 密钥留空 = 跟随配置
    bus.post(config.ROOM, "老板", "开工", "msg", {"human": True})
    err_body = json.dumps({"type": "result", "is_error": True, "session_id": "s1",
                           "result": f"upstream rejected credential {FAKE_TOKEN}"})
    proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=err_body, stderr="")
    with _stub(config, "RETRIES", 1), _stub(config, "MIN_CALL_INTERVAL", 0.0), \
         _stub(worker, "_wait_slot", lambda: None), \
         _stub(worker.subprocess, "run", lambda *a, **k: proc):
        res = worker.run_turn(roles.load("dev"), config.ROOM, ["dev"], "测试")
    assert res["state"] == "failed", res
    msgs = [m.body for m in bus.history(config.ROOM, limit=10)]
    blob = " | ".join(msgs)
    assert FAKE_TOKEN not in blob, f"群播报泄了生效密钥原文：{msgs}"
    assert "***" in blob, f"播报没打码（名单可能整个失效）：{blob}"
    with db.ro() as s:
        errs = list(s.scalars(select(models.TurnRow.error)).all())
    blob2 = " | ".join(errs)
    assert FAKE_TOKEN not in blob2 and "***" in blob2, f"turns.error 泄了生效密钥：{errs}"
    _wipe_runtime()
    _wipe_profiles()


def t_probe_uses_profile_gateway() -> None:
    """角色留空网关时探针测的是所选配置：请求打到配置网关、带上配置密钥与模型。"""
    _wipe_profiles()
    from . import probe
    settings.create({"name": "主力", "model": "SYS-MODEL-9", "base_url": "https://sysgw.test",
                     "auth_token": FAKE_TOKEN})
    second = settings.create({"name": "备用", "model": "BACKUP-9", "base_url": "https://backup.test",
                              "api_key": FAKE_KEY})
    stub = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res = probe.probe(_role(name="dev", model="", effort=""))      # 0 → 默认那条
    assert stub.calls[0]["url"] == "https://sysgw.test/v1/messages", stub.calls
    assert stub.calls[0]["body"]["model"] == "SYS-MODEL-9", stub.calls
    assert stub.calls[0]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}", stub.calls
    assert res["probed"]["base_url"] == "https://sysgw.test", res["probed"]
    assert res["probed"]["model"] == "SYS-MODEL-9", res["probed"]
    # 显式选第二条：探针改测第二条的网关与密钥
    stub_b = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub_b):
        res_b = probe.probe(_role(name="dev", model="", effort="", llm_profile_id=second.id))
    assert stub_b.calls[0]["url"] == "https://backup.test/v1/messages", stub_b.calls
    assert stub_b.calls[0]["body"]["model"] == "BACKUP-9", stub_b.calls
    assert stub_b.calls[0]["headers"]["x-api-key"] == FAKE_KEY, stub_b.calls
    assert res_b["probed"]["base_url"] == "https://backup.test", res_b["probed"]
    # 同一条解析链也喂 runtime_env：resolved_role 把配置网关填进角色副本
    env = roles.runtime_env(settings.resolved_role(_role(name="dev", model="", effort="")),
                            {"PATH": "/usr/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://sysgw.test", env
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, env
    _wipe_profiles()
    # 一条配置都不剩 → 还是 invalid，一发请求都不许出去（不许猜地址）
    stub2 = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub2):
        res2 = probe.probe(_role(name="plain", model="", effort=""))
    assert stub2.calls == [], f"探针拿不到配置也不许猜一个地址：{stub2.calls}"
    assert (res2["ok"], res2["stage"]) == (False, "invalid"), res2


# ------------------------------------------------------------- worker：提示词

def t_system_prompt_injects_memory_only_when_on() -> None:
    from . import memory, worker
    memory.save("dev", [{"content": "老板讨厌半成品", "ts": "t", "source": "turn:1"}])
    on = worker.system_prompt(_role(memory="on"), ["dev", "leader"])
    assert "## 你的长期记忆（跨 session 的重要信息，优先参考）\n- 老板讨厌半成品" in on, on[-400:]
    off = worker.system_prompt(_role(memory=""), ["dev", "leader"])
    assert "长期记忆" not in off, "没开记忆的角色也被注入了"


def t_system_prompt_sections_and_protocol() -> None:
    from . import worker
    p = worker.system_prompt(_role(goal="竖切优先\n风险高的先做", backstory="十年后端",
                                   memory="on"), ["dev", "leader"])
    assert p.startswith("你是开发。"), p[:40]
    assert "## 你的目标\n竖切优先\n风险高的先做" in p, p
    assert "## 你的背景\n十年后端" in p, p
    assert "# 群聊协作协议" in p and "NOOP" in p, p          # 协议永远拼在最后
    assert p.index("## 你的目标") < p.index("# 群聊协作协议"), "注入顺序变了"


def t_save_memories_gated_and_counted() -> None:
    """run_turn 里那段「回复 → 🧠 → 落库」的门控与计数（拆出来才测得到，不起子进程）。"""
    from . import memory, worker
    reply = "本轮验收通过。\n🧠 交付必须先跑自测\n🧠 老板不要半成品\n其余照旧"
    on = _role(name="dev", memory="on")
    assert worker.save_memories(on, reply, "t1") == 2
    assert [m["content"] for m in memory.load("dev")] == ["交付必须先跑自测", "老板不要半成品"], \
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
    from . import worker

    class Msg:                                    # 只需要 sender/body 两个字段
        def __init__(self, sender, body):
            self.sender, self.body = sender, body

    got = worker.build_prompt("main", [Msg("老板", "先做竖切"), Msg("leader", "@dev 接")])
    assert got.splitlines()[0] == "[群聊 main] 自你上次发言后的新消息：", got
    assert "- 老板：先做竖切" in got and "- leader：@dev 接" in got, got
    assert got.endswith("请按协议回复（需要时用 @角色名 交接；无话可说回 NOOP）。"), got


def t_mentions_grammar_single_source() -> None:
    roster = ["dev", "dev2", "tester"]
    assert roles.extract_mentions("交给 @dev2 复核", roster) == ["dev2"]
    assert roles.mentions_of_reply("@dev 看一下，我自己知道", roster, "dev") == []
    assert roles.mentions_of_reply("@dev @tester 接力", roster, "leader") == ["dev", "tester"]


# ---------------------------------------------------------------- 探针

def _stub_post(**cases):
    """造一个假 _post：按 (状态码, 文本) 或异常返回，顺便记下每次调用的参数。"""
    calls = []
    mode = cases.get("_raise")
    ret = (cases.get("status", 200), cases.get("text", ""))

    def fake(url, headers, body, timeout):
        calls.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        if mode is not None:
            raise mode
        return ret

    fake.calls = calls                                   # type: ignore[attr-defined]
    return fake


def _probe_role(**kw):
    """一个填好网关三件套的候选角色（不落库，探针本来就不许写库）。"""
    kw.setdefault("base_url", GW)
    kw.setdefault("auth_token", FAKE_TOKEN)
    return _role(**kw)


def t_probe_quick_verdicts() -> None:
    """判定表逐格硬编码：状态码 → (ok, stage, status)。429 是通的，不是失败。"""
    from . import probe
    cases = [
        (200, '{"id":"msg_1","type":"message"}', True, "ok", 200),
        (401, '{"type":"error","error":{"type":"authentication_error",'
              '"message":"invalid api key"}}', False, "auth", 401),
        (403, '{"type":"error","error":{"type":"permission_error","message":"forbidden"}}',
         False, "auth", 403),
        (404, '{"type":"error","error":{"type":"not_found_error","message":"model not found"}}',
         False, "model", 404),
        (400, '{"type":"error","error":{"type":"invalid_request_error",'
              '"message":"model: claude-x9 not supported"}}', False, "model", 400),
        (422, '{"type":"error","error":{"type":"invalid_request_error",'
              '"message":"max_tokens: less than 8"}}', False, "http", 422),
        (429, '{"type":"error","error":{"type":"rate_limit_error","message":"overloaded"}}',
         True, "limited", 429),
        (503, "网关挂了", False, "http", 503),
        (418, '{"error":{"message":"i am a teapot"}}', False, "http", 418),
    ]
    for status, text, want_ok, want_stage, want_code in cases:
        stub = _stub_post(status=status, text=text)
        with _no_global_gateway(), _stub(probe, "_post", stub):
            res = probe.probe(_probe_role())
        got = (res["ok"], res["stage"], res["status"])
        assert got == (want_ok, want_stage, want_code), f"{status} → {got}"
        assert res["detail"], res
        assert res["probed"]["has_auth"] is True, res["probed"]
    # detail 要把上游那句人话带出来，否则用户只知道「失败了」
    stub = _stub_post(status=401, text='{"error":{"message":"invalid api key"}}')
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res = probe.probe(_probe_role())
    assert "invalid api key" in res["detail"], res["detail"]


def t_probe_quick_request_shape() -> None:
    """quick 只该打一发 max_tokens=1 的 ping，头/体/超时/清洗后的地址都得照契约来。"""
    from . import probe
    stub = _stub_post(status=200, text="{}")
    role = _role(name="dev", model="Fast", base_url="https://gw.test/", api_key=FAKE_KEY)
    with _no_global_gateway(), _stub(probe, "_post", stub), _stub(config, "PROBE_TIMEOUT", 20.0):
        res = probe.probe(role)
    assert len(stub.calls) == 1, stub.calls
    c = stub.calls[0]
    assert c["url"] == "https://gw.test/v1/messages", c["url"]      # 尾斜杠不洗就打成 //v1
    assert c["timeout"] == 20.0, c["timeout"]
    assert c["body"] == {"model": "Fast", "max_tokens": 1,
                         "messages": [{"role": "user", "content": "ping"}]}, c["body"]
    assert c["headers"]["anthropic-version"] == "2023-06-01", c["headers"]
    assert c["headers"]["content-type"] == "application/json", c["headers"]
    assert c["headers"]["x-api-key"] == FAKE_KEY, c["headers"]
    assert "authorization" not in c["headers"], "没配 auth_token 却发了 Bearer"
    assert res["stage"] == "ok" and res["ok"] is True
    assert res["probed"] == {"name": "dev", "model": "Fast", "base_url": GW,
                             "has_auth": True}, res["probed"]


def t_probe_sends_both_keys_when_both_set() -> None:
    """两套密钥都填了就都发：网关只认其中一种时也能通，别替用户挑。"""
    from . import probe
    stub = _stub_post(status=200, text="{}")
    role = _probe_role(auth_token=FAKE_TOKEN, api_key=FAKE_KEY)
    with _no_global_gateway(), _stub(probe, "_post", stub):
        probe.probe(role)
    h = stub.calls[0]["headers"]
    assert h["authorization"] == f"Bearer {FAKE_TOKEN}", h
    assert h["x-api-key"] == FAKE_KEY, h


def t_probe_ignores_process_env() -> None:
    """探针只看角色自己填的配置，**绝不**回落到进程环境的 ANTHROPIC_*。

    ANTHROPIC_* 是给 claude CLI 的，不是应用配置：角色没填 base_url 时，快速测试无从测起，
    必须报 invalid 且一发请求都不许打出去，而不是偷偷拿全局网关去测出一句"通"。
    """
    from . import probe
    role = _role(name="dev", base_url="https://override.test", auth_token=FAKE_TOKEN)
    globals_env = dict(ANTHROPIC_BASE_URL="https://global.test",
                       ANTHROPIC_AUTH_TOKEN="global-token-012345", ANTHROPIC_API_KEY=None)
    filled = _stub_post(status=401, text='{"error":{"message":"denied"}}')
    blank = _stub_post(status=200, text="{}")
    with _env(**globals_env), _stub(probe, "_post", filled):
        res = probe.probe(role)
    assert filled.calls[0]["url"] == "https://override.test/v1/messages", filled.calls[0]["url"]
    assert filled.calls[0]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}", "没让角色覆盖"
    assert res["probed"]["base_url"] == "https://override.test", res["probed"]
    # 角色留空 + 进程环境里有全局网关/密钥：不许去测它
    with _env(**globals_env), _stub(probe, "_post", blank):
        res2 = probe.probe(_role(name="plain"))
    assert blank.calls == [], f"探针拿进程环境的 ANTHROPIC_BASE_URL 去测了：{blank.calls}"
    assert (res2["ok"], res2["stage"]) == (False, "invalid"), res2
    assert res2["probed"]["base_url"] == "" and res2["probed"]["has_auth"] is False, res2["probed"]
    assert "base_url" in res2["detail"], res2["detail"]     # 指回那个该填的字段，别只说"不行"
    assert "global.test" not in json.dumps(res2, ensure_ascii=False), res2


def t_probe_requires_base_or_credentials() -> None:
    """没网关 / 没密钥都直接 invalid 收口，并且一发请求都不许打出去。"""
    from . import probe
    stub = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub):
        nobase = probe.probe(_role(name="dev", auth_token=FAKE_TOKEN))
        nokey = probe.probe(_role(name="dev", base_url=GW))
        nothing = probe.probe(_role(name="dev"))
    assert stub.calls == [], "invalid 分支居然把请求打出去了"
    assert (nobase["ok"], nobase["stage"]) == (False, "invalid"), nobase
    assert "没填 base_url" in nobase["detail"], nobase["detail"]
    assert "没配密钥" in nokey["detail"], nokey["detail"]
    for res in (nobase, nokey, nothing):
        assert (res["ok"], res["stage"]) == (False, "invalid"), res
        assert res["status"] is None and "填" in res["detail"], res["detail"]


def t_probe_post_signature() -> None:
    """_post 的真实现必须真能被调起来。

    其余探针用例都把 _post 打桩了，等于永远不碰 urllib 的调用约定——上一轮把 `context=`
    直接传给 OpenerDirector.open() 就是这样溜过去的：真跑时每次探针都 TypeError，
    被兜底吞成 stage="http"，看上去像网关坏了。这里对本地保留端口打一次（不联网），
    只要签名/参数不匹配就会露出来。
    """
    from . import probe
    try:
        probe._post("http://127.0.0.1:9/v1/messages", {"a": "b"}, {"model": "x"}, 2.0)
    except TypeError as e:
        raise AssertionError(f"_post 的调用约定坏了（opener/urlopen 参数不匹配）：{e}") from None
    except Exception as e:
        assert "unexpected keyword" not in str(e), f"还是参数问题：{e}"
    else:
        raise AssertionError("127.0.0.1:9 竟然连通了，这条用例的环境不对")
    # 不跟重定向的处理器必须挂在 opener 里，否则密钥会随 3xx 送到别的主机
    handlers = probe._opener().handlers
    assert any(isinstance(h, probe._NoRedirect) for h in handlers), [type(h).__name__ for h in handlers]


def t_probe_never_follows_redirect() -> None:
    """3xx 必须原样收口，不能跟着跳——跟跳会把 authorization / x-api-key 送到目标主机。"""
    from . import probe
    assert probe._NoRedirect().redirect_request(
        None, None, 303, "See Other", None, "https://evil.test/x") is None, "重定向处理器没关掉"
    exc = urllib.error.HTTPError(GW + "/v1/messages", 303, "See Other",
                                 {"Location": "https://evil.test/x"}, None)
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(_raise=exc)):
        res = probe.probe(_probe_role())
    assert (res["ok"], res["stage"], res["status"]) == (False, "http", 303), res
    assert "重定向" in res["detail"], res["detail"]
    assert FAKE_TOKEN not in json.dumps(res, ensure_ascii=False), res


def t_base_url_rejects_credentials_in_url() -> None:
    """`https://密钥@网关` 是把凭据藏进一个不受"不出库/不出接口"约束的字段，唯一入口必须拒收。

    它同时还是 urllib 的炸弹：netloc 里多出来的 @ 会让 Request 把它当端口号解析，
    报 InvalidURL: nonnumeric port，密钥原文还会顺着异常文本回显到前端。
    """
    from . import roles as R
    for bad in ("https://sk-ABCDEF123456@gw.test", "https://svc:pw-FROB-9@gw.test",
                "http://key@127.0.0.1:4443"):
        try:
            R.clean_base_url(bad)
        except ValueError as e:
            assert "auth_token" in str(e), str(e)
        else:
            raise AssertionError(f"带 userinfo 的 base_url 没被拦住：{bad}")
    assert R.clean_base_url("https://gw.test:4443/") == "https://gw.test:4443"
    try:
        R.merge_update(_role(name="dev"), {"base_url": "https://tok-SECRET-99999@gw.test"})
    except ValueError:
        pass
    else:
        raise AssertionError("merge_update 把带密钥的 URL 放进了角色")


def t_mask_secrets_table() -> None:
    """脱敏原语的期望值逐个钉死：worker 的失败播报、turns.error、CLI 输出都靠它。"""
    from . import roles as R
    assert R.mask_secrets("普通一句话", []) == "普通一句话"
    assert R.mask_secrets(f"用 {FAKE_TOKEN} 调 gw", [FAKE_TOKEN]) == "用 *** 调 gw"
    # 没有冒号的形态（key 直接当 username）也要抹掉——并行实现里那份副本正则正是漏在这
    assert R.mask_secrets("GET https://sk-ABCDEF123456@gw/v1/messages", []) == \
        "GET https://***@gw/v1/messages"
    assert R.mask_secrets("https://svc:pw-FROB-9@gw", []) == "https://***@gw"
    assert R.mask_secrets("abcd here", ["abcd"]) == "abcd here"      # 短于 6 位的不打码
    out = R.mask_for(_role(name="dev", auth_token=FAKE_TOKEN, api_key=FAKE_KEY),
                     f"Bearer {FAKE_TOKEN} / x-api-key {FAKE_KEY} 都被拒")
    assert out == "Bearer *** / x-api-key *** 都被拒", out


def t_export_import_keeps_max_turns_and_secrets() -> None:
    """备份→回灌不能丢配置。

    导出的 yaml 按设计不含密钥，所以 --overwrite 回灌时必须沿用库里已有的那把，
    否则"做一次备份"等于"把所有角色的钥匙清空"，它们会静默回落到 CLI 的默认上游。
    角色选的大模型配置同一条标准：yaml 按**名字**带（id 跨库不稳定），回灌按名字解析回
    id——不带的话回灌会把所有角色静默改跟默认那条配置，上游网关换掉且无任何报错。
    """
    from . import roles as R
    _wipe_profiles()
    keep = settings.create({"name": "备用网关", "model": "BACKUP-9"})
    R.save(_role(name="dev", base_url="https://gw.test", auth_token=FAKE_TOKEN,
                 api_key=FAKE_KEY, max_turns=7, llm_profile_id=keep.id))
    out = R.to_yaml(R.load("dev"))
    assert "max_turns: 7" in out, out
    assert "llm_profile: 备用网关" in out, out
    assert "llm_profile_id" not in out, "id 跨库不稳定，不许把 id 写进 yaml"
    assert FAKE_TOKEN not in out and FAKE_KEY not in out, out
    dst = _TMP_ROOT / "bak"
    assert R.export_yaml_dir(dst) == 1
    # 复现旧病的前置：把手上的行打回跟随默认（= 回灌前库里没有选择），再回灌
    R.save(_role(name="dev", base_url="https://gw.test", auth_token=FAKE_TOKEN,
                 api_key=FAKE_KEY, max_turns=7))
    assert R.load("dev").llm_profile_id == 0, "前置没铺好：行本该已被打回 0"
    assert R.import_yaml_dir(dst, overwrite=True) == 1
    back = R.load("dev")
    assert (back.max_turns, back.auth_token, back.api_key, back.base_url) == \
        (7, FAKE_TOKEN, FAKE_KEY, "https://gw.test"), R.public_dict(back)
    assert back.llm_profile_id == keep.id, f"回灌把角色的配置选择清零了：{back.llm_profile_id}"
    # 名字在库里查不到（配置在别的库被删了）→ 回落 0 跟随默认，宽容到底不炸导入
    f = dst / "dev.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("备用网关", "查无此配置"), encoding="utf-8")
    assert R.import_yaml_dir(dst, overwrite=True) == 1
    assert R.load("dev").llm_profile_id == 0, "指向不存在的配置必须回落跟随默认"
    _wipe_profiles()


def t_probe_rejects_bad_base_url() -> None:
    """候选角色的 base_url 是用户刚敲的原文：非法协议要判 invalid，不能拿去拼 URL。"""
    from . import probe
    stub = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res = probe.probe(_role(name="dev", base_url="gw.example.com", auth_token=FAKE_TOKEN))
    assert (res["ok"], res["stage"]) == (False, "invalid"), res
    assert "网关地址不合法" in res["detail"], res["detail"]
    assert stub.calls == []


def t_probe_network_stages() -> None:
    """网络层异常 → stage。只发契约里那几个取值，前端才敢穷举。"""
    from . import probe
    cases = [
        (ssl.SSLCertVerificationError("certificate verify failed"), "tls"),
        (urllib.error.URLError(ssl.SSLCertVerificationError("self-signed certificate")), "tls"),
        (socket.timeout("The read operation timed out"), "timeout"),
        (urllib.error.URLError(socket.timeout("timed out")), "timeout"),
        (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), "dns"),
        (urllib.error.URLError(ConnectionRefusedError(10061, "refused")), "connect"),
        (ConnectionResetError(10054, "existing connection was forcibly closed"), "connect"),
    ]
    for exc, want in cases:
        with _no_global_gateway(), _stub(probe, "_post", _stub_post(_raise=exc)):
            res = probe.probe(_probe_role())
        assert (res["ok"], res["stage"]) == (False, want), f"{exc!r} → {res['stage']}"
        assert res["status"] is None and res["detail"], res
    # 上游直接抛 HTTPError（桩或真 urllib 都可能）：按状态码判，不许退化成 connect
    http_exc = urllib.error.HTTPError("https://gw.test/v1/messages", 403, "Forbidden", None, None)
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(_raise=http_exc)):
        res = probe.probe(_probe_role())
    assert (res["ok"], res["stage"], res["status"]) == (False, "auth", 403), res


def t_probe_masks_secrets() -> None:
    """红线：detail / probed 里不能出现密钥原文；URL 里塞了凭据的那类老配置整条拒收。"""
    from . import probe
    body = json.dumps({"error": {"message": f"bad credential {FAKE_TOKEN} / {FAKE_KEY}"}})
    stub = _stub_post(status=401, text=body)
    role = _role(name="dev", model="Fast", auth_token=FAKE_TOKEN, api_key=FAKE_KEY, base_url=GW)
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res = probe.probe(role)
    blob = json.dumps(res, ensure_ascii=False)
    for secret in (FAKE_TOKEN, FAKE_KEY):
        assert secret not in blob, f"探针回包泄了凭据：{secret}"
    assert "***" in res["detail"], res["detail"]
    assert res["probed"]["base_url"] == "https://gw.test", res["probed"]
    assert stub.calls[0]["url"] == "https://gw.test/v1/messages", stub.calls[0]["url"]
    # 带 userinfo 的网关地址不再参与探测：它绕开"密钥不出库/不出接口"的整套规则
    legacy = _role(name="dev", auth_token=FAKE_TOKEN,
                   base_url=f"https://{FAKE_URL_USER}:{FAKE_URL_PW}@gw.test")
    stub2 = _stub_post(status=401, text=body)
    with _no_global_gateway(), _stub(probe, "_post", stub2):
        res2 = probe.probe(legacy)
    blob2 = json.dumps(res2, ensure_ascii=False)
    assert stub2.calls == [], "带凭据的 URL 居然还是把请求发出去了"
    assert (res2["ok"], res2["stage"]) == (False, "invalid"), res2
    for secret in (FAKE_URL_USER, FAKE_URL_PW):
        assert secret not in blob2, f"拒绝文案里回显了 URL 凭据：{secret}"


def t_probe_result_contract() -> None:
    """出接口的键集：api/前端按这 7 键 + probed 4 键渲染，多一个少一个都要同步。"""
    from . import probe
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(status=200, text="{}")):
        res = probe.probe(_probe_role())
    assert sorted(res) == ["checked_at", "detail", "latency_ms", "ok", "probed", "stage",
                           "status"], sorted(res)
    assert sorted(res["probed"]) == ["base_url", "has_auth", "model", "name"], res["probed"]
    assert isinstance(res["latency_ms"], int) and res["latency_ms"] >= 0, res["latency_ms"]
    assert res["checked_at"].count("-") == 2 and "T" in res["checked_at"], res["checked_at"]
    assert res["stage"] in ("invalid", "ok", "auth", "model", "limited", "http", "tls",
                            "timeout", "dns", "connect"), res["stage"]


def t_probe_writes_nothing() -> None:
    """探针不是轮次：不写 turns / 群消息 / 队列状态，也不把没保存的候选角色落库。"""
    from . import memory, probe
    memory.save("dev", [{"content": "别被我碰", "ts": "t", "source": ""}])

    def counts():
        return (_row_count(models.TurnRow), _row_count(models.MessageRow),
                _row_count(models.QueueStateRow), tuple(roles.list_names()))

    before = counts()
    cand = _role(name="ghost", model="Fast", base_url=GW, auth_token=FAKE_TOKEN)
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(status=200, text="{}")):
        assert probe.probe(cand)["ok"] is True
    assert counts() == before, f"探针动了库：{before} → {counts()}"
    assert [m["content"] for m in memory.load("dev")] == ["别被我碰"], memory.load("dev")


def t_probe_seams_are_real_functions() -> None:
    """打桩完必须还回去：这条按字母序排在其余探针用例之后，谁漏了 finally 就在这里炸。"""
    from . import probe
    assert probe._post.__module__ == "loveless.probe", "_post 还是上一轮的桩"


# ------------------------------------------------------------ 库：会话与迁移


def t_write_inside_read_session_is_refused() -> None:
    """只读会话里不许开写事务。旧版那种「查询中间顺手 tx() 各自提交」会悄悄丢数据。"""
    raised = False
    with db.ro():
        try:
            with db.tx():
                pass
        except RuntimeError:
            raised = True
    assert raised, "只读会话里竟然写进去了，提交归属就没人管了"


def t_nested_scope_reuses_the_same_session() -> None:
    """同一线程嵌套取会话必须复用同一个事务，否则「事务里再读一次」会另起连接。"""
    with db.tx() as outer:
        with db.tx() as inner:
            assert inner is outer, "写事务嵌套没有复用同一会话"
        with db.ro() as rd:
            assert rd is outer, "事务里的读辅助跑到了另一条连接上"
    with db.ro() as a, db.ro() as b:
        assert a is b


def t_tx_rolls_back_the_whole_transaction() -> None:
    """一个事务里多条语句：后面炸了，前面的写入也不能留下半个。"""
    roles.save(_role(name="dev"))
    try:
        with db.tx() as s:
            s.execute(sa_delete(models.RoleRow))
            raise RuntimeError("中途炸")
    except RuntimeError:
        pass
    assert _has_role("dev"), "回滚没生效，角色行被删掉了"


def t_version_mismatch_wipes_runtime_but_keeps_config() -> None:
    """结构版本对不上 = 清空重做：群聊记录可以整张丢，角色 / 大模型配置与 meta 记账一个都不许动。

    预发布阶段就这么定（见 db.REBUILD_TABLES 与 README）：不写保历史的原地迁移，
    改列就提一版 SCHEMA_VERSION。但配置不能跟着丢——那要重录网关密钥，
    而且 roles_seeded 一旦丢，被删掉的角色还会从 roles/*.yaml 里复活。
    """
    weird = config.DATA_DIR / "weird.sqlite3"
    if weird.exists():
        weird.unlink()
    raw = sqlite3.connect(weird)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','9'),('roles_seeded','1');"
        "CREATE TABLE messages(junk TEXT);"                    # 根本不是本代码认的形状
        "INSERT INTO messages VALUES('不认识的老表');"
        "CREATE TABLE roles(name TEXT PRIMARY KEY, prompt TEXT NOT NULL DEFAULT '',"
        " auth_token TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL DEFAULT '');"
        "INSERT INTO roles(name,prompt,auth_token) VALUES('dev','老角色','" + FAKE_TOKEN + "');"
        # llm_profiles 预先放一行：版本对撞重建后这行必须原样还在——配置表进了 REBUILD_TABLES
        # 这条断言就会咬（变异：把 llm_profiles 加进重建清单，本条 FAIL）
        "CREATE TABLE llm_profiles(id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
        " is_default INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '',"
        " effort TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',"
        " auth_token TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',"
        " updated TEXT NOT NULL DEFAULT '');"
        "INSERT INTO llm_profiles(id,name,is_default,model,effort,base_url,auth_token,api_key,updated)"
        " VALUES(1,'KEEP-NAME',1,'SYS-KEEP-7','high','https://keep.test','"
        + FAKE_TOKEN + "','KEY-KEEP-9','t0');")
    raw.commit()
    raw.close()

    assert "llm_profiles" not in db.REBUILD_TABLES, "配置表进了重建清单，版本对撞会抹掉网关密钥"
    saved = config.DB_PATH
    config.DB_PATH = weird
    db.reconnect()
    roles.reset_process_state()
    try:
        assert {"messages", "cursors", "turns", "queue_state"} <= _tables(), _tables()
        assert "llm_profiles" in _tables(), "大模型配置表没随迁移建出来"
        assert _columns_of("messages") == {"seq", "id", "room", "sender", "kind", "body", "meta", "ts"}
        assert _row_count(models.MessageRow) == 0, "认不出来的消息结构只能重建，别硬读"
        assert bus.meta_get("roles_seeded") == "1", "meta 被重建掉了，删掉的角色会从 yaml 复活"
        assert roles.load("dev").auth_token == FAKE_TOKEN, "重建把角色密钥抹了"
        p = settings.get(1)
        assert p is not None, "llm_profiles 里预置的那行被重建掉了"
        assert (p.name, p.is_default) == ("KEEP-NAME", True), p
        assert (p.model, p.effort) == ("SYS-KEEP-7", "high"), p
        assert (p.base_url, p.auth_token, p.api_key) == \
            ("https://keep.test", FAKE_TOKEN, "KEY-KEEP-9"), p
        assert p.updated == "t0", p.updated
        assert settings.default_profile().id == 1, "预置行是唯一配置，默认就该是它"
        assert bus.meta_get("schema_version") == models.SCHEMA_VERSION
        assert bus.post("main", "dev", "重建后照样能写").seq == 1
    finally:
        config.DB_PATH = saved
        db.reconnect()
        roles.reset_process_state()


def t_role_fields_and_columns_stay_in_sync() -> None:
    """加角色字段必须同时加列：DDL 不再由 dataclass 反推，漏一处就靠这条咬住。"""
    missing = set(roles._FIELDS) - set(roles.columns())
    extra = set(roles.columns()) - set(roles._FIELDS) - {"updated"}
    assert missing == set(), f"Role 有字段没有对应列：{sorted(missing)}"
    assert extra == set(), f"roles 表有列不在 Role 里：{sorted(extra)}"
    # 读视图 = 无密钥的列 + 四个派生键，多一个少一个都要同步 types.ts
    derived = {"auth_token_set", "auth_token_hint", "api_key_set", "api_key_hint", "cursor_seen"}
    assert set(schemas.RolePublic.model_fields) - set(roles.columns()) == derived
    for secret in schemas.SECRET_FIELDS:
        assert secret not in schemas.RolePublic.model_fields, f"读视图里出现了密钥字段 {secret}"
    assert set(schemas.Role.model_fields) - set(schemas.RoleBase.model_fields) == set(schemas.SECRET_FIELDS)


# ------------------------------------------------------------ 总线：水位语义


def t_since_and_history_anchor_semantics() -> None:
    """锚点失效时两个函数的不对称是有意的：since 退回最近一页，history 给空页。"""
    ids = [bus.post(config.ROOM, "老板", f"第{i}条").id for i in range(1, 4)]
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
    m1 = bus.post(config.ROOM, "老板", "派活", "msg", {"human": True})
    bus.post(config.ROOM, "系统", "调度器上线", "sys")
    m2 = bus.post(config.ROOM, "dev", "收到", "msg")
    bus.post(config.ROOM, "老板", "报错播报", "error")
    assert bus.latest_seq(config.ROOM) == 4
    states = bus.read_states(config.ROOM, ["dev", "qa"])
    assert states["dev"].unread == 1, states["dev"]          # 老板那句，不含自己那句
    assert states["dev"].has_cursor is False and states["dev"].read_seq == 0
    assert states["qa"].unread == 2, states["qa"]            # 两条 msg，播报不算
    assert states["dev"].last_spoke == m2.ts and states["qa"].last_spoke == ""
    bus.set_cursor(config.ROOM, "dev", m1.id)
    again = bus.read_states(config.ROOM, ["dev"])
    assert again["dev"].read_seq == 1 and again["dev"].unread == 0, again["dev"]
    assert again["dev"].has_cursor is True


def t_turn_note_appends_then_turn_end_overwrites() -> None:
    """重试备注在 SQL 侧追加；收尾是整行覆盖——worker 的调用顺序就靠这个语义。"""
    tid = bus.turn_start(config.ROOM, "dev", "老板发言")
    running = bus.running_turns()
    assert [t.id for t in running] == [tid] and running[0].ended_at == ""
    bus.turn_note(tid, "重试 1/2：429")
    bus.turn_note(tid, "重试 2/2：529")
    with db.ro() as s:
        assert s.get(models.TurnRow, tid).error == "重试 1/2：429 | 重试 2/2：529"
    bus.turn_end(tid, "done", session_id="sid-1", cost=0.5)
    with db.ro() as s:
        row = s.get(models.TurnRow, tid)
        assert (row.state, row.error, row.session_id, row.ended_at != "") == ("done", "", "sid-1", True)
    assert bus.running_turns() == []
    assert bus.totals().model_dump() == {"turns": 1, "cost_usd": 0.5, "messages": 0}
    bus.turn_start(config.ROOM, "qa", "孤儿")
    assert bus.reap_stale_turns() == 1
    assert bus.reap_stale_turns() == 0, "回收过的行不该再算一次"


def t_member_state_is_last_writer_wins() -> None:
    bus.set_member_state(config.ROOM, "dev", "queued", "老板发言")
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


# ------------------------------------------------------------ API：响应契约


def _client():
    """跑在临时库上的 TestClient：自检的 config 已被 _isolate 指到临时目录。"""
    from fastapi.testclient import TestClient

    from . import api as api_mod
    return TestClient(api_mod.create_app())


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
    roles.save(_role(name="dev"))
    c = _client()
    r = c.post("/api/say", json={"text": "@dev 看一下", "sender": "老板"})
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
    ok = c.put("/api/roles/dev", json={"prompt": "写代码", "wake_on": "*"})
    assert ok.status_code == 200 and ok.json() == {"ok": True, "name": "dev"}, ok.text
    assert roles.get("dev").is_leader is True
    assert bus.history(config.ROOM, limit=1)[0].kind == "sys", "保存成功要往群里播一条"
    assert "未配独立上游" in bus.history(config.ROOM, limit=1)[0].body, "播报不能说成沿用全局配置"


def t_api_delete_and_wake() -> None:
    roles.save(_role(name="dev"))
    c = _client()
    assert c.delete("/api/roles/qa").status_code == 404
    assert c.delete("/api/roles/bad name").json()["detail"] == "角色名非法"
    r = c.delete("/api/roles/dev")
    assert r.json() == {"ok": True, "name": "dev"}, r.text
    assert roles.list_names() == []
    assert c.post("/api/wake").json()["targets"] == [], "没角色也要照发，别报错"
    roles.save(_role(name="leader"))
    assert c.post("/api/wake?name=nobody").status_code == 404
    w = c.post("/api/wake", params={"name": "leader", "note": "汇报进展"})
    assert w.json()["targets"] == ["leader"] and sorted(w.json()) == ["id", "ok", "targets"]
    last = bus.since(config.ROOM, None)[-1]
    assert last.meta["mentions"] == ["leader"] and last.meta["human"] is True


def t_api_status_is_flat_and_typed() -> None:
    roles.save(_role(name="dev"))
    bus.post_human("干活", mentions=["dev"])
    bus.set_member_state(config.ROOM, "dev", "running", "老板发言")
    bus.turn_start(config.ROOM, "dev", "老板发言")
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
    assert s2["members"][0]["detail"] == "老板发言"


def t_api_probe_and_workdir_shapes() -> None:
    from . import api as api_mod
    from . import probe as probe_mod

    c = _client()
    with _no_global_gateway(), _stub(probe_mod, "_post", _stub_post(status=200, text="{}")):
        r = c.post("/api/roles/probe",
                   json={"base_url": GW, "auth_token": FAKE_TOKEN, "model": "Efficient"})
    body = r.json()
    assert sorted(body) == ["checked_at", "detail", "latency_ms", "ok", "probed", "stage", "status"]
    assert sorted(body["probed"]) == ["base_url", "has_auth", "model", "name"], body["probed"]
    assert body["ok"] is True and body["status"] == 200 and body["probed"]["has_auth"] is True
    assert FAKE_TOKEN not in json.dumps(body, ensure_ascii=False)
    assert _row_count(models.RoleRow) == 0, "探针不落库"

    busy = api_mod._probe_failed(roles.Role(name="dev"), "已经在跑")
    assert sorted(busy.model_dump()) == sorted(body), "忙回包必须和真结果同一个形状"

    (config.WORK_DIR / "a.py").write_text("x", encoding="utf-8")
    (config.WORK_DIR / ".hidden").write_text("yyy", encoding="utf-8")
    sub = config.WORK_DIR / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "b.md").write_text("zz", encoding="utf-8")
    w = c.get("/api/workdir").json()
    assert sorted(w) == ["files", "ok", "root"]
    assert [f["path"] for f in w["files"]] == ["a.py", "sub/b.md"], w["files"]
    assert sorted(w["files"][0]) == ["mtime", "path", "size"] and w["files"][0]["size"] == 1


def t_every_api_endpoint_declares_a_response_model() -> None:
    """逐端点硬编码期望的 response_model。

    只断言「没有模型的端点为空集」是假断言：把端点退回 `-> dict`（FastAPI 仍给个泛型
    object 模型？不会——返回 dict 的端点 response_model 是 None）它照样全绿。
    这里直接比对期望映射：漏挂、挂错模型、挂的不是 pydantic 类，三种都算失败。
    """
    import pydantic

    from . import api as api_mod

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
            ("POST", "/api/llm-profiles/{pid}/probe"): schemas.ProbeResult}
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


# ------------------------------------------------------------ 库：迁移必须可重入


def t_failed_migration_does_not_leave_a_broken_engine() -> None:
    """迁移抛错时不能把引擎交出去：否则进程会带着没建好的表一直跑，且再也不重试。

    形状：cursors 缺主键列 who（主键补不了，必须报错）。报错要指名道姓，
    否则运维只看到一句「no such column」；修好之后同一个进程还得能正常开库。
    """
    import sqlite3

    f = config.DATA_DIR / "broken.sqlite3"
    if f.exists():
        f.unlink()
    raw = sqlite3.connect(f)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','3');"
        "CREATE TABLE cursors(room TEXT PRIMARY KEY);")   # 缺 who（主键）与 last_id
    raw.commit()
    raw.close()

    saved = config.DB_PATH
    config.DB_PATH = f
    db.reconnect()
    roles.reset_process_state()
    try:
        try:
            db.engine()
        except RuntimeError as e:
            msg = str(e)
        else:
            raise AssertionError("补不上的列被静默跳过了，第一次写库才会炸")
        assert "cursors.who" in msg, msg
        assert db._engine is None, "迁移失败的引擎被留下了，进程之后会一直用这个坏引擎"

        with sqlite3.connect(f) as fix:
            fix.execute("DROP TABLE cursors")
        db.engine()                              # 修好后同一个进程必须能重试
        assert "cursors" in _tables(), _tables()
        bus.set_cursor("main", "dev", "x1")
        assert bus.get_cursor("main", "dev") == "x1"
    finally:
        config.DB_PATH = saved
        db.reconnect()
        roles.reset_process_state()


def t_missing_indexes_are_backfilled_on_an_existing_table() -> None:
    """老库上「表在、索引不在」也要补：create_all 只会整张表跳过。"""
    import sqlite3

    f = config.DATA_DIR / "noidx.sqlite3"
    if f.exists():
        f.unlink()
    raw = sqlite3.connect(f)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','3');"
        "CREATE TABLE turns(id TEXT PRIMARY KEY, room TEXT NOT NULL, who TEXT NOT NULL,"
        " state TEXT NOT NULL DEFAULT 'running', trigger TEXT NOT NULL DEFAULT '',"
        " session_id TEXT NOT NULL DEFAULT '', cost_usd REAL NOT NULL DEFAULT 0,"
        " error TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT '',"
        " ended_at TEXT NOT NULL DEFAULT '');")
    raw.commit()
    raw.close()

    saved = config.DB_PATH
    config.DB_PATH = f
    db.reconnect()
    roles.reset_process_state()
    try:
        got = _indexes_of("turns")
        assert {"ix_turns_state", "ix_turns_started"} <= got, got
    finally:
        config.DB_PATH = saved
        db.reconnect()
        roles.reset_process_state()


def t_read_session_discards_and_reports_writes() -> None:
    """只读会话里写库必须当场抛错，而不是退出时静默丢掉（旧版那种悄悄提交更坏）。"""
    raised = False
    try:
        with db.ro() as s:
            s.add(models.MetaRow(key="偷写", value="x"))
    except RuntimeError:
        raised = True
    assert raised, "只读会话的写入既没报错也没拦住——这行数据就这么没了"
    assert bus.meta_get("偷写", "") == "", "报错了还把数据落进去了，契约两头都不算"


# ------------------------------------------------------------ 记录：读方向要宽容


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
    t = [x for x in bus.running_turns() if x.id == tid][0]
    assert t.cost_usd == 0.0 and t.state == "running", t
    assert c.get("/api/status").status_code == 200, c.get("/api/status").text

    roles.save(_role(name="dev"))
    _raw_update("roles", "max_turns", "不限", "name", "dev")
    roles.reset_process_state()
    assert roles.get("dev").max_turns == 0, "读不懂的整数列必须降级，否则 registry() 拖死调度循环"


# ------------------------------------------------------------ 角色：写库闸口与往返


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


def t_from_dict_normalizes_illegal_seed_values() -> None:
    """种子/导入路径必须宽容到底：认不得的枚举退回默认值，别让一个手抖的文件炸掉整批导入。"""
    r = roles.from_dict("x", {"wake_on": "everybody", "permission_mode": "yolo",
                              "auto_start": "false", "max_turns": "很多"})
    assert (r.wake_on, r.permission_mode) == (schemas.DEFAULT_WAKE_ON, schemas.DEFAULT_PERMISSION_MODE)
    assert r.auto_start is False and r.max_turns == 0
    assert roles.from_dict("y", {}).auto_start is True       # 没写 = 上岗，历史语义
    assert roles.from_dict("z", {"auto_start": "no"}).auto_start is False
    assert roles.wakeable(_role(name="n", auto_start=False)) is False
    assert roles.wakeable(_role(name="n", wake_on="off")) is False
    assert roles.wakeable(_role(name="n")) is True
    assert roles.from_dict("w", {"allowed_tools": "Read, Write"}).allowed_tools == ["Read", "Write"]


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


def t_queries_are_scoped_to_their_room() -> None:
    """每个带 room 参数的仓储都必须真的按房间过滤：跨房间串消息等于把两个群的上下文混喂。"""
    bus.post(config.ROOM, "老板", "本房间", "msg", {"human": True})
    bus.post("other", "老板", "隔壁房间", "msg", {"human": True})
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
    tid = bus.turn_start(config.ROOM, "dev", "老板发言")
    assert bus.reap_stale_turns() == 1
    with db.ro() as s:
        row = s.get(models.TurnRow, tid)
        assert row.state == "failed" and "孤儿" in row.error and row.ended_at != "", (
            row.state, row.error, row.ended_at)
    assert bus.running_turns() == []
    assert bus.reap_stale_turns() == 0


def t_api_rejects_absurd_sizes() -> None:
    """有下界还得有上界：max_turns 进 INTEGER 列，2^63 会让 PUT 直接 500 而不是 400。"""
    c = _client()
    assert c.put("/api/roles/dev", json={"prompt": "x", "max_turns": 2 ** 62}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x" * 50000}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x", "auth_token": "t" * 5000}).status_code == 400
    assert c.put("/api/roles/dev", json={"prompt": "x", "base_url": "https://" + "g" * 2000}).status_code == 400
    assert _row_count(models.RoleRow) == 0, "被拒的请求一个都不该落库"


def t_sse_stream_advances_without_repeating() -> None:
    """SSE 生成器内部循环此前零覆盖：seen 不推进就会把同一条消息无限重放。"""
    c = _client()
    frames: list[tuple[str, str]] = []
    with c.stream("GET", "/api/stream") as r:
        it = r.iter_lines()
        event = ""
        m1 = bus.post(config.ROOM, "老板", "SSE 第一条", "msg", {"human": True})
        m2 = bus.post(config.ROOM, "dev", "SSE 第二条", "msg", {"chain": 1})
        for _ in range(200):
            line = next(it, None)
            if line is None:
                break
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                frames.append((event, line[len("data: "):]))
            if len([f for f in frames if f[0] == "msg"]) >= 2:
                break
        assert frames, "一帧都没收到"
        assert frames[0][0] == "hello", frames[0]
        hello = json.loads(frames[0][1])
        assert sorted(hello) == ["latest", "room"], hello
        msgs = [json.loads(d) for e, d in frames if e == "msg"]
        assert [x["id"] for x in msgs][:2] == [m1.id, m2.id], msgs
        assert sorted(msgs[0]) == ["body", "id", "kind", "meta", "room", "sender", "seq", "ts"]


def t_api_probe_keeps_type_errors_out_of_the_way() -> None:
    """探针端点的历史契约是「结论永远 200 + 结构化体」，只有非法网关地址才回 400。"""
    from . import probe as probe_mod
    c = _client()
    with _no_global_gateway(), _stub(probe_mod, "_post", _stub_post(status=401, text="{}")):
        r = c.post("/api/roles/probe", json={"base_url": GW, "auth_token": FAKE_TOKEN})
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["stage"] == "auth", r.text
    bad = c.post("/api/roles/probe", json={"base_url": f"https://{FAKE_TOKEN}@gw.test"})
    assert bad.status_code == 400, bad.text          # 网关地址非法：沿用历史 400
    assert "auth_token" in bad.json()["detail"]


# ------------------------------------------------------------ worker：游标契约


@contextmanager
def _no_throttle():
    """关掉重试与全局节流：不关掉的话失败路径要 sleep 十几秒才测得完。

    必须是「每次 with 都新建一组 _stub」——同一个 context manager 对象复用第二次就废了。
    """
    with _stub(config, "RETRIES", 1), _stub(config, "RETRY_BASE", 0),             _stub(config, "MIN_CALL_INTERVAL", 0):
        yield


def _fake_proc(payload=None, *, raw="", returncode=0, stderr=""):
    """造一个假的 claude 子进程结果：worker 只吃 stdout/stderr/returncode 三样。"""
    import types

    out = raw if raw else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
    return types.SimpleNamespace(stdout=out, stderr=stderr, returncode=returncode)


def t_run_turn_advances_cursor_only_on_success() -> None:
    """本模块最关键的一条契约：成功才推进水位，失败必须原地不动，否则消息会被永久吞掉。

    worker.run_turn 之前完全没有覆盖——把推进游标那行删掉、或者失败也推进，自检都全绿。
    """
    from . import worker

    roles.save(_role(name="dev"))
    m1 = bus.post_human("干活", mentions=["dev"])
    with _no_throttle():
        ok = _fake_proc({"type": "result", "result": "收到，@qa 接手", "session_id": "sid-9",
                         "total_cost_usd": 0.5})
        with _stub(worker.subprocess, "run", lambda *a, **k: ok):
            res = worker.run_turn(roles.get("dev"), config.ROOM, ["dev", "qa"], "老板发言")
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
    bad = _fake_proc(raw="", returncode=1, stderr="HTTP 429 rate limit")
    with db.tx() as s:
        s.execute(sa_delete(models.CursorRow))
    with _no_throttle():
        res2 = None
        with _stub(worker.subprocess, "run", lambda *a, **k: bad):
            res2 = worker.run_turn(roles.get("dev"), config.ROOM, ["dev", "qa"], "老板发言")
    assert res2["state"] == "failed" and "429" in res2["error"], res2
    assert bus.get_cursor(config.ROOM, "dev") is None, "失败也把水位推进了，这条消息就再也读不到了"
    assert bus.since(config.ROOM, None)[-1].kind == "error", "失败要在群里看得见"


def t_run_turn_without_new_messages_is_free() -> None:
    """没新未读就直接返回 idle：不建轮次、不起子进程、不烧配额。"""
    from . import worker

    roles.save(_role(name="dev"))
    bus.post_human("干活", mentions=["dev"])
    bus.set_cursor(config.ROOM, "dev", bus.last_id(config.ROOM))
    calls = []
    with _stub(worker.subprocess, "run", lambda *a, **k: calls.append(1) or _fake_proc()):
        res = worker.run_turn(roles.get("dev"), config.ROOM, ["dev"], "老板发言")
    assert res["state"] == "idle" and calls == [], (res, calls)
    assert bus.running_turns() == []


# ------------------------------------------------------------ supervisor：接力与退避


def _drain(sup):
    """把待跑队列掏成 [(who, chain), ...]，不动线程池。"""
    out = []
    while True:
        try:
            who, _trigger, chain = sup.pending.get_nowait()
        except Exception:
            return out
        out.append((who, chain))


def t_supervisor_wakes_mentioned_then_breaks_the_chain() -> None:
    """两条防线此前零覆盖：员工互 @ 到上限必须熔断，且熔断只播报不再排人。"""
    from . import supervisor

    for n in ("dev", "qa"):
        roles.save(_role(name=n))
    sup = supervisor.Supervisor()
    assert sup.dispatch() == 0                      # 没有比构造时更新的消息

    bus.post(config.ROOM, "老板", "@dev 上", "msg", {"human": True, "mentions": ["dev"]})
    assert sup.dispatch() == 1
    assert _drain(sup) == [("dev", 1)], "老板点名应该只排 dev，chain 从 1 起"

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
    bus.post(config.ROOM, "老板", "@dev 正文也点了 @sleepy", "msg",
             {"human": True, "mentions": ["dev"]})
    sup.dispatch()
    assert [w for w, _ in _drain(sup)] == ["dev"], "名单要以 meta 为准，off 的角色不能上岗"


def t_supervisor_leader_supervises_and_retry_backoff_is_parsed() -> None:
    """wake_on='*' 的组长要盯每一条员工发言；429 提示的等待秒数要夹在 [20, 上限] 里。"""
    from . import supervisor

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


# ------------------------------------------------------------ API：结构断言要真咬


# ------------------------------------------------------------ worker：游标契约


# ------------------------------------------------------------ supervisor：接力与退避


# ------------------------------------------------------------ API：结构断言要真咬


def t_api_response_models_are_exact() -> None:
    """逐端点硬编码期望的 response_model。

    上一版只断言「没有 response_model 的端点为空集」——把端点退回 `-> dict` 它照样全绿，
    等于没测。这里直接比对期望映射：漏挂、挂错、类型不是 pydantic 模型，都算失败。
    """
    import pydantic

    from . import api as api_mod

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
            ("POST", "/api/llm-profiles/{pid}/probe"): schemas.ProbeResult}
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


# ------------------------------------------------ 跨语言契约：types.ts ↔ schemas


def _ts_interfaces(text: str) -> dict[str, list[str]]:
    """粗解析 `export interface X { field: T }`：只要字段名，嵌套的内联对象算一个字段。"""
    out: dict[str, list[str]] = {}
    cur = None
    depth = 0
    for raw in text.splitlines():
        line = raw.strip()
        if cur is None:
            m = re.match(r"^export interface (\w+)\s*\{", line)
            if m:
                cur = m.group(1)
                out[cur] = []
                depth = line.count("{") - line.count("}")
            continue
        depth += line.count("{") - line.count("}")
        fm = re.match(r"^(\w+)\??\s*[?:]", line)
        if fm and depth >= 1:
            out[cur].append(fm.group(1))
        if depth <= 0:
            cur = None
    return out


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
             "LLMProfileList": schemas.LLMProfileList}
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


# ---------------------------------------------------------------- 运行

def _reset_state() -> None:
    """每条用例前清场：记忆删文件，角色删表行（不再删 yaml），并让缓存失效。

    种子记账 roles_seeded 故意留着——它正是「测试里删掉的角色不会被 yaml 复活」的依据。
    临时 roles/ 目录每一步都被清空，所以就算哪次真触发了种子导入也只进 0 个角色。
    """
    config.ensure_dirs()
    for d in (config.MEMORY_DIR, config.ROLES_DIR, config.WORK_DIR):
        if not d.is_dir():
            continue
        for f in d.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()
    roles.reset_process_state()
    roles.list_names()                      # 头一条用例前表可能还不存在，先让它建出来
    _wipe_roles()
    _wipe_runtime()
    bus.meta_bump(roles._VERSION_KEY)       # 缓存版本号照样推进，和 reset 一起双保险


def main() -> int:
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("t_")]
    passed, failed = 0, []
    with tempfile.TemporaryDirectory(prefix="loveless-selftest-") as tmp:
        _isolate(Path(tmp))
        try:
            for name, fn in tests:
                try:
                    _reset_state()
                    fn()
                except Exception:
                    failed.append(name)
                    print(f"FAIL {name}")
                    print("".join("    " + l + "\n" for l in
                                  traceback.format_exc().splitlines()[-6:]))
                else:
                    passed += 1
                    print(f"PASS {name}")
        finally:
            # 不关连接，Windows 下 TemporaryDirectory 删不掉（sqlite 还握着文件句柄），
            # 同进程再跑一遍自检还会继续往这个已删的库写。
            bus.reconnect()
            roles.reset_process_state()
    total = len(tests)
    print(f"\n{passed}/{total} PASS" + (f"，失败 {len(failed)}：{', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
