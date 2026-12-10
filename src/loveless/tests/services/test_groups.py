"""services.groups 用例：CRUD/文法/默认组合兜底/角色引用级联"""

from __future__ import annotations

from loveless import config, models
from loveless.core import LovelessBadRequest, LovelessNotFound
from loveless.services import groups, roles
from loveless.tests.harness import _role, _row_count



def t_groups_crud_and_name_grammar() -> None:
    """组合名文法与角色同一条正则；成员表整表覆盖、去空白去重、文法外的名字不进库。"""
    g = groups.create("小分队", members=["dev", " dev ", "dev", "bad name", "qa"])
    assert g.members == ["dev", "qa"], g.members          # 去重去空白；"bad name" 文法不过被剪
    assert groups.exists("小分队") and not groups.exists("没这个")

    try:
        groups.create("小分队")
        raise AssertionError("重名不该建出来")
    except LovelessBadRequest as e:
        assert "已有名为" in str(e)
    try:
        groups.create("bad name!")
        raise AssertionError("非法名不该建出来")
    except LovelessBadRequest as e:
        assert "组合名只能用" in str(e)

    u = groups.update("小分队", {"members": ["dev"], "note": "竖切优先"})
    assert (u.members, u.note) == (["dev"], "竖切优先")
    assert u.updated, "updated 要有戳"
    try:
        groups.update("没这个", {"members": ["dev"]})
        raise AssertionError("改不存在的组合不该静默成功")
    except LovelessNotFound as e:
        assert "没有名为" in str(e)

    assert groups.delete("小分队") is True
    assert groups.delete("小分队") is False and groups.delete("bad name") is False
    assert _row_count(models.GroupRow) == 0
    # update 只动传了的键：note=None 不碰原值（PATCH 三态与 RolePatch 同口径）
    groups.create("g", members=["dev"], note="原话")
    groups.update("g", {"note": None})
    assert groups.load("g").note == "原话"



def t_groups_default_room_provisioned_once() -> None:
    """空表兜底：默认组合名 = config.ROOM，收编现有全部角色——老库升级零感知连续。"""
    roles.save(_role(name="dev"))
    roles.save(_role(name="qa"))
    groups.ensure_default()
    g = groups.load(config.ROOM)
    assert g is not None and sorted(g.members) == ["dev", "qa"], g
    # 幂等：表非空就一个字节不动（自己删掉默认组合也不复活——「只兜空表」语义）
    groups.update(config.ROOM, {"members": ["dev"]})
    groups.ensure_default()
    assert groups.members_of(config.ROOM) == ["dev"]
    groups.delete(config.ROOM)
    groups.create("别的组合")
    groups.ensure_default()
    assert not groups.exists(config.ROOM), "非空表不该再被塞默认组合"
    # 全新库（角色表也空）：也要有一个入口组合，成员为空
    from loveless.tests.harness import _wipe_roles
    _wipe_roles()
    roles.reset_process_state()
    for name in groups.list_names():
        groups.delete(name)
    groups.ensure_default()
    assert groups.members_of(config.ROOM) == [] and groups.exists(config.ROOM)
    # default_room 三档：config.ROOM 在列 → 它；否则名字序第一个；全空 → config.ROOM
    assert groups.default_room() == config.ROOM
    groups.delete(config.ROOM)              # 默认组合不在列了 → 名字序第一个顶上
    groups.create("aaa")
    assert groups.default_room() == "aaa"
    groups.delete("aaa")
    assert groups.default_room() == config.ROOM   # 一个组合都没有 → 兼容回退



def t_groups_role_references_and_cascade() -> None:
    """角色是可复用资源：一个名字进多个组合；删角色时引用逐组合摘除、悬空名零行为。"""
    roles.save(_role(name="dev"))
    roles.save(_role(name="qa"))
    groups.create("g1", members=["dev", "qa"])
    groups.create("g2", members=["dev"])
    assert sorted(groups.rooms_of_role("dev")) == ["g1", "g2"]
    assert groups.rooms_of_role("qa") == ["g1"]
    assert groups.rooms_of_role("没人") == []

    # 悬空引用在 effective_roster 被滤掉：组合里可以躺着还没建的角色名
    groups.create("g3", members=["dev", "还没建的角色"])
    reg = roles.registry()
    assert groups.effective_roster("g3", reg) == ["dev"]
    assert groups.effective_roster("不存在的组合") == []

    # 级联：删 qa 后 g1 的名单只剩 dev，g2 不动；组合本身留在原地
    roles.delete("qa")
    assert groups.remove_role_everywhere("qa") == 1
    assert groups.members_of("g1") == ["dev"] and groups.members_of("g2") == ["dev"]
    assert groups.remove_role_everywhere("qa") == 0, "摘两次不该报数"
