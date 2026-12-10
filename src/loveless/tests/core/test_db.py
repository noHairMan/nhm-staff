"""core/db 层用例：会话嵌套/只读拒写/事务回滚/迁移重建/引擎发布时机"""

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




def t_write_inside_read_session_is_refused() -> None:
    """只读会话里不许开写事务。旧版那种「查询中间顺手 tx() 各自提交」会悄悄丢数据。"""
    raised = False
    with db.ro():
        try:
            with db.tx():
                pass
        except RuntimeError:
            raised = True
    assert raised, "只读会话里竟然写进去了，提交归属就没人管了"



def t_nested_scope_reuses_the_same_session() -> None:
    """同一线程嵌套取会话必须复用同一个事务，否则「事务里再读一次」会另起连接。"""
    with db.tx() as outer:
        with db.tx() as inner:
            assert inner is outer, "写事务嵌套没有复用同一会话"
        with db.ro() as rd:
            assert rd is outer, "事务里的读辅助跑到了另一条连接上"
    with db.ro() as a, db.ro() as b:
        assert a is b



def t_tx_rolls_back_the_whole_transaction() -> None:
    """一个事务里多条语句：后面炸了，前面的写入也不能留下半个。"""
    roles.save(_role(name="dev"))
    try:
        with db.tx() as s:
            s.execute(sa_delete(models.RoleRow))
            raise RuntimeError("中途炸")
    except RuntimeError:
        pass
    assert _has_role("dev"), "回滚没生效，角色行被删掉了"



def t_version_mismatch_wipes_runtime_but_keeps_config() -> None:
    """结构版本对不上 = 清空重做：群聊记录可以整张丢，角色 / 大模型配置与 meta 记账一个都不许动。

    预发布阶段就这么定（见 db.REBUILD_TABLES 与 README）：不写保历史的原地迁移，
    改列就提一版 SCHEMA_VERSION。但配置不能跟着丢——那要重录网关密钥；
    meta 里的版本等记账也不能跟着丢。
    """
    weird = config.DATA_DIR / "weird.sqlite3"
    if weird.exists():
        weird.unlink()
    raw = sqlite3.connect(weird)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','9'),('keep_me','1');"
        "CREATE TABLE messages(junk TEXT);"                    # 根本不是本代码认的形状
        "INSERT INTO messages VALUES('不认识的老表');"
        "CREATE TABLE roles(name TEXT PRIMARY KEY, prompt TEXT NOT NULL DEFAULT '',"
        " auth_token TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL DEFAULT '');"
        "INSERT INTO roles(name,prompt,auth_token) VALUES('dev','老角色','" + FAKE_TOKEN + "');"
        # llm_profiles 预先放一行：版本对撞重建后这行必须原样还在——配置表进了 REBUILD_TABLES
        # 这条断言就会咬（变异：把 llm_profiles 加进重建清单，本条 FAIL）
        "CREATE TABLE llm_profiles(id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',"
        " is_default INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '',"
        " effort TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',"
        " auth_token TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',"
        " updated TEXT NOT NULL DEFAULT '');"
        "INSERT INTO llm_profiles(id,name,is_default,model,effort,base_url,auth_token,api_key,updated)"
        " VALUES(1,'KEEP-NAME',1,'SYS-KEEP-7','high','https://keep.test','"
        + FAKE_TOKEN + "','KEY-KEEP-9','t0');")
    raw.commit()
    raw.close()

    assert "llm_profiles" not in db.REBUILD_TABLES, "配置表进了重建清单，版本对撞会抹掉网关密钥"
    with swap_db(weird):
        assert {"messages", "cursors", "turns", "queue_state"} <= _tables(), _tables()
        assert "llm_profiles" in _tables(), "大模型配置表没随迁移建出来"
        assert _columns_of("messages") == {"seq", "id", "room", "sender", "kind", "body", "meta", "ts"}
        assert _row_count(models.MessageRow) == 0, "认不出来的消息结构只能重建，别硬读"
        assert bus.meta_get("keep_me") == "1", "meta 被重建掉了，记账不该随版本对撞陪葬"
        assert roles.load("dev").auth_token == FAKE_TOKEN, "重建把角色密钥抹了"
        p = settings.get(1)
        assert p is not None, "llm_profiles 里预置的那行被重建掉了"
        assert (p.name, p.is_default) == ("KEEP-NAME", True), p
        assert (p.model, p.effort) == ("SYS-KEEP-7", "high"), p
        assert (p.base_url, p.auth_token, p.api_key) == \
            ("https://keep.test", FAKE_TOKEN, "KEY-KEEP-9"), p
        assert p.updated == "t0", p.updated
        assert settings.default_profile().id == 1, "预置行是唯一配置，默认就该是它"
        assert bus.meta_get("schema_version") == models.SCHEMA_VERSION
        assert bus.post("main", "dev", "重建后照样能写").seq == 1



def t_failed_migration_does_not_leave_a_broken_engine() -> None:
    """迁移抛错时不能把引擎交出去：否则进程会带着没建好的表一直跑，且再也不重试。

    形状：cursors 缺主键列 who（主键补不了，必须报错）。报错要指名道姓，
    否则运维只看到一句「no such column」；修好之后同一个进程还得能正常开库。
    """
    import sqlite3

    f = config.DATA_DIR / "broken.sqlite3"
    if f.exists():
        f.unlink()
    raw = sqlite3.connect(f)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','3');"
        "CREATE TABLE cursors(room TEXT PRIMARY KEY);")   # 缺 who（主键）与 last_id
    raw.commit()
    raw.close()

    with swap_db(f):
        try:
            db.engine()
        except RuntimeError as e:
            msg = str(e)
        else:
            raise AssertionError("补不上的列被静默跳过了，第一次写库才会炸")
        assert "cursors.who" in msg, msg
        assert db._engine is None, "迁移失败的引擎被留下了，进程之后会一直用这个坏引擎"

        with sqlite3.connect(f) as fix:
            fix.execute("DROP TABLE cursors")
        db.engine()                              # 修好后同一个进程必须能重试
        assert "cursors" in _tables(), _tables()
        bus.set_cursor("main", "dev", "x1")
        assert bus.get_cursor("main", "dev") == "x1"



def t_missing_indexes_are_backfilled_on_an_existing_table() -> None:
    """老库上「表在、索引不在」也要补：create_all 只会整张表跳过。"""
    import sqlite3

    f = config.DATA_DIR / "noidx.sqlite3"
    if f.exists():
        f.unlink()
    raw = sqlite3.connect(f)
    raw.executescript(
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta(key,value) VALUES('schema_version','3');"
        "CREATE TABLE turns(id TEXT PRIMARY KEY, room TEXT NOT NULL, who TEXT NOT NULL,"
        " state TEXT NOT NULL DEFAULT 'running', trigger TEXT NOT NULL DEFAULT '',"
        " session_id TEXT NOT NULL DEFAULT '', cost_usd REAL NOT NULL DEFAULT 0,"
        " error TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT '',"
        " ended_at TEXT NOT NULL DEFAULT '');")
    raw.commit()
    raw.close()

    with swap_db(f):
        got = _indexes_of("turns")
        assert {"ix_turns_state", "ix_turns_started"} <= got, got



def t_read_session_discards_and_reports_writes() -> None:
    """只读会话里写库必须当场抛错，而不是退出时静默丢掉（旧版那种悄悄提交更坏）。"""
    raised = False
    try:
        with db.ro() as s:
            s.add(models.MetaRow(key="偷写", value="x"))
    except RuntimeError:
        raised = True
    assert raised, "只读会话的写入既没报错也没拦住——这行数据就这么没了"
    assert bus.meta_get("偷写", "") == "", "报错了还把数据落进去了，契约两头都不算"
