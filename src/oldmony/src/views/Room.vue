<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, subscribe } from '../api/client'
import type { Member, Message, Status, WorkFile } from '../types'

// 与后端 config.HUMAN_SENDER 默认值一致：界面靠它区分老板发言与员工发言
const HUMAN = '老板'

const msgs = ref<Message[]>([])
const draft = ref('')
const status = ref<Status | null>(null)
const files = ref<WorkFile[]>([])
const live = ref(false)
const sending = ref(false)
const error = ref('')

let stop: (() => void) | null = null
let poll: number | null = null
let scrollQueued = false
const log = ref<HTMLElement | null>(null)

const byId = new Set<string>()
function push(m: Message) {
  if (byId.has(m.id)) return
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
    if (log.value) log.value.scrollTop = log.value.scrollHeight
  })
}

function cls(m: Message) {
  if (m.kind === 'error') return 'err'
  if (m.kind === 'sys') return 'sys'
  return m.sender === HUMAN ? 'human' : 'ai'
}
const time = (ts: string) => ts.slice(11, 19)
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

async function refreshStatus() {
  try {
    const [s, w] = await Promise.all([api.status(), api.workdir()])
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
    await api.say(t)
    draft.value = ''
    await tick()
    refreshStatus()
  } catch (e) {
    error.value = `发送失败：${(e as Error).message}（后端在跑吗？uv run loveless api）`
  } finally {
    sending.value = false
  }
}

async function tick() {
  try {
    const r = await api.messages(msgs.value[msgs.value.length - 1]?.id)
    r.messages.forEach(push)
    live.value = true
    error.value = ''
  } catch (e) {
    live.value = false
    if (!msgs.value.length) error.value = `连不上后端：${(e as Error).message}`
  }
}

onMounted(async () => {
  const first = await api.messages().catch(() => null)
  if (first) {
    first.messages.forEach(push)
    live.value = true
  } else {
    error.value = '连不上后端。先跑：uv run loveless api'
  }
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
  )
  refreshStatus()
  poll = window.setInterval(() => {
    refreshStatus()
    if (!live.value) void tick()
  }, 4000) as unknown as number
})

onBeforeUnmount(() => {
  stop?.()
  if (poll) clearInterval(poll)
  if (statusDue !== null) clearTimeout(statusDue)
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
</script>

<template>
  <div class="body">
    <div class="main">
      <div ref="log" class="log">
        <p v-if="error" class="msg err">{{ error }}</p>
        <div v-for="m in msgs" :key="m.id" :class="['msg', cls(m)]">
          <div class="head">
            <b>{{ m.sender }}</b>
            <span>{{ time(m.ts) }}</span>
            <span v-if="m.meta.chain" class="cost">L{{ m.meta.chain }}</span>
            <span v-if="m.meta.cost_usd" class="cost">${{ m.meta.cost_usd.toFixed(4) }}</span>
          </div>
          <div class="text">
            <span v-for="(p, i) in parts(m.body)" :key="i" :class="{ at: p.at }">{{ p.t }}</span>
          </div>
          <div v-if="m.kind === 'msg' && members.length" class="receipt">
            <span v-if="receipt(m).read.length" class="rd" :title="'已读：' + receipt(m).read.join('、')">✓ {{ receipt(m).read.join(' ') }}</span>
            <span v-if="receipt(m).unread.length" class="unr">未读 {{ receipt(m).unread.join(' ') }}</span>
            <span v-if="!receipt(m).read.length && !receipt(m).unread.length" class="unr">—</span>
          </div>
        </div>
      </div>

      <div class="composer">
        <textarea
          v-model="draft"
          placeholder="以老板身份发言；用 @角色名 点名，不点名则交给组长。Ctrl+Enter 发送"
          @keydown.ctrl.enter.prevent="say(draft)"
          @keydown.meta.enter.prevent="say(draft)"
        />
        <button class="btn sec" :disabled="sending" @click="say('请各位汇报当前进展、产出与阻塞。')">催进度</button>
        <button class="btn" :disabled="sending || !draft.trim()" @click="say(draft)">发送</button>
      </div>
    </div>

    <aside class="side">
      <h3>运行</h3>
      <div class="row">
        <span :class="['dot', supLive ? 'on' : '']" />
        {{ supLive ? '调度器在跑' : '调度器未启动' }}
        <span class="r">{{ status?.room ?? '' }}</span>
      </div>
      <p v-if="status && !supLive" class="hint">
        员工现在不会醒来。跑 <code>uv run loveless start</code>
      </p>
      <div class="row" v-if="status">
        轮次 {{ status.totals.turns }} · 消息 {{ status.totals.messages }}
        <span class="r">${{ status.totals.cost_usd }}</span>
      </div>
      <div class="row" v-if="status">
        并发 {{ status.concurrency }} · 接力上限 {{ status.max_chain }}
        <span class="r">群内 #{{ status.latest_seq }}</span>
      </div>

      <h3>员工状态</h3>
      <div class="member" v-for="x in members" :key="x.name">
        <div class="mrow">
          <span :class="['pill', st(x.status).c]">{{ st(x.status).t }}</span>
          <b>{{ x.name }}</b>
          <span class="r">{{ ago(x.last_spoke) }}</span>
        </div>
        <div class="mbar"><i :style="{ width: barWidth(x) }" /></div>
        <div class="msub">
          <span v-if="!x.has_cursor">还没被唤醒过</span>
          <span v-else>读到 #{{ x.read_seq }}{{ x.unread ? ` · 欠 ${x.unread} 条` : ' · 无积压' }}</span>
          <span v-if="x.detail" class="det" :title="x.detail">{{ x.detail }}</span>
        </div>
      </div>
      <p v-if="!members.length" class="hint">还没有角色包</p>

      <div class="tools" v-if="members.length">
        <button class="btn sec" @click="api.wake()">全员汇报</button>
      </div>

      <h3>进行中的轮次</h3>
      <div v-for="t in running" :key="t.id" class="row">
        <span class="dot on" /> {{ t.who }}
        <span class="r">{{ t.trigger.slice(0, 14) }}</span>
      </div>
      <p v-if="!running.length" class="hint">空闲</p>

      <h3>工作目录产出</h3>
      <div class="files">
        <div v-for="f in files.slice(0, 40)" :key="f.path">
          {{ f.path }} <span class="r">{{ f.size }}B</span>
        </div>
        <div v-if="!files.length">（空）</div>
      </div>
    </aside>
  </div>
</template>
