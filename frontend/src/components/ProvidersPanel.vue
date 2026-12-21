<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api.js'

const knownProviders = ref([])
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

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.getProviders()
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
  </section>
</template>
