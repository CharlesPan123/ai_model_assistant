<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../api.js'
import { formatDateTime, toLocalIsoString } from '../utils/format.js'

const providers = ref([])
const loading = ref(true)
const error = ref('')
const notice = ref('')

const editing = ref(null)
const saving = ref(false)
const editError = ref('')

const form = reactive({
  api_key: '',
  models: '',
  free_until: '',
  base_url: '',
  priority: 100,
  enabled: true,
  clear_api_key: false,
})

const configuredCount = computed(() => providers.value.filter((item) => item.has_key).length)
const enabledCount = computed(
  () => providers.value.filter((item) => item.has_key && item.enabled).length
)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.listProviderConfigs()
    providers.value = data.providers || []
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
  form.api_key = ''
  form.models = item.models || ''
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

function statusOf(item) {
  if (!item.has_key) return { label: '未配置', cls: 'badge-gray' }
  if (!item.enabled) return { label: '已停用', cls: 'badge-orange' }
  return { label: '已启用', cls: 'badge-green' }
}

onMounted(load)
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div>
        <h3>厂商 API Key 配置</h3>
        <p class="muted">
          为当前账户填写各免费模型厂商的 API Key、模型与免费截止时间，保存后立即生效，无需修改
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
        未填写 API Key 或已停用的厂商会自动跳过。优先级数字越小越靠前，多个模型按优先级依次尝试，失败或免费期已过时自动切换到下一个。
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
      <table class="data-table">
        <thead>
          <tr>
            <th>厂商</th>
            <th>状态</th>
            <th>API Key</th>
            <th>模型列表</th>
            <th>免费截止时间</th>
            <th>接口地址</th>
            <th>优先级</th>
            <th>最后修改</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in providers" :key="item.id">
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
            <td class="config-cell">
              <template v-if="item.models">
                <code>{{ item.models }}</code>
              </template>
              <template v-else>
                <span class="muted">默认：</span>
                <code>{{ item.default_models.join(', ') }}</code>
              </template>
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
                class="link-danger"
                type="button"
                @click="remove(item)"
              >
                清除
              </button>
            </td>
          </tr>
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
              可写 <code>模型名@2026-12-31T23:59:59+08:00</code> 为单个模型指定免费截止时间（需完整 ISO 时间）；留空使用默认模型。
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
