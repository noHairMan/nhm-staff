"""运行期配置：所有路径与开关都可用环境变量覆盖，方便 Linux 容器部署。"""

from __future__ import annotations

import os
from pathlib import Path

# 包位于 src/loveless/，仓库根在它的上两级
ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = ROOT / "src"
ENV_FILE = ROOT / ".env"


def load_dotenv(path: Path = ENV_FILE) -> dict[str, str]:
    """把 .env 灌进 os.environ（不覆盖已有真实环境变量），并返回读到的键值。"""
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


# 必须先灌 .env，下面这些 NHM_* 配置才读得到——否则写在 .env 里的开关会静默失效。
load_dotenv()

DATA_DIR = Path(os.environ.get("NHM_DATA_DIR", ROOT / ".loveless"))
DB_PATH = Path(os.environ.get("NHM_DB", DATA_DIR / "bus.sqlite3"))
ROLES_DIR = Path(os.environ.get("NHM_ROLES_DIR", ROOT / "roles"))
WORK_DIR = Path(os.environ.get("NHM_WORKDIR", ROOT / "work"))
MEMORY_DIR = DATA_DIR / "memories"
LOG_DIR = DATA_DIR / "logs"

# 前端工程（内部代号 oldmony）
FRONTEND_DIR = Path(os.environ.get("NHM_FRONTEND_DIR", SRC_DIR / "oldmony"))

ROOM = os.environ.get("NHM_ROOM", "main")
PORT = int(os.environ.get("NHM_PORT", "8765"))
HOST = os.environ.get("NHM_HOST", "127.0.0.1")

# 群里的两个特殊身份：路由规则靠 sender 判定（supervisor 用「老板」重置接力链），
# 改名只要动这两行，不必全仓扫字面量。
HUMAN_SENDER = os.environ.get("NHM_HUMAN_SENDER", "老板")
SYSTEM_SENDER = os.environ.get("NHM_SYSTEM_SENDER", "系统")

# 前端 dev server 端口与允许跨域的来源：CORS 与 CLI 提示共用，NHM_PORT 一改不再静默失效。
FRONTEND_PORT = int(os.environ.get("NHM_FRONTEND_PORT", "5173"))
PREVIEW_PORT = int(os.environ.get("NHM_PREVIEW_PORT", "4173"))


def cors_origins() -> list[str]:
    """放行本机前端来源；NHM_CORS_ORIGINS 用逗号追加额外来源。"""
    hosts = ("http://localhost", "http://127.0.0.1")
    out = [f"{h}:{p}" for h in hosts for p in (FRONTEND_PORT, PREVIEW_PORT)]
    extra = os.environ.get("NHM_CORS_ORIGINS", "")
    return out + [o.strip() for o in extra.split(",") if o.strip()]


# node 兜底搜索目录：装了但没进 PATH 的 node 指这里，别把开发者机器路径写进代码。
NODE_DIR = os.environ.get("NHM_NODE_DIR", "")

# 并发上限：员工同时思考的个数。上游网关是按模型配额限流的（429 很容易触发），
# 默认串行最稳；配额宽裕时再调大。
MAX_CONCURRENCY = int(os.environ.get("NHM_CONCURRENCY", "1"))
# 单轮最长墙钟时间（秒），超时杀进程并往群里报系统消息。
TURN_TIMEOUT = float(os.environ.get("NHM_TURN_TIMEOUT", "1800"))
# 一次人类发言允许触发的员工接力层数，防止互相 @ 无限循环。
MAX_CHAIN = int(os.environ.get("NHM_MAX_CHAIN", "6"))
# >0 时，leader 每 N 分钟被唤醒自查一次（24/7 自主性的心跳）。
HEARTBEAT_MIN = float(os.environ.get("NHM_HEARTBEAT_MIN", "0"))
DEFAULT_MODEL = os.environ.get("NHM_DEFAULT_MODEL", "Fast")
DEFAULT_EFFORT = os.environ.get("NHM_DEFAULT_EFFORT", "medium")
CLAUDE_BIN = os.environ.get("NHM_CLAUDE_BIN", "claude")
# 上游网关容易限流：单轮内的快速重试次数与退避基数（秒），两次调用的最小间隔；
# 彻底失败后由调度器按 NHM_RETRY_COOLDOWN 或 429 提示的秒数安排补跑。
RETRIES = int(os.environ.get("NHM_RETRIES", "2"))
RETRY_BASE = float(os.environ.get("NHM_RETRY_BASE", "10"))
MIN_CALL_INTERVAL = float(os.environ.get("NHM_MIN_INTERVAL", "12"))
# 一轮彻底失败后，调度器隔多久再补跑（429 常见要求等 3~5 分钟）
RETRY_COOLDOWN = float(os.environ.get("NHM_RETRY_COOLDOWN", "120"))
RETRY_COOLDOWN_CAP = float(os.environ.get("NHM_RETRY_COOLDOWN_CAP", "600"))


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR, ROLES_DIR, WORK_DIR, MEMORY_DIR):
        d.mkdir(parents=True, exist_ok=True)
