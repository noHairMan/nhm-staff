"""models 层用例：字段↔列对齐、JsonList 容错解码"""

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



def t_llm_profile_fields_and_columns_stay_in_sync() -> None:
    """LLMProfile 的字段与 llm_profiles 表的列对齐：加字段漏加列当场咬人。

    LLMProfile 自带 id / name / is_default / updated，列集合就是字段集合，不再需要并集补课。
    """
    cols = set(models.LLMProfileRow.__table__.columns.keys())
    assert cols == set(schemas.LLMProfile.model_fields), cols



def t_hand_written_list_column_is_parsed() -> None:
    """列表字段存 JSON 文本；有人手工 UPDATE 成裸列表时也不能读崩。"""
    roles.save(_role(name="dev", allowed_tools=["Read"], plugin_dirs=[]))
    _forge_column_text("roles", "allowed_tools", "Read, Grep", "dev")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["Read", "Grep"]
    _forge_column_text("roles", "allowed_tools", "坏掉的 JSON", "dev")
    roles.reset_process_state()
    assert roles.get("dev").allowed_tools == ["坏掉的 JSON"]
