"""schemas 公共基类：_Model（自 schemas.py 拆出，M1）。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class _Model(BaseModel):
    """公共基类：允许从 ORM 行/任意带属性的对象直接校验，省一遍手工映射。"""

    model_config = ConfigDict(from_attributes=True)
