// 后端接口封装：开发时由 Vite 代理到 http://127.0.0.1:8000
const API_BASE = import.meta.env.VITE_API_BASE || '/api'

async function request(path, { method = 'GET', body, headers = {} } = {}) {
  const options = {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    headers: { ...headers },
  }
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json'
    options.body = JSON.stringify(body)
  }

  let response
  try {
    response = await fetch(`${API_BASE}${path}`, options)
  } catch {
    throw new Error('无法连接后端服务，请确认后端已启动')
  }

  let data = null
  try {
    data = await response.json()
  } catch {
    // 非 JSON 响应时保持 data 为空
  }

  if (!response.ok) {
    const message =
      (data && typeof data.error === 'string' && data.error) ||
      (data && data.error && data.error.message) ||
      `请求失败（HTTP ${response.status}）`
    const error = new Error(message)
    error.status = response.status
    throw error
  }
  return data
}

export const api = {
  register: (username, password) =>
    request('/auth/register', { method: 'POST', body: { username, password } }),
  login: (username, password) =>
    request('/auth/login', { method: 'POST', body: { username, password } }),
  logout: () => request('/auth/logout', { method: 'POST' }),
  me: () => request('/auth/me'),

  listKeys: () => request('/keys'),
  createKey: (name) => request('/keys', { method: 'POST', body: { name } }),
  deleteKey: (id) => request(`/keys/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  getStats: ({ page = 1, pageSize = 5 } = {}) =>
    request(
      `/stats?recent_page=${encodeURIComponent(page)}&recent_page_size=${encodeURIComponent(pageSize)}`
    ),
  getProviders: () => request('/providers'),

  listClaimTasks: () => request('/claim-tasks'),
  claimTask: (taskId) =>
    request(`/claim-tasks/${encodeURIComponent(taskId)}/claim`, { method: 'POST' }),

  listProviderConfigs: () => request('/provider-configs'),
  // 从厂商 /models 接口拉取模型列表；api_key 留空时后端复用已保存的密钥
  fetchProviderModels: (providerId, payload) =>
    request(`/provider-configs/${encodeURIComponent(providerId)}/fetch-models`, {
      method: 'POST',
      body: payload,
    }),
  saveProviderConfig: (providerId, payload) =>
    request(`/provider-configs/${encodeURIComponent(providerId)}`, { method: 'PUT', body: payload }),
  deleteProviderConfig: (providerId) =>
    request(`/provider-configs/${encodeURIComponent(providerId)}`, { method: 'DELETE' }),

  listUsers: () => request('/admin/users'),
  setUserDisabled: (id, disabled) =>
    request(`/admin/users/${encodeURIComponent(id)}/disabled`, {
      method: 'PUT',
      body: { disabled },
    }),
}
