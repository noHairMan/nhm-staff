"""系统级大模型配置：一组可选的「大模型配置」（llm_profiles 表，可以有多条，每条有名字）。

每条配置 = model / effort / base_url / auth_token / api_key 的一份完整组合。角色通过
llm_profile_id 选其中一条；选 0 = 用系统默认那条（is_default，全库恰好一条，有配置时）。
角色自己填的 model / effort / 网关字段仍然可以覆盖所选配置。

角色的大模型字段解析链（逐字段，空串向上兜）：

    角色自己填了                → 角色的
    角色留空                    → 角色选的那条配置（没选 / 选的已不存在 → 系统默认那条）
    所选配置也留空              → model/effort 回落 config.DEFAULT_*；网关三件套回落「不注入环境」，
                                  由 claude 自己的环境/登录态决定

解析链只有 effective_llm 一份（worker 拼参数、探针测配置、api 写播报、cli 显示都吃它），
别的模块别自己拼——「空串=跟随」这个口径一旦抄散，改默认值就会漏掉一半消费者。

边界与 roles 的密钥规矩一致：本模块是应用自己的配置（存库，不碰 ANTHROPIC_* 环境变量
的命名空间）；读方向（LLMProfilePublic）密钥原文永不出现，只有 `*_set` / `*_hint`。
llm_profiles 属于**配置表**：db.REBUILD_TABLES 不含它，schema 版本对不上重建运行数据时
这里原样保留；没有缓存（每次直读，一轮员工执行只读一次，不值得养失效逻辑）。
"""

from __future__ import annotations

# sa_update：本模块自己的 update(pid, patch) 是公开 API，别让 sqlalchemy 的 update 把它顶了名。
from sqlalchemy import select, update as sa_update
from sqlalchemy.orm import Session

from .. import config
from ..core import db, LovelessBadRequest
from ..models import LLMProfileRow
from ..schemas import (SECRET_FIELDS, EffectiveLLM, LLMProfile, LLMProfilePublic,
                       LLMProfilePatch, Role)
# masking：clean_base_url 的家（M6 起 _apply 直连，不再绕 roles 转口，值等价）；
# roles：delete 里的 detach_profile（design-A 白名单边 profiles → masking, roles）。
from . import masking, roles

# 可由 patch 写入的字段（name 单独校验，id / is_default / updated 永远不从外部写）。
_PATCH_FIELDS = ("name", "model", "effort", "base_url", "auth_token", "api_key")


# ---------------------------------------------------------------- 读


def _ordered(s: Session) -> list[LLMProfileRow]:
    """按「默认优先，其次 id」排序：万一默认标记丢了（手工改库），第一条兜底仍是确定的。"""
    return list(s.scalars(select(LLMProfileRow)
                          .order_by(LLMProfileRow.is_default.desc(), LLMProfileRow.id)).all())


def list_profiles() -> list[LLMProfile]:
    """全部配置，按 id 升序（界面展示用）。"""
    with db.ro() as s:
        rows = s.scalars(select(LLMProfileRow).order_by(LLMProfileRow.id)).all()
        return [r.to_profile() for r in rows]


def get(pid: int) -> LLMProfile | None:
    with db.ro() as s:
        row = s.get(LLMProfileRow, pid) if pid else None
        return row.to_profile() if row is not None else None


def default_profile() -> LLMProfile | None:
    """系统默认那条；库里一条都没有 = None（语义就是「系统什么都没配」）。"""
    with db.ro() as s:
        row = _ordered(s)
        return row[0].to_profile() if row else None


def id_by_name(name: str) -> int | None:
    """按名字找 id（cli 的 --llm 用；名字全库唯一）。"""
    with db.ro() as s:
        row = s.scalars(select(LLMProfileRow).where(LLMProfileRow.name == name.strip())).first()
        return row.id if row is not None else None


def preview(p: LLMProfile, patch: dict) -> LLMProfile:
    """拿一份副本试套 patch（探针测表单用），不落库。"""
    return _apply(p.model_copy(), patch)


def public(p: LLMProfile) -> LLMProfilePublic:
    """出接口的视图：密钥只给「配没配 + 尾 4 位」。"""
    return LLMProfilePublic.from_profile(p)


# ---------------------------------------------------------------- 写


def _clean_name(name: str) -> str:
    n = (name or "").strip()
    if not n:
        # M8 起 LovelessBadRequest（ValueError 子类）：api 漏斗折成 400，服务级调用方零改动
        raise LovelessBadRequest("大模型配置的名字不能为空")
    return n


def _apply(p: LLMProfile, patch: dict) -> LLMProfile:
    """部分更新：三态与 roles.merge_update 一字不差。

    不传 / 传 null = 保持原值；传 "" = 清空；传非空 = 覆盖。未知键一律丢弃。
    """
    for k, v in patch.items():
        if v is None or k not in _PATCH_FIELDS:
            continue
        if k == "name":
            v = _clean_name(str(v))
        elif k == "base_url":
            v = masking.clean_base_url(str(v))
        elif k in SECRET_FIELDS or k in ("model", "effort"):
            v = str(v).strip()
        setattr(p, k, v)
    return p


def _ensure_name_free(s: Session, name: str, except_id: int | None) -> None:
    q = select(LLMProfileRow.id).where(LLMProfileRow.name == name)
    if except_id is not None:
        q = q.where(LLMProfileRow.id != except_id)
    if s.scalars(q).first() is not None:
        raise LovelessBadRequest(f"已有同名的大模型配置：{name}")


def _store(row: LLMProfileRow, p: LLMProfile) -> None:
    for f in _PATCH_FIELDS + ("is_default",):
        setattr(row, f, getattr(p, f))
    row.updated = db.now_iso()


def create(patch: LLMProfilePatch | dict) -> LLMProfile:
    """新建一条。库里还没有任何配置时，它自动成为系统默认。名字必填且不重名。"""
    data = patch.model_dump() if isinstance(patch, LLMProfilePatch) else dict(patch)
    p = _apply(LLMProfile(), data)
    if not p.name:
        raise LovelessBadRequest("新建大模型配置必须给名字")
    with db.tx() as s:
        _ensure_name_free(s, p.name, None)
        p.is_default = s.scalars(select(LLMProfileRow.id).limit(1)).first() is None
        row = LLMProfileRow()
        _store(row, p)
        s.add(row)
        s.flush()
        return row.to_profile()


def update(pid: int, patch: LLMProfilePatch | dict) -> LLMProfile:
    """部分更新一条。pid 不存在抛 KeyError（api 转 404）。"""
    data = patch.model_dump() if isinstance(patch, LLMProfilePatch) else dict(patch)
    with db.tx() as s:
        row = s.get(LLMProfileRow, pid)
        if row is None:
            raise KeyError(pid)
        p = _apply(row.to_profile(), data)
        if not p.name:
            raise LovelessBadRequest("大模型配置的名字不能为空")
        _ensure_name_free(s, p.name, pid)
        _store(row, p)
        return row.to_profile()


def set_default(pid: int) -> LLMProfile:
    """把某条设为系统默认（同一事务里一条 UPDATE 把其余全部清掉）。"""
    with db.tx() as s:
        row = s.get(LLMProfileRow, pid)
        if row is None:
            raise KeyError(pid)
        s.execute(sa_update(LLMProfileRow).values(is_default=LLMProfileRow.id == pid))
        s.refresh(row)
        return row.to_profile()


def delete(pid: int) -> None:
    """删一条。还指着它的角色挪回「跟随默认」；删的若是默认，默认顺延到剩下的第一条。"""
    with db.tx() as s:
        row = s.get(LLMProfileRow, pid)
        if row is None:
            raise KeyError(pid)
        was_default = bool(row.is_default)
        roles.detach_profile(s, pid)
        s.delete(row)
        s.flush()
        if was_default:
            rest = _ordered(s)
            if rest:
                rest[0].is_default = True


# ---------------------------------------------------------------- 解析链


def _profile_for(pid: int) -> LLMProfile | None:
    """角色选的那条；没选（0）或选的已不存在 → 系统默认那条。"""
    return (get(pid) if pid else None) or default_profile()


def effective_llm(role: Role) -> EffectiveLLM:
    """这个角色实际生效的大模型配置——解析链的唯一出口。

    空串一路向上兜：角色 → 所选配置（或默认）→ config.DEFAULT_*（effort）或「不注入」
    （model 与网关三件套）。model/effort 为空 = 不注入对应 CLI 参数，由 claude 自己
    已有的配置决定上游；网关字段为空同理。
    """
    prof = _profile_for(role.llm_profile_id)
    base = prof or LLMProfile()
    return EffectiveLLM(
        profile_id=prof.id if prof else 0,
        profile_name=base.name,
        model=(role.model or "").strip() or base.model or config.DEFAULT_MODEL,
        effort=(role.effort or "").strip() or base.effort or config.DEFAULT_EFFORT,
        base_url=(role.base_url or "").strip() or base.base_url,
        auth_token=(role.auth_token or "").strip() or base.auth_token,
        api_key=(role.api_key or "").strip() or base.api_key,
    )


def resolved_role(role: Role) -> Role:
    """把 effective 值填回一份角色副本（探针、runtime_env 吃的是 Role 形状）。"""
    return role.model_copy(update=effective_llm(role).model_dump(
        exclude={"profile_id", "profile_name"}))


def has_gateway(role: Role) -> bool:
    """这个角色生效的配置里有没有网关（base_url 或任一密钥）。播报/CLI 文案用它区分「跟随配置网关」。"""
    e = effective_llm(role)
    return bool(e.base_url or e.auth_token or e.api_key)
