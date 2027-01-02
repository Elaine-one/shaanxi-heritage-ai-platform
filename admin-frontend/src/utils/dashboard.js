const resources = {
  auth: '身份认证', user: '用户账号', heritage: '非遗项目', news: '新闻资讯',
  policy: '政策法规', post: '论坛帖子', tag: '论坛标签', announcement: '公告',
  rule: '版规', report: '举报', creation: '用户创作',
  forumtag: '论坛标签', forumpost: '论坛帖子', usercreation: '用户创作',
  forumannouncement: '公告', forumrule: '版规', forumreport: '举报'
}

export const dashboardMetrics = [
  { key: 'heritage_count', label: '已发布非遗项目', icon: 'Collection' },
  { key: 'news_count', label: '已发布资讯', icon: 'Document' },
  { key: 'user_count', label: '注册用户', icon: 'User' },
  { key: 'post_count', label: '论坛帖子', icon: 'ChatDotRound' },
  { key: 'creation_count', label: '用户创作', icon: 'Picture' },
  { key: 'pending_report_count', label: '待处理举报', icon: 'Warning', attention: true },
  { key: 'today_user_count', label: '今日新增用户', icon: 'UserFilled' },
  { key: 'week_post_count', label: '近 7 日新帖', icon: 'TrendCharts' }
]

export const dashboardShortcuts = [
  { label: '非遗管理', path: '/heritage', icon: 'Collection' },
  { label: '资讯管理', path: '/news', icon: 'Document' },
  { label: '处理举报', path: '/forum/reports', icon: 'Warning', pending: true },
  { label: '用户管理', path: '/users', icon: 'User' },
  { label: '创作管理', path: '/creation', icon: 'Picture' }
]

export function displayCount(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? new Intl.NumberFormat('zh-CN').format(value) : '—'
}

export function operationTarget(log) {
  return log.resource_name || resources[log.resource_type] || log.resource_type || '—'
}

export function operationResource(log) {
  return resources[log.resource_type] || log.resource_type || '—'
}

export function operationAction(log) {
  return log.action_display || {
    create: '新增', update: '修改', delete: '删除', login: '登录', logout: '退出'
  }[log.action] || log.action || '操作'
}

export function operationTime(value, full = false) {
  if (!value) return '—'
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return '—'
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', ...(full ? { year: 'numeric' } : {}),
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false
  }).format(date).replaceAll('/', '-')
}
