"""schemas 线协议：请求体与响应包络（线协议冻结件，一字不改；自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from .base import _Model
from .chat import Member, Message, Totals, Turn
from .group import Group, GroupBody, GroupPatch
from .role import RolePublic


class WorkFile(_Model):
    path: str
    size: int
    mtime: str


class SayBody(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    sender: str | None = None        # 缺省用 config.HUMAN_SENDER
    mentions: list[str] | None = None
    room: str | None = None          # 发到哪个组合（缺省 = 默认组合）


class Ok(_Model):
    """成功包裹：`ok` 恒为 true（失败走 HTTPException，不会带着 ok=false 回来）。"""

    ok: bool = True


class MessagesResponse(Ok):
    room: str
    messages: list[Message] = Field(default_factory=list)
    latest: str | None = None


class SayResponse(Ok):
    id: str
    mentions: list[str] = Field(default_factory=list)


class RolesResponse(Ok):
    roles: list[RolePublic] = Field(default_factory=list)


class RoleNameResponse(Ok):
    name: str


class GroupsResponse(Ok):
    groups: list[Group] = Field(default_factory=list)


class GroupNameResponse(Ok):
    name: str


class WakeResponse(Ok):
    id: str
    targets: list[str] = Field(default_factory=list)


class StatusResponse(Ok):
    room: str
    concurrency: int
    max_chain: int
    heartbeat_min: float
    turn_timeout: float
    work_dir: str
    running: list[Turn] = Field(default_factory=list)
    totals: Totals = Field(default_factory=Totals)
    supervisor_live: bool = False
    supervisor_age: float | None = None
    latest_seq: int = 0
    members: list[Member] = Field(default_factory=list)


class WorkdirResponse(Ok):
    root: str
    files: list[WorkFile] = Field(default_factory=list)
