<script setup>
import { onMounted, ref } from 'vue'
import { api } from '../api.js'
import {
  formatDateTime,
  formatDuration,
  formatNumber,
  formatPercent,
} from '../utils/format.js'

const props = defineProps({
  isAdmin: { type: Boolean, default: false },
})

const scope = ref('mine')
const loading = ref(true)
const error = ref('')
const stats = ref(null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    stats.value = await api.getStats(scope.value)
  } catch (err) {
    error.value = err.message || '加载失败'
  } finally {
    loading.value = false
  }
}

function changeScope(next) {
  if (scope.value === next) return
  scope.value = next
  load()
}

function providerLabel(item) {
  if (!item.provider && !item.model) return '—'
  return item.provider_name || item.provider || '—'
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>使用统计</h3>
        <p class="muted">统计每个用户 / 每个 API Key 使用了哪个厂家的模型、调用耗时与自动切换情况。</p>
      </div>
      <div class="panel-actions">
        <div v-if="props.isAdmin" class="segmented">
          <button type="button" :class="{ active: scope === 'mine' }" @click="changeScope('mine')">我的用量</button>
          <button type="button" :class="{ active: scope === 'all' }" @click="changeScope('all')">全部用户</button>
        </div>
        <button class="ghost-btn" type="button" :disabled="loading" @click="load">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>

    <div v-if="loading && !stats" class="empty-state">加载中…</div>

    <template v-else-if="stats">
      <div class="stat-cards">
        <div class="stat-card">
          <span class="stat-label">总请求数</span>
          <strong class="stat-value">{{ formatNumber(stats.totals.requests) }}</strong>
          <span class="stat-sub">成功 {{ formatNumber(stats.totals.success) }} · 失败 {{ formatNumber(stats.totals.failed) }}</span>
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
        <div class="stat-card">
          <span class="stat-label">自动切换次数</span>
          <strong class="stat-value">{{ formatNumber(stats.totals.failover_count) }}</strong>
          <span class="stat-sub">模型失效 / 额度耗尽时切换</span>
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
              <th>切换次数</th>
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

      <template v-if="props.isAdmin">
        <h4 class="section-title">按用户统计</h4>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>用户</th>
                <th>请求数</th>
                <th>累计耗时</th>
                <th>切换次数</th>
                <th>总 Token</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!stats.by_user.length">
                <td colspan="5" class="empty-cell">暂无数据</td>
              </tr>
              <tr v-for="item in stats.by_user" :key="item.user_id">
                <td class="strong-cell">{{ item.username }}</td>
                <td>{{ formatNumber(item.requests) }}</td>
                <td>{{ formatDuration(item.total_duration_ms) }}</td>
                <td>{{ formatNumber(item.failover_count) }}</td>
                <td>{{ formatNumber(item.total_tokens) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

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
              <th>切换</th>
              <th>总 Token</th>
              <th>错误信息</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!stats.recent.length">
              <td colspan="9" class="empty-cell">暂无调用记录</td>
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
                <span v-else>—</span>
              </td>
              <td>
                <span :class="['badge', item.status === 'success' ? 'badge-green' : 'badge-red']">
                  {{ item.status === 'success' ? '成功' : '失败' }}
                </span>
              </td>
              <td class="nowrap-cell">{{ formatDuration(item.duration_ms) }}</td>
              <td>{{ formatNumber(item.failover_count) }}</td>
              <td>{{ formatNumber(item.total_tokens) }}</td>
              <td class="error-cell" :title="item.error || ''">{{ item.error || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>
