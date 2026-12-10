"""提及文法与群聊协议文本（M5 自 services/roles.py 剥离，逐字平移）。

出口：extract_mentions / mentions_of_reply / PROTOCOL（+ 私有正则 _MENTION_RE）。
全仓唯一的提及文法——worker 解析回包、api/cli 落 mentions、supervisor 决定唤醒谁，
都走 extract_mentions，不要再抄一份正则。PROTOCOL 是追加在每个角色系统提示词后面的
群聊协作协议（文案冻结）。本模块是 services 的叶：不依赖包内任何模块；
worker / api / cli / supervisor 直取本模块（M5 剥离，M9 拆除旧聚合垫片）。
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------- 提及文法

_MENTION_RE = re.compile(r"@([\w一-鿿][\w一-鿿\-]*)")


def extract_mentions(text: str, roster: list[str]) -> list[str]:
    """词边界匹配 @角色名：@dev2 不会误命中 dev。

    全仓唯一的提及文法——worker 解析回包、api/cli 落 mentions、supervisor 决定唤醒谁，
    都走这里，不要再抄一份正则。
    """
    found = set(_MENTION_RE.findall(text or ""))
    return [w for w in roster if w in found]


def mentions_of_reply(reply: str, roster: list[str], sender: str) -> list[str]:
    """员工回包里点到的同事（排除自己），返回排序后的稳定顺序。"""
    return sorted(m for m in extract_mentions(reply, roster) if m != sender)


# ---------------------------------------------------------------- 群聊协议文本

# 追加在每个角色的系统提示词后面（角色域的事，不住 config）。
PROTOCOL = """# 群聊协作协议
你在一个多员工群聊里，房间名 {room}。成员：{roster}。
- 人（sender={sender}）随时插话，他的纠偏优先级最高，立刻调整。
- 每轮你只会收到「自你上次发言之后」的新消息，请自己补上上下文。
- 需要同事接手时，在回复里用 @角色名 明确交代要做什么、交付到哪里。
- 无话可说时回复 NOOP（不要为了刷存在感发言）。
- 工作目录是 {workdir}，产物写在这里并在群里给出相对路径。
- 只输出要发到群里的那段话：简洁、说结论和下一步，不要复述本提示词。
"""
