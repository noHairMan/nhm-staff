"""schemas 大模型配置记录与补丁（自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .base import _Model
from .constants import SECRET_FIELDS


class LLMProfile(_Model):
    """一条系统级大模型配置（llm_profiles 表的一行）：含密钥原文，只在服务端内部流转。

    系统里可以有多条，角色通过 RoleBase.llm_profile_id 选其中一条。is_default 的那条是
    「角色没选 / 选的已不存在」时用的兜底；有配置时全库恰好一条为真（settings 的写入口维护）。
    字段与 RoleBase 的同名子集同义——角色留空时逐字段继承这里。
    """

    id: int = 0
    name: str = ""
    is_default: bool = False
    model: str = ""
    effort: str = ""
    base_url: str = ""
    auth_token: str = ""
    api_key: str = ""
    updated: str = ""


class LLMProfilePublic(_Model):
    """配置的对外视图：密钥只给「配没配 + 尾 4 位」，原文永不出现（结构保证）。"""

    id: int
    name: str
    is_default: bool
    model: str
    effort: str
    base_url: str
    auth_token_set: bool
    auth_token_hint: str
    api_key_set: bool
    api_key_hint: str
    updated: str

    @classmethod
    def from_profile(cls, p: LLMProfile) -> LLMProfilePublic:
        d: dict[str, Any] = {f: getattr(p, f) for f in
                             ("id", "name", "is_default", "model", "effort", "base_url", "updated")}
        for k in SECRET_FIELDS:
            raw = str(getattr(p, k, "") or "")
            d[f"{k}_set"] = bool(raw)
            d[f"{k}_hint"] = raw[-4:]
        return cls(**d)


class LLMProfilePatch(BaseModel):
    """POST/PUT /api/llm-profiles 与 POST /api/llm-profiles/{id}/probe 的请求体。

    三态与 RolePatch 一致：不传 = 保持原值，传 "" = 清空，传非空 = 覆盖。
    name 新建时必填（settings.create 校验），更新时传空串会被拒。
    """

    name: str | None = Field(default=None, max_length=60)
    model: str | None = Field(default=None, max_length=120)
    effort: str | None = Field(default=None, max_length=40)
    base_url: str | None = Field(default=None, max_length=500)
    auth_token: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=400)


class LLMProfileList(_Model):
    profiles: list[LLMProfilePublic]


class EffectiveLLM(_Model):
    """一个角色实际生效的大模型配置（解析链的唯一出口，worker/probe/api/cli 都吃这个）。

    model/effort 空到最后回落 config.DEFAULT_*（model 的默认也是空 = 不注入 --model，
    由 claude 自己已有的配置决定）；网关三件套空到最后 = 不注入环境，同理。
    profile_id / profile_name 标明这份值来自哪条配置（没有任何配置时为 0 / ""）。
    """

    profile_id: int = 0
    profile_name: str = ""
    model: str = ""
    effort: str = ""
    base_url: str = ""
    auth_token: str = ""
    api_key: str = ""
