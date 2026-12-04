<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api } from '../api/client'
import type { Role } from '../types'

const roles = ref<Role[]>([])
const editing = ref<Role | null>(null)
const isNew = ref(false)
const toast = ref('')
const bad = ref(false)
const saving = ref(false)

const blank = (): Role => ({
  name: '',
  prompt: '',
  model: 'Fast',
  effort: 'medium',
  permission_mode: 'acceptEdits',
  wake_on: '@me',
  auto_start: true,
  allowed_tools: ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash'],
  mcp_config: '',
  plugin_dirs: [],
  max_turns: 0,
})

async function load() {
  try {
    roles.value = (await api.roles()).roles
  } catch (e) {
    toast.value = `读取失败：${(e as Error).message}`
    bad.value = true
  }
}

function open(r: Role) {
  bad.value = false
  isNew.value = false
  editing.value = { ...r, allowed_tools: [...r.allowed_tools], plugin_dirs: [...r.plugin_dirs] }
}
function create() {
  bad.value = false
  isNew.value = true
  editing.value = blank()
}

async function save() {
  const r = editing.value
  if (!r) return
  saving.value = true
  bad.value = false
  try {
    const res = await api.saveRole(r.name, {
      prompt: r.prompt,
      model: r.model,
      effort: r.effort,
      permission_mode: r.permission_mode,
      wake_on: r.wake_on,
      auto_start: r.auto_start,
      allowed_tools: r.allowed_tools,
      mcp_config: r.mcp_config,
      plugin_dirs: r.plugin_dirs,
      max_turns: r.max_turns,
    })
    toast.value = `已保存 → ${res.path}`
    editing.value = null
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `保存失败：${(e as Error).message}`
  } finally {
    saving.value = false
  }
}

async function del(r: Role) {
  if (!confirm(`删除角色 ${r.name}？（只删角色包文件，历史消息保留）`)) return
  try {
    await api.deleteRole(r.name)
    await load()
  } catch (e) {
    bad.value = true
    toast.value = `删除失败：${(e as Error).message}`
  }
}

const toolsText = ref('')
function editTools(r: Role) {
  r.allowed_tools = toolsText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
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
        一个角色 = 系统提示词 + 模型 + 工具/权限配置，存成 <code>roles/&lt;名字&gt;.yaml</code>。
        保存后调度器下一次扫描即生效，不用重启。<code>wake_on=* </code>的角色是组长，任何发言都会叫他。
      </p>
      <div class="grid">
        <div v-for="r in roles" :key="r.name" class="card">
          <h4>
            {{ r.name }}
            <span v-if="r.wake_on === '*'" class="chip">组长</span>
            <span v-if="!r.auto_start" class="chip">手动</span>
            <span class="spacer" />
            <button class="btn sec" @click="open(r); toolsText = r.allowed_tools.join(', ')">编辑</button>
            <button class="btn danger" @click="del(r)">删除</button>
          </h4>
          <div class="row"><span class="chip">{{ r.model }}</span><span class="chip">{{ r.effort }}</span>
            <span class="chip">{{ r.permission_mode }}</span><span class="chip">{{ r.allowed_tools.length }} 工具</span></div>
          <div class="text" style="margin-top:8px;color:var(--mut);font-size:12.5px;white-space:pre-wrap">{{
            r.prompt.slice(0, 220) }}{{ r.prompt.length > 220 ? '…' : '' }}</div>
        </div>
      </div>
      <div class="tools"><button class="btn" @click="create">新建角色</button></div>
    </div>

    <aside v-if="editing" class="side" style="width:380px;border-left:1px solid var(--line)">
      <h3>{{ isNew ? '新建角色' : `编辑 ${editing.name}` }}</h3>
      <div class="field">
        <label>名字（同时是 roles/&lt;名字&gt;.yaml）</label>
        <input v-model="editing.name" :disabled="!isNew" placeholder="如 dev / writer / ops" />
      </div>
      <div class="two">
        <div class="field">
          <label>模型</label>
          <select v-model="editing.model">
            <option v-for="m in ['Fast', 'Efficient', 'Ultimate', 'Auto', 'Cantus']" :key="m">{{ m }}</option>
          </select>
        </div>
        <div class="field">
          <label>思考强度</label>
          <select v-model="editing.effort">
            <option v-for="m in ['low', 'medium', 'high', 'xhigh']" :key="m">{{ m }}</option>
          </select>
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
      <div class="field">
        <label>允许的工具（逗号分隔）</label>
        <input v-model="toolsText" @change="editing && editTools(editing)"
               placeholder="Read, Write, Edit, Bash" />
      </div>
      <div class="field">
        <label>MCP 配置文件（相对仓库根，可留空）</label>
        <input v-model="editing.mcp_config" placeholder="mcp/whatever.json" />
      </div>
      <div class="field">
        <label>系统提示词（岗位职责）</label>
        <textarea v-model="editing.prompt" rows="14"
                  placeholder="你是谁、负责什么、交付标准、什么时候该 @ 谁" />
      </div>
      <div class="row"><input id="auto" type="checkbox" v-model="editing.auto_start" style="width:auto" />
        <label for="auto" style="margin:0">随调度器自动上岗</label></div>
      <div class="tools">
        <button class="btn" :disabled="saving || !editing.name || !editing.prompt.trim()" @click="save">
          {{ saving ? '保存中…' : '保存' }}
        </button>
        <button class="btn sec" @click="editing = null">取消</button>
      </div>
    </aside>

    <div v-if="toast" :class="['toast', bad ? 'bad' : '']">{{ toast }}</div>
  </div>
</template>
