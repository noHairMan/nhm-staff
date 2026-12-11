"""services.profiles 用例：大模型配置 CRUD/三态/解析链/生效密钥"""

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




def t_settings_api_three_state_and_400() -> None:
    """llm-profiles 六端点的接口契约（TestClient 直打）：name 必填、三态、400/404、密钥永不外泄。

    重点咬 settings.update 必须呆在 400 的 try 里：它自己会清洗 base_url，
    挪到 try 外非法地址就从 400 变 500（老端点冒烟抓到过一次）。
    """
    # 本用例的 _stub(settings, "delete", …) 是属性写点：M6 起测试与 api 两侧都直接
    # 指向真身 loveless.services.profiles，桩 setattr 落在同一个模块对象上，
    # 竞态窗语义不变（旧路径垫片已随 M9 拆除）。
    from loveless.services import profiles as settings
    _wipe_profiles()
    from fastapi.testclient import TestClient

    from loveless import api as api_mod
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

    from loveless import api as api_mod
    from loveless.services import probing as probe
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
    env = runtime_env(settings.resolved_role(plain), {"PATH": "/usr/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://sysgw.test", env
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, env
    assert "ANTHROPIC_API_KEY" not in env, env
    assert env["PATH"] == "/usr/bin", "没动的键要被原样透传"
    env2 = runtime_env(settings.resolved_role(chosen), {"PATH": "/usr/bin"})
    assert env2["ANTHROPIC_BASE_URL"] == "https://backup.test", env2
    assert env2["ANTHROPIC_API_KEY"] == FAKE_KEY, env2
    assert "ANTHROPIC_AUTH_TOKEN" not in env2, env2
    _wipe_profiles()



def t_worker_args_use_effective_llm() -> None:
    """worker 拼的 options 与环境吃解析后的配置：model 非空才注入 --model，网关按生效值注入。"""
    _wipe_profiles()
    from loveless.runtime import worker

    # 角色、配置、config 默认三层全空：不注入 --model，由 claude 自己已有的配置决定上游
    bare = _role(name="bare", model="", effort="")
    eff_bare = settings.effective_llm(bare)
    assert eff_bare.model == "", eff_bare
    opts_bare = worker._build_options(bare, eff_bare, [], "", {}, "claude")
    assert opts_bare.model is None, opts_bare

    p = settings.create({"name": "主力", "model": "SYS-MODEL-9", "effort": "high",
                         "base_url": "https://sysgw.test", "auth_token": FAKE_TOKEN})
    assert p.is_default is True, "库里第一条必须自动成为默认"
    role = _role(name="dev", model="", effort="")
    opts = worker._build_options(role, settings.effective_llm(role), [], "", {}, "claude")
    assert opts.model == "SYS-MODEL-9", opts.model
    assert opts.effort == "high", opts.effort
    assert opts.permission_mode == "acceptEdits", opts.permission_mode
    env = runtime_env(settings.resolved_role(role), {"PATH": "/usr/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://sysgw.test", env
    assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, env

    # --resume 只在存过会话时带上；mcp / plugin 按存在性映射成 SDK 的对应选项。
    # config.ROOT 在 _isolate 里没被重绑：不套 _stub 的话文件会写进真实仓库根。
    with _stub(config, "ROOT", harness._TMP_ROOT):
        mcp_file = harness._TMP_ROOT / "mcp-test.json"
        mcp_file.write_text("{}", encoding="utf-8")
        plugin_dir = harness._TMP_ROOT / "plug-test"
        plugin_dir.mkdir(exist_ok=True)
        (plugin_dir / "keep.txt").write_text("", encoding="utf-8")
        ghost_dir = harness._TMP_ROOT / "plug-ghost"          # 目录不存在 → 不进 plugins
        opts2 = worker._build_options(role, settings.effective_llm(role), [], "sid-x", {},
                                      "claude")
        assert opts2.resume == "sid-x", opts2.resume
        bare_role = _role(name="bare2", model="", effort="", mcp_config="mcp-test.json",
                          plugin_dirs=["plug-test", "plug-ghost"])
        opts3 = worker._build_options(bare_role, settings.effective_llm(bare_role), [], "", {},
                                      "claude")
        assert opts3.resume is None, opts3.resume
        assert opts3.mcp_servers == str(mcp_file), opts3.mcp_servers
        assert opts3.strict_mcp_config is True, opts3.strict_mcp_config
        assert opts3.plugins == [{"type": "local", "path": str(plugin_dir)}], opts3.plugins
    _wipe_profiles()



async def t_worker_failure_masks_effective_secrets() -> None:
    """失败播报/turns.error 的脱敏名单必须含**生效**密钥：角色留空 + 配置密钥回显时不许漏原文。

    角色密钥留空时它的生效密钥来自所选的大模型配置（只存在库里，不在进程环境），
    mask_for(role, ...) 的名单盖不住它——变异：把名单改回 role-only，本条必 FAIL。
    """
    _wipe_profiles()
    from loveless.runtime import worker
    settings.create({"name": "网关", "base_url": "https://sysgw.test", "auth_token": FAKE_TOKEN})
    roles.save(_role(name="dev", model="", effort=""))        # 密钥留空 = 跟随配置
    bus.post(config.ROOM, "管理员", "开工", "msg", {"human": True})

    async def _noop_slot() -> None:
        return None

    async def _fake_error(*a, **k):
        return _fake_turn(payload={"type": "result", "is_error": True, "session_id": "s1",
                                   "result": f"upstream rejected credential {FAKE_TOKEN}"})
    with _stub(config, "RETRIES", 1), _stub(config, "MIN_CALL_INTERVAL", 0.0), \
         _stub(worker, "_wait_slot", _noop_slot), \
         _stub(worker, "_run_claude", _fake_error):
        res = await worker.run_turn(roles.load("dev"), config.ROOM, ["dev"], "测试")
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
