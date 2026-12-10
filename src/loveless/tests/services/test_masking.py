"""services.masking 用例：网关地址清洗与密钥脱敏原语"""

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




def t_clean_base_url_rules() -> None:
    assert masking.clean_base_url("") == "", "空串是合法值（= 不注入），不能报错"
    assert masking.clean_base_url("  https://gw.test/  ") == "https://gw.test"
    assert masking.clean_base_url("http://127.0.0.1:8787/v1//") == "http://127.0.0.1:8787/v1"
    for bad in ("gw.example.com", "ftp://x", "https://gw test", "//gw.test"):
        try:
            masking.clean_base_url(bad)
        except ValueError:
            continue
        raise AssertionError(f"非法网关地址 {bad!r} 没被拦住")



def t_base_url_rejects_credentials_in_url() -> None:
    """`https://密钥@网关` 是把凭据藏进一个不受"不出库/不出接口"约束的字段，唯一入口必须拒收。

    它同时还是 urllib 的炸弹：netloc 里多出来的 @ 会让 Request 把它当端口号解析，
    报 InvalidURL: nonnumeric port，密钥原文还会顺着异常文本回显到前端。
    """
    from loveless.services import masking, roles as R
    for bad in ("https://sk-ABCDEF123456@gw.test", "https://svc:pw-FROB-9@gw.test",
                "http://key@127.0.0.1:4443"):
        try:
            masking.clean_base_url(bad)
        except ValueError as e:
            assert "auth_token" in str(e), str(e)
        else:
            raise AssertionError(f"带 userinfo 的 base_url 没被拦住：{bad}")
    assert masking.clean_base_url("https://gw.test:4443/") == "https://gw.test:4443"
    try:
        R.merge_update(_role(name="dev"), {"base_url": "https://tok-SECRET-99999@gw.test"})
    except ValueError:
        pass
    else:
        raise AssertionError("merge_update 把带密钥的 URL 放进了角色")



def t_mask_secrets_table() -> None:
    """脱敏原语的期望值逐个钉死：worker 的失败播报、turns.error、CLI 输出都靠它。"""
    from loveless.services import masking as R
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
