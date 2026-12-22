<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime } from '../utils/format.js'

const knownProviders = ref([])
const models = ref([])
const imageAvailable = ref(false)
const loading = ref(true)
const error = ref('')

const configuredCount = computed(
  () => knownProviders.value.filter((item) => cardState(item) === 'configured').length
)
const disabledCount = computed(
  () => knownProviders.value.filter((item) => cardState(item) === 'disabled').length
)
const unconfiguredCount = computed(
  () => knownProviders.value.filter((item) => cardState(item) === 'unconfigured').length
)
const availableCount = computed(
  () => models.value.filter((item) => modelState(item) === 'available').length
)
const restingCount = computed(
  () => models.value.filter((item) => modelState(item) === 'resting').length
)
const freeExpiredCount = computed(
  () => models.value.filter((item) => modelState(item) === 'free_expired').length
)

function cardState(item) {
  if (!item.has_key) return 'unconfigured'
  return item.enabled === false ? 'disabled' : 'configured'
}

function statusLabel(item) {
  const state = cardState(item)
  if (state === 'configured') return '已配置'
  if (state === 'disabled') return '已停用'
  return '未配置'
}

// 模型快照状态：available 可用 / resting 冷却中 / free_expired 免费期已过
function modelState(item) {
  return item.status || 'available'
}

function modelStatusLabel(item) {
  return (
    { available: '可用', resting: '冷却中', free_expired: '免费期已过' }[modelState(item)] ||
    modelState(item)
  )
}

function modelStatusClass(item) {
  return (
    {
      available: 'badge-green',
      resting: 'badge-orange',
      free_expired: 'badge-gray',
    }[modelState(item)] || 'badge-gray'
  )
}

const restReasonLabels = {
  quota: '免费额度耗尽',
  auth: '鉴权失败',
  rate_limit: '触发限流',
  server: '上游服务错误',
  timeout: '请求超时',
  network: '网络错误',
  bad_response: '响应异常',
  stream_interrupted: '流式中断',
  unknown: '未知错误',
}
const restReasonLabel = (reason) => restReasonLabels[reason] || reason || '冷却中'

function formatContextWindow(tokens) {
  const value = Number(tokens || 0)
  if (!value) return '未知'
  if (value >= 1000000) return `${(value / 1000000).toFixed(value % 1000000 ? 1 : 0)}M`
  if (value >= 1000) return `${Math.round(value / 1000)}K`
  return String(value)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.getProviders()
    knownProviders.value = data.known_providers || []
    models.value = data.models || []
    imageAvailable.value = Boolean(data.image_available)
  } catch (err) {
    error.value = err.message || '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>模型渠道</h3>
        <p class="muted">
          点击厂商卡片前往对应厂商官网；已配置的厂商为绿色，已停用的为红色，未配置的为灰色。
        </p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新状态' }}
      </button>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>

    <div class="provider-summary">
      <span class="badge badge-green">已配置 {{ configuredCount }}</span>
      <span class="badge badge-red">已停用 {{ disabledCount }}</span>
      <span class="badge badge-gray">未配置 {{ unconfiguredCount }}</span>
      <span class="badge badge-gray">共 {{ knownProviders.length }} 家厂商</span>
      <span :class="['badge', imageAvailable ? 'badge-green' : 'badge-gray']">
        {{ imageAvailable ? '已配置生图模型' : '未配置生图模型' }}
      </span>
    </div>

    <div v-if="loading && !knownProviders.length" class="empty-state">加载中…</div>

    <div v-else class="provider-card-grid">
      <a
        v-for="provider in knownProviders"
        :key="provider.id"
        :href="provider.website || '#'"
        target="_blank"
        rel="noopener noreferrer"
        :class="[
          'provider-card',
          cardState(provider) === 'configured'
            ? 'provider-card-green'
            : cardState(provider) === 'disabled'
              ? 'provider-card-red'
              : 'provider-card-gray',
        ]"
        :title="`前往 ${provider.name} 官网`"
      >
        <div class="provider-card-head">
          <strong class="provider-card-name">{{ provider.name }}</strong>
          <span
            :class="[
              'badge',
              cardState(provider) === 'configured'
                ? 'badge-green'
                : cardState(provider) === 'disabled'
                  ? 'badge-red'
                  : 'badge-gray',
            ]"
          >
            {{ statusLabel(provider) }}
          </span>
        </div>
        <span class="provider-card-link">前往官网 ↗</span>
      </a>
    </div>

    <template v-if="!loading || models.length">
      <h4 class="section-title">
        当前模型状态
        <span class="muted">
          （共 {{ models.length }} 个 · 可用 {{ availableCount }} · 冷却中 {{ restingCount }} · 免费期已过
          {{ freeExpiredCount }}）
        </span>
      </h4>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>厂商 / 模型</th>
              <th>状态</th>
              <th>冷却截止 / 原因</th>
              <th>上下文窗口</th>
              <th>计费类型</th>
              <th>免费截止时间</th>
              <th>最近错误</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!models.length">
              <td colspan="7" class="empty-cell">暂无已加载的模型</td>
            </tr>
            <tr v-for="item in models" :key="`${item.provider}:${item.model}`">
              <td>
                <div class="strong-cell">{{ item.provider_name || item.provider || '—' }}</div>
                <code class="muted-code">{{ item.model || '—' }}</code>
              </td>
              <td>
                <span :class="['badge', modelStatusClass(item)]">{{ modelStatusLabel(item) }}</span>
              </td>
              <td class="nowrap-cell">
                <template v-if="item.rest_until">
                  <div>{{ formatDateTime(item.rest_until) }}</div>
                  <div class="muted">{{ restReasonLabel(item.rest_reason) }}</div>
                </template>
                <span v-else class="muted">—</span>
              </td>
              <td>{{ formatContextWindow(item.context_window) }}</td>
              <td>{{ item.billing_type_label || item.billing_type || '—' }}</td>
              <td class="nowrap-cell">
                <template v-if="item.free_until">{{ formatDateTime(item.free_until) }}</template>
                <span v-else class="muted">—</span>
              </td>
              <td class="error-cell" :title="item.last_error || ''">{{ item.last_error || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>
