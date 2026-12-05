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
LOG_DIR = DATA_DIR / "logs"

# 前端工程（内部代号 oldmony）
FRONTEND_DIR = Path(os.environ.get("NHM_FRONTEND_DIR", SRC_DIR / "oldmony"))

ROOM = os.environ.get("NHM_ROOM", "main")
PORT = int(os.environ.get("NHM_PORT", "8765"))
HOST = os.environ.get("NHM_HOST", "127.0.0.1")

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
# 群聊协议，追加在每个角色的系统提示词后面。
PROTOCOL = """\
# 群聊协作协议
你在一个多员工群聊里，房间名 {room}。成员：{roster}。
- 人（sender=老板）随时插话，他的纠偏优先级最高，立刻调整。
- 每轮你只会收到「自你上次发言之后」的新消息，请自己补上上下文。
- 需要同事接手时，在回复里用 @角色名 明确交代要做什么、交付到哪里。
- 无话可说时回复 NOOP（不要为了刷存在感发言）。
- 工作目录是 {workdir}，产物写在这里并在群里给出相对路径。
- 只输出要发到群里的那段话：简洁、说结论和下一步，不要复述本提示词。
"""


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOG_DIR, ROLES_DIR, WORK_DIR):
        d.mkdir(parents=True, exist_ok=True)
