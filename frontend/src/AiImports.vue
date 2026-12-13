<script setup>
import { onMounted, ref } from 'vue'
import { post, requestErrorMessage } from './host'

const props = defineProps({api: Object})
const enabled = ref(null)
const ready = ref(false)
const key = ref('')
const busy = ref(false)
const error = ref('')
const endpoint = window.location.origin + '/api/v1/plugin/P115Tool/ai/imports'
const page = window.location.origin + '/api/v1/plugin/P115Tool/ai/page'
const notice = ref('')

async function update(action) {
  if (busy.value) return
  const confirmations = {
    issue_ai_key: '重置后旧密钥和全部网页登录立即失效。确认重置？',
    revoke_ai_key: '关闭后旧密钥和全部网页登录立即失效，已提交的任务会继续处理。确认关闭？',
    revoke_ai_sessions: '所有浏览器都需要重新登录加剧页。API 密钥和已提交的任务不受影响。确认退出？'
  }
  if (action && enabled.value && !window.confirm(confirmations[action])) return
  notice.value = ''
  busy.value = true
  key.value = ''
  error.value = ''
  try {
    const data = action
      ? await post(props.api, 'action', {action})
      : await post(props.api, 'data', {kind: 'ai_imports'})
    enabled.value = data.enabled
    ready.value = data.ready
    key.value = data.key || ''
    if (action === 'revoke_ai_sessions') notice.value = '已退出全部加剧网页登录。'
  } catch (e) {
    enabled.value = null
    error.value = requestErrorMessage(e, '无法确认接口状态，请刷新后重试。')
  } finally {
    busy.value = false
  }
}
onMounted(() => update())
</script>

<template>
  <details class="p115-disclosure p115-disclosure-card" @toggle="!$event.target.open && (key = '')">
    <summary>
      <span>AI 加剧 API</span>
      <small>{{busy ? '处理中…' : enabled === null ? '状态未知' : !enabled ? '已关闭' : ready ? '已开启' : '已暂停'}}</small>
    </summary>
    <div class="p115-disclosure-body">
      <p class="p115-note">允许 AI 提交 115 分享，导入虚拟库并生成 STRM。仅可查询本密钥提交的任务。密钥操作立即生效，无需保存配置。</p>
      <v-alert v-if="error" type="error" variant="tonal" class="mt-3">{{error}}</v-alert>
      <p v-else-if="enabled !== null && !ready" class="p115-note mt-3">请先保存 115 Cookie 并切换到 Cookie 模式。已有密钥会在切回后恢复使用。</p>
      <v-text-field class="mt-4" label="AI 加剧网页" :model-value="page" readonly density="comfortable" variant="outlined"
        hint="通过 HTTPS 访问。用下方密钥登录，最长保持 30 天。对外只需放行此路径的 GET 和 POST。" persistent-hint/>
      <div class="p115-actions mt-3" v-if="enabled">
        <v-btn v-if="page.startsWith('https://')" color="primary" variant="tonal" :href="page" target="_blank" rel="noreferrer">打开加剧页</v-btn>
        <v-btn variant="text" :disabled="busy" @click="update('revoke_ai_sessions')">退出全部网页登录</v-btn>
      </div>
      <p v-if="notice" class="p115-note mt-2" role="status">{{notice}}</p>
      <v-text-field class="mt-4" label="提交地址 · POST" :model-value="endpoint" readonly density="comfortable" variant="outlined"
        hint="按当前站点显示。外部访问请使用 AI 可达的 HTTPS 地址。" persistent-hint/>
      <div v-if="key" class="mt-4">
        <v-alert type="warning" variant="tonal">密钥仅显示一次。请妥善保存，用于登录加剧网页或配置 Bearer 认证，避免发到聊天里。</v-alert>
        <v-text-field class="mt-3" label="Bearer 密钥" :model-value="key" readonly autocomplete="off" variant="outlined" hide-details @focus="$event.target.select()"/>
      </div>
      <div class="p115-actions mt-4">
        <v-btn v-if="enabled === null" :disabled="busy" variant="tonal" @click="update()">刷新状态</v-btn>
        <v-btn v-else-if="ready" color="primary" :disabled="busy" variant="tonal" @click="update('issue_ai_key')">{{enabled ? '重置密钥' : '开启并生成密钥'}}</v-btn>
        <v-btn v-if="key" variant="text" @click="key = ''">已复制，隐藏密钥</v-btn>
        <v-btn v-if="enabled" color="error" variant="text" :disabled="busy" @click="update('revoke_ai_key')">关闭并撤销</v-btn>
        <v-btn variant="text" href="https://github.com/Rst307/p115tool/blob/main/docs/AI_IMPORTS.md" target="_blank" rel="noreferrer">接入说明与 OpenAPI</v-btn>
      </div>
    </div>
  </details>
</template>
