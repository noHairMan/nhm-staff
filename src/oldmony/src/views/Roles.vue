<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { ProbeResult, Role, RolePatch } from '../types'

// 模型/思考强度只是「常用提示」，不是枚举：角色现在可以对接自己的网关，
// 模型名由网关侧定义，所以用 input + datalist，别把可选项写死成唯一答案。
const MODEL_PRESETS = ['Fast', 'Efficient', 'Ultimate', 'Auto', 'Cantus']
const EFFORT_PRESETS = ['low', 'medium', 'high', 'xhigh']

const STAGE_TEXT: Record<string, string> = {
  ok: '网关与密钥可用',
  limited: '可用，但当前限流',
  auth: '密钥被拒',
  model: '路径或模型名不对',
  http: '网关返回异常',
  tls: 'TLS 证书校验失败',
  timeout: '超时',
  dns: '域名解析失败',
  connect: '连不上网关',
  invalid: '配置不完整',
  cli: 'claude 命令行未跑通',
  error: '探针自身出错',   // api 兜异常时给的，契约没列举，这里补个人话
}

// 编辑态 = 读视图 + 两个只写不读的密钥草稿（后端永不回传原文，所以初值只能是空）。
interface Form extends Role {
  auth_token: string
  api_key: string
}

const roles = ref<Role[]>([])
const editing = ref<Form | null>(null)
const isNew = ref(false)
const toast = ref('')
const bad = ref(false)
const saving = ref(false)

// 密钥三态：草稿空 + 没点清除 => body 里干脆不带这个键（保持原值）；
// 点了清除 => 传 ""；敲了字 => 传新值。搞错就会把已存密钥误清空。
const tokenCleared = ref(false)
const keyCleared = ref(false)

const toolsText = ref('')
const pluginText = ref('')

const deep = ref(false)
const probing = ref(false)
const probe = ref<ProbeResult | null>(null)

const blank = (): Form => ({
  name: '',
  prompt: '',
  goal: '',
  backstory: '',
  model: 'Fast',
  effort: 'medium',
  permission_mode: 'acceptEdits',
  wake_on: '@me',
  auto_start: true,
  allowed_tools: ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash'],
  mcp_config: '',
  plugin_dirs: [],
  max_turns: 0,
  memory: '',
  base_url: '',
  auth_token_set: false,
  auth_token_hint: '',
  api_key_set: false,
  api_key_hint: '',
  auth_token: '',
  api_key: '',
})

// 后端 remembers() 认 'on'/'true'/'yes'/'1'，库里是字符串，别按 'on' 硬比。
const isOn = (v?: string) => ['on', 'true', 'yes', '1'].includes((v || '').trim().toLowerCase())

const memoryOn = computed({
  get: () => isOn(editing.value?.memory),
  set: (v: boolean) => {
    if (editing.value) editing.value.memory = v ? 'on' : ''
  },
})

// base_url 后端会清洗（去尾斜杠），非 http(s):// 直接 400；这里提前挡一下，省一次往返。
const baseUrlBad = computed(() => {
  const u = (editing.value?.base_url || '').trim()
  return !!u && !/^https?:\/\/\S{2,}$/i.test(u)
})

const hasOwnKey = computed(() => {
  const r = editing.value
  if (!r) return false
  return !!(r.auth_token.trim() || r.api_key.trim() ||
    (r.auth_token_set && !tokenCleared.value) || (r.api_key_set && !keyCleared.value))
})

async function load() {
  try {
    roles.value = (await api.roles()).roles
  } catch (e) {
    toast.value = `读取失败：${(e as Error).message}`
    bad.value = true
  }
}

function startEdit(form: Form) {
  editing.value = form
  tokenCleared.value = false
  keyCleared.value = false
  probe.value = null
  deep.value = false     // 换角色就别继承上一次的勾选：深度测试要等一分多钟
  toolsText.value = form.allowed_tools.join(', ')
  pluginText.value = form.plugin_dirs.join(', ')
}

function open(r: Role) {
  bad.value = false
  isNew.value = false
  startEdit({
    ...r, allowed_tools: [...r.allowed_tools], plugin_dirs: [...r.plugin_dirs],
    auth_token: '', api_key: '',
  })
}

function create() {
  bad.value = false
  isNew.value = true
  startEdit(blank())
}

function secretHint(set: boolean, hint: string) {
  // 「留空」的语义要讲准：不是"沿用应用的全局配置"（应用不读 ANTHROPIC_*），
  // 而是"这一项不注入，交给 claude CLI 自己的环境/登录态"。
  return set ? `已配置 ····${hint}（留空保持不变）` : '留空 = 不注入，由 claude 自己决定'
}

function clearSecret(which: 'token' | 'key') {
  const r = editing.value
  if (!r) return
  if (which === 'token') {
    tokenCleared.value = !tokenCleared.value
    if (tokenCleared.value) r.auth_token = ''
  } else {
    keyCleared.value = !keyCleared.value
    if (keyCleared.value) r.api_key = ''
  }
}

// PUT 和探针共用这一份 body：探针测的就是「这么保存下去会是什么结果」。
function formBody(): RolePatch {
  const r = editing.value
  if (!r) return {}
  const body: RolePatch = {
    prompt: r.prompt,
    goal: r.goal.trim(),
    backstory: r.backstory,
    // 清空了就传 ""，让后端的 roles.save 去补 LOVELESS_DEFAULT_MODEL/EFFORT——
    // 在前端写死 'Fast' 会把部署方改过的默认值顶掉。
    model: r.model.trim(),
    effort: r.effort.trim(),
    permission_mode: r.permission_mode,
    wake_on: r.wake_on,
    allowed_tools: r.allowed_tools,
    mcp_config: r.mcp_config.trim(),
    plugin_dirs: r.plugin_dirs,
    auto_start: r.auto_start,
    max_turns: Number.isFinite(r.max_turns) ? Math.max(0, Math.trunc(r.max_turns)) : 0,
    memory: r.memory,
    base_url: r.base_url.trim(),
  }
  const token = r.auth_token.trim()
  if (token) body.auth_token = token
  else if (tokenCleared.value) body.auth_token = ''
  const key = r.api_key.trim()
  if (key) body.api_key = key
  else if (keyCleared.value) body.api_key = ''
  return body
}

async function save() {
  const r = editing.value
  if (!r || baseUrlBad.value) return
  const name = r.name.trim()
  saving.value = true
  bad.value = false
  try {
    const res = await api.saveRole(name, formBody())
    toast.value = `已存进本地库：${res.name || name}`
    editing.value = null
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `保存失败：${(e as Error).message}`
  } finally {
    saving.value = false
  }
}

function failProbe(msg: string): ProbeResult {
  const r = editing.value
  return {
    ok: false, stage: 'invalid', status: null, latency_ms: 0,
    detail: `测试请求没发出去：${msg}`,
    checked_at: new Date().toISOString(),
    probed: {
      name: r?.name.trim() || '', model: r?.model.trim() || '',
      base_url: (r?.base_url || '').trim(), has_auth: hasOwnKey.value,
    },
  }
}

async function runProbe() {
  if (!editing.value || probing.value) return
  probing.value = true
  probe.value = null
  bad.value = false
  try {
    probe.value = await api.probeRole({
      ...formBody(), name: editing.value.name.trim(), deep: deep.value,
    })
  } catch (e) {
    probe.value = failProbe((e as Error).message)
  } finally {
    probing.value = false
  }
}

const probeCls = computed(() => {
  const p = probe.value
  if (!p) return ''
  if (p.stage === 'limited') return 'warn'   // 限流其实是通的，别渲染成失败
  return p.ok ? 'good' : 'bad'
})

const probeLabel = computed(() => {
  const p = probe.value
  if (!p) return ''
  return STAGE_TEXT[p.stage] || (p.ok ? `通（${p.stage}）` : `不通（${p.stage}）`)
})

// 后端给的是 UTC ISO，直接截字符串会在东八区少显示 8 小时。
function fmtTime(iso: string) {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString()
}

async function del(r: Role) {
  if (!confirm(`删除角色 ${r.name}？（只删本地库里的这一行，历史消息保留）`)) return
  try {
    await api.deleteRole(r.name)
    if (editing.value?.name === r.name) editing.value = null
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `删除失败：${(e as Error).message}`
  }
}

function editTools(r: Form) {
  r.allowed_tools = toolsText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
}
function editPlugins(r: Form) {
  r.plugin_dirs = pluginText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
}

function gwChip(r: Role) {
  if (!r.base_url && !r.auth_token_set && !r.api_key_set) return '未配独立上游'
  const parts: string[] = []
  if (r.base_url) parts.push('自建网关')
  if (r.auth_token_set) parts.push('Bearer')
  if (r.api_key_set) parts.push('x-api-key')
  return parts.join(' · ')
}

onMounted(() => {
  load()
  setTimeout(() => (toast.value = ''), 4000)
})
</script>

<template>
  <div class="body">
    <div class="pane">
      <p class="hint">
        一个角色 = 系统提示词 + 模型/权限/工具 + 它自己的上游网关，全部存在本地库里（不再是
        <code>roles/*.yaml</code>，yaml 只剩首次建库的种子和导出格式）。
        保存后调度器下一次扫描即生效，不用重启。<code>wake_on=*</code> 的角色是组长，任何发言都会叫他。
      </p>
      <div class="grid">
        <div v-for="r in roles" :key="r.name" class="card">
          <h4>
            {{ r.name }}
            <span v-if="r.wake_on === '*'" class="chip">组长</span>
            <span v-if="!r.auto_start" class="chip">手动</span>
            <span v-if="isOn(r.memory)" class="chip">长期记忆</span>
            <span class="spacer" />
            <button class="btn sec" @click="open(r)">编辑</button>
            <button class="btn danger" @click="del(r)">删除</button>
          </h4>
          <div class="row"><span class="chip">{{ r.model }}</span><span class="chip">{{ r.effort }}</span>
            <span class="chip">{{ r.permission_mode }}</span>
            <span class="chip">{{ r.allowed_tools.length }} 工具</span>
            <span class="chip" :class="{ gw: !!r.base_url || !!r.auth_token_set || !!r.api_key_set }">
              {{ gwChip(r) }}</span></div>
          <div v-if="r.goal" class="goal">{{ r.goal }}</div>
          <div class="text" style="margin-top:8px;color:var(--mut);font-size:12.5px;white-space:pre-wrap">{{
            r.prompt.slice(0, 220) }}{{ r.prompt.length > 220 ? '…' : '' }}</div>
        </div>
      </div>
      <div class="tools"><button class="btn" @click="create">新建角色</button></div>
    </div>

    <aside v-if="editing" class="side panel">
      <h3>{{ isNew ? '新建角色' : `编辑 ${editing.name}` }}</h3>
      <div class="field">
        <label>名字（存进本地库，是主键）</label>
        <input v-model="editing.name" :disabled="!isNew" placeholder="如 dev / writer / ops" />
      </div>
      <div class="two">
        <div class="field">
          <label>模型（可自填网关侧的名字）</label>
          <input v-model="editing.model" list="model-presets" placeholder="Fast / claude-sonnet-4-5" />
          <datalist id="model-presets"><option v-for="m in MODEL_PRESETS" :key="m" :value="m" /></datalist>
        </div>
        <div class="field">
          <label>思考强度（可自定义）</label>
          <input v-model="editing.effort" list="effort-presets" placeholder="medium" />
          <datalist id="effort-presets"><option v-for="m in EFFORT_PRESETS" :key="m" :value="m" /></datalist>
        </div>
      </div>
      <div class="two">
        <div class="field">
          <label>唤醒条件</label>
          <select v-model="editing.wake_on">
            <option value="@me">被 @ 才醒</option>
            <option value="*">所有消息都看（组长）</option>
            <option value="off">不自动醒</option>
          </select>
        </div>
        <div class="field">
          <label>权限模式</label>
          <select v-model="editing.permission_mode">
            <option v-for="m in ['acceptEdits', 'auto', 'manual', 'bypassPermissions']" :key="m">{{ m }}</option>
          </select>
        </div>
      </div>
      <div class="two">
        <div class="field">
          <label>单轮最大工具轮数（0=不限）</label>
          <input type="number" min="0" v-model.number="editing.max_turns" />
        </div>
        <div class="field">
          <label class="ck"><input type="checkbox" v-model="memoryOn" /> 启用长期记忆</label>
        </div>
      </div>
      <div class="field">
        <label>允许的工具（逗号分隔）</label>
        <input v-model="toolsText" @change="editing && editTools(editing)"
               placeholder="Read, Write, Edit, Bash" />
      </div>
      <div class="field">
        <label>插件目录（逗号分隔，相对仓库根，可留空）</label>
        <input v-model="pluginText" @change="editing && editPlugins(editing)" placeholder="plugins/dev" />
      </div>
      <div class="field">
        <label>MCP 配置文件（相对仓库根，可留空）</label>
        <input v-model="editing.mcp_config" placeholder="mcp/whatever.json" />
      </div>

      <h3>上游网关</h3>
      <p class="note">填了就只影响这一个角色；留空则由 <code>claude</code> 自己的环境 / 登录态决定上游
        （<code>ANTHROPIC_*</code> 是给 CLI 的，应用不拿它当配置）。</p>
      <div class="field">
        <label>Base URL<span v-if="!editing.base_url.trim()" class="dim">（未配置）</span></label>
        <input v-model="editing.base_url" placeholder="https://gateway:4443" autocomplete="off" />
        <p v-if="baseUrlBad" class="warn">要用 http:// 或 https:// 开头，不能有空格，
          也不要把密钥写进网址（https://密钥@网关 这种一律拒收）。</p>
      </div>
      <div class="field">
        <div class="lb">
          <label>Auth Token（Bearer）</label>
          <button v-if="editing.auth_token_set || tokenCleared" class="btn sec mini"
                  @click="clearSecret('token')">{{ tokenCleared ? '撤销清除' : '清除' }}</button>
        </div>
        <input type="password" v-model="editing.auth_token" autocomplete="new-password"
               @input="tokenCleared = false"
               :placeholder="secretHint(editing.auth_token_set, editing.auth_token_hint)" />
        <p v-if="tokenCleared" class="warn">保存后这个角色不再自带 Bearer，上游由 claude 自己的配置决定。</p>
      </div>
      <div class="field">
        <div class="lb">
          <label>API Key（x-api-key）</label>
          <button v-if="editing.api_key_set || keyCleared" class="btn sec mini"
                  @click="clearSecret('key')">{{ keyCleared ? '撤销清除' : '清除' }}</button>
        </div>
        <input type="password" v-model="editing.api_key" autocomplete="new-password"
               @input="keyCleared = false"
               :placeholder="secretHint(editing.api_key_set, editing.api_key_hint)" />
        <p v-if="keyCleared" class="warn">保存后这个角色不再自带 x-api-key，上游由 claude 自己的配置决定。</p>
      </div>
      <div v-if="!hasOwnKey" class="note">两套密钥都没填：快速测试没法测（它只测这个角色自己配的配置），
        请填一把密钥，或改用深度测试。</div>

      <h3>连通性测试</h3>
      <div class="field">
        <label class="ck"><input type="checkbox" v-model="deep" /> 深度测试（起一次 claude，慢，约 1~2 分钟）</label>
      </div>
      <div class="tools">
        <button class="btn sec" :disabled="probing || baseUrlBad" @click="runProbe"
                :title="baseUrlBad ? '先把 Base URL 改成 http(s):// 开头' : ''">
          {{ probing ? (deep ? '深度测试中…' : '测试中…') : '测试连通性' }}
        </button>
        <span v-if="probe" class="note">
          {{ fmtTime(probe.checked_at) }} · {{ probe.probed.base_url || '未配网关' }}
        </span>
      </div>
      <div v-if="probe" class="probe" :class="probeCls">
        <div class="prow"><b>{{ probeLabel }}</b><span class="pr">{{ probe.latency_ms }} ms</span></div>
        <div class="pdet">{{ probe.detail }}</div>
        <div class="pmeta">stage={{ probe.stage }}<template v-if="probe.status !== null">
          · HTTP {{ probe.status }}</template> · 模型 {{ probe.probed.model || '—' }}
          · 密钥 {{ probe.probed.has_auth ? '已带上' : '未带' }}</div>
      </div>

      <h3>岗位职责</h3>
      <div class="field">
        <label>目标（一句话说明这个角色为了什么存在）</label>
        <input v-model="editing.goal" placeholder="把后端接口按契约实现并通过自检" />
      </div>
      <div class="field">
        <label>背景故事（它出身/习惯/风格，喂给模型的补充人设）</label>
        <textarea v-model="editing.backstory" rows="4"
                  placeholder="干了多年后端，习惯先看数据模型再写接口，讨厌没有测试的改动" />
      </div>
      <div class="field">
        <label>系统提示词（岗位职责）</label>
        <textarea v-model="editing.prompt" rows="12"
                  placeholder="你是谁、负责什么、交付标准、什么时候该 @ 谁" />
      </div>
      <div class="row"><input id="auto" type="checkbox" v-model="editing.auto_start" style="width:auto" />
        <label for="auto" style="margin:0">随调度器自动上岗</label></div>
      <div class="tools">
        <button class="btn" :disabled="saving || !editing.name || !editing.prompt.trim() || baseUrlBad"
                @click="save">{{ saving ? '保存中…' : '保存' }}</button>
        <button class="btn sec" @click="editing = null">取消</button>
      </div>
    </aside>

    <div v-if="toast" :class="['toast', bad ? 'bad' : '']">{{ toast }}</div>
  </div>
</template>

<style scoped>
/* 只写本组件需要的东西，颜色沿用 styles.css 里 pill / msg 已经用过的那几档。 */
.panel { width: 430px; }
.chip.gw { color: #93c5fd; background: #141f33; }
.goal { margin-top: 8px; font-size: 12.5px; color: var(--fg); }
.lb { display: flex; align-items: center; gap: 8px; }
.lb label { flex: 1; }
.btn.mini { padding: 0 9px; font-size: 11.5px; border-radius: 6px; }
.ck { display: flex; align-items: center; gap: 7px; margin: 0; font-size: 12.5px; color: var(--fg); }
.ck input { width: auto; }
.dim { color: #6f7889; }
.note { color: var(--mut); font-size: 11.5px; margin: 2px 0 8px; }
.warn { color: #fcd34d; font-size: 11.5px; margin: 3px 0 0; }
.probe { border: 1px solid var(--line); border-radius: 9px; padding: 8px 10px; margin: 4px 0 8px; }
.probe.good { border-color: #1f4a2c; background: #14291c; }
.probe.good .prow b { color: #86efac; }
.probe.warn { border-color: #5a4519; background: #2b2210; }
.probe.warn .prow b { color: #fcd34d; }
.probe.bad { border-color: #5a1f22; background: #2a1517; }
.probe.bad .prow b { color: #fca5a5; }
.prow { display: flex; align-items: baseline; gap: 8px; font-size: 13px; }
.pr { margin-left: auto; color: var(--mut); font-size: 11.5px; white-space: nowrap; }
.pdet { font-size: 12.5px; margin-top: 3px; white-space: pre-wrap; word-break: break-word; }
.pmeta { font-size: 11.5px; color: var(--mut); margin-top: 4px; }
</style>
