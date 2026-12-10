"""密钥脱敏基建：全仓唯一的打码实现（M4 自 roles.py 剥离；M9 起消费者直取本模块，roles.py 只留 clean_base_url）。

出口：mask_secrets / secret_values / ambient_secrets / mask_for / clean_base_url
（+ 常量 MIN_SECRET_LEN、正则 _URL_CRED_RE）。规矩只有一条：**任何**要出模块的
失败文本/日志先过 mask_secrets——群聊播报、turns.error、queue_state.detail、CLI
输出都无鉴权，漏一处就等于把密钥发到前端。本模块是 services 的叶：不依赖包内
任何兄弟模块，只依赖 schemas 的 Role 类型与 core 的域错误类（clean_base_url 的
拒绝在 M8 起升级为 LovelessBadRequest——ValueError 子类，api 漏斗折成 400，
服务级调用方的 except ValueError 零改动）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from ..core import LovelessBadRequest
from ..schemas import Role

# ---------------------------------------------------------------- 密钥脱敏

# 出体的文本一律过这条：把 `https://user:pass@host` / `https://key@host` 的 userinfo 抹掉。
# 不要求中间有冒号——很多网关就是把 key 直接当 username 写。
_URL_CRED_RE = re.compile(r"://[^/@\s]*@")

# 短于这个长度的串不参与打码：否则 detail 里的普通词会被成片替换成 ***。
MIN_SECRET_LEN = 6


def mask_secrets(text, secrets: Sequence[str] | tuple[str, ...] = ()) -> str:
    """把密钥原文与 URL 里的凭据换成 ***。**任何**要出模块的失败文本/日志都先过这里。

    在源头脱敏，而不是指望每个出口各自记得过滤——群聊播报、turns.error、
    queue_state.detail、CLI 输出都无鉴权，漏一处就等于把密钥发到前端。
    """
    out = str(text or "")
    # 先长后短：短串若是长串的前缀，先把长的替掉才不会留下半截残片
    for s in sorted({s for s in secrets if s and len(s) >= MIN_SECRET_LEN}, key=len, reverse=True):
        out = out.replace(s, "***")
    return _URL_CRED_RE.sub("://***@", out)


def secret_values(role: Role) -> list[str]:
    """这个角色的两把密钥（供 mask_secrets 用）。宁可多打码，也不把原文带出去。"""
    return [str(v) for v in ((role and role.auth_token), (role and role.api_key)) if v]


def ambient_secrets() -> list[str]:
    """进程环境里那两套 ANTHROPIC_* 密钥的值。

    这不是"应用读 ANTHROPIC_* 当配置"——它只有一个用途：出体文本的脱敏名单。
    子进程会继承这些变量（.env 灌进来的），claude 的报错文本可能把它们原样回显，
    而失败文本会进群聊、进 turns.error、进 queue_state，那些口子都没鉴权。
    判定「用哪个网关/哪把密钥」永远只看角色字段，见 services/probing._Ctx.base()。
    """
    return [str(v) for v in (os.environ.get("ANTHROPIC_AUTH_TOKEN"),
                             os.environ.get("ANTHROPIC_API_KEY")) if v]


def mask_for(role: Role, text) -> str:
    """便捷版：按这个角色自己的密钥 + 环境里那两套脱敏。"""
    return mask_secrets(text, [*secret_values(role), *ambient_secrets()])


def clean_base_url(url: str) -> str:
    """归一化网关地址：去空白与结尾斜杠，必须带 http(s)://，否则拒绝。

    空串是合法值（= 不覆盖），所以直接返回 ""。
    **拒绝 URL 里带 userinfo**（`https://key@gw` / `https://user:pass@gw`）：那是把密钥
    藏进一个不受"密钥不出库/不出接口"规则约束的字段——它会随 public_dict 出接口、随
    roles-export 进 git 跟踪的文件、还会被 urllib 当成端口号解析炸掉。密钥请填 auth_token/api_key。

    拒绝时抛 LovelessBadRequest（ValueError 子类）：api 层的全局漏斗把它折成
    400 + str(e)，本进程其他调用方（seed 的宽容导入、cli）照旧 except ValueError。
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.lower().startswith(("http://", "https://")):
        raise LovelessBadRequest(f"base_url 要用 http:// 或 https:// 开头：{url!r}")
    if any(c.isspace() for c in u):
        raise LovelessBadRequest(f"base_url 不能含空白：{url!r}")
    netloc = u.split("://", 1)[1].split("/", 1)[0]
    if "@" in netloc:
        raise LovelessBadRequest("base_url 不要写成 https://密钥@网关：密钥请填到 auth_token / api_key 字段")
    return u
