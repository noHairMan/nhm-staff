"""长期记忆：让 agent 记住跨 session 的重要信息。

每个角色一个 JSON 文件，存储关键决策、偏好和教训。
记忆在 agent 回复时通过 🧠 标记自动提取，下次唤醒时注入系统提示词。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import config

MAX_ENTRIES = 20  # 每个角色最多保留的记忆条数


def _path(role_name: str) -> Path:
    """角色记忆文件路径。"""
    config.ensure_dirs()
    return config.MEMORY_DIR / f"{role_name}.json"


def load(role_name: str) -> list[dict]:
    """读取角色的所有记忆条目。

    返回 list[dict]，每个 dict 包含：
    - content: str  记忆内容
    - ts: str       ISO8601 时间戳
    - source: str   来源（如 "turn:xxx"）
    """
    p = _path(role_name)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save(role_name: str, memories: list[dict]) -> None:
    """覆盖写入角色的所有记忆。"""
    p = _path(role_name)
    p.write_text(json.dumps(memories, ensure_ascii=False, indent=2), encoding="utf-8")


def append(role_name: str, content: str, source: str = "") -> None:
    """追加一条记忆，自动裁剪到 MAX_ENTRIES 条（保留最新）。"""
    memories = load(role_name)
    memories.append({
        "content": content,
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": source,
    })
    # 防止无限增长：只保留最近 MAX_ENTRIES 条
    if len(memories) > MAX_ENTRIES:
        memories = memories[-MAX_ENTRIES:]
    save(role_name, memories)


def format_for_prompt(role_name: str, max_items: int = 5) -> str:
    """格式化记忆，用于注入系统提示词。

    返回空字符串表示无记忆，否则返回格式化后的文本块。
    只取最近 max_items 条，避免 prompt 膨胀。
    """
    memories = load(role_name)
    if not memories:
        return ""

    recent = memories[-max_items:]
    lines = ["## 你的长期记忆（跨 session 的重要信息，优先参考）"]
    for m in recent:
        lines.append(f"- {m['content']}")
    return "\n".join(lines)


# agent 回复中用 🧠 前缀标记需要记住的内容
_MEMORY_MARKER = re.compile(r"🧠\s*(.+)")


def extract_from_reply(reply: str) -> list[str]:
    """从 agent 回复中提取 🧠 标记的记忆条目。

    agent 被引导在回复中用 `🧠 内容` 标记值得长期记住的信息。
    返回提取到的内容列表（已去空白），空列表表示无需记录。
    """
    return [m.strip() for m in _MEMORY_MARKER.findall(reply or "") if m.strip()]
