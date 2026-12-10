"""组合端点：列表 / 新建 / 改成员与说明 / 删除。（多组合改造新增）

组合是房间级资源：新建/更新会在**该组合自己的房间**里播报一条 sys（让之后翻
历史的人看得到成员何时变动）；删除不播报——房间随组合一起从花名册消失，没处可播。
"""

from __future__ import annotations

from fastapi import HTTPException

from ..core import LovelessRouter
from ..schemas import GroupBody, GroupNameResponse, GroupPatch, GroupsResponse
from ..services import broadcast, groups

router = LovelessRouter()


@router.get("/api/groups", response_model=GroupsResponse)
def list_groups() -> GroupsResponse:
    return GroupsResponse(groups=groups.list_all())


@router.post("/api/groups", response_model=GroupNameResponse)
def create_group(body: GroupBody) -> GroupNameResponse:
    # 非法名/重名在服务层源头抛 LovelessBadRequest，全局漏斗折 400 + 中文整句
    g = groups.create(body.name, members=body.members, note=body.note or "")
    broadcast.group_created(g)
    return GroupNameResponse(name=g.name)


@router.put("/api/groups/{name}", response_model=GroupNameResponse)
def put_group(name: str, body: GroupPatch) -> GroupNameResponse:
    # 不存在的组合：服务层抛 LovelessNotFound → 404（与 DELETE 同形状）
    g = groups.update(name, body.model_dump())
    broadcast.group_updated(g)
    return GroupNameResponse(name=g.name)


@router.delete("/api/groups/{name}", response_model=GroupNameResponse)
def del_group(name: str) -> GroupNameResponse:
    if not groups.delete(name):
        raise HTTPException(404, "no such group")
    return GroupNameResponse(name=name)
