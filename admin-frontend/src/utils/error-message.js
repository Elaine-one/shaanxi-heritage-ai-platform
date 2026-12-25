// 后端错误结构有四种：{message}、DRF {detail}、heritage_api 的 {error}，
// 以及序列化器字段错误字典 {字段: [错误] 或嵌套索引对象}。统一提取为
// 可读文案；识别不出时返回空串，由调用方决定兜底文案。
export function extractErrorMessage(data) {
  if (!data || typeof data !== 'object') return ''
  if (typeof data.message === 'string' && data.message) return data.message
  if (typeof data.detail === 'string' && data.detail) return data.detail
  if (typeof data.error === 'string' && data.error) return data.error
  const parts = []
  for (const [key, value] of Object.entries(data)) {
    const text = expandErrorValue(value)
    if (text) parts.push(`${key}: ${text}`)
  }
  return parts.join('；')
}

function expandErrorValue(value) {
  if (Array.isArray(value)) {
    return value.map(item => expandErrorValue(item)).filter(Boolean).join('、')
  }
  if (value && typeof value === 'object') {
    // DRF ListField 嵌套错误形如 {"0": ["请输入..."] }：按索引展开。
    return Object.entries(value)
      .map(([k, v]) => `${k}: ${expandErrorValue(v)}`)
      .filter(Boolean).join('；')
  }
  if (typeof value === 'string' && value) return value
  return ''
}
