export const reportReasons = { spam: '垃圾信息', inappropriate: '不当内容', harassment: '骚扰', copyright: '版权侵犯', other: '其他' }
export const reportStatuses = {
  pending: { label: '待处理', type: 'warning' }, processing: { label: '处理中', type: 'warning' },
  resolved: { label: '已处理', type: 'success' }, rejected: { label: '已驳回', type: 'info' }
}
export function reportTarget(report) {
  if (report.comment_id) return `评论 #${report.comment_id} · ${report.comment_preview || '查看评论原文'}`
  if (report.post_id) return `帖子 · ${report.post_title || '#' + report.post_id}`
  return '关联内容不可用'
}
export function formatDate(value) {
  if (!value || !Number.isFinite(new Date(value).getTime())) return '—'
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(new Date(value)).replaceAll('/', '-')
}
export function safeMediaUrl(value) {
  if (!value) return ''
  try {
    const url = new URL(value, 'http://localhost')
    return ['http:', 'https:'].includes(url.protocol) && !value.startsWith('//') ? value : ''
  } catch { return '' }
}
