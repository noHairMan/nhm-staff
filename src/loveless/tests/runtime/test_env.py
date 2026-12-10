"""runtime.env 用例：ANTHROPIC_* 注入契约"""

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




def t_runtime_env_overrides_only_filled_fields() -> None:
    """留空 = 不覆盖：应用不去解释 ANTHROPIC_*，只把角色自己填的写进去。"""
    base = {"ANTHROPIC_BASE_URL": "https://global.test", "ANTHROPIC_AUTH_TOKEN": "global-token",
            "PATH": "/usr/bin", "NO_COLOR": "1"}
    full = runtime_env(_role(base_url=GW, auth_token=FAKE_TOKEN, api_key=FAKE_KEY), base)
    assert full["ANTHROPIC_BASE_URL"] == GW, full
    assert full["ANTHROPIC_AUTH_TOKEN"] == FAKE_TOKEN, full
    assert full["ANTHROPIC_API_KEY"] == FAKE_KEY, full
    assert full["PATH"] == "/usr/bin" and full["NO_COLOR"] == "1", "没填的键要被原样透传"
    assert base["ANTHROPIC_AUTH_TOKEN"] == "global-token", "runtime_env 改的是副本，不是入参"
    plain = runtime_env(_role(name="plain"), base)
    assert plain["ANTHROPIC_BASE_URL"] == "https://global.test", "空字段不该把全局值抹掉"
    assert "ANTHROPIC_API_KEY" not in plain, "没配的密钥根本不该出现在环境里"
