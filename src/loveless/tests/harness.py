"""公共夹具（M10 自 selftest.py 逐字搬出）：隔离/打桩/环境/假轮次结果/TestClient/
库层探针帮手/换库 swap_db/TS 接口解析。用例树按被测对象镜像源码树，夹具只此一份；
_TMP_ROOT 由 _isolate 在 runner 开局重绑——测试里要读它请走 harness._TMP_ROOT。"""

from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, inspect as sa_inspect, select, text

from loveless import config, models
from loveless.core import db
from loveless.services import groups as groups_svc, roles, room as bus

_TMP_ROOT = Path(".")

# 假密钥一律 ≥8 位：masking.MIN_SECRET_LEN 以下不打码，短串会让脱敏断言假绿。
FAKE_TOKEN = "tok-FAKE-0123456789"
FAKE_KEY = "sk-ant-FAKEKEY-9876543210"
FAKE_URL_USER = "svc-user"
FAKE_URL_PW = "pw-FROB-99999"
GW = "https://gw.test"

# 探针出口的进程级变量名：本机 .env 里躺着全局 ANTHROPIC_*，不掐掉就没法测「没配密钥」。
_GATEWAY_VARS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")



def _isolate(tmp: Path) -> None:
    """把 config 里的路径全部指到临时目录，并把连接与缓存丢掉。

    模块属性是调用时读的，所以改得动；但 room._conn 和 roles 的进程缓存是在此之前
    就可能已经建好的——不重连，这条命令会直接把测试数据写进真实的 .loveless/。
    """
    global _TMP_ROOT
    _TMP_ROOT = tmp
    config.DATA_DIR = tmp / "state"
    config.MEMORY_DIR = config.DATA_DIR / "memories"
    config.LOG_DIR = config.DATA_DIR / "logs"
    config.DB_PATH = config.DATA_DIR / "bus.sqlite3"
    config.WORK_DIR = tmp / "work"
    bus.reconnect()
    roles.reset_process_state()



@contextmanager
def _stub(obj, name, value):
    """临时替换一个属性/接缝，用完必还——漏还会让后面的用例被上一轮的桩带着走。"""
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)



@contextmanager
def _env(**kw):
    """临时改 os.environ（值为 None 表示删掉这个键）。

    runtime_env 默认继承进程环境，探针吃的就是它：不隔离本机 .env，
    「没配密钥」这类断言会随着开发机上有没有 ANTHROPIC_AUTH_TOKEN 而随机变色。
    """
    old = {k: os.environ.get(k) for k in kw}
    try:
        for k, v in kw.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v



@contextmanager
def swap_db(path: Path):
    """把库整个换到另一个文件跑一段，跑完按原 finally 序切回来（三处换库 dance 的收敛）。

    序逐字等价：存旧 DB_PATH → 换新 → reconnect → reset_process_state → 执行 →
    还旧 DB_PATH → reconnect → reset_process_state。
    t_version_mismatch / t_failed_migration / t_missing_indexes 三处共用。
    """
    saved = config.DB_PATH
    config.DB_PATH = path
    db.reconnect()
    roles.reset_process_state()
    try:
        yield
    finally:
        config.DB_PATH = saved
        db.reconnect()
        roles.reset_process_state()



def _has_role(name: str) -> bool:
    with db.ro() as s:
        return s.get(models.RoleRow, name) is not None



def _row_count(model) -> int:
    with db.ro() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)



def _tables() -> set[str]:
    return set(sa_inspect(db.engine()).get_table_names())



def _columns_of(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {c["name"] for c in sa_inspect(db.engine()).get_columns(table)}



def _drop_meta(key: str) -> None:
    with db.tx() as s:
        s.execute(sa_delete(models.MetaRow).where(models.MetaRow.key == key))



def _wipe_roles() -> None:
    with db.tx() as s:
        s.execute(sa_delete(models.RoleRow))



def _wipe_runtime() -> None:
    """清掉群聊/水位/轮次/队列状态 + 调度器心跳：用例之间必须互不污染。

    meta 里的 schema_version / roles_version 故意留着——它们正是
    「结构版本守恒」「缓存按版本号失效」这些用例的依据。
    """
    with db.tx() as s:
        for model in (models.MessageRow, models.CursorRow, models.TurnRow, models.QueueStateRow):
            s.execute(sa_delete(model))
        s.execute(sa_delete(models.MetaRow).where(models.MetaRow.key == "supervisor_beat"))



def _forge_legacy_roles_table() -> None:
    """造一张只有一列 name 的老 roles 表，并塞一行存量数据（迁移必须保住它）。"""
    with db.tx() as s:
        s.execute(sa_delete(models.RoleRow))
        s.execute(text("DROP TABLE roles"))
        s.execute(text("CREATE TABLE roles(name TEXT PRIMARY KEY)"))
        s.execute(text("INSERT INTO roles(name) VALUES('legacy')"))



def _indexes_of(table: str) -> set[str]:
    if table not in _tables():
        return set()
    return {ix["name"] for ix in sa_inspect(db.engine()).get_indexes(table)}



def _raw_update(table: str, column: str, value: str, pk_col: str, pk_val: str) -> None:
    """绕过映射写任意一列：用来造库里历史上可能存在的脏值（手工 UPDATE / 备份回灌）。"""
    with db.tx() as s:
        s.execute(text(f"UPDATE {table} SET {column} = :v WHERE {pk_col} = :k"),
                  {"v": value, "k": pk_val})



def _forge_column_text(table: str, column: str, value: str, name: str) -> None:
    """绕过映射直接写一个列值：模拟有人用 sqlite 命令行改了库。"""
    with db.tx() as s:
        s.execute(text(f"UPDATE {table} SET {column} = :v WHERE name = :n"),
                  {"v": value, "n": name})



def _no_global_gateway():
    """清空三个 ANTHROPIC_* 全局值：用例只吃角色自己填的那份。"""
    return _env(**{k: None for k in _GATEWAY_VARS})



def _wipe_profiles() -> None:
    """清空 llm_profiles：配置用例之间必须互不污染（多行表，不再只有一行）。"""
    with db.tx() as s:
        s.execute(sa_delete(models.LLMProfileRow))



def _wipe_groups() -> None:
    """清空 groups：组合用例之间必须互不污染（多组合改造的配置表）。"""
    with db.tx() as s:
        s.execute(sa_delete(models.GroupRow))



def _group(name: str = "main", members: list[str] | tuple = (), note: str = ""):
    """造一个组合（默认收编空名单）：多数用例只要「这个房间存在 + 这些人在里面」。"""
    return groups_svc.create(name, members=list(members), note=note)



def _client():
    """跑在临时库上的 TestClient：自检的 config 已被 _isolate 指到临时目录。"""
    from fastapi.testclient import TestClient

    from loveless import api as api_mod
    return TestClient(api_mod.create_app())



def _role(**kw):
    base = dict(name="dev", prompt="你是开发。", model="Fast", effort="medium",
                permission_mode="acceptEdits", wake_on="@me", auto_start=True)
    base.update(kw)
    return roles.Role(**base)



def _stub_post(**cases):
    """造一个假 _post：按 (状态码, 文本) 或异常返回，顺便记下每次调用的参数。"""
    calls = []
    mode = cases.get("_raise")
    ret = (cases.get("status", 200), cases.get("text", ""))

    def fake(url, headers, body, timeout):
        calls.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        if mode is not None:
            raise mode
        return ret

    fake.calls = calls                                   # type: ignore[attr-defined]
    return fake



def _probe_role(**kw):
    """一个填好网关三件套的候选角色（不落库，探针本来就不许写库）。"""
    kw.setdefault("base_url", GW)
    kw.setdefault("auth_token", FAKE_TOKEN)
    return _role(**kw)



@contextmanager
def _no_throttle():
    """关掉重试与全局节流：不关掉的话失败路径要 sleep 十几秒才测得完。

    必须是「每次 with 都新建一组 _stub」——同一个 context manager 对象复用第二次就废了。
    """
    with _stub(config, "RETRIES", 1), _stub(config, "RETRY_BASE", 0),             _stub(config, "MIN_CALL_INTERVAL", 0):
        yield



def _fake_turn(payload=None, *, raw="", returncode=0, stderr=""):
    """造一个假的 _run_claude 结果：run_turn 只吃 CompletedTurn 的四样。

    _fake_proc 的条件判断逐字搬来：payload=None 绝不许吐出字符串 "null"——
    money-contract 的假货靠空 stdout 落进解析失败的文案。
    """
    from loveless.runtime import worker

    out = raw if raw else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
    return worker.CompletedTurn(stdout=out, stderr=stderr, returncode=returncode, data=payload)



def _drain(sup):
    """把待跑队列掏成 [(who, chain), ...]，不动线程池。"""
    out = []
    while True:
        try:
            who, _trigger, chain = sup.pending.get_nowait()
        except Exception:
            return out
        out.append((who, chain))



def _ts_interfaces(text: str) -> dict[str, list[str]]:
    """粗解析 `export interface X { field: T }`：只要字段名，嵌套的内联对象算一个字段。"""
    out: dict[str, list[str]] = {}
    cur = None
    depth = 0
    for raw in text.splitlines():
        line = raw.strip()
        if cur is None:
            m = re.match(r"^export interface (\w+)\s*\{", line)
            if m:
                cur = m.group(1)
                out[cur] = []
                depth = line.count("{") - line.count("}")
            continue
        depth += line.count("{") - line.count("}")
        fm = re.match(r"^(\w+)\??\s*[?:]", line)
        if fm and depth >= 1:
            out[cur].append(fm.group(1))
        if depth <= 0:
            cur = None
    return out



def _reset_state() -> None:
    """每条用例前清场：记忆删文件，角色/组合删表行，并让缓存失效。"""
    config.ensure_dirs()
    for d in (config.MEMORY_DIR, config.WORK_DIR):
        if not d.is_dir():
            continue
        for f in d.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()
    roles.reset_process_state()
    roles.list_names()                      # 头一条用例前表可能还不存在，先让它建出来
    _wipe_roles()
    _wipe_groups()
    _wipe_runtime()
    bus.meta_bump(roles._VERSION_KEY)       # 缓存版本号照样推进，和 reset 一起双保险
