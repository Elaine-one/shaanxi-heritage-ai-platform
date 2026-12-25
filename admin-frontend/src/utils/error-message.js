// 后端错误结构有三种：{message}、DRF {detail}、heritage_api 的 {error}，
// 以及序列化器字段错误字典 {字段: [错误]}。统一提取为可读文案；
// 识别不出时返回空串，由调用方决定兜底文案。
export function extractErrorMessage(data) {
  if (!data || typeof data !== 'object') return ''
  if (typeof data.message === 'string' && data.message) return data.message
  if (typeof data.detail === 'string' && data.detail) return data.detail
  if (typeof data.error === 'string' && data.error) return data.error
  const parts = []
  for (const [key, value] of Object.entries(data)) {
    if (Array.isArray(value)) parts.push(`${key}: ${value.join('、')}`)
    else if (typeof value === 'string') parts.push(`${key}: ${value}`)
  }
  return parts.join('；')
}
