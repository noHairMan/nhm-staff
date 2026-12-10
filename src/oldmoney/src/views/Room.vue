<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, subscribe } from '../api/client'
import type { Group, Member, Message, Status, WorkFile } from '../types'

// App 壳传进来的「当前页签是不是群聊」：窄屏浮动按钮只在群聊页出现
const props = defineProps<{ active?: boolean }>()
// 空态引导去角色包/组合页创建，App 壳负责切页签
const emit = defineEmits<{ (e: 'goRoles'): void; (e: 'goGroups'): void }>()

// 与后端 config.HUMAN_SENDER 默认值一致：界面靠它区分管理员发言与员工发言
const HUMAN = '管理员'

// 多组合：groupList 是组合花名册，room 是当前选中的组合（组合名即房间名）。
// 消息流 / SSE / 发言 / 状态页全部按 room 作用域；切组合 = 换一条群聊。
const groupList = ref<Group[]>([])
const room = ref('')
const msgs = ref<Message[]>([])
const draft = ref('')
const status = ref<Status | null>(null)
const files = ref<WorkFile[]>([])
const live = ref(false)
const sending = ref(false)
const connecting = ref(false) // 手动「重试连接」进行中
const error = ref('')
const sideOpen = ref(false)   // 窄屏（≤900px）状态侧栏抽屉的开合
const showJump = ref(false)   // 上翻读历史时浮出「回到底部」

let stop: (() => void) | null = null
let poll: number | null = null
let scrollQueued = false
const log = ref<HTMLElement | null>(null)

// 窄屏断点与全局样式一致（≤900px 侧栏变覆盖式抽屉）；拖宽窗口时自动收起，避免遮罩残留
const wideMq = window.matchMedia('(min-width: 901px)')
const onWide = () => {
  if (wideMq.matches) sideOpen.value = false
}
// Esc 也能收起侧栏抽屉
const onKey = (e: KeyboardEvent) => {
  if (e.key === 'Escape' && sideOpen.value) sideOpen.value = false
}

const byId = new Set<string>()
function push(m: Message) {
  if (byId.has(m.id)) return
  // 追加前先记贴底状态：只有本来就在底部附近（距底 ≤80px）才自动跟随最新；
  // 用户上翻读历史时不打扰，改为浮出「回到底部」按钮
  const el = log.value
  const stick = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 80
  byId.add(m.id)
  msgs.value.push(m)
  if (msgs.value.length > 400) {
    const gone = msgs.value.splice(0, msgs.value.length - 400)
    gone.forEach((g) => byId.delete(g.id))
  }
  if (scrollQueued) return // 同帧内多条消息共用一次滚动
  scrollQueued = true
  requestAnimationFrame(() => {
    scrollQueued = false
    if (stick && log.value) log.value.scrollTop = log.value.scrollHeight
    else updateJump()
  })
}

// 管理员自己发言后强制回底：这是其主动动作，无论之前翻到哪都跟着最新一条
function forceBottom() {
  showJump.value = false
  requestAnimationFrame(() => {
    if (log.value) log.value.scrollTop = log.value.scrollHeight
  })
}

// 距底 ≥80px 就浮出回底按钮，贴底则收起
function updateJump() {
  const el = log.value
  if (!el) return
  showJump.value = el.scrollHeight - el.scrollTop - el.clientHeight >= 80
}

function jumpToBottom() {
  showJump.value = false
  if (log.value) log.value.scrollTop = log.value.scrollHeight
}

function cls(m: Message) {
  if (m.kind === 'error') return 'err'
  if (m.kind === 'sys') return 'sys'
  return m.sender === HUMAN ? 'human' : 'ai'
}

// 后端给的是 UTC ISO，直接截字符串会在东八区少显示 8 小时；与 Roles 的 fmtTime 同口径
function time(ts: string) {
  const d = new Date(ts)
  return Number.isNaN(d.getTime()) ? ts : d.toLocaleTimeString()
}
const partsCache = new Map<string, { t: string; at: boolean }[]>()
function parts(text: string) {
  // 高亮 @角色名：同一段文本随每次状态刷新重复渲染，切一次存下来即可
  let p = partsCache.get(text)
  if (!p) {
    p = text.split(/(@[\w一-鿿-]+)/g).map((t) => ({ t, at: t.startsWith('@') }))
    if (partsCache.size > 600) partsCache.clear()
    partsCache.set(text, p)
  }
  return p
}

// 身份色相：按名字哈希 0~7，喂给 .avatar / .msg.ai 左边条 / .mbar / .mrow b（设计系统配方）
const hue = (name: string) => [...name].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 0) % 8
// monogram 头像文字：取名字前两字
const monogram = (name: string) => [...name].slice(0, 2).join('')

// 回车族发送：Enter / Ctrl+Enter / Cmd+Enter 都发，Shift+Enter 留给换行；
// 输入法组词中的回车（isComposing / keyCode 229）不算，不然组词被打断还会发错内容
function onEnter(e: KeyboardEvent) {
  if (e.key !== 'Enter' || e.shiftKey) return
  if (e.isComposing || e.keyCode === 229) return
  e.preventDefault()
  say(draft.value)
}

async function loadGroups() {
  try {
    const g = await api.groups()
    groupList.value = g.groups
    // 当前组合被删了（或首次进入没选）：退到第一个组合；一个都没有就保持空串走空态
    if (room.value && !g.groups.some((x) => x.name === room.value)) room.value = ''
    if (!room.value && g.groups.length) room.value = g.groups[0].name
  } catch {
    /* 后端没起，界面上已提示离线 */
  }
}

async function refreshStatus() {
  try {
    const [s, w] = await Promise.all([api.status(room.value || undefined), api.workdir()])
    status.value = s
    files.value = w.files
  } catch {
    /* 后端没起，界面上已提示离线 */
  }
}

// 接力高峰期 SSE 连着来消息：合并成一次刷新
let statusDue: number | null = null
function refreshSoon() {
  if (statusDue !== null) return
  statusDue = window.setTimeout(() => {
    statusDue = null
    void refreshStatus()
  }, 300)
}

async function say(text: string) {
  const t = text.trim()
  if (!t || sending.value) return
  sending.value = true
  error.value = ''
  try {
    await api.say(t, room.value || undefined)
    draft.value = ''
    await tick()
    refreshStatus()
    forceBottom()
  } catch (e) {
    error.value = `发送失败：${(e as Error).message}（后端在跑吗？uv run loveless api）`
  } finally {
    sending.value = false
  }
}

async function tick() {
  try {
    const r = await api.messages(msgs.value[msgs.value.length - 1]?.id, room.value || undefined)
    r.messages.forEach(push)
    live.value = true
    error.value = ''
  } catch (e) {
    live.value = false
    if (!msgs.value.length) error.value = `连不上后端：${(e as Error).message}`
  }
}

// 手动重试：补拉一次消息与状态，成功即清掉离线提示（error 由 tick 自己清）
async function retry() {
  connecting.value = true
  try {
    await tick()
    await refreshStatus()
  } finally {
    connecting.value = false
  }
}

/** 打开 SSE：切组合时会先停旧流再开新流（room 参数决定订阅哪个房间）。 */
function openStream() {
  stop?.()
  stop = subscribe(
    (m) => {
      push(m)
      if (m.kind !== 'msg' || m.sender !== HUMAN) refreshSoon()
    },
    () => {
      // 断线 → 离线，轮询兜底
      live.value = false
    },
    () => {
      // hello / 重连 → 在线 + 补差
      live.value = true
      void tick()
    },
    room.value || undefined,
  )
}

// 切组合：换一条群聊——清空消息缓冲、重拉首页、重开 SSE、刷一次状态
watch(room, async (r, old) => {
  if (r === old) return
  msgs.value = []
  byId.clear()
  error.value = ''
  if (!r) return
  openStream()
  await tick()
  refreshStatus()
})

onMounted(async () => {
  // loadGroups 会把 room 从 '' 设为第一个组合 → 触发下面的 room watch：
  // 首页消息、SSE 流、状态刷新都只走 watch 这一条路，不在挂载里再拉一遍（双流竞态）
  await loadGroups()
  refreshStatus()
  poll = window.setInterval(() => {
    refreshStatus()
    // 组合花名册低频变化：每 4s 顺带对齐一次（组合页增删后回到群聊页 4s 内生效）
    loadGroups()
    if (!live.value) void tick()
  }, 4000) as unknown as number
  wideMq.addEventListener('change', onWide)
  window.addEventListener('keydown', onKey)
})

// 切去别的页签时收起抽屉，回来不带着遮罩
watch(
  () => props.active,
  (v) => {
    if (!v) sideOpen.value = false
  },
)

onBeforeUnmount(() => {
  stop?.()
  if (poll) clearInterval(poll)
  if (statusDue !== null) clearTimeout(statusDue)
  wideMq.removeEventListener('change', onWide)
  window.removeEventListener('keydown', onKey)
})

const members = computed(() => status.value?.members ?? [])
const running = computed(() => status.value?.running ?? [])
const supLive = computed(() => status.value?.supervisor_live ?? false)

const ST: Record<Member['status'], { t: string; c: string }> = {
  working: { t: '思考中', c: 'work' },
  queued: { t: '排队中', c: 'queue' },
  cooldown: { t: '退避冷却', c: 'cool' },
  waiting: { t: '有待办', c: 'wait' },
  idle: { t: '已读完', c: 'idle' },
  offline: { t: '调度器未启动', c: 'off' },
  unknown: { t: '未知', c: 'off' },
}
const st = (s: Member['status']) => ST[s]

/** 已读回执：游标 >= 消息 seq 即已读（发送者自己不算）。整表一次算好，别每行渲染都筛一遍 members */
const receipts = computed(() => {
  const bySeq = new Map<number, { read: string[]; unread: string[] }>()
  if (!members.value.length) return bySeq
  for (const m of msgs.value) {
    if (!m.seq || m.kind !== 'msg') continue
    const read: string[] = []
    const unread: string[] = []
    for (const x of members.value) {
      if (x.name === m.sender) continue
      const hit = x.read_seq >= m.seq ? read : unread
      hit.push(x.name)
    }
    bySeq.set(m.seq, { read, unread })
  }
  return bySeq
})
const NO_RECEIPT = { read: [], unread: [] }
const receipt = (m: Message) => receipts.value.get(m.seq) ?? NO_RECEIPT

// 回执名单最多亮 3 人，其余折成「等 N 人」；全量名单挂在 title 里，信息不丢
function rcptLine(names: string[]) {
  if (names.length <= 3) return names.join(' ')
  return `${names.slice(0, 3).join(' ')} 等 ${names.length} 人`
}

const ago = (ts: string) => {
  if (!ts) return '从没说过话'
  const s = (Date.now() - new Date(ts).getTime()) / 1000
  if (s < 60) return `${Math.max(1, Math.round(s))} 秒前`
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`
  if (s < 86400) return `${Math.round(s / 3600)} 小时前`
  return `${Math.round(s / 86400)} 天前`
}

/** 已读进度条：他的游标 / 群里最新消息号 */
function barWidth(x: Member) {
  const latest = status.value?.latest_seq ?? 0
  if (!latest) return '0%'
  return `${Math.min(100, Math.round((x.read_seq / latest) * 100))}%`
}

// 长路径只显示「…/末两级目录/文件名」，全路径挂 title
function shortPath(p: string) {
  const segs = p.split(/[\\/]/).filter(Boolean)
  if (segs.length <= 3) return p
  return '…/' + segs.slice(-3).join('/')
}
// 文件大小人话化：B / KB / MB，走等宽右对齐不抖动
function fileSize(n: number) {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}
</script>

<template>
  <div class="body">
    <div class="main">
      <!-- 组合切换条：一条组合一个频道；空花名册时给「去建组合」的引导 -->
      <div class="rooms" role="tablist" aria-label="组合切换">
        <button
          v-for="g in groupList"
          :key="g.name"
          role="tab"
          :class="['room-tab', { on: g.name === room }]"
          :aria-selected="g.name === room"
          :title="g.note || g.name"
          @click="room = g.name"
        >
          <span :class="['dot', g.name === room ? 'on' : '']" />
          {{ g.name }}
          <span class="cnt">{{ g.members.length }}</span>
        </button>
        <button v-if="!groupList.length" class="room-tab none" @click="emit('goGroups')">
          还没有组合，去「组合」页建一个 →
        </button>
        <span class="spacer" />
        <span v-if="room" class="dim cur" :title="room">当前：{{ room }}</span>
      </div>

      <div ref="log" class="log" role="log" aria-label="群聊消息" @scroll="updateJump">
        <!-- 首次连不上：给启动命令 + 重试按钮，别让用户干瞪眼 -->
        <div v-if="error && !msgs.length" class="empty log-empty">
          <p>连不上后端，先把服务跑起来：</p>
          <p><code>uv run loveless api</code></p>
          <p class="dim">{{ error }}</p>
          <button class="btn" :disabled="connecting" @click="retry">重试连接</button>
        </div>
        <p v-else-if="error" class="msg err">{{ error }}</p>
        <div v-else-if="!room && groupList.length" class="empty log-empty">
          <p>选一个组合开始对话。</p>
        </div>

        <div v-for="m in msgs" :key="m.id" :class="['msg', cls(m)]">
          <div class="head">
            <span v-if="cls(m) === 'ai'" :class="['avatar', `hue-${hue(m.sender)}`]">{{ monogram(m.sender) }}</span>
            <b>{{ m.sender }}</b>
            <span>{{ time(m.ts) }}</span>
            <span v-if="m.meta.chain" class="dim">L{{ m.meta.chain }}</span>
            <span v-if="m.meta.cost_usd" class="cost">${{ m.meta.cost_usd.toFixed(4) }}</span>
          </div>
          <div class="text">
            <span v-for="(p, i) in parts(m.body)" :key="i" :class="{ at: p.at }">{{ p.t }}</span>
          </div>
          <div
            v-if="m.kind === 'msg' && members.length && (receipt(m).read.length || receipt(m).unread.length)"
            class="receipt"
          >
            <span v-if="receipt(m).read.length" class="rd" :title="'已读：' + receipt(m).read.join('、')">
              ✓ {{ rcptLine(receipt(m).read) }}
            </span>
            <span v-if="receipt(m).unread.length" class="unr" :title="'未读：' + receipt(m).unread.join('、')">
              未读 {{ rcptLine(receipt(m).unread) }}
            </span>
          </div>
        </div>
      </div>

      <!-- 上翻读历史时新消息不打扰，浮钮一键回底 -->
      <button v-if="showJump" class="jump" @click="jumpToBottom">↓ 回到底部</button>

      <!-- 断线横幅：SSE 断了靠轮询兜底，但得让用户知道消息停更了 -->
      <div v-if="!live && msgs.length" class="banner">连接中断，正在每 4 秒重试…</div>

      <div class="composer">
        <textarea
          v-model="draft"
          :placeholder="room
            ? `以管理员身份对「${room}」发言；用 @角色名 点名，不点名则交给值班角色。Enter 发送，Shift+Enter 换行`
            : '先选一个组合再发言'"
          :disabled="!room"
          @keydown="onEnter"
        />
        <button class="btn sec" :disabled="sending || !room" @click="say('请各位汇报当前进展、产出与阻塞。')">催进度</button>
        <button class="btn" :disabled="sending || !draft.trim() || !room" @click="say(draft)">发送</button>
      </div>
    </div>

    <!-- 窄屏侧栏抽屉的遮罩：点遮罩关闭 -->
    <div v-if="sideOpen" class="mask" @click="sideOpen = false" />

    <aside :class="['side', { open: sideOpen }]">
      <h3>运行</h3>
      <div class="row">
        <span :class="['dot', supLive ? 'on' : '']" />
        {{ supLive ? '调度器在跑' : '调度器未启动' }}
        <span v-if="room" class="r" :title="room">{{ room }}</span>
      </div>
      <p v-if="status && !supLive" class="hint">
        员工现在不会醒来。跑 <code>uv run loveless start</code>
      </p>
      <div v-if="status" class="metrics">
        <div><b class="mono">{{ status.totals.turns }}</b><span>总轮次</span></div>
        <div><b class="mono">{{ status.totals.messages }}</b><span>消息数</span></div>
        <div><b class="mono">${{ status.totals.cost_usd }}</b><span>总成本</span></div>
        <div><b class="mono">#{{ status.latest_seq }}</b><span>本组序号</span></div>
        <div><b class="mono">{{ status.concurrency }}</b><span>并发/组</span></div>
        <div><b class="mono">{{ status.max_chain }}</b><span>接力上限</span></div>
      </div>

      <h3>本组成员</h3>
      <div v-for="x in members" :key="x.name" :class="['member', `hue-${hue(x.name)}`]">
        <div class="mrow">
          <span class="avatar">{{ monogram(x.name) }}</span>
          <span :class="['pill', st(x.status).c]">{{ st(x.status).t }}</span>
          <b :title="x.name">{{ x.name }}</b>
          <span class="r">{{ ago(x.last_spoke) }}</span>
        </div>
        <div class="mbar"><i :style="{ width: barWidth(x) }" /></div>
        <div class="msub">
          <span v-if="!x.has_cursor">还没被唤醒过</span>
          <span v-else>读到 #{{ x.read_seq }}{{ x.unread ? ` · 欠 ${x.unread} 条` : ' · 无积压' }}</span>
          <span v-if="x.detail" class="det" :title="x.detail">{{ x.detail }}</span>
        </div>
      </div>
      <div v-if="!members.length" class="empty">
        <p v-if="room">这个组合还没有成员。去「组合」页勾选角色（同一角色可以进多个组合）。</p>
        <p v-else>还没有组合。先建组合，再把角色勾进去。</p>
        <button class="btn sec mini" @click="emit('goGroups')">去组合页编排</button>
      </div>

      <div v-if="members.length" class="tools">
        <button class="btn sec" @click="api.wake(undefined, undefined, room || undefined)">全员汇报</button>
      </div>

      <h3>进行中的轮次</h3>
      <div v-for="t in running" :key="t.id" class="row">
        <span class="dot on" /> {{ t.who }}
        <span class="r" :title="t.trigger">{{ t.trigger }}</span>
      </div>
      <p v-if="!running.length" class="hint">空闲。点名 @某位员工 或直接交代任务，轮次就会开起来。</p>

      <h3>工作目录产出</h3>
      <div class="files">
        <div v-for="f in files.slice(0, 40)" :key="f.path">
          <span class="fp" :title="f.path">{{ shortPath(f.path) }}</span>
          <span class="r">{{ fileSize(f.size) }}</span>
        </div>
      </div>
      <p v-if="!files.length" class="hint">还没有产出。员工跑完任务后，工作目录里的文件会出现在这里。</p>
    </aside>

    <!-- 窄屏唤出状态侧栏的浮动按钮（≤900px 才由全局样式显示） -->
    <button v-show="active" class="fab" @click="sideOpen = !sideOpen">状态</button>
  </div>
</template>

<style scoped>
/* 组合切换条：横排频道签，贴着消息区顶部 */
.rooms {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  padding: 8px 14px; border-bottom: 1px solid var(--line-soft); background: var(--well);
}
.room-tab {
  display: inline-flex; align-items: center; gap: 6px;
  background: transparent; border: 1px solid var(--line-soft); border-radius: var(--r-pill);
  color: var(--mut); padding: 3px 12px; font-size: 12.5px; cursor: pointer;
}
.room-tab:hover { color: var(--fg); border-color: var(--line); }
.room-tab.on {
  color: var(--brand); border-color: var(--brand);
  background: color-mix(in srgb, var(--brand) 10%, transparent);
}
.room-tab.none { border-style: dashed; }
.room-tab .cnt { font-size: 11px; color: var(--mut); }
.room-tab.on .cnt { color: var(--brand); }
.cur { font-size: 12px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* 双字 monogram 在 22px 圆标里排不下默认字号，压一档 */
.avatar {
  font-size: 10px;
}

/* 运行指标块：两列小仪表，数值等宽放大、标签弱化 */
.metrics {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px 8px;
  margin: 4px 0 8px;
}
.metrics > div {
  display: flex;
  flex-direction: column;
  min-width: 0;
  padding: 6px 10px;
  background: var(--well);
  border: 1px solid var(--line-soft);
  border-radius: var(--r-m);
}
.metrics b {
  font-size: 15px;
  font-weight: 600;
  color: var(--fg);
}
.metrics > div span {
  font-size: 11.5px;
  color: var(--mut);
}

/* 首连失败的空态在消息区里居中，别顶在左上角 */
.log-empty {
  margin: auto;
  align-self: center;
  max-width: 460px;
}

/* 空态里的段落节奏：p 默认外边距太大 */
.empty p {
  margin: 4px 0 12px;
}
</style>
