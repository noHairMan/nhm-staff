"""组合域：组合 = 一条命名群聊（组合名即房间名 room）+ 一份成员名单。

角色与组合解耦：角色住在 roles 表，组合只存角色名的**引用**列表，同一角色可以进
任意多个组合（复用，不再每组建一遍）。本模块是这个领域的唯一事实源：名字文法、
读写仓储、默认组合兜底、角色引用的级联清理都在这里，api / cli / supervisor /
前端一律复用，别再各自抄一份。

与 room 的关系：组合名就是 messages/cursors/turns/queue_state 里的 room 值——
那四张运行表从第一天起就带 room 列，多组合在存储层不需要任何迁移。
ensure_default() 兜底：组合表为空时建一个以 config.ROOM 命名的组合、收编现有全部
角色——老库升级后行为与单房间时代完全连续，全新库也有一个开箱即用的入口组合。

成员允许悬空（先建组合后建角色合法；删角色时由 roles 域的调用方负责调
remove_role_everywhere 摘引用——roles 不反手依赖 groups，依赖边只朝一个方向）：
一切取用都按「成员 ∩ 现存角色」过滤（见 effective_roster），悬空名零行为。
本模块不依赖 room（纯存取 + 花名册逻辑）；往房间播报是 broadcast/api 的事。

白名单边：groups → roles。
"""

from __future__ import annotations

import re

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .. import config
from ..core import db, LovelessBadRequest, LovelessNotFound
from ..models import GroupRow, RoleRow
from ..schemas import Group
from . import roles

# 组合名文法与角色名同一条正则：两者都会变成 room 值与提示词里的名字，文法必须一致。
# 本模块是组合侧的唯一事实源，api/cli 一律复用，不要再抄一份。
_NAME_OK = re.compile(r"^[\w一-鿿][\w一-鿿\-]{0,31}$")


def name_ok(name: str) -> bool:
    return bool(_NAME_OK.match(name or ""))


def _clean_members(members: list[str] | None) -> list[str]:
    """成员名单的唯一清洗口径：去空白、去重、文法外的名字不进库，顺序按传入保留。
    create 与 update 都走这一处——api 层不做第二遍（校验规则只写一次）。"""
    out: list[str] = []
    for m in members or []:
        name = str(m or "").strip()
        if name and name not in out and name_ok(name):
            out.append(name)
    return out


def effective_roster(room: str, reg: dict | None = None) -> list[str]:
    """这个组合里**真实能上岗**的成员：组合成员 ∩ 现存角色，保持组合内顺序。

    调度器、播报、状态页一律用这份名单——悬空引用（角色已删、或还没建）在这里
    被滤掉，调用方不需要各自再判一遍角色存不存在。reg 传 registry() 复用缓存。
    """
    r = reg if reg is not None else roles.registry()
    return [n for n in members_of(room) if n in r]


# ---------------------------------------------------------------- 仓储（ORM）


def load(name: str) -> Group | None:
    if not name_ok(name):
        return None
    with db.ro() as s:
        row = s.get(GroupRow, name)
        return row.to_group() if row is not None else None


def exists(name: str) -> bool:
    return load(name) is not None


def list_all() -> list[Group]:
    """全部组合（按名字排序）。表很小（个位数行），不做缓存——调度器每秒 sync
    一次只花一次全表扫，换缓存失效协议不值。"""
    with db.ro() as s:
        return [r.to_group() for r in s.scalars(select(GroupRow).order_by(GroupRow.name)).all()]


def list_names() -> list[str]:
    return [g.name for g in list_all()]


def members_of(room: str) -> list[str]:
    """组合的原始成员名单（含悬空引用）；组合不存在/名字不合法给空表。"""
    g = load(room)
    return g.members if g is not None else []


def default_room() -> str:
    """缺省房间：优先 config.ROOM 那个组合，其次名字序第一个，一个组合都没有时
    退回 config.ROOM（单房间时代的兼容口径——旧测试与 CLI 不建组合也要能跑）。"""
    names = list_names()
    if config.ROOM in names:
        return config.ROOM
    return names[0] if names else config.ROOM


def create(name: str, members: list[str] | None = None, note: str = "") -> Group:
    """建组合。非法名/重名抛 LovelessBadRequest（全局漏斗折 400 + 中文整句）。
    成员名单过一遍文法清洗：拼错的名字不许进库（悬空留给「角色后建」场景）。"""
    name = (name or "").strip()
    if not name_ok(name):
        raise LovelessBadRequest("组合名只能用中英文/数字/-/_（1~32 字）")
    with db.tx() as s:
        if s.get(GroupRow, name) is not None:
            raise LovelessBadRequest(f"已有名为 {name} 的组合")
        row = GroupRow(name=name, members=_clean_members(members),
                       note=note or "", updated=db.now_iso())
        s.add(row)
    return load(name)


def update(name: str, patch: dict) -> Group:
    """改成员/说明（members 整表覆盖）。组合不存在抛 LovelessNotFound（漏斗折 404，
    与 DELETE 的「没有这个资源」同形状；服务层源头抛，api 层零分叉）。
    """
    with db.tx() as s:
        row = s.get(GroupRow, name)
        if row is None:
            raise LovelessNotFound(f"没有名为 {name} 的组合")
        if patch.get("members") is not None:
            row.members = _clean_members(patch["members"])
        if patch.get("note") is not None:
            row.note = str(patch["note"])
        row.updated = db.now_iso()
    return load(name)


def delete(name: str) -> bool:
    """删组合。群聊历史不动（messages 按 room 留档），同名重建也接得回来。"""
    if not name_ok(name):
        return False
    with db.tx() as s:
        hit = s.execute(sa_delete(GroupRow).where(GroupRow.name == name)).rowcount
    return bool(hit)


def rooms_of_role(name: str) -> list[str]:
    """哪些组合收编了这个角色（播报按房间群发时用）。"""
    return [g.name for g in list_all() if name in g.members]


def remove_role_everywhere(name: str) -> int:
    """角色被删后摘掉它在各组合里的引用，返回动了几个组合。

    逐行改写 members 列（JsonList 整列覆盖）；一个语句读改写会有并发丢改的顾虑，
    但组合成员是低频人工操作，跨进程竞窗可以忽略——不为此上版本号协议。
    """
    hit = 0
    for g in list_all():
        if name not in g.members:
            continue
        update(g.name, {"members": [m for m in g.members if m != name]})
        hit += 1
    return hit


def ensure_default() -> None:
    """组合表为空时建默认组合（config.ROOM，收编现有全部角色）。

    老库升级的连续性就在这一步：默认组合名 = 旧的单房间名，历史消息全部落在
    它名下。幂等：非空表一个字节都不动。两个进程（api 与 supervisor）同时首启
    会撞同一个主键，on_conflict_do_nothing 让后到者安静退场。
    """
    with db.tx() as s:
        empty = s.scalar(select(GroupRow.name).limit(1)) is None
        if not empty:
            return
        roster = list(s.scalars(select(RoleRow.name)).all())
        stmt = sqlite_insert(GroupRow).values(
            name=config.ROOM, members=list(roster), note="默认组合（升级/首启自动创建）",
            updated=db.now_iso())
        s.execute(stmt.on_conflict_do_nothing(index_elements=["name"]))
