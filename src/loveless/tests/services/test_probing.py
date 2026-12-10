"""services.probing 用例：探针判定表/请求形状/网络分期/脱敏"""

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




def t_probe_quick_verdicts() -> None:
    """判定表逐格硬编码：状态码 → (ok, stage, status)。429 是通的，不是失败。"""
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
    assert probe._NoRedirect().redirect_request(
        None, None, 303, "See Other", None, "https://evil.test/x") is None, "重定向处理器没关掉"
    exc = urllib.error.HTTPError(GW + "/v1/messages", 303, "See Other",
                                 {"Location": "https://evil.test/x"}, None)
    with _no_global_gateway(), _stub(probe, "_post", _stub_post(_raise=exc)):
        res = probe.probe(_probe_role())
    assert (res["ok"], res["stage"], res["status"]) == (False, "http", 303), res
    assert "重定向" in res["detail"], res["detail"]
    assert FAKE_TOKEN not in json.dumps(res, ensure_ascii=False), res



def t_probe_rejects_bad_base_url() -> None:
    """候选角色的 base_url 是用户刚敲的原文：非法协议要判 invalid，不能拿去拼 URL。"""
    from loveless.services import probing as probe
    stub = _stub_post(status=200, text="{}")
    with _no_global_gateway(), _stub(probe, "_post", stub):
        res = probe.probe(_role(name="dev", base_url="gw.example.com", auth_token=FAKE_TOKEN))
    assert (res["ok"], res["stage"]) == (False, "invalid"), res
    assert "网关地址不合法" in res["detail"], res["detail"]
    assert stub.calls == []



def t_probe_network_stages() -> None:
    """网络层异常 → stage。只发契约里那几个取值，前端才敢穷举。"""
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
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
    from loveless.services import memory
    from loveless.services import probing as probe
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
    from loveless.services import probing as probe
    assert probe._post.__module__ == "loveless.services.probing", "_post 还是上一轮的桩"



def t_probe_uses_profile_gateway() -> None:
    """角色留空网关时探针测的是所选配置：请求打到配置网关、带上配置密钥与模型。"""
    _wipe_profiles()
    from loveless.services import probing as probe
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
    env = runtime_env(settings.resolved_role(_role(name="dev", model="", effort="")),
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
