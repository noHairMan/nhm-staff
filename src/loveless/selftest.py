"""回归自检：`uv run loveless selftest`（或 `uv run python -m loveless.selftest`）。

覆盖三块：长期记忆读写、角色落库（SQLite 的 roles 表 + 每角色独立网关/密钥）、
连通性探针的判定表。不起 claude、不联网、不碰真实的 .loveless/ 与 roles/。
探针靠替换 probe._post / probe._run_cli 两个接缝来跑，全部离线。
所有期望值都是手写字面量，不由被测函数算出——断言必须能失败。
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import traceback
import urllib.error
from contextlib import contextmanager
from pathlib import Path

from . import bus, config, roles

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
    assert bus.read("SELECT 1 FROM roles WHERE name='dev'") is not None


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
    bus.write("DELETE FROM meta WHERE key='roles_seeded'")
    roles.reset_process_state()
    assert roles.load("ghost") is not None
    assert roles.delete("ghost") is True


def t_old_roles_table_is_upgraded() -> None:
    """老库只有一列 name：Role 的字段要自动 ALTER 出来，且存量行不能被重建掉。"""
    with bus.tx() as c:
        c.execute("DROP TABLE roles")
        c.execute("CREATE TABLE roles(name TEXT PRIMARY KEY)")
        c.execute("INSERT INTO roles(name) VALUES('legacy')")
    roles.reset_process_state()
    assert {r["name"] for r in bus.query("PRAGMA table_info(roles)")} == {"name"}
    roles.save(_role(name="newbie", base_url=GW, auth_token=FAKE_TOKEN, max_turns=3))
    have = {r["name"] for r in bus.query("PRAGMA table_info(roles)")}
    missing = {"base_url", "auth_token", "api_key", "goal", "backstory",
               "memory", "max_turns", "updated"} - have
    assert missing == set(), f"迁移没补出这些列：{sorted(missing)}"
    assert roles.list_names() == ["legacy", "newbie"], "重建表把老角色弄丢了"
    old = roles.load("legacy")
    assert old.auto_start is True, "老角色补列后默认不该变成下岗"
    assert old.base_url == "" and old.auth_token == ""
    fresh = roles.load("newbie")
    assert (fresh.base_url, fresh.auth_token, fresh.max_turns) == (GW, FAKE_TOKEN, 3)


def t_hand_written_list_column_is_parsed() -> None:
    """列表字段存 JSON 文本；有人手工 UPDATE 成裸列表时也不能读崩。"""
    roles.save(_role(name="dev", allowed_tools=["Read"], plugin_dirs=[]))
    bus.write("UPDATE roles SET allowed_tools='Read, Grep' WHERE name='dev'")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["Read", "Grep"]
    bus.write("UPDATE roles SET allowed_tools='坏掉的 JSON' WHERE name='dev'")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["坏掉的 JSON"]


# ------------------------------------------------------------ 角色：导出视图

def t_public_dict_contract_keys() -> None:
    """前端按这份键集渲染角色页：加字段要同步改 types.ts，别偷偷漏。"""
    want = ["allowed_tools", "api_key_hint", "api_key_set", "auth_token_hint", "auth_token_set",
            "auto_start", "backstory", "base_url", "effort", "goal", "max_turns", "mcp_config",
            "memory", "model", "name", "permission_mode", "plugin_dirs", "prompt", "wake_on"]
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
    assert not bus.read("SELECT 1 FROM roles WHERE name='bad name'")
    assert bus.read("SELECT 1 FROM roles WHERE name='escape'") is None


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


# claude -p --output-format json 的真实形状（单行 JSON，前面可能混着别的输出）
CLI_OK = ('{"type":"system","subtype":"init","session_id":"s0"}\n'
          '{"type":"result","subtype":"success","is_error":false,"duration_ms":1830,'
          '"duration_api_ms":1500,"num_turns":1,"result":"OK","total_cost_usd":0.0021,'
          '"session_id":"7b0a1c2d-3e4f-5a6b-7c8d","uuid":"f1e2d3c4","api_error_status":null}')
CLI_ERR = ('{"type":"result","subtype":"error_during_execution","is_error":true,'
           '"duration_ms":900,"num_turns":0,"result":"429 rate limit exceeded",'
           '"total_cost_usd":0,"session_id":"","api_error_status":429}')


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
    assert "深度测试" in res2["detail"], res2["detail"]     # 引导去测真正会生效的那条路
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
        assert res["status"] is None and "深度测试" in res["detail"], res["detail"]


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
    """
    from . import roles as R
    R.save(_role(name="dev", base_url="https://gw.test", auth_token=FAKE_TOKEN,
                 api_key=FAKE_KEY, max_turns=7))
    out = R.to_yaml(R.load("dev"))
    assert "max_turns: 7" in out, out
    assert FAKE_TOKEN not in out and FAKE_KEY not in out, out
    dst = _TMP_ROOT / "bak"
    assert R.export_yaml_dir(dst) == 1
    assert R.import_yaml_dir(dst, overwrite=True) == 1
    back = R.load("dev")
    assert (back.max_turns, back.auth_token, back.api_key, back.base_url) == \
        (7, FAKE_TOKEN, FAKE_KEY, "https://gw.test"), R.public_dict(back)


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
                            "timeout", "dns", "connect", "cli"), res["stage"]


def _stub_cli(reply=None, *, rc=0, out="", errtext=""):
    """假 _run_cli：记下 argv/env/timeout，返回 claude 的三元组，或抛异常。"""
    calls = []

    def fake(cmd, env, timeout):
        calls.append({"cmd": cmd, "env": dict(env), "timeout": timeout})
        if reply is not None:
            raise reply
        return rc, out, errtext

    fake.calls = calls                                   # type: ignore[attr-defined]
    return fake


def t_probe_deep_success() -> None:
    """深度模式起一次 claude：argv 必须是最省的探测形状，提示词走 stdin 不进参数。"""
    from . import probe
    stub = _stub_cli(out=CLI_OK)
    role = _probe_role(model="Fast", auth_token=FAKE_TOKEN)
    with _no_global_gateway(), _stub(config, "CLAUDE_BIN", "claude"), \
            _stub(config, "PROBE_DEEP_TIMEOUT", 120.0), _stub(probe, "_run_cli", stub):
        res = probe.probe(role, deep=True)
    assert stub.calls[0]["cmd"] == ["claude", "-p", "--output-format", "json", "--model", "Fast",
                                    "--max-turns", "1", "--permission-mode", "manual"], \
        stub.calls[0]["cmd"]
    assert "只回复 OK" not in " ".join(stub.calls[0]["cmd"]), "提示词漏进了 argv"
    assert stub.calls[0]["timeout"] == 120.0, stub.calls[0]["timeout"]
    env = stub.calls[0]["env"]
    assert (env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"]) == (GW, FAKE_TOKEN), env
    assert "ANTHROPIC_API_KEY" not in env, env
    assert (res["ok"], res["stage"], res["status"]) == (True, "cli", None), res
    assert "claude 可用" in res["detail"] and "Fast" in res["detail"], res["detail"]


def t_probe_deep_failure_branches() -> None:
    """deep 的四条失败路：报的是能行动的那句话，不是 Python 异常。"""
    from . import probe
    with _stub(config, "CLAUDE_BIN", "claude"), _stub(config, "PROBE_DEEP_TIMEOUT", 120.0), \
            _no_global_gateway():
        with _stub(probe, "_run_cli", _stub_cli(out=CLI_ERR)):
            res = probe.probe(_probe_role(), deep=True)
        assert (res["ok"], res["stage"], res["status"]) == (False, "cli", 429), res
        assert "claude 报错" in res["detail"] and "429" in res["detail"], res["detail"]

        with _stub(probe, "_run_cli", _stub_cli(rc=1, out="不是 JSON", errtext="usage: claude")):
            res = probe.probe(_probe_role(), deep=True)
        assert (res["ok"], res["stage"]) == (False, "cli"), res
        assert "无法解析" in res["detail"] and "rc=1" in res["detail"], res["detail"]

        with _stub(probe, "_run_cli", _stub_cli(reply=FileNotFoundError(2, "no such file"))):
            res = probe.probe(_role(name="dev", base_url=GW, auth_token=FAKE_TOKEN), deep=True)
        assert (res["ok"], res["stage"]) == (False, "cli"), res
        assert "找不到 claude" in res["detail"], res["detail"]

        with _stub(probe, "_run_cli", _stub_cli(reply=subprocess.TimeoutExpired("claude", 120))):
            res = probe.probe(_probe_role(), deep=True)
        assert (res["ok"], res["stage"]) == (False, "timeout"), res
        assert "120s" in res["detail"], res["detail"]

        with _stub(probe, "_run_cli", _stub_cli(reply=OSError(13, "permission denied"))):
            res = probe.probe(_probe_role(), deep=True)
        assert (res["ok"], res["stage"]) == (False, "cli"), res


def t_probe_deep_masks_token() -> None:
    """CLI 有时把请求头回显进 result/stderr：密钥照样不能从 detail 出去。"""
    from . import probe
    noisy = ('{"type":"result","subtype":"error","is_error":true,"num_turns":0,'
             f'"result":"upstream rejected Authorization: Bearer {FAKE_TOKEN}",'
             '"total_cost_usd":0,"session_id":"","api_error_status":401}')
    stub = _stub_cli(rc=1, out=noisy, errtext=f"auth_token={FAKE_TOKEN} invalid")
    with _no_global_gateway(), _stub(probe, "_run_cli", stub):
        res = probe.probe(_probe_role(), deep=True)
    assert FAKE_TOKEN not in json.dumps(res, ensure_ascii=False), res
    assert (res["ok"], res["stage"], res["status"]) == (False, "cli", 401), res
    assert "claude 报错" in res["detail"], res["detail"]


def t_probe_writes_nothing() -> None:
    """探针不是轮次：不写 turns / 群消息 / 队列状态，也不把没保存的候选角色落库。"""
    from . import memory, probe
    memory.save("dev", [{"content": "别被我碰", "ts": "t", "source": ""}])

    def counts():
        return (len(bus.query("SELECT 1 FROM turns")),
                len(bus.query("SELECT 1 FROM messages")),
                len(bus.query("SELECT 1 FROM queue_state")),
                tuple(roles.list_names()))

    before = counts()
    cand = _role(name="ghost", model="Fast", base_url=GW, auth_token=FAKE_TOKEN)
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(status=200, text="{}")):
        assert probe.probe(cand)["ok"] is True
    with _no_global_gateway(), _stub(config, "CLAUDE_BIN", "claude"), \
            _stub(probe, "_run_cli", _stub_cli(out=CLI_OK)):
        assert probe.probe(cand, deep=True)["ok"] is True
    assert counts() == before, f"探针动了库：{before} → {counts()}"
    assert [m["content"] for m in memory.load("dev")] == ["别被我碰"], memory.load("dev")


def t_probe_seams_are_real_functions() -> None:
    """打桩完必须还回去：这条按字母序排在其余探针用例之后，谁漏了 finally 就在这里炸。"""
    from . import probe
    for seam in (probe._post, probe._run_cli):
        assert seam.__module__ == "loveless.probe", f"{seam.__name__} 还是上一轮的桩"


# ---------------------------------------------------------------- 运行

def _reset_state() -> None:
    """每条用例前清场：记忆删文件，角色删表行（不再删 yaml），并让缓存失效。

    种子记账 roles_seeded 故意留着——它正是「测试里删掉的角色不会被 yaml 复活」的依据。
    临时 roles/ 目录每一步都被清空，所以就算哪次真触发了种子导入也只进 0 个角色。
    """
    config.ensure_dirs()
    for d in (config.MEMORY_DIR, config.ROLES_DIR):
        for f in d.iterdir():
            f.unlink()
    roles.reset_process_state()
    roles.list_names()                      # 头一条用例前表可能还不存在，先让它建出来
    bus.write("DELETE FROM roles")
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
