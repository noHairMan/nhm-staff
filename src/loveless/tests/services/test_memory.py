"""services.memory 用例：长期记忆读写/去重/原子替换/并发"""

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




def t_append_dedupes_same_content() -> None:
    from loveless.services import memory
    memory.save("dev", [])
    assert memory.append("dev", "  管理员偏好：一次只派一件事\n", source="turn:1") is True
    memory.append("dev", "管理员偏好：一次只派一件事", source="turn:2")   # 只差首尾空白 → 同一条
    got = memory.load("dev")
    assert len(got) == 1, f"去重失败，存了 {len(got)} 条"
    assert got[0]["content"] == "管理员偏好：一次只派一件事", repr(got[0]["content"])
    assert got[0]["source"] == "turn:2", got[0]["source"]          # 新副本顶掉旧的
    memory.append("dev", "Daily 交付要先跑自测")
    memory.append("dev", "DAILY 交付要先跑自测")                    # 只差大小写 → 同一条
    assert [m["content"] for m in memory.load("dev")] == [
        "管理员偏好：一次只派一件事", "Daily 交付要先跑自测"], memory.load("dev")



def t_append_ignores_blank() -> None:
    from loveless.services import memory
    memory.save("writer", [])
    assert memory.append("writer", "") is False
    assert memory.append("writer", "   \n ") is False
    assert memory.load("writer") == []



def t_append_trims_to_max_entries() -> None:
    from loveless.services import memory
    memory.save("leader", [])
    for i in range(1, 26):                      # 写 25 条，上限 20
        memory.append("leader", f"教训第{i}条")
    got = [m["content"] for m in memory.load("leader")]
    assert len(got) == 20, f"裁剪后应是 20 条，实际 {len(got)}"
    assert got[0] == "教训第6条", got[0]         # 最旧的 5 条被淘汰
    assert got[-1] == "教训第25条", got[-1]



def t_save_leaves_no_temp_and_recovers_truncated() -> None:
    from loveless.services import memory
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
    from loveless.services import memory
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
    from loveless.services import memory
    memory.save("dev", ["裸字符串", 5, {"ts": "无 content"},
                        {"content": "   ", "ts": "空"},
                        {"content": "唯一有效的一条", "ts": "2026-12-02T00:00:00+00:00"}])
    block = memory.format_for_prompt("dev")
    assert block == "## 你的长期记忆（跨 session 的重要信息，优先参考）\n- 唯一有效的一条", repr(block)



def t_format_respects_max_items() -> None:
    from loveless.services import memory
    memory.save("dev", [{"content": f"记忆{i}", "ts": "t", "source": ""} for i in range(1, 6)])
    block = memory.format_for_prompt("dev", max_items=2)
    assert block.splitlines() == ["## 你的长期记忆（跨 session 的重要信息，优先参考）",
                                 "- 记忆4", "- 记忆5"], block.splitlines()
    assert memory.format_for_prompt("nobody") == ""      # 没写过记忆 → 空串，不注入标题



def t_load_skips_non_dict_entries() -> None:
    from loveless.services import memory
    (config.MEMORY_DIR / "tester.json").write_text(
        json.dumps(["x", {"content": "y"}, 5, None]), encoding="utf-8")
    got = memory.load("tester")
    assert len(got) == 1 and got[0]["content"] == "y", got



def t_rejects_traversal_name() -> None:
    from loveless.services import memory
    for bad in ("../evil", "a/b", "..\\x", "  "):
        try:
            memory.load(bad)
        except ValueError:
            continue
        raise AssertionError(f"角色名 {bad!r} 没被拦住")



def t_concurrent_append_loses_nothing() -> None:
    """6 个线程同时写同一角色，一条都不能被后写覆盖掉（读改写必须整体互斥）。"""
    from loveless.services import memory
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
    from loveless.services import memory
    reply = "任务已验收。\n🧠 管理员讨厌半成品\n  🧠dev 的产物要先跑自测\n下一轮交给 @tester"
    assert memory.extract_from_reply(reply) == ["管理员讨厌半成品", "dev 的产物要先跑自测"], \
        memory.extract_from_reply(reply)
    assert memory.extract_from_reply("NOOP") == []
    assert memory.extract_from_reply("") == []
