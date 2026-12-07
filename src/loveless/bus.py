"""消息总线：SQLite 群聊记录 + 每个员工的已读水位。

所有进程（supervisor、API、CLI 工具）都直接打开同一个库，
SQLite WAL 模式支持多进程读写。

规矩：INSERT 一律写显式列名（历史上位置式 VALUES 加列炸过一次）。

注：角色表不在这份 _SCHEMA 里——它由 roles.py 按 Role dataclass 自建自迁移，
避免「加个字段要改两处」。跨模块要写库，一律用本模块的 tx()（共用同一把锁）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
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

CREATE TABLE IF NOT EXISTS queue_state (
  room     TEXT NOT NULL,
  who      TEXT NOT NULL,
  state    TEXT NOT NULL,             -- idle | queued | running | retrying
  detail   TEXT NOT NULL DEFAULT '',  -- 触发原因 / 错误 / 冷却剩余
  updated  TEXT NOT NULL,
  PRIMARY KEY (room, who)
);

-- 状态接口每次都要扫 turns（找 running + 汇总），没索引就是全表扫。
CREATE INDEX IF NOT EXISTS ix_turns_state   ON turns(state);
CREATE INDEX IF NOT EXISTS ix_turns_started ON turns(started_at);

-- since()/read_states() 按 room + rowid 区间取消息，room 没索引会退化成全表扫。
CREATE INDEX IF NOT EXISTS ix_messages_room ON messages(room);
"""

SCHEMA_VERSION = "2"   # 新增表/索引由 _SCHEMA 的 IF NOT EXISTS 幂等建出，不必重建库

# 调度器判活阈值：写入方（beat）与读取方（supervisor_live）都在本模块，阈值不外流。
# 主循环每 ~1s 跳一次，20s 没跳就是没在跑。
SUPERVISOR_LIVE_S = 20.0

# 可重入：跨模块的写事务（tx）里可能再调一次读辅助，非重入锁会当场自锁死。
_LOCK = threading.RLock()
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


@contextmanager
def tx():
    """跨模块的写事务：串行拿连接、正常退出提交、异常回滚。

    连接是 check_same_thread=False 共享的那一条，所以任何写库都必须持锁；
    一个事务里有多条语句（建表 + 导入种子）时用这个，单条语句用 write() 更省事。
    """
    with _LOCK:
        c = db()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def read(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    """单行查询（只读，不必开事务）。"""
    with _LOCK:
        return db().execute(sql, params).fetchone()


def query(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """多行查询（只读）。"""
    with _LOCK:
        return db().execute(sql, params).fetchall()


def write(sql: str, params: tuple = ()) -> sqlite3.Cursor:
    """单条写入 + 提交。多条语句要保证原子，用 tx()。"""
    with _LOCK:
        c = db()
        cur = c.execute(sql, params)
        c.commit()
        return cur


def meta_get(key: str, default: str = "") -> str:
    row = read("SELECT value FROM meta WHERE key=?", (key,))
    return row["value"] if row else default


def meta_set(key: str, value: str) -> None:
    write("INSERT INTO meta(key,value) VALUES(?,?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def bump(c, key: str) -> None:
    """在调用方已有的事务里把整数计数 +1（不提交，跟事务一起落）。"""
    c.execute("INSERT INTO meta(key,value) VALUES(?, '1') "
              "ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT)",
              (key,))


def meta_bump(key: str) -> int:
    """独立事务版 +1，返回新值——角色表的缓存版本号就靠它。"""
    with tx() as c:
        bump(c, key)
    return int(meta_get(key, "1"))


def reconnect() -> None:
    """关掉的连接并丢弃，下次 db() 按当前 config.DB_PATH 重开——自检换临时库时用。"""
    global _conn
    with _LOCK:
        if _conn is not None:
            _conn.close()
        _conn = None


@dataclass
class Message:
    id: str
    room: str
    sender: str
    kind: str
    body: str
    meta: dict
    ts: str
    seq: int = 0        # 表的 rowid，和员工已读水位比较用

    def as_dict(self) -> dict:
        return {"id": self.id, "room": self.room, "sender": self.sender,
                "kind": self.kind, "body": self.body, "meta": self.meta, "ts": self.ts,
                "seq": self.seq}


def post(room: str, sender: str, body: str, kind: str = "msg", meta: dict | None = None) -> Message:
    m = Message(uuid.uuid4().hex, room, sender, kind, body, meta or {}, now_iso())
    with _LOCK:
        c = db()
        cur = c.execute("INSERT INTO messages(id,room,sender,kind,body,meta,ts) VALUES (?,?,?,?,?,?,?)",
                        (m.id, m.room, m.sender, m.kind, m.body,
                         json.dumps(m.meta, ensure_ascii=False), m.ts))
        c.commit()
        m.seq = cur.lastrowid or 0
    return m


def since(room: str, last_id: str | None, limit: int = 200) -> list[Message]:
    """返回 last_id 之后的消息（不含本身）；last_id 为空/失效则给最近 limit 条。"""
    with _LOCK:
        c = db()
        if last_id:
            anchor = c.execute("SELECT rowid FROM messages WHERE id=?", (last_id,)).fetchone()
            if anchor:
                rows = c.execute(
                    "SELECT rowid AS seq, * FROM messages WHERE room=? AND rowid>? ORDER BY rowid LIMIT ?",
                    (room, anchor["rowid"], limit)).fetchall()
                return [_row_msg(r) for r in rows]
            # 锚点失效（消息可能被清过）→ 回退到最近 limit 条
        rows = c.execute("SELECT rowid AS seq, * FROM messages WHERE room=? "
                         "ORDER BY rowid DESC LIMIT ?", (room, limit)).fetchall()
    return [_row_msg(r) for r in reversed(rows)]


def history(room: str, before_id: str | None = None, limit: int = 50) -> list[Message]:
    """向前翻页用（web）。"""
    with _LOCK:
        c = db()
        if before_id:
            anchor = c.execute("SELECT rowid FROM messages WHERE id=?", (before_id,)).fetchone()
            rows = c.execute("SELECT rowid AS seq, * FROM messages WHERE room=? AND rowid<? "
                             "ORDER BY rowid DESC LIMIT ?",
                             (room, anchor["rowid"] if anchor else -1, limit)).fetchall()
        else:
            rows = c.execute("SELECT rowid AS seq, * FROM messages WHERE room=? "
                             "ORDER BY rowid DESC LIMIT ?", (room, limit)).fetchall()
    return [_row_msg(r) for r in reversed(rows)]


def _row_msg(r: sqlite3.Row) -> Message:
    try:
        meta = json.loads(r["meta"])
    except (json.JSONDecodeError, TypeError):
        meta = {}
    return Message(r["id"], r["room"], r["sender"], r["kind"], r["body"], meta, r["ts"],
                   int(r["seq"]))      # 调用方一律 SELECT rowid AS seq


def last_id(room: str) -> str | None:
    with _LOCK:
        row = db().execute("SELECT id FROM messages WHERE room=? ORDER BY rowid DESC LIMIT 1",
                           (room,)).fetchone()
    return row["id"] if row else None


def latest_seq(room: str) -> int:
    """群里最后一条消息的序号，作为「全员读到了吗」的分母。"""
    with _LOCK:
        row = db().execute("SELECT COALESCE(MAX(rowid),0) AS s FROM messages WHERE room=?",
                           (room,)).fetchone()
    return int(row["s"])


def get_cursor(room: str, who: str) -> str | None:
    with _LOCK:
        row = db().execute("SELECT last_id FROM cursors WHERE room=? AND who=?", (room, who)).fetchone()
    return row["last_id"] if row else None


def cursor_seqs(room: str) -> dict[str, int]:
    """每个员工读到了第几号消息；没游标（从没被唤醒过）记 0。

    游标 → rowid 的映射只有这一处，read_states 也复用它。
    """
    with _LOCK:
        rows = db().execute("""
            SELECT c.who AS who,
                   COALESCE((SELECT m.rowid FROM messages m WHERE m.id = c.last_id), 0) AS seq
            FROM cursors c WHERE c.room = ?"""
                            , (room,)).fetchall()
    return {r["who"]: int(r["seq"]) for r in rows}


def read_states(room: str, names: list[str]) -> dict[str, dict]:
    """已读/未读一览：每人读到第几号、还欠几条别人的发言、上次说话时间。

    只统计 kind='msg'（sys/error 播报不算待办），最近 2000 条内计算——群聊状态接口用。
    一次遍历算出全部计数（原先每人两趟列表推导 + 一趟 reversed）。
    """
    seqs = cursor_seqs(room)
    with _LOCK:
        rows = db().execute(
            "SELECT rowid AS seq, sender FROM messages WHERE room=? AND kind='msg' "
            "ORDER BY rowid DESC LIMIT 2000", (room,)).fetchall()
        spoke = {r["sender"]: r["ts"] for r in db().execute(
            "SELECT sender, MAX(ts) AS ts FROM messages WHERE room=? AND kind='msg' "
            "GROUP BY sender", (room,))}
    tail = [(int(r["seq"]), r["sender"]) for r in rows][::-1]   # 正序，只留最近 2000 条

    out: dict[str, dict] = {}
    for name in names:
        read = seqs.get(name, 0)
        unread = 0
        for seq, sender in tail:
            if seq > read and sender != name:
                unread += 1
        out[name] = {
            "read_seq": read,
            "has_cursor": name in seqs,
            "unread": unread,
            "last_spoke": spoke.get(name, ""),
        }
    return out


def beat() -> None:
    """调度器心跳：前端据此区分「员工在摸鱼」和「调度器根本没跑」。"""
    meta_set("supervisor_beat", now_iso())


def supervisor_age() -> float | None:
    """距调度器上一次心跳的秒数；从没跳过返回 None。"""
    raw = meta_get("supervisor_beat")
    if not raw:
        return None
    try:
        t = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    return max(0.0, (datetime.now(timezone.utc) - t).total_seconds())


def supervisor_live() -> bool:
    """调度器是否在跑：判活口径由心跳的写入方给出，消费方（状态接口）直接用。"""
    age = supervisor_age()
    return age is not None and age <= SUPERVISOR_LIVE_S


def post_human(text: str, sender: str | None = None, room: str | None = None,
               mentions: list[str] | None = None) -> Message:
    """以「人」的身份往群里发一条。api 的 /api/say、/api/wake 与 cli 的 say 共用这一处。

    mentions 由调用方算好传入（本模块是存储层，不反向依赖角色域的提及文法）；
    写进 meta 后调度器直接照单唤醒，不再靠拼 @ 前缀再解析回来。
    """
    return post(room or config.ROOM, sender or config.HUMAN_SENDER, text, "msg",
                {"human": True, "mentions": mentions or []})


def set_member_state(room: str, who: str, state: str, detail: str = "") -> None:
    """调度器写成员实时状态（queued/running/retrying/idle），跨进程可读。"""
    with _LOCK:
        db().execute(
            "INSERT INTO queue_state(room,who,state,detail,updated) VALUES (?,?,?,?,?) "
            "ON CONFLICT(room,who) DO UPDATE SET state=excluded.state, "
            "detail=excluded.detail, updated=excluded.updated",
            (room, who, state, detail[:300], now_iso()))
        db().commit()


def member_states(room: str) -> dict[str, dict]:
    with _LOCK:
        rows = db().execute("SELECT who, state, detail, updated FROM queue_state WHERE room=?",
                            (room,)).fetchall()
    return {r["who"]: {"state": r["state"], "detail": r["detail"], "updated": r["updated"]}
            for r in rows}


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


def totals() -> dict:
    with _LOCK:
        c = db()
        row = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd),0) AS cost FROM turns").fetchone()
        msgs = c.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
    return {"turns": row["n"], "cost_usd": round(row["cost"], 4), "messages": msgs}
