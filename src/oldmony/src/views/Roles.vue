<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { ProbeResult, Role, RolePatch, SystemLLM, SystemLLMPatch } from '../types'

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

const probing = ref(false)
const probe = ref<ProbeResult | null>(null)

const blank = (): Form => ({
  name: '',
  prompt: '',
  goal: '',
  backstory: '',
  // model / effort 留空 = 跟随系统级配置（系统默认卡片里配），别在前端写死 'Fast'：
  // 那会把「跟随系统」顶成一份写死的旧值，系统默认就再也管不到这个角色。
  model: '',
  effort: '',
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

// ---------------------------------------------------------------- 系统级模型配置
// 角色的 model / effort / base_url / 密钥留空 = 跟随这里的值；角色自己填了就用角色自己的。

const sys = ref<SystemLLM | null>(null)
const sysOpen = ref(false)
const sysSaving = ref(false)
const sysProbing = ref(false)
const sysProbe = ref<ProbeResult | null>(null)
// 编辑态只带可写字段；密钥是只写不读的草稿，初值只能是空。
const sysForm = ref({ model: '', effort: '', base_url: '', auth_token: '', api_key: '' })
// 密钥三态：草稿空 + 没点清除 => body 里不带这个键（保持原值）；点了清除 => 传 ""；敲了字 => 传新值。
const sysCleared = ref({ token: false, key: false })

const sysHasGateway = computed(() =>
  !!(sys.value && (sys.value.base_url || sys.value.auth_token_set || sys.value.api_key_set)))

// 密钥口径与后端 probe.summary 一致（auth_token 或 api_key 配了才算），系统只配 base_url
// 不代表探针带了密钥——用 sysHasGateway 兜底会把「只配了地址」报成「已带上」。
const sysHasKey = computed(() =>
  !!(sys.value && (sys.value.auth_token_set || sys.value.api_key_set)))

const sysBaseUrlBad = computed(() => {
  const u = sysForm.value.base_url.trim()
  return !!u && !/^https?:\/\/\S{2,}$/i.test(u)
})

async function loadSys() {
  try {
    sys.value = await api.llmSettings()
  } catch (e) {
    toast.value = `系统默认读取失败：${(e as Error).message}`
  }
}

async function openSys() {
  // 没成功读到系统配置就别开编辑：全空表单一保存会把库里已存的 model/base_url 清掉
  if (!sys.value) await loadSys()
  if (!sys.value) {
    toast.value = '系统默认没读到，不能盲编辑：先等页面重新加载成功'
    return
  }
  sysOpen.value = true
  sysProbe.value = null
  sysCleared.value = { token: false, key: false }
  const s = sys.value
  sysForm.value = {
    model: s.model,
    effort: s.effort,
    base_url: s.base_url,
    auth_token: '',
    api_key: '',
  }
}

// PUT 和探针共用这一份 body：探针测的就是「这么保存下去会是什么结果」。
function sysBody(): SystemLLMPatch {
  const f = sysForm.value
  const body: SystemLLMPatch = {
    model: f.model.trim(),
    effort: f.effort.trim(),
    base_url: f.base_url.trim(),
  }
  const token = f.auth_token.trim()
  if (token) body.auth_token = token
  else if (sysCleared.value.token) body.auth_token = ''
  const key = f.api_key.trim()
  if (key) body.api_key = key
  else if (sysCleared.value.key) body.api_key = ''
  return body
}

async function saveSys() {
  if (!sys.value) {         // 没成功读过就存 = 用全空表单盲存，会清掉已存配置
    toast.value = '系统默认没读到，不能盲存：先刷新页面再试'
    bad.value = true
    return
  }
  if (sysBaseUrlBad.value) return
  sysSaving.value = true
  try {
    sys.value = await api.saveLLMSettings(sysBody())
    toast.value = '系统默认已保存：留空模型字段的角色立刻跟随新值'
    // 保存已生效，「撤销清除」许诺的撤销在服务端已无从谈起，必须把清除旗标归零
    sysCleared.value = { token: false, key: false }
    sysProbe.value = null
  } catch (e) {
    toast.value = `保存失败：${(e as Error).message}`
    bad.value = true
  } finally {
    sysSaving.value = false
  }
}

async function probeSys() {
  if (sysProbing.value || sysBaseUrlBad.value) return
  sysProbing.value = true
  sysProbe.value = null
  try {
    sysProbe.value = await api.probeLLMSettings(sysBody())
  } catch (e) {
    sysProbe.value = failSysProbe((e as Error).message)
  } finally {
    sysProbing.value = false
  }
}

// 系统卡片自己的失败摘要：从 sysForm 取值。别复用 failProbe——它读角色编辑器，
// 而系统卡片与角色编辑器互不互斥，会把另一个角色的配置当成系统探测摘要展示。
function failSysProbe(msg: string): ProbeResult {
  const f = sysForm.value
  const hasKey = !!(f.auth_token.trim() || f.api_key.trim() ||
    (sys.value?.auth_token_set && !sysCleared.value.token) ||
    (sys.value?.api_key_set && !sysCleared.value.key))
  return {
    ok: false, stage: 'invalid', status: null, latency_ms: 0,
    detail: `测试请求没发出去：${msg}`,
    checked_at: new Date().toISOString(),
    probed: { name: '(系统)', model: f.model.trim(), base_url: f.base_url.trim(), has_auth: hasKey },
  }
}

const sysProbeCls = computed(() => {
  const p = sysProbe.value
  if (!p) return ''
  if (p.stage === 'limited') return 'warn'
  return p.ok ? 'good' : 'bad'
})

const sysProbeLabel = computed(() => {
  const p = sysProbe.value
  if (!p) return ''
  return STAGE_TEXT[p.stage] || (p.ok ? `通（${p.stage}）` : `不通（${p.stage}）`)
})

function clearSys(which: 'token' | 'key') {
  if (which === 'token') {
    sysCleared.value.token = !sysCleared.value.token
    if (sysCleared.value.token) sysForm.value.auth_token = ''
  } else {
    sysCleared.value.key = !sysCleared.value.key
    if (sysCleared.value.key) sysForm.value.api_key = ''
  }
}

function startEdit(form: Form) {
  editing.value = form
  tokenCleared.value = false
  keyCleared.value = false
  probe.value = null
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
  // 留空的语义只讲用户关心的结果：这一项不单独设，跟随系统级配置（系统也没配才轮到
  // claude 自己已有的配置）。别在界面上讲环境变量命名空间之类的实现细节。
  return set ? `已配置 ····${hint}（留空保持不变）` : '留空 = 跟随系统默认'
}

function sysSecretHint(set: boolean, hint: string) {
  // 系统级字段自己就是默认值，不能再说「跟随系统」——那是自指：留空的最终语义
  // 是交给 claude 自己已有的配置（与「清除」后的警告文案同一口径）。
  return set ? `已配置 ····${hint}（留空保持不变）` : '留空 = 用 claude 已有的配置'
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
    // model / effort 传 "" = 清空，角色改为跟随系统级配置（后端不再兜底成默认值）。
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
      name: r?.name.trim() || '', model: r?.model.trim() || sys.value?.model || '',
      base_url: (r?.base_url || '').trim(), has_auth: hasOwnKey.value || sysHasKey.value,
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
      ...formBody(), name: editing.value.name.trim(),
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
  loadSys()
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
      <div class="card syscard">
        <h4>系统级模型配置
          <span class="spacer" />
          <button class="btn sec" @click="sysOpen ? (sysOpen = false) : openSys()">
            {{ sysOpen ? '收起' : '编辑' }}</button>
        </h4>
        <div class="row">
          <span class="chip">{{ sys?.model || '未配模型' }}</span>
          <span class="chip">{{ sys?.effort || '未配强度' }}</span>
          <span class="chip" :class="{ gw: sysHasGateway }">
            {{ sysHasGateway ? '已配系统网关' : '未配系统网关' }}</span>
          <span v-if="sys?.updated" class="chip dim">更新于 {{ fmtTime(sys.updated) }}</span>
        </div>
        <p class="note">所有员工的大模型默认值：角色表单里留空的模型 / 思考强度 / 网关字段跟随这里；
          角色自己填了就用角色自己的。</p>
        <template v-if="sysOpen">
          <div class="two">
            <div class="field">
              <label>默认模型</label>
              <input v-model="sysForm.model" list="model-presets" placeholder="Fast / claude-sonnet-4-5" />
            </div>
            <div class="field">
              <label>默认思考强度</label>
              <input v-model="sysForm.effort" list="effort-presets" placeholder="medium" />
            </div>
          </div>
          <div class="field">
            <label>Base URL</label>
            <input v-model="sysForm.base_url" placeholder="https://gateway:4443" autocomplete="off" />
            <p v-if="sysBaseUrlBad" class="warn">要用 http:// 或 https:// 开头，不能有空格，
              也不要把密钥写进网址（https://密钥@网关 这种一律拒收）。</p>
          </div>
          <div class="field">
            <div class="lb">
              <label>Auth Token（Bearer）</label>
              <button v-if="sys?.auth_token_set || sysCleared.token" class="btn sec mini"
                      @click="clearSys('token')">{{ sysCleared.token ? '撤销清除' : '清除' }}</button>
            </div>
            <input type="password" v-model="sysForm.auth_token" autocomplete="new-password"
                   @input="sysCleared.token = false"
                   :placeholder="sysSecretHint(!!sys?.auth_token_set, sys?.auth_token_hint || '')" />
            <p v-if="sysCleared.token" class="warn">保存后系统不再自带 Bearer，
              跟随它的角色改用 claude 已有的配置。</p>
          </div>
          <div class="field">
            <div class="lb">
              <label>API Key（x-api-key）</label>
              <button v-if="sys?.api_key_set || sysCleared.key" class="btn sec mini"
                      @click="clearSys('key')">{{ sysCleared.key ? '撤销清除' : '清除' }}</button>
            </div>
            <input type="password" v-model="sysForm.api_key" autocomplete="new-password"
                   @input="sysCleared.key = false"
                   :placeholder="sysSecretHint(!!sys?.api_key_set, sys?.api_key_hint || '')" />
            <p v-if="sysCleared.key" class="warn">保存后系统不再自带 x-api-key，
              跟随它的角色改用 claude 已有的配置。</p>
          </div>
          <div class="tools">
            <button class="btn" :disabled="sysSaving || sysBaseUrlBad" @click="saveSys">
              {{ sysSaving ? '保存中…' : '保存系统默认' }}</button>
            <button class="btn sec" :disabled="sysProbing || sysBaseUrlBad" @click="probeSys">
              {{ sysProbing ? '测试中…' : '测试连通性' }}</button>
            <span v-if="sysProbe" class="note">
              {{ fmtTime(sysProbe.checked_at) }} · {{ sysProbe.probed.base_url || '未配网关' }}</span>
          </div>
          <div v-if="sysProbe" class="probe" :class="sysProbeCls">
            <div class="prow"><b>{{ sysProbeLabel }}</b><span class="pr">{{ sysProbe.latency_ms }} ms</span></div>
            <div class="pdet">{{ sysProbe.detail }}</div>
            <div class="pmeta">stage={{ sysProbe.stage }}<template v-if="sysProbe.status !== null">
              · HTTP {{ sysProbe.status }}</template> · 模型 {{ sysProbe.probed.model || '—' }}
              · 密钥 {{ sysProbe.probed.has_auth ? '已带上' : '未带' }}</div>
          </div>
        </template>
        <!-- 预设下拉放系统卡片里（它永远在 DOM）：放角色编辑抽屉内的话，抽屉一关，
             系统表单的 model/effort 输入就丢了 datalist -->
        <datalist id="model-presets"><option v-for="m in MODEL_PRESETS" :key="m" :value="m" /></datalist>
        <datalist id="effort-presets"><option v-for="m in EFFORT_PRESETS" :key="m" :value="m" /></datalist>
      </div>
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
          <div class="row"><span class="chip">{{ r.model || '跟随系统' }}</span><span class="chip">{{ r.effort || '跟随系统' }}</span>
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
          <input v-model="editing.model" list="model-presets"
                 :placeholder="sys?.model ? `留空跟随系统（当前 ${sys.model}）` : '留空跟随系统'" />
        </div>
        <div class="field">
          <label>思考强度（可自定义）</label>
          <input v-model="editing.effort" list="effort-presets"
                 :placeholder="sys?.effort ? `留空跟随系统（当前 ${sys.effort}）` : '留空跟随系统'" />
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
      <p class="note">填了就只影响这一个角色；留空则跟随系统级配置
        （上面的「系统级模型配置」卡片；系统也没配时用 <code>claude</code> 自己已有的配置）。</p>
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
        <p v-if="tokenCleared" class="warn">保存后这个角色不再自带 Bearer，改用系统默认
          （系统也没配时用 claude 已有的配置）。</p>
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
        <p v-if="keyCleared" class="warn">保存后这个角色不再自带 x-api-key，改用系统默认
          （系统也没配时用 claude 已有的配置）。</p>
      </div>
      <div v-if="!hasOwnKey" class="note">
        <template v-if="sysHasGateway">这个角色没填自己的密钥：测试与运行都会用系统网关的密钥。</template>
        <template v-else>还没填这个角色的密钥，也还没配系统网关，测不了：填一把密钥再试。</template>
      </div>

      <h3>连通性测试</h3>
      <div class="tools">
        <button class="btn sec" :disabled="probing || baseUrlBad" @click="runProbe"
                :title="baseUrlBad ? '先把 Base URL 改成 http(s):// 开头' : ''">
          {{ probing ? '测试中…' : '测试连通性' }}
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
.syscard { margin-bottom: 12px; }
.chip.dim { color: #6f7889; background: transparent; }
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
