"""长期记忆：让 agent 记住跨 session 的重要信息。

每个角色一个 JSON 文件，存储关键决策、偏好和教训。
记忆在 agent 回复时通过 🧠 标记自动提取，下次唤醒时注入系统提示词。
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from .. import config

MAX_ENTRIES = 20  # 每个角色最多保留的记忆条数
# 一次追加 = load → 去重 → 裁剪 → save，是一段读改写；多个员工线程可能同时写
# 同一个角色（重派、心跳），不整体互斥就会后写覆盖前写。
_LOCK = threading.Lock()


def _path(role_name: str) -> Path:
    """角色记忆文件路径。"""
    name = (role_name or "").strip()
    if not name or Path(name).name != name:
        raise ValueError(f"非法角色名：{role_name!r}")
    config.ensure_dirs()
    return config.MEMORY_DIR / f"{name}.json"


def _norm(content) -> str:
    """比较用的归一化文本：折叠空白 + 忽略大小写，让「同一句话的两种排版」算同一条。"""
    return " ".join(str(content or "").split()).casefold()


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
    except (json.JSONDecodeError, OSError):
        return []
    # 只认 dict 条目：文件被手改坏 / 老格式留下行字符串时，调用方不必再各自判类型
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []


def save(role_name: str, memories: list[dict]) -> None:
    """覆盖写入角色的所有记忆（先写 .tmp 再原子替换，崩在半路也不会留下截断的 JSON）。"""
    p = _path(role_name)
    tmp = p.with_name(p.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(json.dumps(memories, ensure_ascii=False, indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def append(role_name: str, content: str, source: str = "") -> bool:
    """追加一条记忆：同内容（折叠空白 + 忽略大小写）算同一条，沿用原文、只刷新时间与
    来源并挪到末尾；同时裁剪到 MAX_ENTRIES 条（保留最新）。返回是否真的写入。
    """
    collapsed = " ".join(str(content or "").split())   # 存进文件的写法：只折叠空白，大小写照留
    if not collapsed:
        return False
    key = collapsed.casefold()
    with _LOCK:
        memories = load(role_name)
        dup = next((m for m in memories if _norm(m.get("content")) == key), None)
        memories = [m for m in memories if m is not dup]
        memories.append({
            "content": dup["content"] if dup else collapsed,
            "ts": datetime.now(timezone.utc).isoformat(),
            "source": source or (dup.get("source", "") if dup else ""),
        })
        # 防止无限增长：只保留最近 MAX_ENTRIES 条
        if len(memories) > MAX_ENTRIES:
            memories = memories[-MAX_ENTRIES:]
        save(role_name, memories)
    return True


def format_for_prompt(role_name: str, max_items: int = 5) -> str:
    """格式化记忆，用于注入系统提示词。

    返回空字符串表示无记忆，否则返回格式化后的文本块。
    只取最近 max_items 条，避免 prompt 膨胀。
    """
    memories = load(role_name)
    if not memories:
        return ""

    lines: list[str] = []
    for m in memories[-max_items:]:
        body = str(m.get("content") or "").strip()   # 缺 content 的条目跳过，别 KeyError 打断唤醒
        if body:
            lines.append(f"- {body}")
    if not lines:
        return ""
    return "\n".join(["## 你的长期记忆（跨 session 的重要信息，优先参考）", *lines])


# agent 回复中用 🧠 前缀标记需要记住的内容
_MEMORY_MARKER = re.compile(r"🧠\s*(.+)")


def extract_from_reply(reply: str) -> list[str]:
    """从 agent 回复中提取 🧠 标记的记忆条目。

    agent 被引导在回复中用 `🧠 内容` 标记值得长期记住的信息。
    返回提取到的内容列表（已去空白），空列表表示无需记录。
    """
    return [m.strip() for m in _MEMORY_MARKER.findall(reply or "") if m.strip()]
