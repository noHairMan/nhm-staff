"""schemas 组合记录与补丁：组合 = 命名房间 + 可复用角色的成员名单。（多组合改造）

一个组合就是一条独立的群聊：组合名即 messages/cursors/turns/queue_state 里的 room 值。
成员是**角色名的引用**而不是拷贝——同一角色可以进任意多个组合（复用），角色自己的
配置永远只有 roles 表里那一份。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from .base import _Model


class Group(_Model):
    """一个组合的完整视图（无密钥，可直接出接口）。

    组合名不可改：它是房间名，改名等于把历史消息整个丢进没人找得到的房间。
    成员名允许暂时悬空（先建组合后建角色、角色被删未及级联）：一切取用
    （调度/播报/状态页）都按「成员 ∩ 现存角色」过滤，悬空名不产生任何行为。
    """

    name: str
    members: list[str] = Field(default_factory=list)
    note: str = ""
    updated: str = ""


class GroupPatch(BaseModel):
    """PUT /api/groups/{name} 的请求体。

    members 是**整表覆盖**（以这次传的名单为准），不是增删语义——前端勾选框整组
    提交最直白，也避免增量语义下并发编辑悄悄叠加成员。不传 = 保持原值（PATCH 三态
    与 RolePatch 同一口径）。清洗（去空白/去重/文法外不进库）住在 services.groups
    的 _clean_members，这里是唯一的清洗口径，pydantic 不再抄一份。
    """

    members: list[str] | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=500)


class GroupBody(BaseModel):
    """POST /api/groups 的请求体：name 必填（文法在服务层校验，报错走全局漏斗 400）。"""

    name: str = Field(min_length=1, max_length=32)
    members: list[str] | None = None
    note: str | None = Field(default=None, max_length=500)
