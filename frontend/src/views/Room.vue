<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, subscribe } from '../api/client'
import type { Message, Status, Turn, WorkFile } from '../types'

const msgs = ref<Message[]>([])
const draft = ref('')
const status = ref<Status | null>(null)
const running = ref<Turn[]>([])
const files = ref<WorkFile[]>([])
const live = ref(false)
const sending = ref(false)
const error = ref('')

let stop: (() => void) | null = null
let poll: number | null = null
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
  requestAnimationFrame(() => {
    if (log.value) log.value.scrollTop = log.value.scrollHeight
  })
}

function cls(m: Message) {
  if (m.kind === 'error') return 'err'
  if (m.kind === 'sys') return 'sys'
  return m.sender === '老板' ? 'human' : 'ai'
}
const time = (ts: string) => ts.slice(11, 19)
function parts(text: string) {
  // 高亮 @角色名
  return text.split(/(@[\w一-鿿-]+)/g).map((p) => ({ t: p, at: p.startsWith('@') }))
}

async function refreshStatus() {
  try {
    const s = await api.status()
    status.value = s
    running.value = s.running
    files.value = (await api.workdir()).files
  } catch {
    /* 后端没起，界面上已提示离线 */
  }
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
    error.value = `发送失败：${(e as Error).message}（后端在跑吗？python -m staff.cli api）`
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
    error.value = '连不上后端。先跑：python -m staff.cli api'
  }
  stop = subscribe(
    (m) => {
      push(m)
      if (m.kind !== 'msg' || m.sender !== '老板') refreshStatus()
    },
    () => {
      live.value = true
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
})

const activeRoles = computed(() => status.value?.roles ?? [])
const isRunning = (n: string) => running.value.some((t) => t.who === n)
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
        <span :class="['dot', live ? 'on' : '']" /> {{ live ? '已连接' : '离线' }}
        <span class="r">{{ status?.room ?? '' }}</span>
      </div>
      <div class="row" v-if="status">
        轮次 {{ status.totals.turns }} · 消息 {{ status.totals.messages }}
        <span class="r">${{ status.totals.cost_usd }}</span>
      </div>
      <div class="row" v-if="status">
        并发 {{ status.concurrency }} · 接力上限 {{ status.max_chain }}
        <span class="r">心跳 {{ status.heartbeat_min || 'off' }}</span>
      </div>

      <h3>员工</h3>
      <div v-for="r in activeRoles" :key="r.name" class="row">
        <span :class="['dot', isRunning(r.name) ? 'on' : '', r.wake_on === '*' ? 'leader' : '']" />
        {{ r.name }}
        <span class="r">{{ isRunning(r.name) ? '思考中' : r.wake_on === '*' ? '组长' : r.model }}</span>
      </div>
      <p v-if="!activeRoles.length" class="hint">还没有角色包</p>

      <div class="tools" v-if="activeRoles.length">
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
