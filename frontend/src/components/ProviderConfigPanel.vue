<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime, toLocalIsoString } from '../utils/format.js'
import { parseConfiguredModels, summarizeModelSpecs } from '../utils/modelSpecs.js'

const providers = ref([])
const loading = ref(true)
const error = ref('')
const notice = ref('')

const editing = ref(null)
const saving = ref(false)
const togglingId = ref(null)
const editError = ref('')

// 自动拉取模型列表相关的状态
const fetchingModels = ref(false)
const fetchError = ref('')
const fetchNotice = ref('')
const fetchedModels = ref([]) // 每项：{ id, billing_type, billing_label, auto, selected }
const fetchedProvider = ref('')
const fetchedAutoBilling = ref(false) // 该厂商能否按接口价格字段自动识别计费类型，用于驱动提示文案
const fetchedFallback = ref(false) // 厂商未实现 /models（如讯飞星火）时回退到内置默认模型

const form = reactive({
  api_key: '',
  models: '',
  billing_type: 'free',
  free_until: '',
  base_url: '',
  priority: 100,
  enabled: true,
  clear_api_key: false,
})

const billingOptions = [
  { value: 'free', label: '免费模型', hint: '最优先尝试，所有免费模型都不可用时才会使用积分 / 付费模型' },
  { value: 'credit', label: '积分模型', hint: '仅在免费模型全部不可用时尝试，优先于付费模型' },
  { value: 'paid', label: '付费模型', hint: '最低优先级，仅在免费 / 积分模型都不可用时才会尝试' },
]

const billingLabels = {
  free: '免费模型',
  credit: '积分模型',
  paid: '付费模型',
}

const billingBadgeClass = {
  free: 'badge-green',
  credit: 'badge-blue',
  paid: 'badge-orange',
  none: 'badge-gray',
}

const configuredCount = computed(() => providers.value.filter((item) => item.has_key).length)
const enabledCount = computed(
  () => providers.value.filter((item) => item.has_key && item.enabled).length
)

// 每个厂商模型摘要（数量、免费/积分/付费分布、预览与明细），随配置列表刷新自动重算
const providerModelSummaries = computed(() => {
  const summaries = new Map()
  for (const item of providers.value) {
    summaries.set(
      item.id,
      summarizeModelSpecs(
        item.models,
        item.billing_type || item.default_billing_type,
        item.default_models
      )
    )
  }
  return summaries
})

function summaryOf(item) {
  return (
    providerModelSummaries.value.get(item.id) ||
    summarizeModelSpecs(
      item.models,
      item.billing_type || item.default_billing_type,
      item.default_models
    )
  )
}

// 模型明细行内展开状态：支持同时展开多个厂商
const expandedProviders = ref(new Set())

function isModelsExpanded(providerId) {
  return expandedProviders.value.has(providerId)
}

function toggleModelsExpanded(providerId) {
  const next = new Set(expandedProviders.value)
  if (next.has(providerId)) {
    next.delete(providerId)
  } else {
    next.add(providerId)
  }
  expandedProviders.value = next
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listProviderConfigs()
    providers.value = data.providers || []
    const visibleIds = new Set(providers.value.map((item) => item.id))
    expandedProviders.value = new Set(
      [...expandedProviders.value].filter((providerId) => visibleIds.has(providerId))
    )
  } catch (err) {
    error.value = err.message || '加载失败'
  } finally {
    loading.value = false
  }
}

function showNotice(message) {
  notice.value = message
  window.setTimeout(() => {
    if (notice.value === message) notice.value = ''
  }, 4000)
}

function openEdit(item) {
  editing.value = item
  editError.value = ''
  fetchError.value = ''
  fetchNotice.value = ''
  fetchedModels.value = []
  fetchedProvider.value = ''
  fetchedFallback.value = false
  form.api_key = ''
  form.models = item.models || ''
  form.billing_type = item.billing_type || item.default_billing_type || 'free'
  form.free_until = item.free_until || ''
  form.base_url = item.base_url || ''
  form.priority = item.priority
  form.enabled = item.enabled
  form.clear_api_key = false
}

function closeEdit() {
  if (saving.value) return
  editing.value = null
  editError.value = ''
}

// 调用后端 /models 接口拉取模型；计费类型分三种来源处理，避免把付费模型误标成免费
async function fetchModels() {
  if (!editing.value || fetchingModels.value) return
  fetchError.value = ''
  fetchNotice.value = ''
  editError.value = ''
  fetchingModels.value = true
  try {
    const data = await api.fetchProviderModels(editing.value.id, {
      base_url: form.base_url.trim(),
      api_key: form.api_key.trim(),
    })
    const configured = parseConfiguredModels(form.models)
    const alreadySelected = new Set(Object.keys(configured))
    const defaultTier = form.billing_type || 'free'
    fetchedAutoBilling.value = data.auto_billing === true
    fetchedFallback.value = data.fallback === true
    fetchedModels.value = (data.models || []).map((item) => {
      const auto = item.auto === true
      const fallback = item.fallback === true
      const history = configured[item.id]
      let tier
      if (fallback) {
        // 厂商未实现 /models，回退到内置默认模型：按厂商默认计费类型预设，仍需用户确认
        tier = item.billing_type || defaultTier
      } else if (auto) {
        // 自动识别厂商（价格字段可靠）：沿用识别结果，字段缺失时回退厂商默认
        tier = item.billing_type || defaultTier
      } else if (history) {
        // 非自动识别但此前已配置：保留历史计费类型，不擅自改成免费，避免破坏已有配置
        tier = history.billing_type || defaultTier
      } else {
        // 非自动识别的新模型：标为「不使用」，强制用户确认计费类型，防止被当作免费模型优先路由
        tier = 'none'
      }
      return {
        ...item,
        billing_type: tier,
        selected: alreadySelected.has(item.id) || fallback,
      }
    })
    fetchedProvider.value = data.provider
    const pendingCount = fetchedModels.value.filter((m) => m.billing_type === 'none').length
    if (!fetchedModels.value.length) {
      fetchNotice.value = '该厂商接口返回了空模型列表，请检查接口地址与密钥。'
    } else if (fetchedFallback.value) {
      const names = fetchedModels.value.map((m) => m.id).join('、')
      const reason = data.fallback_reason ? `（${data.fallback_reason}）` : ''
      fetchNotice.value = `该厂商未提供 /models 模型列表接口${reason}，已回退为内置默认模型：${names}。计费类型按厂商默认预设，请确认后点「填入模型列表」。`
    } else if (fetchedAutoBilling.value) {
      fetchNotice.value = `已拉取 ${fetchedModels.value.length} 个模型，并按价格自动标记免费 / 付费，可直接修改；选「不使用」则跳过该模型。`
    } else {
      // 明确告知：未识别的模型不会自动标免费，必须手动确认后才会写入模型列表
      fetchNotice.value = `已拉取 ${fetchedModels.value.length} 个模型；该厂商无法自动识别计费类型，其中 ${pendingCount} 个未配置模型已标为「不使用」，请为要使用的模型手动选择计费类型后再点「填入模型列表」。已配置过的模型沿用原计费类型，请一并确认是否正确。`
    }
  } catch (err) {
    // 拉取错误紧挨着按钮展示，避免藏到表单底部用户看不到原因
    fetchError.value = err.message || '拉取模型失败'
  } finally {
    fetchingModels.value = false
  }
}

// 根据勾选的模型与各自的计费类型重新生成 models 字符串，保留用户为单个模型设置的截止时间
// billing_type 为 none 的模型视为「不使用」，即使勾选也不会写入
function applyFetchedModels() {
  const chosen = fetchedModels.value.filter((item) => item.selected && item.billing_type !== 'none')
  const existing = parseConfiguredModels(form.models)
  const parts = chosen.map((item) => {
    // 复用同一套解析规则回填截止时间，避免拉取与填入两处解析出现偏差
    const until = existing[item.id] ? existing[item.id].until : ''
    const withUntil = until ? `${item.id}@${until}` : item.id
    const tier = billingLabels[item.billing_type]
    return tier ? `${withUntil}#${tier}` : withUntil
  })
  form.models = parts.join(', ')
  const skipped = fetchedModels.value.filter((item) => item.selected && item.billing_type === 'none').length
  if (!chosen.length) {
    fetchNotice.value = '未填入任何模型（未勾选或都选了「不使用」），models 已清空。'
  } else {
    fetchNotice.value = `已填入 ${chosen.length} 个模型到模型列表${skipped ? `，跳过 ${skipped} 个「不使用」的模型` : ''}，保存后生效。`
  }
}

function setFreeUntilDays(days) {
  const date = new Date()
  date.setDate(date.getDate() + days)
  form.free_until = toLocalIsoString(date)
}

function setFreeUntilEndOfMonth() {
  const now = new Date()
  form.free_until = toLocalIsoString(new Date(now.getFullYear(), now.getMonth() + 1, 0, 23, 59, 59))
}

function clearFreeUntil() {
  form.free_until = ''
}

async function save() {
  if (!editing.value) return
  editError.value = ''

  const priorityText = String(form.priority).trim()
  const priority = Number(priorityText)
  if (priorityText === '' || !Number.isInteger(priority) || priority < 0 || priority > 9999) {
    editError.value = '优先级必须是 0-9999 的整数'
    return
  }

  const payload = {
    models: form.models.trim(),
    billing_type: form.billing_type,
    free_until: form.free_until.trim(),
    base_url: form.base_url.trim(),
    priority,
    enabled: Boolean(form.enabled),
  }
  if (form.clear_api_key) {
    payload.clear_api_key = true
  } else if (form.api_key.trim()) {
    payload.api_key = form.api_key.trim()
  }

  saving.value = true
  try {
    const data = await api.saveProviderConfig(editing.value.id, payload)
    editing.value = null
    showNotice(`「${data.item.name}」配置已保存，当前账户的模型路由已立即生效。`)
    await load()
  } catch (err) {
    editError.value = err.message || '保存失败'
  } finally {
    saving.value = false
  }
}

async function remove(item) {
  const confirmed = window.confirm(
    `确定清除「${item.name}」的配置吗？清除后该厂商的 API Key、模型与免费时间设置都会删除，不再参与自动切换。`
  )
  if (!confirmed) return
  error.value = ''
  try {
    await api.deleteProviderConfig(item.id)
    showNotice(`已清除「${item.name}」的配置。`)
    await load()
  } catch (err) {
    error.value = err.message || '清除失败'
  }
}

// 快捷启用/停用：只传 enabled，后端会保留密钥与其他配置，并立即重建该用户的路由
async function toggleEnabled(item) {
  if (togglingId.value) return
  const next = !item.enabled
  togglingId.value = item.id
  error.value = ''
  try {
    await api.saveProviderConfig(item.id, { enabled: next })
    showNotice(`「${item.name}」已${next ? '启用' : '停用'}，当前账户的模型路由已立即生效。`)
    await load()
  } catch (err) {
    error.value = err.message || '操作失败'
  } finally {
    togglingId.value = null
  }
}

function statusOf(item) {
  if (!item.has_key) return { label: '未配置', cls: 'badge-gray' }
  if (!item.enabled) return { label: '已停用', cls: 'badge-orange' }
  return { label: '已启用', cls: 'badge-green' }
}

function billingLabel(item) {
  return billingLabels[item.billing_type] || billingLabels[item.default_billing_type] || '免费模型'
}

function billingClass(item) {
  return billingBadgeClass[item.billing_type] || 'badge-green'
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>厂商 API Key 配置</h3>
        <p class="muted">
          为当前账户填写各厂商的 API Key、模型、计费类型与免费截止时间，保存后立即生效，无需修改
          <code>.env</code> 或重启服务。
        </p>
      </div>
      <button class="ghost-btn" type="button" :disabled="loading" @click="load">
        {{ loading ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div class="info-banner">
      <strong>安全说明</strong>
      <span>
        每个账户都是独立租户，厂商 API Key 配置仅自己可见可用；密钥使用对称加密后保存到 MySQL，页面只展示末四位。
        未填写 API Key 或已停用的厂商会自动跳过。路由<strong>严格遵守 免费模型 → 积分模型 → 付费模型 的顺序</strong>，
        只有前一类全部不可用时才会尝试下一类；同一计费类型内才按优先级数字从小到大排序。
      </span>
    </div>

    <p v-if="error" class="form-error block">{{ error }}</p>
    <p v-if="notice" class="form-notice block">{{ notice }}</p>

    <div class="provider-summary">
      <span class="badge badge-green">已启用 {{ enabledCount }}</span>
      <span class="badge badge-blue">已配置 {{ configuredCount }}</span>
      <span class="badge badge-gray">共 {{ providers.length }} 家厂商</span>
    </div>

    <div v-if="loading && !providers.length" class="empty-state">加载中…</div>

    <div v-else class="table-wrap">
      <table class="data-table provider-config-table">
        <colgroup>
          <col style="width: 140px" />
          <col style="width: 84px" />
          <col style="width: 96px" />
          <col style="width: 240px" />
          <col style="width: 84px" />
          <col style="width: 110px" />
          <col style="width: 190px" />
          <col style="width: 60px" />
          <col style="width: 152px" />
          <col style="width: 130px" />
        </colgroup>
        <thead>
          <tr>
            <th>厂商</th>
            <th>状态</th>
            <th>API Key</th>
            <th>模型列表</th>
            <th>计费类型</th>
            <th>免费截止时间</th>
            <th>接口地址</th>
            <th>优先级</th>
            <th>最后修改</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="item in providers" :key="item.id">
            <tr :class="['provider-row', { 'provider-row-expanded': isModelsExpanded(item.id) }]">
              <td>
                <div class="strong-cell">{{ item.name }}</div>
                <code class="muted-code">{{ item.id }}</code>
                <span v-if="item.note" class="config-flag" :title="item.note">特殊配置</span>
              </td>
              <td>
                <span :class="['badge', statusOf(item).cls]">{{ statusOf(item).label }}</span>
              </td>
              <td>
                <code v-if="item.has_key">{{ item.api_key_masked }}</code>
                <span v-else class="muted">未填写</span>
              </td>
              <td class="model-summary-cell">
                <button
                  class="model-summary-toggle"
                  type="button"
                  :aria-expanded="isModelsExpanded(item.id) ? 'true' : 'false'"
                  :aria-controls="`model-detail-${item.id}`"
                  :title="isModelsExpanded(item.id) ? '收起模型明细' : '展开模型明细'"
                  @click="toggleModelsExpanded(item.id)"
                >
                  <span class="model-summary-head">
                    <span class="model-summary-title">
                      {{ summaryOf(item).usingDefaults ? '默认模型' : '模型' }}
                      <strong>{{ summaryOf(item).total }}</strong> 个
                    </span>
                    <span class="model-summary-badges">
                      <span v-if="summaryOf(item).counts.free" class="badge badge-green">
                        免费 {{ summaryOf(item).counts.free }}
                      </span>
                      <span v-if="summaryOf(item).counts.credit" class="badge badge-blue">
                        积分 {{ summaryOf(item).counts.credit }}
                      </span>
                      <span v-if="summaryOf(item).counts.paid" class="badge badge-orange">
                        付费 {{ summaryOf(item).counts.paid }}
                      </span>
                    </span>
                    <span
                      class="model-summary-caret"
                      :class="{ expanded: isModelsExpanded(item.id) }"
                    >
                      ▸
                    </span>
                  </span>
                  <span v-if="summaryOf(item).total" class="model-summary-preview">
                    <code
                      v-for="entry in summaryOf(item).entries.slice(0, 2)"
                      :key="entry.model"
                      class="model-preview-chip"
                      :title="entry.model"
                    >
                      {{ entry.model }}
                    </code>
                    <span v-if="summaryOf(item).total > 2" class="model-preview-more">
                      +{{ summaryOf(item).total - 2 }}
                    </span>
                  </span>
                  <span v-else class="muted">暂无模型</span>
                </button>
              </td>
              <td class="nowrap-cell">
                <span :class="['badge', billingClass(item)]">{{ billingLabel(item) }}</span>
              </td>
              <td class="nowrap-cell">
                <template v-if="item.free_until">{{ item.free_until }}</template>
                <span v-else class="muted">不限</span>
              </td>
              <td class="config-cell">
                <template v-if="item.base_url">
                  <code>{{ item.base_url }}</code>
                </template>
                <template v-else>
                  <span class="muted">默认</span>
                  <div class="muted default-url">{{ item.default_base_url }}</div>
                </template>
              </td>
              <td>{{ item.priority }}</td>
              <td class="nowrap-cell">
                <template v-if="item.updated_at">
                  <div>{{ formatDateTime(item.updated_at) }}</div>
                  <div class="muted">{{ item.updated_by_username || '—' }}</div>
                </template>
                <span v-else class="muted">—</span>
              </td>
              <td class="nowrap-cell">
                <button class="link-primary" type="button" @click="openEdit(item)">
                  {{ item.has_key || item.updated_at ? '编辑' : '配置' }}
                </button>
                <button
                  v-if="item.has_key || item.updated_at"
                  :class="item.enabled ? 'link-warning' : 'link-primary'"
                  type="button"
                  :disabled="togglingId === item.id"
                  @click="toggleEnabled(item)"
                >
                  {{ togglingId === item.id ? '…' : item.enabled ? '停用' : '启用' }}
                </button>
                <button
                  v-if="item.has_key || item.updated_at"
                  class="link-danger"
                  type="button"
                  @click="remove(item)"
                >
                  清除
                </button>
              </td>
            </tr>
            <tr
              v-if="isModelsExpanded(item.id)"
              :id="`model-detail-${item.id}`"
              class="model-detail-row"
            >
              <td colspan="10">
                <div class="model-detail-panel">
                  <div class="model-detail-head">
                    <div class="model-detail-title">
                      <strong>
                        {{ summaryOf(item).usingDefaults ? '内置默认模型' : '模型明细' }}（共
                        {{ summaryOf(item).total }} 个）
                      </strong>
                      <span class="muted">
                        {{ item.name }} · 厂商默认计费：{{ billingLabel(item) }}
                        <template v-if="summaryOf(item).usingDefaults">
                          · 未填写模型列表，当前使用厂商默认值
                        </template>
                      </span>
                    </div>
                    <button
                      class="ghost-btn model-detail-edit"
                      type="button"
                      @click="openEdit(item)"
                    >
                      编辑模型
                    </button>
                  </div>
                  <div v-if="summaryOf(item).entries.length" class="model-detail-list">
                    <div
                      v-for="entry in summaryOf(item).entries"
                      :key="entry.model"
                      class="model-detail-item"
                    >
                      <div class="model-detail-main">
                        <code class="model-detail-id" :title="entry.model">{{ entry.model }}</code>
                        <span v-if="entry.legacyImagePrefix" class="model-detail-tag">
                          旧配置 image: 前缀
                        </span>
                      </div>
                      <span :class="['badge', billingBadgeClass[entry.billingType]]">
                        {{ billingLabels[entry.billingType] }}
                      </span>
                      <div class="model-detail-sub">
                        <span>
                          {{ entry.tierOverridden ? `单模型覆盖 #${entry.tierRaw}` : '厂商默认计费' }}
                        </span>
                        <span v-if="entry.until">免费截止：{{ entry.until }}</span>
                        <span v-else-if="item.free_until">沿用厂商截止：{{ item.free_until }}</span>
                        <span v-else class="muted">免费截止：不限</span>
                      </div>
                    </div>
                  </div>
                  <p v-else class="muted model-detail-empty">暂无模型</p>
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>

    <!-- 编辑 / 配置弹窗 -->
    <div v-if="editing" class="modal-mask" @click.self="closeEdit">
      <div class="modal modal-wide">
        <h4>
          {{ editing.name }}
          <code>{{ editing.id }}</code>
        </h4>
        <p class="muted">
          默认接口：<code>{{ editing.default_base_url }}</code><br />
          默认模型：<code>{{ editing.default_models.join(', ') }}</code>
        </p>

        <div v-if="editing.note" class="config-note">
          <strong>配置提醒</strong>
          <span>{{ editing.note }}</span>
        </div>

        <form @submit.prevent="save">
          <label class="field">
            <span>
              厂商 API Key
              <template v-if="editing.has_key">（当前：{{ editing.api_key_masked }}）</template>
              <template v-else>（尚未配置）</template>
            </span>
            <input
              v-model="form.api_key"
              type="password"
              autocomplete="new-password"
              :placeholder="editing.has_key ? '留空表示不修改已保存的密钥' : '请输入该厂商的 API Key'"
              :disabled="saving || form.clear_api_key"
            />
          </label>

          <label v-if="editing.has_key" class="check-field">
            <input v-model="form.clear_api_key" type="checkbox" :disabled="saving" />
            <span>清除已保存的 API Key（清除后该厂商不再参与路由）</span>
          </label>

          <label class="field">
            <span>模型列表（可选，逗号分隔）</span>
            <input
              v-model="form.models"
              type="text"
              :placeholder="`默认：${editing.default_models.join(', ')}`"
              :disabled="saving"
            />
            <small class="field-hint">
              无需标记生图模型：发送明确画图请求时会按路由顺序调用模型的 <code>/images/generations</code>，
              模型是否支持生图由厂商返回结果决定，生成不了会自动换下一个；生成结果需为可访问的图片 URL。<br />
              可写 <code>模型名@2026-12-31T23:59:59+08:00</code> 为单个模型指定免费截止时间；
              也可追加 <code>#免费 / #积分 / #付费</code> 单独标记某个模型的计费类型（如
              <code>deepseek-chat#付费</code>）；留空使用默认模型。
            </small>
            <div class="fetch-models-row">
              <button
                class="ghost-btn"
                type="button"
                :disabled="fetchingModels || saving"
                @click="fetchModels"
              >
                {{ fetchingModels ? '拉取中…' : '从接口拉取模型' }}
              </button>
              <small class="field-hint">
                填写接口地址与密钥后拉取 <code>/models</code> 列表；留空密钥则复用已保存的密钥。
              </small>
            </div>
            <p v-if="fetchError" class="form-error block">{{ fetchError }}</p>
            <p v-if="fetchNotice" class="form-notice">{{ fetchNotice }}</p>

            <div v-if="fetchedModels.length" class="fetched-models">
              <div class="fetched-models-head">
                <strong>拉取到的模型（{{ fetchedFallback ? '厂商未提供 /models，已回退内置默认' : fetchedAutoBilling ? '计费类型已自动识别' : '计费类型需手动确认' }}，可修改并点「填入模型列表」）</strong>
                <span class="muted">{{ fetchedModels.filter((m) => m.selected && m.billing_type !== 'none').length }} / {{ fetchedModels.length }} 将使用</span>
              </div>
              <div class="fetched-models-list">
                <div v-for="item in fetchedModels" :key="item.id" class="fetched-model-row">
                  <label class="fetched-model-check">
                    <input v-model="item.selected" type="checkbox" />
                  </label>
                  <code class="fetched-model-id" :title="item.id">{{ item.id }}</code>
                  <span v-if="item.fallback" class="fetched-auto-tag" title="厂商未提供 /models 接口，使用内置默认模型">默认</span>
                  <span v-else-if="item.auto" class="fetched-auto-tag" title="根据接口返回的信息自动识别，可手动修改">自动</span>
                  <select
                    v-model="item.billing_type"
                    class="fetched-tier-select"
                    :class="billingBadgeClass[item.billing_type]"
                    :disabled="!item.selected"
                  >
                    <option value="free">免费模型</option>
                    <option value="credit">积分模型</option>
                    <option value="paid">付费模型</option>
                    <option value="none">不使用</option>
                  </select>
                </div>
              </div>
              <button class="primary-btn" type="button" @click="applyFetchedModels">
                填入模型列表
              </button>
            </div>
          </label>

          <label class="field">
            <span>计费类型（决定严格路由顺序）</span>
            <select v-model="form.billing_type" :disabled="saving">
              <option v-for="option in billingOptions" :key="option.value" :value="option.value">
                {{ option.label }}（{{ option.hint }}）
              </option>
            </select>
            <small class="field-hint">
              路由严格按 <strong>免费模型 → 积分模型 → 付费模型</strong> 排序，优先级数字无法让付费模型越过免费或积分模型；
              同一计费类型内才按优先级数字从小到大尝试。单个模型可用 <code>#免费</code> / <code>#积分</code> / <code>#付费</code> 覆盖此处的厂商默认计费类型。
            </small>
          </label>

          <div class="field-grid">
            <div class="field">
              <span>免费截止时间（可选，留空 = 不限）</span>
              <input
                v-model="form.free_until"
                type="text"
                placeholder="留空即可；也可填 2026-12-31T23:59:59+08:00"
                :disabled="saving"
              />
              <div class="preset-row">
                <button
                  class="preset-btn"
                  type="button"
                  :disabled="saving"
                  @click="setFreeUntilDays(7)"
                >
                  7 天后
                </button>
                <button
                  class="preset-btn"
                  type="button"
                  :disabled="saving"
                  @click="setFreeUntilDays(30)"
                >
                  30 天后
                </button>
                <button
                  class="preset-btn"
                  type="button"
                  :disabled="saving"
                  @click="setFreeUntilEndOfMonth()"
                >
                  本月底
                </button>
                <button
                  class="preset-btn preset-btn-muted"
                  type="button"
                  :disabled="saving"
                  @click="clearFreeUntil"
                >
                  清空（不限）
                </button>
              </div>
              <small class="field-hint">
                免费截止时间不是必填，也不能从厂商接口自动获知。留空即可；模型额度用完、限时结束或 Key
                失效时后端会自动跳过并切换下一个模型。快捷按钮仅用于在已知试用期时自动生成 ISO 时间。
              </small>
            </div>
            <label class="field">
              <span>优先级（0-9999，越小越靠前）</span>
              <input
                v-model="form.priority"
                type="number"
                min="0"
                max="9999"
                step="1"
                :disabled="saving"
              />
            </label>
          </div>

          <label class="field">
            <span>自定义接口地址（可选）</span>
            <input
              v-model="form.base_url"
              type="text"
              :placeholder="`默认：${editing.default_base_url}`"
              :disabled="saving"
            />
          </label>

          <label class="check-field">
            <input v-model="form.enabled" type="checkbox" :disabled="saving" />
            <span>启用该厂商（停用后不参与路由）</span>
          </label>

          <p v-if="editError" class="form-error block">{{ editError }}</p>

          <div class="modal-actions">
            <button class="ghost-btn" type="button" :disabled="saving" @click="closeEdit">取消</button>
            <button class="primary-btn" type="submit" :disabled="saving">
              {{ saving ? '保存中…' : '保存配置' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </section>
</template>
