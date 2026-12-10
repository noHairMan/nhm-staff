"""api SSE 用例：帧格式与推流推进"""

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




def t_sse_stream_advances_without_repeating() -> None:
    """SSE 生成器内部循环此前零覆盖：seen 不推进就会把同一条消息无限重放。"""
    c = _client()
    frames: list[tuple[str, str]] = []
    with c.stream("GET", "/api/stream") as r:
        it = r.iter_lines()
        event = ""
        m1 = bus.post(config.ROOM, "管理员", "SSE 第一条", "msg", {"human": True})
        m2 = bus.post(config.ROOM, "dev", "SSE 第二条", "msg", {"chain": 1})
        for _ in range(200):
            line = next(it, None)
            if line is None:
                break
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                frames.append((event, line[len("data: "):]))
            if len([f for f in frames if f[0] == "msg"]) >= 2:
                break
        assert frames, "一帧都没收到"
        assert frames[0][0] == "hello", frames[0]
        hello = json.loads(frames[0][1])
        assert sorted(hello) == ["latest", "room"], hello
        msgs = [json.loads(d) for e, d in frames if e == "msg"]
        assert [x["id"] for x in msgs][:2] == [m1.id, m2.id], msgs
        assert sorted(msgs[0]) == ["body", "id", "kind", "meta", "room", "sender", "seq", "ts"]
