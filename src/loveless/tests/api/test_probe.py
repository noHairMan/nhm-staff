"""api 探针端点用例：workdir 树/忙回包/类型错误不外泄"""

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




def t_api_probe_and_workdir_shapes() -> None:
    from loveless import api as api_mod
    from loveless.services import probing as probe_mod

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

    busy = probe_mod.probe_failure(roles.Role(name="dev"), "已经在跑")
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



def t_api_probe_keeps_type_errors_out_of_the_way() -> None:
    """探针端点的历史契约是「结论永远 200 + 结构化体」，只有非法网关地址才回 400。"""
    from loveless.services import probing as probe_mod
    c = _client()
    with _no_global_gateway(), _stub(probe_mod, "_post", _stub_post(status=401, text="{}")):
        r = c.post("/api/roles/probe", json={"base_url": GW, "auth_token": FAKE_TOKEN})
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["stage"] == "auth", r.text
    bad = c.post("/api/roles/probe", json={"base_url": f"https://{FAKE_TOKEN}@gw.test"})
    assert bad.status_code == 400, bad.text          # 网关地址非法：沿用历史 400
    assert "auth_token" in bad.json()["detail"]
