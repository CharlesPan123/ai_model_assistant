<script setup>
import { onMounted, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime } from '../utils/format.js'

const props = defineProps({
  isAdmin: { type: Boolean, default: false },
})

const models = ref([])
const total = ref(0)
const available = ref(0)
const knownProviders = ref([])
const loading = ref(true)
const error = ref('')

const statusLabels = {
  available: '可用',
  cooldown: '冷却中',
  free_expired: '免费期已过',
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.getProviders()
    models.value = data.models || []
    total.value = data.total || 0
    available.value = data.available || 0
    knownProviders.value = data.known_providers || []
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
          按优先级从上到下尝试免费模型；某个模型免费期已过或调用失败（限流 / 额度耗尽 / 密钥失效等）时自动切换到下一个，并继续携带完整上下文。
        </p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新状态' }}
      </button>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>

    <div class="provider-summary">
      <span class="badge badge-green">可用 {{ available }}</span>
      <span class="badge badge-gray">已配置 {{ total }} 个模型</span>
    </div>

    <div v-if="loading && !models.length" class="empty-state">加载中…</div>

    <div v-else-if="!models.length" class="empty-box">
      <h4>尚未配置任何免费模型渠道</h4>
      <p v-if="props.isAdmin">
        请点击左侧「<strong>厂商 API Key 配置</strong>」填写至少一个厂商的 API Key 并保存，配置会加密保存到数据库并立即生效，无需修改
        <code>backend/.env</code> 或重启服务。当前支持以下免费厂商渠道：
      </p>
      <p v-else>
        请联系管理员登录后台，在「<strong>厂商 API Key 配置</strong>」页面填写厂商 API Key 后即可使用。当前支持以下免费厂商渠道：
      </p>
      <div class="chip-list">
        <span v-for="provider in knownProviders" :key="provider.id" class="chip">
          {{ provider.name }}<code>{{ provider.id }}</code>
        </span>
      </div>
      <p class="muted">
        管理员可在配置页面设置模型列表（支持 <code>模型名@免费截止时间</code>）、免费截止时间与优先级。
      </p>
    </div>

    <div v-else class="table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th>顺序</th>
            <th>厂商</th>
            <th>模型</th>
            <th>状态</th>
            <th>免费截止时间</th>
            <th>冷却截止</th>
            <th>上次使用</th>
            <th>最近错误</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(item, index) in models" :key="`${item.provider}:${item.model}`">
            <td>{{ index + 1 }}</td>
            <td>
              <div class="strong-cell">{{ item.provider_name }}</div>
              <code class="muted-code">{{ item.provider }}</code>
            </td>
            <td><code>{{ item.model }}</code></td>
            <td>
              <span
                :class="[
                  'badge',
                  item.status === 'available'
                    ? 'badge-green'
                    : item.status === 'cooldown'
                      ? 'badge-orange'
                      : 'badge-gray',
                ]"
              >
                {{ statusLabels[item.status] || item.status }}
              </span>
            </td>
            <td>{{ item.free_until ? formatDateTime(item.free_until) : '不限' }}</td>
            <td>{{ item.cooldown_until ? formatDateTime(item.cooldown_until) : '—' }}</td>
            <td>{{ item.last_used_at ? formatDateTime(item.last_used_at) : '未使用' }}</td>
            <td class="error-cell" :title="item.last_error || ''">
              <template v-if="item.last_error">
                <span class="badge badge-light">{{ item.last_error_kind || 'error' }}</span>
                {{ item.last_error }}
              </template>
              <span v-else>—</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
