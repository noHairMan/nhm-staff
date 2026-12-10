"""子进程环境注入契约（M5 自 services/roles.py 剥离，搬到它唯一消费者 worker 的旁边）。

runtime_env(role)：继承进程环境，再按角色自己的网关/密钥覆盖 ANTHROPIC_*——留空字段
原样透传。消费者一律 `from ..runtime.env import runtime_env` 或 runtime.env 命名空间
取用（M5 自 roles 剥离，M7 worker 落位本包，M9 拆除旧聚合垫片后即此唯一入口）。
"""

from __future__ import annotations

import os

from ..schemas import Role


def runtime_env(role: Role, base: dict[str, str] | None = None) -> dict[str, str]:
    """这个角色调 claude 时用的环境：继承进程环境，再覆盖成它自己的网关/密钥。

    只在字段非空时写入对应的 ANTHROPIC_* —— 那是「应用给 CLI 指定上游」，不是「应用读
    ANTHROPIC_* 当配置」：留空的字段原样透传，最终由 CLI 自己的环境或登录态决定。
    `base` 只为自检存在（传固定字典，断言才不依赖本机环境）。
    """
    env = dict(os.environ if base is None else base)
    if role.base_url:
        env["ANTHROPIC_BASE_URL"] = role.base_url
    if role.auth_token:
        env["ANTHROPIC_AUTH_TOKEN"] = role.auth_token
    if role.api_key:
        env["ANTHROPIC_API_KEY"] = role.api_key
    return env
