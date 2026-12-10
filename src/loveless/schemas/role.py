"""schemas 角色记录与补丁：RoleBase 单点共享，Role/RolePublic/RolePatch/ProbeRequest 派生结构原样保持（自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from .base import _Model
from .constants import (DEFAULT_PERMISSION_MODE, DEFAULT_WAKE_ON, PERMISSION_MODES,
                        SECRET_FIELDS, WAKE_ONS)


class RoleBase(_Model):
    """角色的无密钥部分：Role 与 RolePublic 的共同底座。"""

    name: str
    prompt: str = ""
    goal: str = ""
    backstory: str = ""
    # 留空 = 跟随系统级配置（settings.effective_llm 解析；系统也没配才回落 config.DEFAULT_*）。
    # 别在这里把默认值写成 config.DEFAULT_MODEL：那会把「跟随系统」顶成「写死一份旧值」，
    # 存进库后系统级配置就再也管不到这个角色了。
    model: str = ""
    effort: str = ""
    permission_mode: str = DEFAULT_PERMISSION_MODE
    allowed_tools: list[str] = Field(default_factory=list)
    mcp_config: str = ""                 # 相对仓库根
    plugin_dirs: list[str] = Field(default_factory=list)
    auto_start: bool = True
    wake_on: str = DEFAULT_WAKE_ON       # "@me" | "*"（任何新消息都醒，适合 leader）| "off"
    max_turns: int = 0                   # >0 传给 --max-turns，限制单轮工具调用轮数
    memory: str = ""                     # 长期记忆：字符串 "on" 才算开（别改成 bool，前端按串判）
    base_url: str = ""                   # → ANTHROPIC_BASE_URL；留空 = 不覆盖上游
    # 选用的系统级大模型配置（llm_profiles 表的 id）。0 = 用系统默认那条；指向已不存在的
    # id 同样回落默认（删配置时会把指向它的角色先挪回 0，所以正常情况下碰不到这条兜底）。
    llm_profile_id: int = 0

    @field_validator("allowed_tools", "plugin_dirs", mode="before")
    @classmethod
    def _tolerate_csv(cls, v: Any) -> Any:
        """逗号分隔的裸字符串也算列表：命令行、老 yaml、手工 UPDATE 都这么传。"""
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return v


class Role(RoleBase):
    """一个角色 = 系统提示词 + 模型/权限/工具/MCP/插件 + 它自己的上游网关。

    这是领域记录，不是表：表在 models.RoleRow，列定义与行转换都在那里。
    字段默认值只有这里一份是权威的（列上的 DEFAULT 只为让老库结构能对上）。
    """

    auth_token: str = ""                 # Bearer 密钥 → ANTHROPIC_AUTH_TOKEN
    api_key: str = ""                    # x-api-key 密钥 → ANTHROPIC_API_KEY

    @property
    def is_leader(self) -> bool:
        return self.wake_on == "*"


class RolePatch(BaseModel):
    """PUT /api/roles/{name} 与 POST /api/roles/probe 的请求体（三态见模块 docstring）。

    枚举用 str + 校验器而不是 Literal：报错文案要和历史一致（中文列出取值），
    同时把 enum 标进 schema，前端下拉与 /api/docs 照样受益。
    """

    prompt: str | None = Field(default=None, max_length=40000)
    goal: str | None = Field(default=None, max_length=10000)
    backstory: str | None = Field(default=None, max_length=10000)
    model: str | None = Field(default=None, max_length=120)
    effort: str | None = Field(default=None, max_length=40)
    permission_mode: str | None = Field(
        default=None, json_schema_extra={"enum": list(PERMISSION_MODES)})
    wake_on: str | None = Field(default=None, json_schema_extra={"enum": list(WAKE_ONS)})
    allowed_tools: list[str] | None = None
    mcp_config: str | None = Field(default=None, max_length=500)
    plugin_dirs: list[str] | None = Field(default=None, max_length=64)
    auto_start: bool | None = None
    # 0 = 不限。必须有上界：这列最终进 INTEGER，负数没意义，2^63 直接把 PUT 打成 500。
    max_turns: int | None = Field(default=None, ge=0, le=10000)
    memory: str | None = Field(default=None, max_length=40)
    base_url: str | None = Field(default=None, max_length=500)
    auth_token: str | None = Field(default=None, max_length=400)
    api_key: str | None = Field(default=None, max_length=400)
    llm_profile_id: int | None = Field(default=None, ge=0, le=2**31 - 1)

    @field_validator("permission_mode")
    @classmethod
    def _check_perm(cls, v: str | None) -> str | None:
        if v is not None and v not in PERMISSION_MODES:
            raise ValueError(f"permission_mode 只能 {' / '.join(PERMISSION_MODES)}")
        return v

    @field_validator("wake_on")
    @classmethod
    def _check_wake(cls, v: str | None) -> str | None:
        if v is not None and v not in WAKE_ONS:
            raise ValueError(f"wake_on 只能 {' / '.join(WAKE_ONS)}")
        return v


class ProbeRequest(RolePatch):
    name: str | None = None            # 已存角色名；空或不存在 = 只拿 body 拼一个临时候选去测


class RolePublic(RoleBase):
    """给接口/前端的角色视图：密钥换成 `*_set` / `*_hint`，原文永不出现。"""

    auth_token_set: bool = False
    auth_token_hint: str = ""
    api_key_set: bool = False
    api_key_hint: str = ""
    cursor_seen: bool | None = None      # 只有列表接口会填

    @classmethod
    def from_role(cls, role: Role, *, cursor_seen: bool | None = None) -> RolePublic:
        d = {f: getattr(role, f) for f in RoleBase.model_fields}
        for k in SECRET_FIELDS:
            raw = str(getattr(role, k, "") or "")
            d[f"{k}_set"] = bool(raw)
            d[f"{k}_hint"] = raw[-4:]
        out = cls(**d)
        if cursor_seen is not None:
            out.cursor_seen = cursor_seen
        return out
