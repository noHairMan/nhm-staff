"""连接层：一个进程一条 SQLite 连接，进程内串行访问，表结构由 models 的 ORM 模型说了算。

与旧版（bus.py 里手搓 sqlite3）的等价关系，改这里之前先看清：

* 一条共享连接 + 一把可重入锁 ⇒ 进程内所有库操作串行；跨进程（supervisor / api / cli 三个
  进程共写一个库文件）靠 WAL 加 SQLite 自己的写锁，和旧版一模一样。
* tx() 正常退出提交、异常回滚；ro() 只读不提交。
* 嵌套调用复用**同一线程已开的那个会话**（旧版靠 RLock + 同一条连接达成同一效果），
  所以「写事务里再调一个读辅助」不会另起连接、也不会自锁；提交权始终属于最外层。
* 只读会话里不许开写事务：旧版 `tx()` 嵌在查询中间会各自提交，那是悄悄丢数据的写法，
  现在直接抛错，逼调用方把读写分干净。
* 引擎按 **当前** config.DB_PATH 懒建：selftest 会把库指到临时目录，早绑死就写进真实库了。

坑（踩过一次，别再踩）：在事务里做反射必须用 `inspect(conn)`，不能用 `inspect(conn.engine)`。
StaticPool 下 engine 级 Inspector 会再借一次同一条 DBAPI 连接，用完回滚，
把当前事务里还没提交的语句一起抹掉——搬表的 INSERT/DROP 就是这么无声消失的。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Engine, create_engine, delete, event, inspect, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from . import config, models
from .models import Base, CursorRow, MetaRow, MessageRow, QueueStateRow, TurnRow

_OLD_MESSAGES = "_messages_old"
# 老 messages 表必须有的列，缺一张就不是「v2 结构」，别硬搬
_V2_COLUMNS = {"id", "room", "sender", "kind", "body", "meta", "ts"}


def now_iso() -> str:
    """全仓唯一的时间戳口径：UTC、ISO8601、精确到秒。

    秒级精度是有意的：messages.ts 靠它做「谁最后说话」的 MAX() 字符串比较，
    字典序 == 时间序只在格式统一时成立，别改成本地时区或带毫秒。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_LOCK = threading.RLock()
_LOCAL = threading.local()
_engine: Engine | None = None


def _make_engine(path: Path) -> Engine:
    eng = create_engine(
        f"sqlite:///{path.as_posix()}",
        poolclass=StaticPool,                  # 全进程共一条连接，与旧版 bus.db() 等价
        connect_args={"check_same_thread": False, "timeout": 5.0},
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _record):     # 每条新连接都要设：WAL 是连接级生效的
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=5000")
        finally:
            cur.close()

    return eng


def engine() -> Engine:
    """取引擎；第一次取时建库、迁移，并把 schema_version 记进 meta。

    发布时机很讲究：**迁移成功后**才把 _engine 交出去。先赋值再迁移的话，
    迁移中途撞一次锁（另一进程正持写锁）就会留下一个指向未迁移结构的引擎，
    整个进程之后每次读库都在错误结构上跑，而且再也不会重试迁移。
    """
    global _engine
    with _LOCK:
        if _engine is not None:
            return _engine
        config.ensure_dirs()
        eng = _make_engine(Path(config.DB_PATH))
        try:
            migrate(eng)
        except BaseException:
            eng.dispose()          # 没成就收回：下一次调用还会重试迁移
            _engine = None
            raise
        _engine = eng
        return _engine


def reconnect() -> None:
    """丢掉引擎与本线程会话，下次 engine() 按**当前** config.DB_PATH 重开。

    selftest 换临时库、以及 Windows 上释放文件句柄（不然临时目录删不掉）都靠它。
    """
    global _engine
    with _LOCK:
        s = getattr(_LOCAL, "session", None)
        if s is not None:
            s.close()
        _LOCAL.session = None
        _LOCAL.depth = 0
        _LOCAL.mode = ""
        if _engine is not None:
            _engine.dispose()
        _engine = None


# ---------------------------------------------------------------- 会话


def _session() -> Session:
    return sessionmaker(bind=engine(), expire_on_commit=False)()


@contextmanager
def _scope(mode: str) -> Iterator[Session]:
    """mode："tx" = 写事务（最外层提交），"ro" = 只读。"""
    with _LOCK:
        depth = getattr(_LOCAL, "depth", 0)
        if depth:
            if mode == "tx" and getattr(_LOCAL, "mode", "") != "tx":
                raise RuntimeError("写事务不能开在只读会话里：把调用方改成 db.tx()")
            _LOCAL.depth = depth + 1
            try:
                yield _LOCAL.session
            finally:
                _LOCAL.depth = depth
            return
        s = _session()
        _LOCAL.session, _LOCAL.depth, _LOCAL.mode = s, 1, mode
        try:
            yield s
            if mode == "tx":
                s.commit()
            elif s.new or s.dirty or s.deleted:
                # 只读会话退出时不回滚掉就算了，还悄悄丢数据——那比报错坏得多，所以报错。
                raise RuntimeError("只读会话里有写入（这些改动不会落库）：调用方改用 db.tx()")
        except BaseException:
            s.rollback()
            raise
        finally:
            _LOCAL.depth = 0
            _LOCAL.mode = ""
            _LOCAL.session = None
            s.close()


@contextmanager
def tx() -> Iterator[Session]:
    """写事务：正常退出提交、异常回滚。一个事务里多条语句（建表 + 导入种子）用它。"""
    with _scope("tx") as s:
        yield s


@contextmanager
def ro() -> Iterator[Session]:
    """只读会话。别在这里面写库——写不进去，会当场抛错。"""
    with _scope("ro") as s:
        yield s


# ---------------------------------------------------------------- 迁移


def _schema_version(conn: Connection) -> str | None:
    """库里记录的版本；meta 表还没有 = None（全新库）。"""
    if not inspect(conn).has_table("meta"):
        return None
    return conn.execute(select(MetaRow.value).where(MetaRow.key == "schema_version")).scalar()


def _stamp_version(conn: Connection) -> None:
    stmt = sqlite_insert(MetaRow).values(key="schema_version", value=models.SCHEMA_VERSION)
    conn.execute(stmt.on_conflict_do_update(index_elements=["key"],
                                           set_={"value": stmt.excluded.value}))


def _copy_old_messages(conn: Connection) -> None:
    """把老表的行按原 rowid 搬进新表。按 id 去重，所以搬一半崩了也能重跑。"""
    conn.execute(text(
        "INSERT INTO messages(seq,id,room,sender,kind,body,meta,ts) "
        f"SELECT rowid,id,room,sender,kind,body,meta,ts FROM {_OLD_MESSAGES} "
        "WHERE id NOT IN (SELECT id FROM messages)"))


def _migrate_in_place(conn: Connection) -> bool:
    """能不能把老结构原地搬到当前版本。返回 False = 搬不动，调用方去清运行数据。

    v3 唯一的结构改动是 messages 的主键：旧表 `id TEXT PRIMARY KEY`，rowid 是隐式的；
    新表把那个 rowid 显式命名成 `seq` 当主键，ORM 才有自增主键可用。因为 rowid 的取值
    本来就等于 seq，游标水位（存的是消息 id）不用重算，历史消息一条都不用丢——所以搬表，不清库。

    **每一步都得能重跑**：pysqlite 不会把 DDL 卷进事务（实测：BEGIN 之后 CREATE，再 ROLLBACK，
    表还在），所以 RENAME 落盘后进程被杀，下次开库看到的就只有 `_messages_old`。
    两个进程同时首启迁移也一样：先建出来的那个赢，后到的靠 checkfirst / IF EXISTS / 
    id NOT IN 变成空操作，而不是报「表已存在」。
    """
    insp = inspect(conn)
    cols = ({c["name"] for c in insp.get_columns("messages")}
            if insp.has_table("messages") else set())
    old_exists = insp.has_table(_OLD_MESSAGES)
    migrated = "seq" in cols

    if old_exists:
        # 上一次搬表没跑完：临时表就是那份历史，补完它，别当成脏表删掉
        if not migrated:
            if cols:
                return False        # 新表没建好、老表又是一副没见过的结构：交给兜底
            MessageRow.__table__.create(conn, checkfirst=True)
        _copy_old_messages(conn)
        conn.execute(text(f"DROP TABLE IF EXISTS {_OLD_MESSAGES}"))
        return True
    if migrated or not cols:
        return True                                  # 已是当前结构 / 全新库，没东西要搬
    if not _V2_COLUMNS <= cols:
        return False                                 # 结构对不上，别硬搬
    conn.execute(text(f"ALTER TABLE messages RENAME TO {_OLD_MESSAGES}"))
    # 老表的索引会跟着改名继续占着 ix_messages_room 这个名字，先腾出来
    conn.execute(text("DROP INDEX IF EXISTS ix_messages_room"))
    MessageRow.__table__.create(conn, checkfirst=True)
    _copy_old_messages(conn)
    conn.execute(text(f"DROP TABLE IF EXISTS {_OLD_MESSAGES}"))
    return True


# 兜底重建会**连结构一起**重来的表：代码不再认识它们的形状时，光清行没用（老结构
# 还在那儿杵着，新代码一写就报 no such column），必须 DROP 掉让 create_all 重建。
REBUILD_TABLES = ("messages", "cursors", "turns", "queue_state")


def _rebuild(conn: Connection) -> None:
    """搬不动时的兜底：把群聊的运行数据表整个重建，角色与 meta 一个字节都不动。

    这是本仓唯一被允许抹数据的代码路径。queue_state 也在其中——它是调度器的
    瞬时状态，留着只会显示「某某在思考」这种过期信息。
    """
    for name in (*REBUILD_TABLES, _OLD_MESSAGES):
        conn.execute(text(f"DROP TABLE IF EXISTS {name}"))


def _add_missing_columns(conn: Connection) -> None:
    """模型加了字段，老库自动 ALTER 补列——「加字段只改一处」的那一处就是 models。

    两种列补不了，直接跳过不猜：主键列（那种改动得走版本兜底）、
    以及没有默认值的非空列（SQLite 不允许往存量表上加）。
    """
    insp = inspect(conn)
    blocked: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            sd = col.server_default.arg.text if col.server_default is not None else None
            if col.primary_key or (sd is None and not col.nullable):
                # 主键补不了（得走版本重建），SQLite 也不让往存量表上加无默认值的非空列。
                # 这两种都别静默跳过——那会把失败推到第一次写库时，报一句看不懂的约束冲突。
                blocked.append(f"{table.name}.{col.name}")
                continue
            spec = f"{col.name} {col.type.compile(conn.dialect)}"
            if sd is not None:
                spec += f" NOT NULL DEFAULT {sd}"
            conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {spec}"))
    if blocked:
        raise RuntimeError(
            "这些列加不上存量表：" + ", ".join(blocked) +
            "。非主键列请给 models.py 里的列加 server_default；"
            "改主键请同时把 models.SCHEMA_VERSION 提一版（走重建/迁移路径）。")


def _add_missing_indexes(conn: Connection) -> None:
    """已存在的表被 create_all 整张跳过，新加的索引得自己补上。"""
    insp = inspect(conn)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {ix["name"] for ix in insp.get_indexes(table.name)}
        for ix in table.indexes:
            if ix.name not in have:
                ix.create(conn)


def migrate(eng: Engine) -> None:
    """建表 + 原地迁移 + 补列补索引 + 记版本。

    别指望"一个事务包住就原子"：SQLite 的 DDL 不在 pysqlite 的事务管辖里，RRENAME/CREATE
    都是当场落盘的。所以这里的安全性来自**每一步都可重入**（见 _migrate_in_place），
    失败就抛给 engine()，进程不会带着半个结构继续跑。
    """
    with _LOCK:
        with eng.begin() as conn:
            if _schema_version(conn) != models.SCHEMA_VERSION:
                if not _migrate_in_place(conn):
                    _rebuild(conn)
            Base.metadata.create_all(conn, checkfirst=True)
            _add_missing_columns(conn)
            _add_missing_indexes(conn)
            _stamp_version(conn)
