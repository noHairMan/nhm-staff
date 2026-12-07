"""运行期配置：应用只认 LOVELESS_* 这一组变量。

`.env` 是整个进程的环境文件，里面可能同时躺着两类变量，用途完全不同：

  LOVELESS_*   给**应用**用的配置。只有本模块读它（唯一入口 setting()）。
  ANTHROPIC_*  给 **claude CLI** 用的配置。应用不读、不解释、也不拿它当"全局兜底"，
               只随子进程环境原样透传。某个角色要走自己的网关/密钥，就写进 roles 表
               （roles.runtime_env 负责注入）；没写就照 CLI 自己的配置走。

把这条边界写死，是为了不让"后端读哪个环境变量"变成一件要猜的事：答案是只有 LOVELESS_。
所有配置项都能用真实环境变量覆盖（load_dotenv 用 setdefault，不盖已有值），容器部署方便。
"""

from __future__ import annotations

import os
from pathlib import Path

# 包位于 src/loveless/，仓库根在它的上两级
ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = ROOT / "src"
ENV_FILE = ROOT / ".env"

# 应用配置的命名空间。改前缀只动这一行。
APP_PREFIX = "LOVELESS_"


def setting(name: str, default: str = "") -> str:
    """读一个应用配置项 LOVELESS_<name>。

    全仓唯一的环境变量入口：本模块以外不要再出现 os.environ.get("LOVELESS_...")，
    否则「应用只读自己前缀」这条边界就又漏了。
    """
    return os.environ.get(f"{APP_PREFIX}{name}", default)


def load_dotenv(path: Path = ENV_FILE) -> dict[str, str]:
    """把 .env 灌进 os.environ（不覆盖已有真实环境变量），并返回读到的键值。

    这里灌的是整个环境文件，ANTHROPIC_* 也会跟着进 os.environ —— 那是为了让它透传到
    claude 子进程（CLI 自己的配置），不代表应用会去读它。应用配置一律走 setting()。
    """
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key:
            out[key] = value
            os.environ.setdefault(key, value)
    return out


# 必须先灌 .env，下面这些 LOVELESS_* 配置才读得到——否则写在 .env 里的开关会静默失效。
load_dotenv()

DATA_DIR = Path(setting("DATA_DIR", ROOT / ".loveless"))
DB_PATH = Path(setting("DB", DATA_DIR / "bus.sqlite3"))
# 角色现在住在 SQLite（roles 表）里，这个目录只剩两个用途：
# 首次启动的种子（空库时自动导入，只发生一次）+ loveless roles export 的默认落点。
ROLES_DIR = Path(setting("ROLES_DIR", ROOT / "roles"))
WORK_DIR = Path(setting("WORKDIR", ROOT / "work"))
MEMORY_DIR = DATA_DIR / "memories"
LOG_DIR = DATA_DIR / "logs"

# 前端工程（内部代号 oldmony）
FRONTEND_DIR = Path(setting("FRONTEND_DIR", SRC_DIR / "oldmony"))

ROOM = setting("ROOM", "main")
PORT = int(setting("PORT", "8765"))
HOST = setting("HOST", "127.0.0.1")

# 群里的两个特殊身份：路由规则靠 sender 判定（supervisor 用「老板」重置接力链），
# 改名只要动这两行，不必全仓扫字面量。
HUMAN_SENDER = setting("HUMAN_SENDER", "老板")
SYSTEM_SENDER = setting("SYSTEM_SENDER", "系统")

# 前端 dev server 端口与允许跨域的来源：CORS 与 CLI 提示共用，LOVELESS_PORT 一改不再静默失效。
FRONTEND_PORT = int(setting("FRONTEND_PORT", "5173"))
PREVIEW_PORT = int(setting("PREVIEW_PORT", "4173"))

# 前端连后端：dev 由 vite 代理，生产构建时把这个地址烧进 bundle（vite.config.ts 读同名变量）。
API_ORIGIN = setting("API_ORIGIN", f"http://{HOST}:{PORT}")


def cors_origins() -> list[str]:
    """放行本机前端来源；LOVELESS_CORS_ORIGINS 用逗号追加额外来源。"""
    hosts = ("http://localhost", "http://127.0.0.1")
    out = [f"{h}:{p}" for h in hosts for p in (FRONTEND_PORT, PREVIEW_PORT)]
    extra = setting("CORS_ORIGINS", "")
    return out + [o.strip() for o in extra.split(",") if o.strip()]


# node 兜底搜索目录：装了但没进 PATH 的 node 指这里，别把开发者机器路径写进代码。
NODE_DIR = setting("NODE_DIR", "")

# 并发上限：员工同时思考的个数。上游网关是按模型配额限流的（429 很容易触发），
# 默认串行最稳；配额宽裕时再调大。
MAX_CONCURRENCY = int(setting("CONCURRENCY", "1"))
# 单轮最长墙钟时间（秒），超时杀进程并往群里报系统消息。
TURN_TIMEOUT = float(setting("TURN_TIMEOUT", "1800"))
# 一次人类发言允许触发的员工接力层数，防止互相 @ 无限循环。
MAX_CHAIN = int(setting("MAX_CHAIN", "6"))
# >0 时，leader 每 N 分钟被唤醒自查一次（24/7 自主性的心跳）。
HEARTBEAT_MIN = float(setting("HEARTBEAT_MIN", "0"))
DEFAULT_MODEL = setting("DEFAULT_MODEL", "Fast")
DEFAULT_EFFORT = setting("DEFAULT_EFFORT", "medium")
CLAUDE_BIN = setting("CLAUDE_BIN", "claude")
# 上游网关容易限流：单轮内的快速重试次数与退避基数（秒），两次调用的最小间隔；
# 彻底失败后由调度器按 LOVELESS_RETRY_COOLDOWN 或 429 提示的秒数安排补跑。
RETRIES = int(setting("RETRIES", "2"))
RETRY_BASE = float(setting("RETRY_BASE", "10"))
MIN_CALL_INTERVAL = float(setting("MIN_INTERVAL", "12"))
# 一轮彻底失败后，调度器隔多久再补跑（429 常见要求等 3~5 分钟）
RETRY_COOLDOWN = float(setting("RETRY_COOLDOWN", "120"))
RETRY_COOLDOWN_CAP = float(setting("RETRY_COOLDOWN_CAP", "600"))

# 连通性测试：配置角色时验证「网关 + 密钥 + 模型」这三件套能不能真打通。
# QUICK 只打一次上游 /v1/messages（秒级，保存前就能点）；DEEP 真的起一次 claude -p，
# 连 CLI 的模型别名映射（ANTHROPIC_DEFAULT_*_MODEL）都一并验了，代价是一次完整往返。
PROBE_TIMEOUT = float(setting("PROBE_TIMEOUT", "20"))
PROBE_DEEP_TIMEOUT = float(setting("PROBE_DEEP_TIMEOUT", "120"))
# 自建网关常用自签证书：默认严格校验，报 TLS 错时再按提示打开这个开关。
PROBE_INSECURE = setting("PROBE_INSECURE", "").strip().lower() in ("1", "true", "yes", "on")


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR, ROLES_DIR, WORK_DIR, MEMORY_DIR):
        d.mkdir(parents=True, exist_ok=True)
