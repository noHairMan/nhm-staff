"""schemas 常量与字面量枚举（自 schemas.py 拆出，M1）。"""

from typing import Literal


# 角色字段的默认值只写在这里一次：Role 的字段默认、models.to_role 的读时兜底、
# seed.from_dict 的导入兜底、以及下面那两组合法取值，都引用这两个常量，
# 不许再各抄一份字面量（历史上 model/effort/permission_mode/wake_on 的默认值抄过三份）。
DEFAULT_PERMISSION_MODE = "acceptEdits"
DEFAULT_WAKE_ON = "@me"

# 合法取值集合：api 校验、cli 选项、前端下拉、roles.check_enums 都指这里
# （值照抄 claude CLI，别改成 snake_case）。
PERMISSION_MODES = ("manual", DEFAULT_PERMISSION_MODE, "auto", "bypassPermissions")
WAKE_ONS = (DEFAULT_WAKE_ON, "*", "off")


# 出体枚举的分工，别搞反：
#   - 值由我们自己算出来的（Member.status 是 queue_state + 水位映射出来的）→ 用 Literal，
#     它能真拦住「新增一个状态、前端查样式表拿到 undefined 就渲染成空胶囊」；
#   - 值直接从库里读出来的（Message.kind / Turn.state）→ 用 str。
#     库里躺着过什么值没人保证（手工 UPDATE、从更早的备份回灌、以后新增一种 kind），
#     一行脏值就够让 /api/messages 整页 500、SSE 首帧后断流、每个员工每轮 bus.since() 抛错。
#     旧版是透传的，这次不在这里变严格。
MemberStatus = Literal["working", "queued", "cooldown", "waiting", "idle", "offline"]


# 密钥字段名：读接口必须脱敏，写 yaml 必须排除，全仓指这一处。
SECRET_FIELDS = ("auth_token", "api_key")
