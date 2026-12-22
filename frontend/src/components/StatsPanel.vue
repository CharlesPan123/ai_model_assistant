<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api.js'
import {
  formatDateTime,
  formatDuration,
  formatNumber,
  formatPercent,
} from '../utils/format.js'

const loading = ref(true)
const error = ref('')
const stats = ref(null)
const showAttemptDetails = ref(false)
const refreshing = ref(false)
// 最近调用记录分页（服务端分页，默认每页 5 条）
const recentPage = ref(1)
const recentPageSize = ref(5)
const recentTotal = ref(0)
const recentTotalPages = ref(1)
const recentPageSizes = [5, 10, 20, 50]
// 最近调用记录里「逐次尝试」默认折叠，只按记录 id 记忆被展开的行；自动刷新不会重置
const expandedAttemptIds = ref(new Set())
let refreshTimer = null
let disposed = false

// 切换某条记录的逐次明细展开状态；Set 需整体替换以触发 Vue 响应式更新
function toggleAttempts(id) {
  const next = new Set(expandedAttemptIds.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  expandedAttemptIds.value = next
}

// 折叠态摘要：只统计成功与失败次数（跳过/调用中不计入，避免误导），并汇总跳过原因
function attemptSummary(item) {
  let success = 0
  let failed = 0
  let skipped = 0
  const skipReasons = {}
  for (const attempt of item.attempts || []) {
    if (attempt.status === 'success') success += 1
    else if (attempt.status === 'error') failed += 1
    else if (attempt.status === 'skipped') {
      skipped += 1
      const reason = attempt.error_kind || 'other'
      skipReasons[reason] = (skipReasons[reason] || 0) + 1
    }
  }
  const skipText = Object.entries(skipReasons)
    .map(([kind, count]) => `${attemptReasonLabel(kind)}×${count}`)
    .join('、')
  return { success, failed, skipped, skipText }
}

async function load({ silent = false } = {}) {
  if (refreshing.value) return
  refreshing.value = true
  if (!silent) {
    loading.value = true
    error.value = ''
  }
  try {
    const data = await api.getStats({
      page: recentPage.value,
      pageSize: recentPageSize.value,
    })
    stats.value = data
    recentPage.value = data.recent_page || 1
    recentTotal.value = data.recent_total || 0
    recentTotalPages.value = data.recent_total_pages || 1
    error.value = ''
  } catch (err) {
    if (!silent) error.value = err.message || '加载失败'
  } finally {
    refreshing.value = false
    loading.value = false
  }
}

function goRecentPage(page) {
  const target = Math.min(Math.max(1, page), recentTotalPages.value)
  if (target === recentPage.value) return
  recentPage.value = target
  load()
}

function changeRecentPageSize(event) {
  const size = Number(event.target.value)
  if (!Number.isFinite(size) || size <= 0) return
  recentPageSize.value = size
  recentPage.value = 1
  load()
}

function refreshIfVisible() {
  if (disposed || document.hidden) return
  load({ silent: true })
}

function onVisibilityChange() {
  if (!document.hidden) load({ silent: true })
}

onMounted(() => {
  load()
  window.addEventListener('focus', refreshIfVisible)
  document.addEventListener('visibilitychange', onVisibilityChange)
  // 统计页保持打开时也会自动刷新，提问后无需手动刷新即可看到最新调用记录
  refreshTimer = window.setInterval(refreshIfVisible, 5000)
})

onUnmounted(() => {
  disposed = true
  window.removeEventListener('focus', refreshIfVisible)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  if (refreshTimer) window.clearInterval(refreshTimer)
})

function providerLabel(item) {
  if (!item.provider && !item.model) return '—'
  return item.provider_name || item.provider || '—'
}

function activeAttempt(item) {
  if (item.status !== 'pending' || !item.attempts || !item.attempts.length) return null
  return item.attempts[item.attempts.length - 1]
}

// 上下文构成：按角色汇总 token 占比（只含统计数字，不含提示词原文）
const ROLE_LABELS = { system: '系统提示', user: '用户输入', assistant: '助手回复' }
function compositionRows(item) {
  const byRole = item.context?.by_role || {}
  const entries = Object.entries(byRole).map(([role, info]) => ({
    role,
    label: ROLE_LABELS[role] || role,
    messages: info.messages || 0,
    tokens: info.tokens || 0,
    imageParts: info.image_parts || 0,
  }))
  const total = entries.reduce((sum, e) => sum + e.tokens, 0)
  return entries
    .map((e) => ({ ...e, percent: total ? Math.round((e.tokens / total) * 1000) / 10 : 0 }))
    .sort((a, b) => b.tokens - a.tokens)
}

const attemptStatusLabel = (status) =>
  ({ calling: '调用中', success: '成功', error: '失败', skipped: '跳过' })[status] || status || '—'
const attemptStatusClass = (status) =>
  ({
    calling: 'badge-orange',
    success: 'badge-green',
    error: 'badge-red',
    skipped: 'badge-gray',
  })[status] || 'badge-gray'
const callStatusLabel = (status) =>
  ({ success: '成功', failed: '失败', pending: '进行中' })[status] || status || '—'
const callStatusClass = (status) =>
  ({ success: 'badge-green', failed: 'badge-red', pending: 'badge-orange' })[status] || 'badge-gray'

// 尝试失败/跳过原因的可读文案；跳过细分 cooldown / free_expired / context_overflow / busy
const attemptReasonLabels = {
  cooldown: '冷却中',
  free_expired: '免费期已过',
  context_overflow: '上下文超窗',
  busy: '并发已满',
  quota: '免费额度耗尽',
  auth: '鉴权失败',
  rate_limit: '触发限流',
  server: '上游服务错误',
  timeout: '请求超时',
  network: '网络错误',
  bad_response: '响应异常',
  stream_interrupted: '流式中断',
  invalid_request: '请求参数错误',
  content_filter: '内容审核拦截',
  unsupported: '不支持流式',
  image_unsupported: '该模型不支持生图',
}
const attemptReasonLabel = (kind) => attemptReasonLabels[kind] || kind || '—'
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>使用统计</h3>
        <p class="muted">统计当前账户每个 API Key 使用了哪个厂家的模型、调用耗时与自动切换情况（仅自己可见）。</p>
      </div>
      <div class="panel-actions">
        <span class="muted">每 5 秒自动刷新</span>
        <button class="ghost-btn" type="button" :disabled="loading || refreshing" @click="load()">
          {{ loading || refreshing ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>

    <div v-if="loading && !stats" class="empty-state">加载中…</div>

    <template v-else-if="stats">
      <div class="stat-cards">
        <div
          class="stat-card stat-card-clickable"
          role="button"
          tabindex="0"
          title="点击查看按厂商尝试明细"
          @click="showAttemptDetails = true"
          @keydown.enter.prevent="showAttemptDetails = true"
          @keydown.space.prevent="showAttemptDetails = true"
        >
          <span class="stat-label">总请求数</span>
          <strong class="stat-value">{{ formatNumber(stats.totals.requests) }}</strong>
          <span class="stat-sub">
            成功 {{ formatNumber(stats.totals.success) }} · 失败 {{ formatNumber(stats.totals.failed) }}
            <template v-if="stats.totals.pending"> · 进行中 {{ formatNumber(stats.totals.pending) }}</template>
          </span>
          <span class="stat-card-more">点击查看尝试明细 →</span>
        </div>
        <div class="stat-card">
          <span class="stat-label">成功率</span>
          <strong class="stat-value">{{ formatPercent(stats.totals.success, stats.totals.requests) }}</strong>
          <span class="stat-sub">含自动切换后成功的请求</span>
        </div>
        <div class="stat-card">
          <span class="stat-label">累计调用耗时</span>
          <strong class="stat-value">{{ formatDuration(stats.totals.total_duration_ms) }}</strong>
          <span class="stat-sub">平均每次 {{ formatDuration(stats.totals.avg_duration_ms) }}</span>
        </div>
        <div
          class="stat-card stat-card-clickable"
          role="button"
          tabindex="0"
          title="点击查看按厂商尝试明细"
          @click="showAttemptDetails = true"
          @keydown.enter.prevent="showAttemptDetails = true"
          @keydown.space.prevent="showAttemptDetails = true"
        >
          <span class="stat-label">失败切换次数</span>
          <strong class="stat-value">{{ formatNumber(stats.totals.failover_count) }}</strong>
          <span class="stat-sub">仅真实调用失败后切换，跳过冷却不计入</span>
          <span class="stat-card-more">点击查看尝试明细 →</span>
        </div>
        <div class="stat-card">
          <span class="stat-label">Token 总用量</span>
          <strong class="stat-value">{{ formatNumber(stats.totals.total_tokens) }}</strong>
          <span class="stat-sub">输入 {{ formatNumber(stats.totals.prompt_tokens) }} · 输出 {{ formatNumber(stats.totals.completion_tokens) }}</span>
        </div>
      </div>

      <h4 class="section-title">按厂商 / 模型统计</h4>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>厂商</th>
              <th>模型</th>
              <th>请求数</th>
              <th>累计耗时</th>
              <th>平均耗时</th>
              <th>失败切换</th>
              <th>输入 Token</th>
              <th>输出 Token</th>
              <th>总 Token</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!stats.by_provider.length">
              <td colspan="9" class="empty-cell">暂无成功调用记录</td>
            </tr>
            <tr v-for="item in stats.by_provider" :key="`${item.provider}:${item.model}`">
              <td>
                <div class="strong-cell">{{ item.provider_name }}</div>
                <code class="muted-code">{{ item.provider }}</code>
              </td>
              <td><code>{{ item.model }}</code></td>
              <td>{{ formatNumber(item.requests) }}</td>
              <td>{{ formatDuration(item.total_duration_ms) }}</td>
              <td>{{ formatDuration(item.avg_duration_ms) }}</td>
              <td>{{ formatNumber(item.failover_count) }}</td>
              <td>{{ formatNumber(item.prompt_tokens) }}</td>
              <td>{{ formatNumber(item.completion_tokens) }}</td>
              <td>{{ formatNumber(item.total_tokens) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <h4 class="section-title">按 API Key 统计</h4>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>名称</th>
              <th>API Key ID</th>
              <th>所属人</th>
              <th>请求数</th>
              <th>累计耗时</th>
              <th>切换次数</th>
              <th>总 Token</th>
              <th>最后使用时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!stats.by_key.length">
              <td colspan="8" class="empty-cell">暂无数据</td>
            </tr>
            <tr v-for="item in stats.by_key" :key="item.api_key_id">
              <td class="strong-cell">{{ item.name }}</td>
              <td><code>{{ item.api_key_id }}</code></td>
              <td>{{ item.owner }}</td>
              <td>{{ formatNumber(item.requests) }}</td>
              <td>{{ formatDuration(item.total_duration_ms) }}</td>
              <td>{{ formatNumber(item.failover_count) }}</td>
              <td>{{ formatNumber(item.total_tokens) }}</td>
              <td>{{ formatDateTime(item.last_used_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <h4 class="section-title">最近调用记录</h4>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>时间</th>
              <th>用户</th>
              <th>API Key</th>
              <th>厂商 / 模型</th>
              <th>状态</th>
              <th>耗时</th>
              <th>失败切换</th>
              <th>逐次尝试（厂商 / 模型 · 状态 · 耗时）</th>
              <th>总 Token</th>
              <th>错误信息</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!stats.recent.length">
              <td colspan="10" class="empty-cell">暂无调用记录</td>
            </tr>
            <tr v-for="item in stats.recent" :key="item.id">
              <td class="nowrap-cell">{{ formatDateTime(item.created_at) }}</td>
              <td>{{ item.username }}</td>
              <td>{{ item.key_name }}</td>
              <td>
                <template v-if="item.provider || item.model">
                  <div class="strong-cell">{{ providerLabel(item) }}</div>
                  <code class="muted-code">{{ item.model || '—' }}</code>
                </template>
                <template v-else-if="activeAttempt(item)">
                  <div class="strong-cell">
                    {{ activeAttempt(item).provider_name || activeAttempt(item).provider || '—' }}
                  </div>
                  <code class="muted-code">{{ activeAttempt(item).model || '—' }}</code>
                  <span class="muted">调用中…</span>
                </template>
                <span v-else-if="item.status === 'pending'" class="muted">等待模型返回…</span>
                <span v-else>—</span>
              </td>
              <td>
                <span :class="['badge', callStatusClass(item.status)]">
                  {{ callStatusLabel(item.status) }}
                </span>
                <span v-if="item.stream" class="badge badge-blue">流式</span>
              </td>
              <td class="nowrap-cell">
                {{ item.status === 'pending' ? '—' : formatDuration(item.duration_ms) }}
                <div v-if="item.stream" class="muted">
                  首 token {{ item.first_token_ms ? formatDuration(item.first_token_ms) : '—' }}
                </div>
              </td>
              <td>{{ formatNumber(item.failover_count) }}</td>
              <td class="attempts-cell">
                <template v-if="item.attempts && item.attempts.length">
                  <button
                    type="button"
                    class="attempts-toggle"
                    :aria-expanded="expandedAttemptIds.has(item.id)"
                    @click="toggleAttempts(item.id)"
                  >
                    <span class="attempts-caret">{{ expandedAttemptIds.has(item.id) ? '▼' : '▶' }}</span>
                    <span class="muted">{{ item.attempts.length }} 次尝试</span>
                    <span v-if="attemptSummary(item).success" class="badge badge-green">
                      成功 {{ attemptSummary(item).success }}
                    </span>
                    <span v-if="attemptSummary(item).failed" class="badge badge-red">
                      失败 {{ attemptSummary(item).failed }}
                    </span>
                    <span
                      v-if="attemptSummary(item).skipped"
                      class="badge badge-gray"
                      :title="attemptSummary(item).skipText"
                    >
                      跳过 {{ attemptSummary(item).skipped }}
                    </span>
                    <span v-if="!attemptSummary(item).success && !attemptSummary(item).failed && !attemptSummary(item).skipped" class="muted">
                      调用中
                    </span>
                  </button>
                  <div v-if="expandedAttemptIds.has(item.id)" class="attempts-detail">
                    <div v-for="(attempt, index) in item.attempts" :key="index" class="attempt-line">
                      <span class="attempt-index">{{ index + 1 }}</span>
                      <span :class="['badge', attemptStatusClass(attempt.status)]">{{ attemptStatusLabel(attempt.status) }}</span>
                      <span v-if="attempt.cache_hit" class="badge badge-blue">缓存命中</span>
                      <span
                        v-if="item.stream"
                        :class="['badge', attempt.committed ? 'badge-blue' : 'badge-gray']"
                      >
                        {{ attempt.committed ? '已提交' : '未提交' }}
                      </span>
                      <span class="attempt-provider">{{ attempt.provider_name || attempt.provider || '—' }}</span>
                      <code class="muted-code">{{ attempt.model || '—' }}</code>
                      <span class="muted">{{ attempt.status === 'calling' ? '调用中' : formatDuration(attempt.duration_ms) }}</span>
                      <span v-if="item.stream" class="muted">
                        首 token {{ attempt.first_token_ms ? formatDuration(attempt.first_token_ms) : '—' }}
                      </span>
                      <span v-if="attempt.rest_until" class="muted">
                        冷却至 {{ formatDateTime(attempt.rest_until) }}
                      </span>
                      <span v-if="attempt.error_kind" class="muted" :title="attempt.error || ''">
                        （{{ attemptReasonLabel(attempt.error_kind) }}）
                      </span>
                      <span v-if="attempt.total_tokens" class="muted">Token：输入 {{ formatNumber(attempt.prompt_tokens) }} · 输出 {{ formatNumber(attempt.completion_tokens) }} · 总计 {{ formatNumber(attempt.total_tokens) }}</span>
                    </div>
                    <div v-if="compositionRows(item).length" class="context-composition">
                      <div class="context-title">上下文构成（按角色，共 {{ formatNumber(item.context?.total_tokens || 0) }} tokens，仅统计不含原文）</div>
                      <div v-for="row in compositionRows(item)" :key="row.role" class="context-row">
                        <span class="context-role">{{ row.label }}</span>
                        <span class="context-bar"><span class="context-bar-fill" :style="{ width: row.percent + '%' }"></span></span>
                        <span class="muted">{{ row.percent }}% · {{ formatNumber(row.tokens) }} tokens · {{ row.messages }} 条<span v-if="row.imageParts"> · {{ row.imageParts }} 图</span></span>
                      </div>
                    </div>
                  </div>
                </template>
                <span v-else class="muted">无逐次明细</span>
              </td>
              <td>
                {{ formatNumber(item.total_tokens) }}
                <div class="muted">输入 {{ formatNumber(item.prompt_tokens) }} · 输出 {{ formatNumber(item.completion_tokens) }}</div>
              </td>
              <td class="error-cell" :title="item.error || ''">{{ item.error || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="pager">
        <span class="muted">共 {{ formatNumber(recentTotal) }} 条记录</span>
        <label class="muted pager-size">
          每页
          <select :value="recentPageSize" :disabled="refreshing" @change="changeRecentPageSize">
            <option v-for="size in recentPageSizes" :key="size" :value="size">{{ size }} 条</option>
          </select>
        </label>
        <span class="muted">第 {{ recentPage }} / {{ recentTotalPages }} 页</span>
        <div class="pager-actions">
          <button
            class="ghost-btn pager-btn"
            type="button"
            :disabled="recentPage <= 1 || refreshing"
            @click="goRecentPage(recentPage - 1)"
          >
            上一页
          </button>
          <button
            class="ghost-btn pager-btn"
            type="button"
            :disabled="recentPage >= recentTotalPages || refreshing"
            @click="goRecentPage(recentPage + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </template>

    <div v-if="showAttemptDetails" class="modal-mask" @click.self="showAttemptDetails = false">
      <div class="modal modal-xwide">
        <div class="modal-head-row">
          <div>
            <h4>按厂商尝试明细</h4>
            <p class="muted">含切换经过的模型与每次耗时</p>
          </div>
          <button class="ghost-btn" type="button" @click="showAttemptDetails = false">关闭</button>
        </div>
        <div v-if="stats" class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>厂商 / 模型</th>
                <th>尝试次数</th>
                <th>缓存命中</th>
                <th>成功</th>
                <th>失败</th>
                <th>跳过</th>
                <th>累计耗时</th>
                <th>平均耗时</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!stats.by_attempt || !stats.by_attempt.length">
                <td colspan="8" class="empty-cell">暂无尝试明细</td>
              </tr>
              <tr v-for="item in stats.by_attempt" :key="`attempt:${item.provider}:${item.model}`">
                <td>
                  <div class="strong-cell">{{ item.provider_name }}</div>
                  <code class="muted-code">{{ item.provider }} / {{ item.model }}</code>
                </td>
                <td>{{ formatNumber(item.attempts) }}</td>
                <td><span class="badge badge-blue">{{ formatNumber(item.cache_hits) }}</span></td>
                <td><span class="badge badge-green">{{ formatNumber(item.success) }}</span></td>
                <td><span class="badge badge-red">{{ formatNumber(item.error) }}</span></td>
                <td><span class="badge badge-gray">{{ formatNumber(item.skipped) }}</span></td>
                <td>{{ formatDuration(item.total_duration_ms) }}</td>
                <td>{{ formatDuration(item.avg_duration_ms) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </section>
</template>
