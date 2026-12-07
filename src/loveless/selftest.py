"""回归自检：`uv run loveless selftest`（或 `uv run python -m loveless.selftest`）。

只测纯逻辑（记忆读写 / 角色包解析 / 提示词拼装），不启动 claude CLI、不联网。
所有期望值都是手写字面量，不由被测函数算出——断言必须能失败。
跑起来用一个临时目录顶掉 .loveless/ 与 roles/，不会污染真实状态。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import traceback
from pathlib import Path

from . import config


def _isolate(tmp: Path) -> None:
    """把 config 里的路径全部指到临时目录（模块属性是调用时读的，改得起）。"""
    config.DATA_DIR = tmp / "state"
    config.MEMORY_DIR = config.DATA_DIR / "memories"
    config.LOG_DIR = config.DATA_DIR / "logs"
    config.DB_PATH = config.DATA_DIR / "bus.sqlite3"
    config.ROLES_DIR = tmp / "roles"
    config.WORK_DIR = tmp / "work"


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


# ------------------------------------------------------------ 角色包

def _role(**kw):
    from . import roles
    base = dict(name="dev", prompt="你是开发。", model="Fast", effort="medium",
                permission_mode="acceptEdits", wake_on="@me", auto_start=True)
    base.update(kw)
    return roles.Role(**base)


def t_goal_multiline_survives_yaml() -> None:
    from . import roles
    r = _role(goal="拿下可交付竖切\n风险最高的先做")
    text = roles.to_yaml(r)
    assert "goal: |" in text, text
    back = roles.from_dict("dev", roles.parse_simple_yaml(text))
    assert back.goal == "拿下可交付竖切\n风险最高的先做", repr(back.goal)   # 旧写法这里会掉换行


def t_multiline_goal_does_not_leak_keys() -> None:
    from . import roles
    r = _role(goal="第一行\n第二行", backstory="十年后端")
    parsed = roles.parse_simple_yaml(roles.to_yaml(r))
    assert "第二行" not in parsed, f"块标量没兜住，泄漏成键：{sorted(parsed)}"
    assert parsed.get("backstory") == "十年后端", parsed.get("backstory")
    assert parsed.get("name") == "dev", parsed.get("name")


def t_prompt_and_backstory_roundtrip() -> None:
    from . import roles
    r = _role(prompt="第一行\n  缩进行\n最后一行", backstory="背景一\n背景二",
              goal="目标一\n目标二")
    roles.save(r)
    back = roles.load("dev")
    assert back is not None
    assert back.prompt == "第一行\n  缩进行\n最后一行", repr(back.prompt)
    assert back.backstory == "背景一\n背景二", repr(back.backstory)
    assert back.goal == "目标一\n目标二", repr(back.goal)


def t_wake_on_star_is_quoted() -> None:
    from . import roles
    text = roles.to_yaml(_role(name="leader", wake_on="*"))
    assert 'wake_on: "*"' in text, text
    back = roles.from_dict("leader", roles.parse_simple_yaml(text))
    assert back.wake_on == "*" and back.is_leader is True, back.wake_on


def t_remembers_truth_table() -> None:
    from . import roles
    cases = [("on", True), ("ON", True), ("true", True), ("yes", True),
             ("", False), ("off", False), ("0", False)]
    got = [(v, roles.remembers(_role(memory=v))) for v, _ in cases]
    assert got == cases, got
    assert roles.remembers(None) is False


def t_memory_flag_roundtrip() -> None:
    from . import roles
    assert "memory: on" in roles.to_yaml(_role(memory="on"))
    assert "memory:" not in roles.to_yaml(_role(memory=""))
    assert roles.from_dict("dev", roles.parse_simple_yaml(roles.to_yaml(_role(memory="on")))).memory == "on"


def t_list_fields_roundtrip() -> None:
    from . import roles
    r = _role(allowed_tools=["Read", "Grep"], plugin_dirs=["plugins/x"])
    back = roles.from_dict("dev", roles.parse_simple_yaml(roles.to_yaml(r)))
    assert back.allowed_tools == ["Read", "Grep"], back.allowed_tools
    assert back.plugin_dirs == ["plugins/x"], back.plugin_dirs
    assert roles.from_dict("dev", {"allowed_tools": "Read, Grep"}).allowed_tools == ["Read", "Grep"]


def t_registry_cache_follows_mtime() -> None:
    from . import roles
    roles.save(_role(name="dev2", goal="旧目标"))
    assert roles.registry()["dev2"].goal == "旧目标"
    roles.save(_role(name="dev2", goal="新目标"))
    assert roles.get("dev2").goal == "新目标", "落盘后缓存没失效"
    assert roles.load("dev2") is not None and roles.load("../nope") is None


def t_mentions_grammar_single_source() -> None:
    from . import roles
    roster = ["dev", "dev2", "tester"]
    assert roles.extract_mentions("交给 @dev2 复核", roster) == ["dev2"], roles.extract_mentions("x", roster)
    assert roles.mentions_of_reply("@dev 看一下，我自己知道", roster, "dev") == []
    assert roles.mentions_of_reply("@dev @tester 接力", roster, "leader") == ["dev", "tester"]


# -------------------------------------------------------------- worker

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
    from . import bus, worker

    class Msg:                                    # 只需要 sender/body 两个字段
        def __init__(self, sender, body):
            self.sender, self.body = sender, body

    got = worker.build_prompt("main", [Msg("老板", "先做竖切"), Msg("leader", "@dev 接")])
    assert got.splitlines()[0] == "[群聊 main] 自你上次发言后的新消息：", got
    assert "- 老板：先做竖切" in got and "- leader：@dev 接" in got, got
    assert got.endswith("请按协议回复（需要时用 @角色名 交接；无话可说回 NOOP）。"), got


def _reset_state() -> None:
    """每条断言前清空临时状态，避免前一条测试写的角色污染后一条的期望值。"""
    config.ensure_dirs()
    for d in (config.MEMORY_DIR, config.ROLES_DIR):
        for f in d.iterdir():
            f.unlink()


# ---------------------------------------------------------------- 运行

def main() -> int:
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("t_")]
    passed, failed = 0, []
    with tempfile.TemporaryDirectory(prefix="loveless-selftest-") as tmp:
        _isolate(Path(tmp))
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
    total = len(tests)
    print(f"\n{passed}/{total} PASS" + (f"，失败 {len(failed)}：{', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
