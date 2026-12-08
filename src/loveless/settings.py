"""系统级大模型配置：所有角色共享的「默认大模型设置」，存 system_llm 表的单行记录。

角色的大模型字段（model / effort / base_url / auth_token / api_key）有两级来源：

    角色自己填了   → 用角色的（角色级覆盖）
    角色留空       → 跟随系统级配置（本模块，前端「系统默认」卡片可改）
    系统也没配     → model/effort 回落 config.DEFAULT_*（LOVELESS_DEFAULT_* 可调）；
                     网关三件套回落「不注入环境」，由 claude 自己的环境/登录态决定

解析链只有 effective_llm 一份（worker 拼参数、探针测配置、api 写播报都吃它），
别的模块别自己拼——「空串=跟随」这个口径一旦抄散，改默认值就会漏掉一半消费者。

边界与 roles 的密钥规矩一致：本模块是应用自己的配置（存库，不碰 ANTHROPIC_* 环境变量
的命名空间）；读方向（public_view）密钥原文永不出现，只有 `*_set` / `*_hint`。
system_llm 属于**配置表**：db.REBUILD_TABLES 不含它，schema 版本对不上重建运行数据时
这里原样保留；没有缓存（每次直读主键行，一轮员工执行只读一次，不值得养失效逻辑）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from . import bus, config, db, models, roles
from .models import SystemLLMRow
from .schemas import EffectiveLLM, Role, SECRET_FIELDS, SystemLLM, SystemLLMPublic

_ROW_ID = 1                                    # 全库就这一行，主键写死

_LLM_FIELDS = tuple(SystemLLM.model_fields)    # patch 过滤未知键用，别让野键进库


def get() -> SystemLLM:
    """系统级配置（表没行 = 全空的默认记录，语义就是「系统什么都没配」）。"""
    with db.ro() as s:
        row = s.get(SystemLLMRow, _ROW_ID)
        return row.to_llm() if row is not None else SystemLLM()


def save(llm: SystemLLM) -> None:
    """落库（整行覆盖）。网关地址在这里清洗校验，model/effort/密钥顺手 trim。"""
    llm.base_url = roles.clean_base_url(llm.base_url)
    llm.model = (llm.model or "").strip()
    llm.effort = (llm.effort or "").strip()
    llm.auth_token = (llm.auth_token or "").strip()
    llm.api_key = (llm.api_key or "").strip()
    with db.tx() as s:
        _upsert(s, llm)


def _upsert(s: Session, llm: SystemLLM) -> None:
    vals: dict[str, Any] = {f: getattr(llm, f) for f in _LLM_FIELDS}
    vals["id"] = _ROW_ID
    vals["updated"] = db.now_iso()
    stmt = sqlite_insert(SystemLLMRow).values(**vals)
    s.execute(stmt.on_conflict_do_update(
        index_elements=["id"],
        set_={k: getattr(stmt.excluded, k) for k in vals if k != "id"}))


def apply_patch(llm: SystemLLM, patch: dict) -> SystemLLM:
    """部分更新（api 的 PUT 与探针候选共用）：三态与 roles.merge_update 一字不差。

    不传 / 传 null = 保持原值；传 "" = 清空；传非空 = 覆盖。未知键一律丢弃。
    """
    for k, v in patch.items():
        if v is None or k not in _LLM_FIELDS:
            continue
        if k == "base_url":
            v = roles.clean_base_url(str(v))
        elif k in SECRET_FIELDS or k in ("model", "effort"):
            v = str(v).strip()
        setattr(llm, k, v)
    return llm


def public_view() -> SystemLLMPublic:
    """出接口的视图：密钥只给「配没配 + 尾 4 位」。"""
    with db.ro() as s:
        row = s.get(SystemLLMRow, _ROW_ID)
        updated = row.updated if row is not None else ""
    return SystemLLMPublic.from_llm(get(), updated=updated)


def effective_llm(role: Role) -> EffectiveLLM:
    """这个角色实际生效的大模型配置——解析链的唯一出口。

    空串一路向上兜：角色 → 系统 → config.DEFAULT_*（model/effort）或「不注入」
    （网关三件套）。返回值五个字段里 model/effort 保证非空可直接拼 CLI 参数；
    网关字段为空表示「不覆盖，由 claude 自己决定上游」。
    """
    sys = get()
    return EffectiveLLM(
        model=(role.model or "").strip() or sys.model or config.DEFAULT_MODEL,
        effort=(role.effort or "").strip() or sys.effort or config.DEFAULT_EFFORT,
        base_url=(role.base_url or "").strip() or sys.base_url,
        auth_token=(role.auth_token or "").strip() or sys.auth_token,
        api_key=(role.api_key or "").strip() or sys.api_key,
    )


def resolved_role(role: Role) -> Role:
    """把 effective 值填回一份角色副本（探针、runtime_env 吃的是 Role 形状）。"""
    return role.model_copy(update=effective_llm(role).model_dump())


def has_gateway() -> bool:
    """系统级配没配上游（base_url 或任一密钥）。播报文案用它区分「跟随系统网关」。"""
    g = get()
    return bool(g.base_url or g.auth_token or g.api_key)
