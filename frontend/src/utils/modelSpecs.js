// 模型列表配置解析：格式为「模型名@免费截止时间#计费类型」，@ 与 # 两段都可省略。
// 厂商默认模型在 models 为空时作为兜底展示，解析规则与后端 parse_model_specs 保持一致。

export const MODEL_BILLING_LABELS = {
  free: '免费模型',
  credit: '积分模型',
  paid: '付费模型',
}

const BILLING_ALIASES = {
  free: 'free',
  免费: 'free',
  免费模型: 'free',
  credit: 'credit',
  credits: 'credit',
  point: 'credit',
  points: 'credit',
  积分: 'credit',
  积分模型: 'credit',
  paid: 'paid',
  pay: 'paid',
  付费: 'paid',
  付费模型: 'paid',
}

export function normalizeBillingType(value, fallback = 'free') {
  const key = String(value ?? '')
    .trim()
    .toLowerCase()
  return BILLING_ALIASES[key] || fallback
}

// 只解析用户显式填写的 models 字符串；不填默认模型，供弹窗保留/回填单模型信息。
function parseRawModelEntries(raw) {
  const entries = []
  const indexByModel = new Map()
  for (const chunk of String(raw || '').split(',')) {
    const text = chunk.trim()
    if (!text) continue

    const hashIndex = text.indexOf('#')
    const nameAndUntil = hashIndex >= 0 ? text.slice(0, hashIndex) : text
    const tierRaw = hashIndex >= 0 ? text.slice(hashIndex + 1).trim() : ''

    const atIndex = nameAndUntil.indexOf('@')
    const rawName = (atIndex >= 0 ? nameAndUntil.slice(0, atIndex) : nameAndUntil).trim()
    const until = (atIndex >= 0 ? nameAndUntil.slice(atIndex + 1) : '').trim()

    // 兼容旧配置遗留的 image: 前缀：只用于按模型名匹配计费/截止时间，不再回填该前缀
    const legacyImagePrefix = rawName.startsWith('image:')
    const model = (legacyImagePrefix ? rawName.slice(6) : rawName).trim()
    if (!model) continue

    const entry = {
      model,
      until,
      tier: normalizeBillingType(tierRaw, ''),
      tierRaw,
      legacyImagePrefix,
      raw: text,
    }
    if (indexByModel.has(model)) {
      entries[indexByModel.get(model)] = entry
    } else {
      indexByModel.set(model, entries.length)
      entries.push(entry)
    }
  }
  return entries
}

// 弹窗用：模型名 → { until, billing_type }，billing_type 为空串表示未显式覆盖。
export function parseConfiguredModels(raw) {
  const result = {}
  for (const entry of parseRawModelEntries(raw)) {
    result[entry.model] = {
      until: entry.until,
      billing_type: entry.tier || '',
    }
  }
  return result
}

// 列表展示用：返回带默认计费、来源标记、计费统计的模型明细。
export function summarizeModelSpecs(raw, defaultBillingType = 'free', fallbackModels = []) {
  const defaultType = normalizeBillingType(defaultBillingType)
  const rawEntries = parseRawModelEntries(raw)
  const usingDefaults = rawEntries.length === 0

  let entries
  if (usingDefaults) {
    const seen = new Set()
    entries = []
    for (const rawModel of fallbackModels || []) {
      const model = String(rawModel || '').trim()
      if (!model || seen.has(model)) continue
      seen.add(model)
      entries.push({
        model,
        until: '',
        tier: null,
        tierRaw: '',
        legacyImagePrefix: false,
        raw: model,
        billingType: defaultType,
        billingLabel: MODEL_BILLING_LABELS[defaultType],
        tierOverridden: false,
      })
    }
  } else {
    entries = rawEntries.map((entry) => {
      const billingType = entry.tier || defaultType
      return {
        ...entry,
        billingType,
        billingLabel: MODEL_BILLING_LABELS[billingType],
        tierOverridden: Boolean(entry.tier),
      }
    })
  }

  const counts = { free: 0, credit: 0, paid: 0 }
  for (const entry of entries) {
    counts[entry.billingType] += 1
  }
  return { entries, total: entries.length, counts, usingDefaults }
}
