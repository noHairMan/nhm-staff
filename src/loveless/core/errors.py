"""域错误基类：既保持旧 isinstance 契约（ValueError / KeyError），又自带 HTTP 语义。

全局异常漏斗（core/fastapi.LovelessAPI）只接三类（A5 收窄）：请求校验失败 / 本模块的
LovelessBadRequest / LovelessNotFound。**裸 ValueError 不做全局映射**（维持 500 语义），
**裸 KeyError 同样不接**（字典访问遍地都是，误伤面太大）。

M8 起，服务层把「这次用户操作不合法」的既有 ValueError 升级为本模块的
LovelessBadRequest（api 层五处手写 try/except ValueError→400 由此收敛进漏斗）；
它是 ValueError 子类，服务级调用方（cli / selftest / seed 的宽容路径）的
`except ValueError` 零改动——子类关系原样兼容。
"""

from __future__ import annotations


class LovelessBadRequest(ValueError):
    """这次请求本身不合法（字段校验、引用的配置不存在等）→ 漏斗折成 400 + str(e)。"""


class LovelessNotFound(KeyError):
    """引用的对象不存在 → 漏斗折成 404。只有明确抛本类的位置才走 404，
裸 KeyError 不会被漏斗接住（避免把字典访问误伤成 404）。"""
