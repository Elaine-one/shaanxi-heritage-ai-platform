export const menuGroups = [
  { label: '', items: [
    { path: '/', title: '仪表盘', icon: 'Odometer' },
    { path: '/heritage', title: '非遗项目', icon: 'Collection' },
    { path: '/news', title: '新闻资讯', icon: 'Document' },
    { path: '/policy', title: '政策法规', icon: 'Notebook' },
    { path: '/forum', title: '论坛管理', icon: 'ChatDotRound', children: [
      { path: '/forum/posts', title: '帖子管理', icon: 'ChatDotRound' },
      { path: '/forum/tags', title: '标签管理', icon: 'PriceTag' },
      { path: '/forum/announcements', title: '公告管理', icon: 'Bell' },
      { path: '/forum/rules', title: '版规管理', icon: 'List' },
      { path: '/forum/reports', title: '举报管理', icon: 'Warning' }
    ] },
    { path: '/creation', title: '创作管理', icon: 'Picture' },
    { path: '/users', title: '用户管理', icon: 'User' }
  ] }
]

export function adminLocation(path, title = '') {
  const breadcrumbs = [{ title: '仪表盘', path: '/' }]
  if (path === '/') return { activeMenu: '/', breadcrumbs }
  const matches = item => path === item.path || path.startsWith(`${item.path}/`)
  for (const item of menuGroups.flatMap(group => group.items)) {
    if (item.path === '/' || !matches(item)) continue
    breadcrumbs.push({ title: item.title, path: item.children || path === item.path ? null : item.path })
    const child = item.children?.find(matches)
    if (child) breadcrumbs.push({ title: child.title, path: path === child.path ? null : child.path })
    const current = child || item
    if (path !== current.path && title) breadcrumbs.push({ title, path: null })
    return { activeMenu: current.path, breadcrumbs }
  }
  if (title) breadcrumbs.push({ title, path: null })
  return { activeMenu: '', breadcrumbs }
}
