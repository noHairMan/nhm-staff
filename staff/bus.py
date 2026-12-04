"""消息总线：SQLite 群聊记录 + 每个员工的已读水位。

所有进程（supervisor、API、CLI 工具）都直接打开同一个库，
SQLite WAL 模式支持多进程读写。

规矩：INSERT 一律写显式列名（历史上位置式 VALUES 加列炸过一次）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id         TEXT PRIMARY KEY,          -- uuid
  room       TEXT NOT NULL,
  sender     TEXT NOT NULL,             -- 角色名 | '老板' | '系统'
  kind       TEXT NOT NULL DEFAULT 'msg', -- msg | sys | error
  body       TEXT NOT NULL,
  meta       TEXT NOT NULL DEFAULT '{}', -- json: {turn_id, cost_usd, mentions:[..], chain}
  ts         TEXT NOT NULL              -- ISO8601 UTC
);

CREATE TABLE IF NOT EXISTS cursors (
  room    TEXT NOT NULL,
  who     TEXT NOT NULL,
  last_id TEXT NOT NULL,               -- 该员工已读到的最后一条消息 id
  PRIMARY KEY (room, who)
);

CREATE TABLE IF NOT EXISTS turns (
  id         TEXT PRIMARY KEY,
  room       TEXT NOT NULL,
  who        TEXT NOT NULL,
  state      TEXT NOT NULL,            -- running | done | failed | timeout
  trigger    TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  cost_usd   REAL NOT NULL DEFAULT 0,
  error      TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  ended_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

SCHEMA_VERSION = "2"

_LOCK = threading.Lock()
_conn: sqlite3.Connection | None = None


def db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.ensure_dirs()
        c = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(_SCHEMA)
        row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            c.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (SCHEMA_VERSION,))
        elif row["value"] != SCHEMA_VERSION:
            # 旧结构与代码不匹配：v1 阶段直接重建（消息记录是开发数据，不值得迁移）
            c.executescript("DROP TABLE IF EXISTS messages; DROP TABLE IF EXISTS cursors;"
                            " DROP TABLE IF EXISTS turns;")
            c.executescript(_SCHEMA)
            c.execute("UPDATE meta SET value=? WHERE key='schema_version'", (SCHEMA_VERSION,))
        c.commit()
        _conn = c
    return _conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Message:
    id: str
    room: str
    sender: str
    kind: str
    body: str
    meta: dict
    ts: str

    def as_dict(self) -> dict:
        return {"id": self.id, "room": self.room, "sender": self.sender,
                "kind": self.kind, "body": self.body, "meta": self.meta, "ts": self.ts}


def post(room: str, sender: str, body: str, kind: str = "msg", meta: dict | None = None) -> Message:
    m = Message(uuid.uuid4().hex, room, sender, kind, body, meta or {}, now_iso())
    with _LOCK:
        c = db()
        c.execute("INSERT INTO messages(id,room,sender,kind,body,meta,ts) VALUES (?,?,?,?,?,?,?)",
                  (m.id, m.room, m.sender, m.kind, m.body,
                   json.dumps(m.meta, ensure_ascii=False), m.ts))
        c.commit()
    return m


def since(room: str, last_id: str | None, limit: int = 200) -> list[Message]:
    """返回 last_id 之后的消息（不含本身）；last_id 为空/失效则给最近 limit 条。"""
    with _LOCK:
        c = db()
        rows = []
        if last_id:
            anchor = c.execute("SELECT rowid FROM messages WHERE id=?", (last_id,)).fetchone()
            if anchor:
                rows = c.execute(
                    "SELECT * FROM messages WHERE room=? AND rowid>? ORDER BY rowid LIMIT ?",
                    (room, anchor["rowid"], limit)).fetchall()
        if not rows:
            rows = c.execute("SELECT * FROM messages WHERE room=? ORDER BY rowid DESC LIMIT ?",
                             (room, limit)).fetchall()
            rows = list(reversed(rows))
    return [_row_msg(r) for r in rows]


def history(room: str, before_id: str | None = None, limit: int = 50) -> list[Message]:
    """向前翻页用（web）。"""
    with _LOCK:
        c = db()
        if before_id:
            anchor = c.execute("SELECT rowid FROM messages WHERE id=?", (before_id,)).fetchone()
            rows = c.execute("SELECT * FROM messages WHERE room=? AND rowid<? ORDER BY rowid DESC LIMIT ?",
                             (room, anchor["rowid"] if anchor else -1, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM messages WHERE room=? ORDER BY rowid DESC LIMIT ?",
                             (room, limit)).fetchall()
    return [_row_msg(r) for r in reversed(rows)]


def _row_msg(r: sqlite3.Row) -> Message:
    try:
        meta = json.loads(r["meta"])
    except (json.JSONDecodeError, TypeError):
        meta = {}
    return Message(r["id"], r["room"], r["sender"], r["kind"], r["body"], meta, r["ts"])


def last_id(room: str) -> str | None:
    with _LOCK:
        row = db().execute("SELECT id FROM messages WHERE room=? ORDER BY rowid DESC LIMIT 1",
                           (room,)).fetchone()
    return row["id"] if row else None


def get_cursor(room: str, who: str) -> str | None:
    with _LOCK:
        row = db().execute("SELECT last_id FROM cursors WHERE room=? AND who=?", (room, who)).fetchone()
    return row["last_id"] if row else None


def set_cursor(room: str, who: str, last: str) -> None:
    with _LOCK:
        c = db()
        c.execute("INSERT INTO cursors(room,who,last_id) VALUES(?,?,?) "
                  "ON CONFLICT(room,who) DO UPDATE SET last_id=excluded.last_id", (room, who, last))
        c.commit()


def turn_start(room: str, who: str, trigger: str) -> str:
    tid = uuid.uuid4().hex
    with _LOCK:
        db().execute("INSERT INTO turns(id,room,who,state,trigger,started_at) VALUES (?,?,?,?,?,?)",
                     (tid, room, who, "running", trigger, now_iso()))
        db().commit()
    return tid


def turn_end(turn_id: str, state: str, *, session_id: str = "", cost: float = 0.0, error: str = "") -> None:
    with _LOCK:
        db().execute("UPDATE turns SET state=?, session_id=?, cost_usd=?, error=?, ended_at=? WHERE id=?",
                     (state, session_id, cost, error[:2000], now_iso(), turn_id))
        db().commit()


def turn_note(turn_id: str, note: str) -> None:
    """轮次还在跑时追加一条备注（比如第几次重试），供 /api/turns 观察。"""
    with _LOCK:
        db().execute("UPDATE turns SET error = error || CASE WHEN error='' THEN '' ELSE ' | ' END || ? "
                     "WHERE id=?", (note[:300], turn_id))
        db().commit()


def running_turns() -> list[dict]:
    with _LOCK:
        rows = db().execute("SELECT * FROM turns WHERE state='running' ORDER BY started_at").fetchall()
    return [dict(r) for r in rows]


def reap_stale_turns() -> int:
    """把上一代调度器被杀时留下的 running 轮次收尾，否则界面永远显示「思考中」。"""
    with _LOCK:
        c = db()
        rows = c.execute("SELECT id FROM turns WHERE state='running'").fetchall()
        for r in rows:
            c.execute("UPDATE turns SET state='failed', error=?, ended_at=? WHERE id=?",
                      ("调度器重启，该轮次已成为孤儿", now_iso(), r["id"]))
        c.commit()
    return len(rows)


def recent_turns(limit: int = 50) -> list[dict]:
    with _LOCK:
        rows = db().execute("SELECT * FROM turns ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def totals() -> dict:
    with _LOCK:
        c = db()
        row = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd),0) AS cost FROM turns").fetchone()
        msgs = c.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
    return {"turns": row["n"], "cost_usd": round(row["cost"], 4), "messages": msgs}


def all_cursors(room: str) -> dict[str, str]:
    with _LOCK:
        rows = db().execute("SELECT who, last_id FROM cursors WHERE room=?", (room,)).fetchall()
    return {r["who"]: r["last_id"] for r in rows}
