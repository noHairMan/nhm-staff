"""ORM 层：表结构用 SQLAlchemy 声明式模型定义，行 ↔ schemas 记录的转换也在这里。

规矩（改这张表之前先读）：

1. **列定义 = 这里**，不再有第二份 DDL。db.migrate() 会建表、给老库 ALTER 补列、
   补建缺失的索引，所以「加一个字段」= 改一次模型（外加把 Role 的字段也加上——
   selftest 的 t_role_fields_and_columns_stay_in_sync 会咬漏改的人）。
2. **非主键列一律带 server_default**，否则 SQLite 不给存量表加非空列，轻量迁移会跳过它。
3. **ORM 对象不出会话**：所有读取都在 db.ro()/db.tx() 的 with 块里转成 schemas 记录再返回。
   这样身份映射不会跨请求复活，自检换库时也不会读到上一轮的旧行。
4. messages 的主键是 `seq`（INTEGER PRIMARY KEY 即 SQLite 的 rowid，由数据库发号，
   多进程并发插入也不撞号）；`id` 是应用生成的 uuid，唯一索引供游标按 id 定位。

M3 起按域拆为 chat / role / llm 三个子模块（自 models.py 拆出），__init__ 显式转口
全部旧公共名：`from loveless.models import X` 与 `models.X` 属性访问全仓零改动。
"""

# 基座（版本号/声明式基类/宽容 JSON 列/meta 行）住在 core/db.py，M2 的临时转口
# 至此由 __init__ 正式承担：selftest 的 models.SCHEMA_VERSION / models.MetaRow
# 引用与 roles 的 from .models import MetaRow 保持零改动。
from ..core.db import Base, JsonList, JsonDict, MetaRow, SCHEMA_VERSION
from .chat import CursorRow, MessageRow, QueueStateRow, TurnRow
from .group import GroupRow
from .llm import LLMProfileRow
from .role import RoleRow, role_values

# 旧公共名显式 re-export（不用 import *）：与 schemas/__init__ 同一纪律（M3 拆包）。
__all__ = [
    "MessageRow", "CursorRow", "TurnRow", "QueueStateRow",
    "RoleRow", "role_values",
    "GroupRow",
    "LLMProfileRow",
    "Base", "JsonList", "JsonDict", "MetaRow", "SCHEMA_VERSION",
]
