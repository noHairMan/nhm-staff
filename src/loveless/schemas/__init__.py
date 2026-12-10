"""数据定义：域内记录、API 请求体、API 响应体，全部用 pydantic 说清楚。

分层约定（谁是什么的事实源）：

    schemas.py   pydantic —— 字段、类型、默认值、校验、对外视图     ← 看接口长什么样就读这里
    models.py    SQLAlchemy ORM —— 表、列、索引，行 ↔ 记录的转换
    db.py        连接层 —— 引擎、会话、进程内串行锁、轻量迁移
    bus.py / roles.py   仓储与领域规则（不再出现裸 SQL，也不再手拼响应 dict）

三条不能动的规矩（前端 oldmoney 按字段名逐字渲染，见 src/oldmoney/src/types.ts）：

1. 出体的键一律 snake_case，禁止 alias_generator 之类的驼峰改写。
2. `None` 与「缺键」不等价：响应里该出 null 的字段必须显式出 null
   （probe.status、status.supervisor_age），前端靠它区分「没测到」和「没这个键」。
   所以别给任何响应模型加 exclude_none。
3. 读方向永不出现 auth_token / api_key 原文，只有 `{字段}_set` / `{字段}_hint`；
   密钥只存在于写方向的 RolePatch 里。前端 Role / RolePatch 两个类型就是这条的镜像。

写方向的三态（PUT 与 probe 共用，别在模型里"顺手"改成 exclude_unset）：
    不传 / 传 null  = 保持库里原值
    传 ""          = 清空
    传非空          = 覆盖

`RolePublic` 与 `Role` 共用 RoleBase（15 个无密钥字段只写一遍）：加一个角色字段，
读视图自动跟着长，密钥那两列永远进不了响应——这件事由类型结构保证，不靠记得过滤。

大模型配置有两级：系统级的「大模型配置」（services/profiles.py 存 llm_profiles 表，可以有多条，
每条有名字）与角色级。角色通过 llm_profile_id 选一条；0 = 用系统默认那条。角色自己填的
model / effort / base_url / auth_token / api_key 覆盖所选配置；角色留空的字段逐个跟随所选配置；
所选配置也留空时 model/effort 回落 config.DEFAULT_*，网关三件套回落「claude 自己的配置」。
解析链只有 profiles.effective_llm 一份，别在别的模块自己拼。
"""

from .base import _Model
from .constants import (DEFAULT_PERMISSION_MODE, DEFAULT_WAKE_ON, PERMISSION_MODES,
                        SECRET_FIELDS, WAKE_ONS, MemberStatus)
from .chat import Member, MemberState, Message, ReadState, SseHello, Totals, Turn
from .group import Group, GroupBody, GroupPatch
from .llm import (EffectiveLLM, LLMProfile, LLMProfileList, LLMProfilePatch,
                  LLMProfilePublic)
from .probe import ProbeResult, ProbeSummary
from .role import ProbeRequest, Role, RoleBase, RolePatch, RolePublic
from .api import (MessagesResponse, Ok, RoleNameResponse, RolesResponse, SayBody,
                  SayResponse, StatusResponse, WakeResponse, WorkdirResponse, WorkFile,
                  GroupNameResponse, GroupsResponse)

# 旧公共名显式 re-export：`from loveless.schemas import X` 全仓零改动（M1 拆包）。
__all__ = [
    "DEFAULT_PERMISSION_MODE", "DEFAULT_WAKE_ON", "PERMISSION_MODES", "SECRET_FIELDS",
    "WAKE_ONS", "MemberStatus",
    "Message", "Turn", "ReadState", "MemberState", "Totals", "Member", "SseHello",
    "RoleBase", "Role", "RolePublic", "RolePatch", "ProbeRequest",
    "Group", "GroupBody", "GroupPatch", "GroupNameResponse", "GroupsResponse",
    "LLMProfile", "LLMProfilePublic", "LLMProfilePatch", "LLMProfileList", "EffectiveLLM",
    "ProbeResult", "ProbeSummary",
    "SayBody", "Ok", "MessagesResponse", "SayResponse", "RolesResponse",
    "RoleNameResponse", "WakeResponse", "StatusResponse", "WorkdirResponse", "WorkFile",
]
