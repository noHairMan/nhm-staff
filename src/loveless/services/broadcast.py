"""系统播报文案的唯一出口：系统消息的组合函数（文案逐字保留）。

角色包 PUT/DELETE、配置新建/更新/删除/切默认、组合新建/改成员——api 写路径负责
「做」，本模块只负责「说」：播报只说网关用谁的、配没配，永不说配的是哪把钥匙。
多组合时代角色播报发到**收编该角色的每个房间**（名单由调用方算好传入——本模块
不反手拉 groups）；大模型配置是系统级资源，仍播到默认房间 config.ROOM。
文案与发送口径改这里一处，前端与群聊里看到的就是同一句（M8 从 api.py 六个
handler 里逐字剥出）。
白名单边：broadcast → room（gw 决策树需要的 roles/profiles 由调用方算好传入）。
"""

from __future__ import annotations

from .. import config
from ..schemas import EffectiveLLM, Group, LLMProfile, Role
from . import room as bus


def _gw_word(p: LLMProfile) -> str:
    """播报里的网关说法：只说配没配。"""
    return "网关已配" if (p.base_url or p.auth_token or p.api_key) else "网关未配"


def role_updated(r: Role, eff: EffectiveLLM, gw: str, name: str,
                 rooms: list[str] | None = None) -> None:
    """角色包 PUT 成功后的播报。gw 由调用方按 roles.has_credentials /
    settings.has_gateway 决策树算好传入（本模块不反手拉那两个服务）；
    rooms 是收编该角色的组合名列表，缺省退回默认房间（单房间时代的兼容口径）。
    """
    for room in (rooms or [config.ROOM]):
        # 播报只说「网关用谁的」，永不说配的是哪把钥匙。
        bus.post(room, config.SYSTEM_SENDER,
                 f"角色包已更新：{r.name}（配置={eff.profile_name or '未配'}, model={eff.model}, "
                 f"wake_on={r.wake_on}, {gw}）",
                 "sys", {"role": name})


def role_removed(name: str, rooms: list[str] | None = None) -> None:
    for room in (rooms or [config.ROOM]):
        bus.post(room, config.SYSTEM_SENDER, f"角色已移除：{name}", "sys", {"role": name})


def group_created(g: Group) -> None:
    bus.post(g.name, config.SYSTEM_SENDER,
             f"组合已建立：{g.name}，成员 {', '.join(g.members) or '（暂无，去组合页勾选）'}",
             "sys", {"group": g.name})


def group_updated(g: Group) -> None:
    bus.post(g.name, config.SYSTEM_SENDER,
             f"组合成员已更新：{', '.join(g.members) or '（空）'}", "sys", {"group": g.name})



def profile_created(p: LLMProfile) -> None:
    # 播报只说「配没配」，永不说配的是哪把钥匙。
    bus.post(config.ROOM, config.SYSTEM_SENDER,
             f"大模型配置已新建：{p.name}（model={p.model or '未配'}，{_gw_word(p)}）", "sys")


def profile_updated(p: LLMProfile) -> None:
    bus.post(config.ROOM, config.SYSTEM_SENDER,
             f"大模型配置已更新：{p.name}（model={p.model or '未配'}，{_gw_word(p)}）", "sys")


def profile_removed(name: str) -> None:
    bus.post(config.ROOM, config.SYSTEM_SENDER,
             f"大模型配置已删除：{name}（引用它的角色已改回跟随默认）", "sys")


def default_changed(name: str) -> None:
    bus.post(config.ROOM, config.SYSTEM_SENDER, f"系统默认大模型配置已切换为：{name}", "sys")
