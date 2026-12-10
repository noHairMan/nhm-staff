"""services.seed 用例：mini-YAML 解析/导入导出/种子宽容度"""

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




def t_multiline_fields_survive_export() -> None:
    """多行字段一律走块标量：裸写成 `key: 第一行` 会掉换行，后续行还会被当成新键。"""
    r = _role(prompt="第一行\n  缩进行\n最后一行", goal="拿下竖切\n风险先做",
              backstory="十年后端\n带 空 格")
    text = seed.to_yaml(r)
    assert "goal: |" in text and "backstory: |" in text, text
    parsed = seed.parse_simple_yaml(text)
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
    text = seed.to_yaml(_role(name="leader", wake_on="*"))
    assert 'wake_on: "*"' in text, text
    back = seed.from_dict("leader", seed.parse_simple_yaml(text))
    assert back.wake_on == "*" and back.is_leader is True, back.wake_on
    roles.save(_role(name="leader", wake_on="*"))
    assert roles.get("leader").is_leader is True
    assert seed.to_yaml(_role(name="dev", wake_on="@me")).count("wake_on: @me") == 1



def t_memory_and_list_fields_roundtrip() -> None:
    """memory 空值不落行；列表字段在导出里是缩进列表，在库里是 JSON 列。"""
    assert "memory:" not in seed.to_yaml(_role(memory=""))
    assert "memory: on" in seed.to_yaml(_role(memory="on"))
    r = _role(memory="on", allowed_tools=["Read", "Grep"], plugin_dirs=["plugins/x"])
    parsed = seed.parse_simple_yaml(seed.to_yaml(r))
    assert seed.from_dict("dev", parsed).memory == "on"
    assert seed.from_dict("dev", parsed).allowed_tools == ["Read", "Grep"], parsed
    assert seed.from_dict("dev", parsed).plugin_dirs == ["plugins/x"], parsed
    assert seed.from_dict("dev", {"allowed_tools": "Read, Grep"}).allowed_tools == \
        ["Read", "Grep"]
    roles.save(r)
    back = roles.load("dev")
    assert (back.allowed_tools, back.plugin_dirs, back.memory) == \
        (["Read", "Grep"], ["plugins/x"], "on"), (back.allowed_tools, back.plugin_dirs)
    assert roles.remembers(roles.get("dev")) is True



def t_export_yaml_dir_writes_no_secrets() -> None:
    """导出是给人看 diff 的：网关地址带走，密钥必须留在库里。"""
    dst = harness._TMP_ROOT / "backup"
    roles.save(_role(base_url=GW, auth_token=FAKE_TOKEN, api_key=FAKE_KEY, goal="拿竖切"))
    assert seed.export_yaml_dir(dst) == 1
    text = (dst / "dev.yaml").read_text(encoding="utf-8")
    for secret in (FAKE_TOKEN, FAKE_KEY):
        assert secret not in text, "导出文件泄了密钥"
    assert "auth_token" not in text and "api_key" not in text, text
    assert f"base_url: {GW}" in text and "goal: |" in text, text
    assert roles.delete("dev") is True
    assert seed.import_yaml_dir(dst, overwrite=True) == 1
    back = roles.get("dev")
    assert (back.base_url, back.auth_token, back.api_key) == (GW, "", ""), "导回时密钥不该凭空出现"



def t_import_yaml_dir_skips_dirty_files() -> None:
    """种子目录里可能有手抖留下的坏文件：非法名跳过（没写 name 就拿文件名兜底）。"""
    src = harness._TMP_ROOT / "seed"
    src.mkdir(parents=True, exist_ok=True)
    (src / "ok.yaml").write_text("name: qa\nprompt: 测试\nwake_on: '@me'\n", encoding="utf-8")
    (src / "escape.yaml").write_text("name: ../escape\nprompt: x\n", encoding="utf-8")
    (src / "bad name.yaml").write_text("prompt: 文件名也非法\n", encoding="utf-8")
    (src / "no-name.yaml").write_text("prompt: 没写名字\n", encoding="utf-8")
    assert seed.import_yaml_dir(src) == 2, "只该收下两个合法角色"
    assert roles.list_names() == ["no-name", "qa"], roles.list_names()
    assert roles.get("no-name").prompt == "没写名字"
    assert not _has_role("bad name")
    assert not _has_role("escape")



def t_export_import_keeps_max_turns_and_secrets() -> None:
    """备份→回灌不能丢配置。

    导出的 yaml 按设计不含密钥，所以 --overwrite 回灌时必须沿用库里已有的那把，
    否则"做一次备份"等于"把所有角色的钥匙清空"，它们会静默回落到 CLI 的默认上游。
    角色选的大模型配置同一条标准：yaml 按**名字**带（id 跨库不稳定），回灌按名字解析回
    id——不带的话回灌会把所有角色静默改跟默认那条配置，上游网关换掉且无任何报错。
    """
    from loveless.services import roles as R, seed
    _wipe_profiles()
    keep = settings.create({"name": "备用网关", "model": "BACKUP-9"})
    R.save(_role(name="dev", base_url="https://gw.test", auth_token=FAKE_TOKEN,
                 api_key=FAKE_KEY, max_turns=7, llm_profile_id=keep.id))
    out = seed.to_yaml(R.load("dev"))
    assert "max_turns: 7" in out, out
    assert "llm_profile: 备用网关" in out, out
    assert "llm_profile_id" not in out, "id 跨库不稳定，不许把 id 写进 yaml"
    assert FAKE_TOKEN not in out and FAKE_KEY not in out, out
    dst = harness._TMP_ROOT / "bak"
    assert seed.export_yaml_dir(dst) == 1
    # 复现旧病的前置：把手上的行打回跟随默认（= 回灌前库里没有选择），再回灌
    R.save(_role(name="dev", base_url="https://gw.test", auth_token=FAKE_TOKEN,
                 api_key=FAKE_KEY, max_turns=7))
    assert R.load("dev").llm_profile_id == 0, "前置没铺好：行本该已被打回 0"
    assert seed.import_yaml_dir(dst, overwrite=True) == 1
    back = R.load("dev")
    assert (back.max_turns, back.auth_token, back.api_key, back.base_url) == \
        (7, FAKE_TOKEN, FAKE_KEY, "https://gw.test"), R.public_dict(back)
    assert back.llm_profile_id == keep.id, f"回灌把角色的配置选择清零了：{back.llm_profile_id}"
    # 名字在库里查不到（配置在别的库被删了）→ 回落 0 跟随默认，宽容到底不炸导入
    f = dst / "dev.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace("备用网关", "查无此配置"), encoding="utf-8")
    assert seed.import_yaml_dir(dst, overwrite=True) == 1
    assert R.load("dev").llm_profile_id == 0, "指向不存在的配置必须回落跟随默认"
    _wipe_profiles()



def t_from_dict_normalizes_illegal_seed_values() -> None:
    """种子/导入路径必须宽容到底：认不得的枚举退回默认值，别让一个手抖的文件炸掉整批导入。"""
    r = seed.from_dict("x", {"wake_on": "everybody", "permission_mode": "yolo",
                              "auto_start": "false", "max_turns": "很多"})
    assert (r.wake_on, r.permission_mode) == (schemas.DEFAULT_WAKE_ON, schemas.DEFAULT_PERMISSION_MODE)
    assert r.auto_start is False and r.max_turns == 0
    assert seed.from_dict("y", {}).auto_start is True       # 没写 = 上岗，历史语义
    assert seed.from_dict("z", {"auto_start": "no"}).auto_start is False
    assert roles.wakeable(_role(name="n", auto_start=False)) is False
    assert roles.wakeable(_role(name="n", wake_on="off")) is False
    assert roles.wakeable(_role(name="n")) is True
    assert seed.from_dict("w", {"allowed_tools": "Read, Write"}).allowed_tools == ["Read", "Write"]
